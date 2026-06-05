/*
 * main.c
 *
 * Entry point for the Wayland transparency proxy.
 *
 * Usage:
 *   ./wayland-proxy <app> [app-args...]
 *
 * What happens:
 *   1. Connect to the real GNOME compositor socket
 *      (reads $WAYLAND_DISPLAY, falls back to "wayland-0")
 *   2. Create our own proxy socket in $XDG_RUNTIME_DIR/wayland-proxy
 *   3. Fork + exec the target app with WAYLAND_DISPLAY=wayland-proxy
 *   4. Accept exactly one client connection (the app we just launched)
 *   5. Hand both fds to run_proxy() for the event loop
 *
 * JSON log lines are written to stdout; diagnostic messages to stderr.
 * Pipe stdout to `jq .` for pretty-printed output during development.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <errno.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>

#include "proxy.h"

/* ── Helper: connect to the real compositor ─────────────────────────────── */

static int connect_to_compositor(void)
{
    const char *display = getenv("WAYLAND_DISPLAY");
    const char *runtime = getenv("XDG_RUNTIME_DIR");

    if (!display || display[0] == '\0') display = "wayland-0";
    if (!runtime || runtime[0] == '\0') runtime = "/run/user/1000";

    char path[256];
    if (display[0] == '/') {
        /* Absolute path — use as-is */
        snprintf(path, sizeof(path), "%s", display);
    } else {
        /* Relative name — join with XDG_RUNTIME_DIR */
        snprintf(path, sizeof(path), "%s/%s", runtime, display);
    }

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) { perror("[main] socket"); return -1; }

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    strncpy(addr.sun_path, path, sizeof(addr.sun_path) - 1);

    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        fprintf(stderr, "[main] Cannot connect to compositor at '%s': %s\n",
                path, strerror(errno));
        close(fd);
        return -1;
    }

    fprintf(stderr, "[main] Connected to compositor: %s\n", path);
    return fd;
}

/* ── Helper: create our proxy socket ───────────────────────────────────── */

static int create_proxy_socket(const char *name, char *out_path, size_t out_sz)
{
    const char *runtime = getenv("XDG_RUNTIME_DIR");
    if (!runtime || runtime[0] == '\0') runtime = "/run/user/1000";

    snprintf(out_path, out_sz, "%s/%s", runtime, name);

    /* Remove stale socket file if it exists */
    unlink(out_path);

    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) { perror("[main] socket"); return -1; }

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    strncpy(addr.sun_path, out_path, sizeof(addr.sun_path) - 1);

    if (bind(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
        perror("[main] bind");
        close(fd);
        return -1;
    }

    if (listen(fd, 4) < 0) {
        perror("[main] listen");
        close(fd);
        return -1;
    }

    fprintf(stderr, "[main] Proxy socket: %s\n", out_path);
    return fd;
}

/* ── Cleanup on exit ────────────────────────────────────────────────────── */

static char g_proxy_path[256];

static void cleanup(void)
{
    if (g_proxy_path[0]) unlink(g_proxy_path);
}

static void handle_sigchld(int sig)
{
    (void)sig;
    /* Reap any zombie child processes */
    while (waitpid(-1, NULL, WNOHANG) > 0) {}
}

/* ── main ───────────────────────────────────────────────────────────────── */

int main(int argc, char *argv[])
{
    if (argc < 2) {
        fprintf(stderr,
                "Usage: %s <app> [args...]\n"
                "\n"
                "Examples:\n"
                "  %s gtk4-demo\n"
                "  %s gnome-calculator\n"
                "  %s gedit\n"
                "\n"
                "JSON log lines are written to stdout.\n"
                "Pipe to 'jq .' for formatted output.\n",
                argv[0], argv[0], argv[0], argv[0]);
        return 1;
    }

    /* Ignore SIGPIPE — we handle broken pipes via return values */
    signal(SIGPIPE, SIG_IGN);
    signal(SIGCHLD, handle_sigchld);
    atexit(cleanup);

    /* 1. Connect to real compositor */
    int compositor_fd = connect_to_compositor();
    if (compositor_fd < 0) return 1;

    /* 2. Create proxy socket */
    int server_fd = create_proxy_socket("wayland-proxy",
                                        g_proxy_path, sizeof(g_proxy_path));
    if (server_fd < 0) { close(compositor_fd); return 1; }

    /* 3. Fork + exec target app */
    pid_t pid = fork();
    if (pid < 0) {
        perror("[main] fork");
        close(compositor_fd);
        close(server_fd);
        return 1;
    }

    if (pid == 0) {
        /* ── Child process ── */

        /* Point the app at our proxy socket */
        setenv("WAYLAND_DISPLAY", "wayland-proxy", 1);

        /* Silence libwayland's own debug output — we do our own logging */
        unsetenv("WAYLAND_DEBUG");

        /* Child does not need these fds */
        close(compositor_fd);
        close(server_fd);

        execvp(argv[1], argv + 1);
        fprintf(stderr, "[child] execvp('%s'): %s\n", argv[1], strerror(errno));
        exit(1);
    }

    fprintf(stderr, "[main] Launched '%s' (pid=%d)\n", argv[1], pid);

    /* 4. Accept the app's connection (it may take a moment to start) */
    fprintf(stderr, "[main] Waiting for client connection...\n");

    int client_fd = accept(server_fd, NULL, NULL);
    if (client_fd < 0) {
        perror("[main] accept");
        close(server_fd);
        close(compositor_fd);
        return 1;
    }

    /* We only proxy one client — stop accepting */
    close(server_fd);

    fprintf(stderr, "[main] Client connected — starting proxy loop\n");
    fprintf(stderr, "[main] JSON events on stdout\n");
    fprintf(stderr, "────────────────────────────────────────\n");

    /* 5. Run the proxy event loop (blocks until disconnect) */
    int rc = run_proxy(client_fd, compositor_fd);

    close(client_fd);
    close(compositor_fd);

    /* Wait for child */
    int status;
    waitpid(pid, &status, 0);
    fprintf(stderr, "[main] App exited (status=%d)\n", status);

    return rc;
}
