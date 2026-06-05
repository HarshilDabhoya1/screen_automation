/*
 * proxy.c
 *
 * Bidirectional Wayland message forwarder.
 *
 * The tricky part is ancillary data (file descriptors sent via SCM_RIGHTS).
 * Plain read()/write() would silently drop them, breaking wl_shm pool
 * creation and any other protocol that passes fds.  We use recvmsg() /
 * sendmsg() throughout so fds are faithfully relayed.
 *
 * Reading strategy
 * ────────────────
 * We read up to READ_BUF_SIZE bytes at a time.  Each read may contain
 * zero, one, or many complete Wayland messages, possibly followed by a
 * partial message.
 *
 * For forwarding we send the raw bytes verbatim — partial trailing
 * data is fine because the destination will buffer it and wait for
 * the rest (Unix stream sockets guarantee ordering and no loss).
 *
 * For parsing we iterate over complete messages only (offset + 8 ≤ n
 * and the declared msg_size fits within what we read).  Partial
 * messages at the tail of a read are skipped — they will be parsed
 * when the next read delivers the missing bytes.  This means we may
 * very occasionally miss a message that straddles two reads; for Phase 1
 * observation that is acceptable.
 */

#include "proxy.h"
#include "object_map.h"
#include "message_log.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <errno.h>
#include <poll.h>
#include <sys/socket.h>

/* ── Constants ──────────────────────────────────────────────────────────── */

#define READ_BUF_SIZE  (64 * 1024)   /* 64 KiB per read */
#define MAX_FDS        28            /* max fds in one SCM_RIGHTS message    */
#define WAYLAND_HDR    8             /* object_id(4) + size+opcode(4) bytes  */

/* ── Forward one direction ──────────────────────────────────────────────── */

/*
 * forward_once — drain up to READ_BUF_SIZE bytes from src, parse any
 * complete Wayland messages found, then write everything to dst.
 *
 * Returns:
 *   > 0   bytes forwarded
 *   0     peer closed the connection
 *   < 0   error (check errno; EAGAIN/EWOULDBLOCK means nothing ready)
 */
static int forward_once(int src, int dst,
                        ObjectMap *map, MsgDirection dir)
{
    uint8_t  buf[READ_BUF_SIZE];
    int      fds[MAX_FDS];
    int      fd_count = 0;

    /* ── 1. Receive (with ancillary fd support) ── */
    char cmsg_in_buf[CMSG_SPACE(sizeof(int) * MAX_FDS)];
    memset(cmsg_in_buf, 0, sizeof(cmsg_in_buf));

    struct iovec  iov_in  = { .iov_base = buf, .iov_len = sizeof(buf) };
    struct msghdr hdr_in  = {
        .msg_iov        = &iov_in,
        .msg_iovlen     = 1,
        .msg_control    = cmsg_in_buf,
        .msg_controllen = sizeof(cmsg_in_buf),
    };

    ssize_t n = recvmsg(src, &hdr_in, MSG_DONTWAIT);
    if (n <= 0) return (int)n;

    /* Extract file descriptors from ancillary data */
    for (struct cmsghdr *cm = CMSG_FIRSTHDR(&hdr_in);
         cm != NULL;
         cm = CMSG_NXTHDR(&hdr_in, cm))
    {
        if (cm->cmsg_level == SOL_SOCKET && cm->cmsg_type == SCM_RIGHTS) {
            int count = (int)((cm->cmsg_len - CMSG_LEN(0)) / sizeof(int));
            if (count > MAX_FDS) count = MAX_FDS;
            memcpy(fds, CMSG_DATA(cm), (size_t)count * sizeof(int));
            fd_count = count;
        }
    }

    /* ── 2. Parse complete messages in buf[0..n) ── */
    size_t offset = 0;
    while (offset + WAYLAND_HDR <= (size_t)n) {
        uint32_t obj_id;
        uint32_t size_opcode;
        memcpy(&obj_id,      buf + offset,     4);
        memcpy(&size_opcode, buf + offset + 4, 4);

        uint16_t msg_size = (uint16_t)((size_opcode >> 16) & 0xFFFF);
        uint16_t opcode   = (uint16_t)(size_opcode & 0xFFFF);

        /* Sanity: msg_size must be at least 8 and fit within what we read */
        if (msg_size < WAYLAND_HDR || offset + msg_size > (size_t)n)
            break;   /* partial message — stop parsing, still forward */

        process_message(map, dir,
                        obj_id, opcode,
                        buf + offset + WAYLAND_HDR,
                        msg_size - WAYLAND_HDR);

        offset += msg_size;
    }

    /* ── 3. Forward raw bytes to dst (preserving fds) ── */
    char cmsg_out_buf[CMSG_SPACE(sizeof(int) * MAX_FDS)];
    memset(cmsg_out_buf, 0, sizeof(cmsg_out_buf));

    struct iovec  iov_out = { .iov_base = buf, .iov_len = (size_t)n };
    struct msghdr hdr_out = {
        .msg_iov    = &iov_out,
        .msg_iovlen = 1,
    };

    if (fd_count > 0) {
        hdr_out.msg_control    = cmsg_out_buf;
        hdr_out.msg_controllen = CMSG_SPACE(sizeof(int) * (size_t)fd_count);

        struct cmsghdr *cm_out = CMSG_FIRSTHDR(&hdr_out);
        cm_out->cmsg_level = SOL_SOCKET;
        cm_out->cmsg_type  = SCM_RIGHTS;
        cm_out->cmsg_len   = CMSG_LEN(sizeof(int) * (size_t)fd_count);
        memcpy(CMSG_DATA(cm_out), fds, sizeof(int) * (size_t)fd_count);
    }

    ssize_t sent = sendmsg(dst, &hdr_out, 0);
    if (sent < 0) {
        perror("[proxy] sendmsg");
        /* Close forwarded fds to avoid leaking them */
        for (int i = 0; i < fd_count; i++) close(fds[i]);
        return -1;
    }

    /* Close the duplicated fds — the receiver now owns them */
    for (int i = 0; i < fd_count; i++) close(fds[i]);

    return (int)n;
}

/* ── Public event loop ──────────────────────────────────────────────────── */

int run_proxy(int client_fd, int compositor_fd)
{
    ObjectMap map;
    object_map_init(&map);

    fprintf(stderr, "[proxy] Event loop started (client_fd=%d compositor_fd=%d)\n",
            client_fd, compositor_fd);

    struct pollfd pfds[2];
    pfds[0].fd     = client_fd;
    pfds[0].events = POLLIN | POLLHUP | POLLERR;
    pfds[1].fd     = compositor_fd;
    pfds[1].events = POLLIN | POLLHUP | POLLERR;

    for (;;) {
        int ret = poll(pfds, 2, -1 /* block forever until event */);

        if (ret < 0) {
            if (errno == EINTR) continue;
            perror("[proxy] poll");
            return -1;
        }

        /* ── Client → Compositor ── */
        if (pfds[0].revents & POLLIN) {
            int r = forward_once(client_fd, compositor_fd, &map, DIR_C2S);
            if (r == 0) {
                fprintf(stderr, "[proxy] Client closed connection\n");
                return 0;
            }
            if (r < 0 && errno != EAGAIN && errno != EWOULDBLOCK) {
                perror("[proxy] forward client→compositor");
                return -1;
            }
        }

        /* ── Compositor → Client ── */
        if (pfds[1].revents & POLLIN) {
            int r = forward_once(compositor_fd, client_fd, &map, DIR_S2C);
            if (r == 0) {
                fprintf(stderr, "[proxy] Compositor closed connection\n");
                return 0;
            }
            if (r < 0 && errno != EAGAIN && errno != EWOULDBLOCK) {
                perror("[proxy] forward compositor→client");
                return -1;
            }
        }

        /* ── Hang-up / error on either end ── */
        if (pfds[0].revents & (POLLHUP | POLLERR)) {
            fprintf(stderr, "[proxy] Client socket hung up\n");
            return 0;
        }
        if (pfds[1].revents & (POLLHUP | POLLERR)) {
            fprintf(stderr, "[proxy] Compositor socket hung up\n");
            return 0;
        }
    }
}
