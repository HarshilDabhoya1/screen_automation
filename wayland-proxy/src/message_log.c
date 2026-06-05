/*
 * message_log.c
 *
 * Wayland protocol message parser + JSON logger.
 *
 * We handle every message that:
 *   (a) creates a new object       → update ObjectMap
 *   (b) destroys an object         → update ObjectMap
 *   (c) carries information we     → emit JSON log line to stdout
 *       want to observe
 *
 * All other messages are silently forwarded by proxy.c without touching
 * this file — we never need to understand every protocol message, only
 * the ones relevant to building our screen state model.
 */

#include "message_log.h"
#include <stdio.h>
#include <string.h>
#include <time.h>

/* ── Argument parsing helpers ───────────────────────────────────────────── */

static uint32_t read_u32(const uint8_t **p, size_t *rem)
{
    if (*rem < 4) return 0;
    uint32_t v;
    memcpy(&v, *p, 4);
    *p   += 4;
    *rem -= 4;
    return v;
}

static int32_t read_i32(const uint8_t **p, size_t *rem)
{
    return (int32_t)read_u32(p, rem);
}

/*
 * read_string — Wayland wire-encoded string
 *   uint32  : byte length including the NUL terminator
 *   bytes   : the string content
 *   padding : to next 4-byte boundary
 *
 * Returns a pointer directly into *p (not separately allocated).
 * The string IS NUL-terminated in the wire buffer, so it is safe to
 * treat the returned pointer as a C string.
 */
static const char *read_string(const uint8_t **p, size_t *rem)
{
    if (*rem < 4) return "";
    uint32_t len = read_u32(p, rem);   /* incl. NUL */
    if (len == 0) return "";

    uint32_t padded = (len + 3u) & ~3u;
    if (*rem < padded) return "";

    const char *s = (const char *)*p;
    *p   += padded;
    *rem -= padded;
    return s;
}

/* Skip over a wl_array argument (uint32 len + padded bytes). */
static void skip_array(const uint8_t **p, size_t *rem)
{
    if (*rem < 4) return;
    uint32_t len    = read_u32(p, rem);
    uint32_t padded = (len + 3u) & ~3u;
    if (*rem >= padded) { *p += padded; *rem -= padded; }
}

/* Milliseconds since proxy start (monotonic). */
static uint64_t now_ms(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)ts.tv_nsec / 1000000ULL;
}

/*
 * json_escape — write string s into buf, escaping characters that would
 * break a JSON string literal.  buf must be at least 2*len+1 bytes.
 */
static void json_escape(const char *s, char *buf, size_t bufsz)
{
    size_t j = 0;
    for (size_t i = 0; s[i] && j + 3 < bufsz; i++) {
        unsigned char c = (unsigned char)s[i];
        if      (c == '"')  { buf[j++] = '\\'; buf[j++] = '"';  }
        else if (c == '\\') { buf[j++] = '\\'; buf[j++] = '\\'; }
        else if (c == '\n') { buf[j++] = '\\'; buf[j++] = 'n';  }
        else if (c == '\r') { buf[j++] = '\\'; buf[j++] = 'r';  }
        else if (c == '\t') { buf[j++] = '\\'; buf[j++] = 't';  }
        else                { buf[j++] = (char)c; }
    }
    buf[j] = '\0';
}

/* Convenience macro: emit a JSON line and flush. */
#define LOG(fmt, ...) \
    do { printf(fmt "\n", ##__VA_ARGS__); fflush(stdout); } while (0)

/* ── Main dispatcher ────────────────────────────────────────────────────── */

void process_message(ObjectMap    *map,
                     MsgDirection  dir,
                     uint32_t      obj_id,
                     uint16_t      opcode,
                     const uint8_t *args,
                     size_t         args_len)
{
    const uint8_t *p   = args;
    size_t         rem = args_len;
    uint64_t       ts  = now_ms();

    ObjectEntry   *entry = object_map_get(map, obj_id);
    InterfaceType  iface = entry ? entry->type : IFACE_UNKNOWN;

    char esc[512];  /* scratch buffer for JSON-escaped strings */

    /* ════════════════════════════════════════════════════════════════════
     * CLIENT → COMPOSITOR  (requests)
     * ════════════════════════════════════════════════════════════════════ */
    if (dir == DIR_C2S) {

        /* ── wl_display ──────────────────────────────────────────────── */
        if (iface == IFACE_WL_DISPLAY) {
            if (opcode == 0) {
                /* wl_display.sync(callback: new_id) */
                uint32_t cb_id = read_u32(&p, &rem);
                object_map_set(map, cb_id, IFACE_WL_CALLBACK, obj_id);
            }
            else if (opcode == 1) {
                /* wl_display.get_registry(registry: new_id) */
                uint32_t reg_id = read_u32(&p, &rem);
                object_map_set(map, reg_id, IFACE_WL_REGISTRY, obj_id);
            }
        }

        /* ── wl_registry ─────────────────────────────────────────────── */
        else if (iface == IFACE_WL_REGISTRY) {
            if (opcode == 0) {
                /*
                 * wl_registry.bind(name: uint, interface: string,
                 *                  version: uint, id: new_id)
                 *
                 * NOTE: because the XML <arg type="new_id"> has no
                 * interface attribute, the client encodes the interface
                 * name + version inline on the wire before the new id.
                 */
                uint32_t    global_name = read_u32(&p, &rem);
                const char *iface_name  = read_string(&p, &rem);
                uint32_t    version     = read_u32(&p, &rem);
                uint32_t    new_id      = read_u32(&p, &rem);

                InterfaceType type = iface_from_string(iface_name);
                object_map_set(map, new_id, type, obj_id);

                json_escape(iface_name, esc, sizeof(esc));
                LOG("{\"ts\":%llu,\"event\":\"bind\","
                    "\"global_name\":%u,\"interface\":\"%s\","
                    "\"version\":%u,\"new_id\":%u}",
                    (unsigned long long)ts, global_name, esc, version, new_id);
            }
        }

        /* ── wl_compositor ───────────────────────────────────────────── */
        else if (iface == IFACE_WL_COMPOSITOR) {
            if (opcode == 0) {
                /* wl_compositor.create_surface(id: new_id) */
                uint32_t new_id = read_u32(&p, &rem);
                object_map_set(map, new_id, IFACE_WL_SURFACE, obj_id);
                LOG("{\"ts\":%llu,\"event\":\"create_surface\","
                    "\"surface_id\":%u}",
                    (unsigned long long)ts, new_id);
            }
        }

        /* ── wl_shm ──────────────────────────────────────────────────── */
        else if (iface == IFACE_WL_SHM) {
            if (opcode == 0) {
                /*
                 * wl_shm.create_pool(id: new_id, fd: fd, size: int)
                 * The fd is sent as ancillary data — it does NOT appear
                 * in the args bytes.  We only see new_id and size here.
                 */
                uint32_t new_id = read_u32(&p, &rem);
                int32_t  size   = read_i32(&p, &rem);
                object_map_set(map, new_id, IFACE_WL_SHM_POOL, obj_id);
                LOG("{\"ts\":%llu,\"event\":\"create_shm_pool\","
                    "\"pool_id\":%u,\"size\":%d}",
                    (unsigned long long)ts, new_id, size);
            }
        }

        /* ── wl_shm_pool ─────────────────────────────────────────────── */
        else if (iface == IFACE_WL_SHM_POOL) {
            if (opcode == 0) {
                /* wl_shm_pool.create_buffer(id, offset, w, h, stride, fmt) */
                uint32_t new_id = read_u32(&p, &rem);
                int32_t  offset = read_i32(&p, &rem);
                int32_t  width  = read_i32(&p, &rem);
                int32_t  height = read_i32(&p, &rem);
                int32_t  stride = read_i32(&p, &rem);
                uint32_t format = read_u32(&p, &rem);
                object_map_set(map, new_id, IFACE_WL_BUFFER, obj_id);
                LOG("{\"ts\":%llu,\"event\":\"create_buffer\","
                    "\"buffer_id\":%u,\"offset\":%d,"
                    "\"width\":%d,\"height\":%d,\"stride\":%d,\"format\":%u}",
                    (unsigned long long)ts, new_id,
                    offset, width, height, stride, format);
            }
        }

        /* ── wl_surface ──────────────────────────────────────────────── */
        else if (iface == IFACE_WL_SURFACE) {
            switch (opcode) {
                case 0:
                    /* wl_surface.destroy() */
                    LOG("{\"ts\":%llu,\"event\":\"destroy\","
                        "\"id\":%u,\"interface\":\"wl_surface\"}",
                        (unsigned long long)ts, obj_id);
                    object_map_remove(map, obj_id);
                    break;

                case 1: {
                    /* wl_surface.attach(buffer: object, x: int, y: int) */
                    uint32_t buf_id = read_u32(&p, &rem);
                    int32_t  x      = read_i32(&p, &rem);
                    int32_t  y      = read_i32(&p, &rem);
                    LOG("{\"ts\":%llu,\"event\":\"surface_attach\","
                        "\"surface_id\":%u,\"buffer_id\":%u,\"x\":%d,\"y\":%d}",
                        (unsigned long long)ts, obj_id, buf_id, x, y);
                    break;
                }

                case 2: {
                    /* wl_surface.damage(x, y, w, h) — surface-local coords */
                    int32_t x = read_i32(&p, &rem);
                    int32_t y = read_i32(&p, &rem);
                    int32_t w = read_i32(&p, &rem);
                    int32_t h = read_i32(&p, &rem);
                    LOG("{\"ts\":%llu,\"event\":\"surface_damage\","
                        "\"surface_id\":%u,\"x\":%d,\"y\":%d,\"w\":%d,\"h\":%d}",
                        (unsigned long long)ts, obj_id, x, y, w, h);
                    break;
                }

                case 6:
                    /* wl_surface.commit() — app says "render this frame" */
                    LOG("{\"ts\":%llu,\"event\":\"surface_commit\","
                        "\"surface_id\":%u}",
                        (unsigned long long)ts, obj_id);
                    break;

                case 9: {
                    /* wl_surface.damage_buffer(x, y, w, h) — buffer coords */
                    int32_t x = read_i32(&p, &rem);
                    int32_t y = read_i32(&p, &rem);
                    int32_t w = read_i32(&p, &rem);
                    int32_t h = read_i32(&p, &rem);
                    LOG("{\"ts\":%llu,\"event\":\"surface_damage_buffer\","
                        "\"surface_id\":%u,\"x\":%d,\"y\":%d,\"w\":%d,\"h\":%d}",
                        (unsigned long long)ts, obj_id, x, y, w, h);
                    break;
                }

                default:
                    break;
            }
        }

        /* ── wl_seat ─────────────────────────────────────────────────── */
        else if (iface == IFACE_WL_SEAT) {
            if (opcode == 0) {
                /* wl_seat.get_pointer(id: new_id) */
                uint32_t new_id = read_u32(&p, &rem);
                object_map_set(map, new_id, IFACE_WL_POINTER, obj_id);
            }
            else if (opcode == 1) {
                /* wl_seat.get_keyboard(id: new_id) */
                uint32_t new_id = read_u32(&p, &rem);
                object_map_set(map, new_id, IFACE_WL_KEYBOARD, obj_id);
            }
            else if (opcode == 2) {
                /* wl_seat.get_touch(id: new_id) */
                uint32_t new_id = read_u32(&p, &rem);
                object_map_set(map, new_id, IFACE_WL_TOUCH, obj_id);
            }
        }

        /* ── xdg_wm_base ─────────────────────────────────────────────── */
        else if (iface == IFACE_XDG_WM_BASE) {
            if (opcode == 1) {
                /* xdg_wm_base.create_positioner(id: new_id) */
                uint32_t new_id = read_u32(&p, &rem);
                object_map_set(map, new_id, IFACE_XDG_POSITIONER, obj_id);
            }
            else if (opcode == 2) {
                /* xdg_wm_base.get_xdg_surface(id: new_id, surface: object) */
                uint32_t new_id  = read_u32(&p, &rem);
                uint32_t surf_id = read_u32(&p, &rem);
                object_map_set(map, new_id, IFACE_XDG_SURFACE, surf_id);
                LOG("{\"ts\":%llu,\"event\":\"get_xdg_surface\","
                    "\"xdg_surface_id\":%u,\"wl_surface_id\":%u}",
                    (unsigned long long)ts, new_id, surf_id);
            }
        }

        /* ── xdg_surface ─────────────────────────────────────────────── */
        else if (iface == IFACE_XDG_SURFACE) {
            if (opcode == 1) {
                /* xdg_surface.get_toplevel(id: new_id) */
                uint32_t new_id = read_u32(&p, &rem);
                object_map_set(map, new_id, IFACE_XDG_TOPLEVEL, obj_id);
                LOG("{\"ts\":%llu,\"event\":\"get_toplevel\","
                    "\"toplevel_id\":%u,\"xdg_surface_id\":%u}",
                    (unsigned long long)ts, new_id, obj_id);
            }
            else if (opcode == 2) {
                /* xdg_surface.get_popup(id, parent, positioner) */
                uint32_t new_id = read_u32(&p, &rem);
                object_map_set(map, new_id, IFACE_XDG_POPUP, obj_id);
            }
            else if (opcode == 4) {
                /* xdg_surface.ack_configure(serial) */
                uint32_t serial = read_u32(&p, &rem);
                LOG("{\"ts\":%llu,\"event\":\"ack_configure\","
                    "\"xdg_surface_id\":%u,\"serial\":%u}",
                    (unsigned long long)ts, obj_id, serial);
            }
        }

        /* ── xdg_toplevel ────────────────────────────────────────────── */
        else if (iface == IFACE_XDG_TOPLEVEL) {
            if (opcode == 0) {
                /* xdg_toplevel.destroy() */
                LOG("{\"ts\":%llu,\"event\":\"destroy\","
                    "\"id\":%u,\"interface\":\"xdg_toplevel\"}",
                    (unsigned long long)ts, obj_id);
                object_map_remove(map, obj_id);
            }
            else if (opcode == 2) {
                /* xdg_toplevel.set_title(title: string) */
                const char *title = read_string(&p, &rem);
                ObjectEntry *e = object_map_get(map, obj_id);
                if (e) {
                    strncpy(e->title, title, TITLE_MAX - 1);
                    e->title[TITLE_MAX - 1] = '\0';
                }
                json_escape(title, esc, sizeof(esc));
                LOG("{\"ts\":%llu,\"event\":\"set_title\","
                    "\"toplevel_id\":%u,\"title\":\"%s\"}",
                    (unsigned long long)ts, obj_id, esc);
            }
            else if (opcode == 3) {
                /* xdg_toplevel.set_app_id(app_id: string) */
                const char *app_id = read_string(&p, &rem);
                ObjectEntry *e = object_map_get(map, obj_id);
                if (e) {
                    strncpy(e->app_id, app_id, APP_ID_MAX - 1);
                    e->app_id[APP_ID_MAX - 1] = '\0';
                }
                json_escape(app_id, esc, sizeof(esc));
                LOG("{\"ts\":%llu,\"event\":\"set_app_id\","
                    "\"toplevel_id\":%u,\"app_id\":\"%s\"}",
                    (unsigned long long)ts, obj_id, esc);
            }
            else if (opcode == 6) {
                /* xdg_toplevel.set_min_size(width, height) */
                int32_t w = read_i32(&p, &rem);
                int32_t h = read_i32(&p, &rem);
                LOG("{\"ts\":%llu,\"event\":\"set_min_size\","
                    "\"toplevel_id\":%u,\"width\":%d,\"height\":%d}",
                    (unsigned long long)ts, obj_id, w, h);
            }
            else if (opcode == 7) {
                /* xdg_toplevel.set_max_size(width, height) */
                int32_t w = read_i32(&p, &rem);
                int32_t h = read_i32(&p, &rem);
                LOG("{\"ts\":%llu,\"event\":\"set_max_size\","
                    "\"toplevel_id\":%u,\"width\":%d,\"height\":%d}",
                    (unsigned long long)ts, obj_id, w, h);
            }
        }

        /* ── wl_buffer ───────────────────────────────────────────────── */
        else if (iface == IFACE_WL_BUFFER) {
            if (opcode == 0) {
                /* wl_buffer.destroy() */
                LOG("{\"ts\":%llu,\"event\":\"destroy\","
                    "\"id\":%u,\"interface\":\"wl_buffer\"}",
                    (unsigned long long)ts, obj_id);
                object_map_remove(map, obj_id);
            }
        }

    /* ════════════════════════════════════════════════════════════════════
     * COMPOSITOR → CLIENT  (events)
     * ════════════════════════════════════════════════════════════════════ */
    } else {

        /* ── wl_display events ───────────────────────────────────────── */
        if (iface == IFACE_WL_DISPLAY) {
            if (opcode == 0) {
                /* wl_display.error(object_id, code, message) */
                uint32_t    err_obj  = read_u32(&p, &rem);
                uint32_t    code     = read_u32(&p, &rem);
                const char *msg      = read_string(&p, &rem);
                json_escape(msg, esc, sizeof(esc));
                LOG("{\"ts\":%llu,\"event\":\"protocol_error\","
                    "\"object_id\":%u,\"code\":%u,\"message\":\"%s\"}",
                    (unsigned long long)ts, err_obj, code, esc);
            }
            else if (opcode == 1) {
                /* wl_display.delete_id(id: uint) — server reclaims an ID */
                uint32_t del_id = read_u32(&p, &rem);
                object_map_remove(map, del_id);
            }
        }

        /* ── xdg_toplevel events ─────────────────────────────────────── */
        else if (iface == IFACE_XDG_TOPLEVEL) {
            if (opcode == 0) {
                /*
                 * xdg_toplevel.configure(width: int, height: int,
                 *                        states: array)
                 * width/height == 0 means "choose your own size"
                 */
                int32_t w = read_i32(&p, &rem);
                int32_t h = read_i32(&p, &rem);
                skip_array(&p, &rem);  /* states: array of uint32 */
                LOG("{\"ts\":%llu,\"event\":\"configure\","
                    "\"toplevel_id\":%u,\"width\":%d,\"height\":%d}",
                    (unsigned long long)ts, obj_id, w, h);
            }
            else if (opcode == 1) {
                /* xdg_toplevel.close() — compositor asks app to close */
                LOG("{\"ts\":%llu,\"event\":\"toplevel_close\","
                    "\"toplevel_id\":%u}",
                    (unsigned long long)ts, obj_id);
            }
        }

        /* ── xdg_surface events ──────────────────────────────────────── */
        else if (iface == IFACE_XDG_SURFACE) {
            if (opcode == 0) {
                /* xdg_surface.configure(serial: uint) */
                uint32_t serial = read_u32(&p, &rem);
                LOG("{\"ts\":%llu,\"event\":\"surface_configure\","
                    "\"xdg_surface_id\":%u,\"serial\":%u}",
                    (unsigned long long)ts, obj_id, serial);
            }
        }

        /* ── wl_keyboard events ──────────────────────────────────────── */
        else if (iface == IFACE_WL_KEYBOARD) {
            if (opcode == 1) {
                /* wl_keyboard.enter(serial, surface, keys: array) */
                uint32_t serial     = read_u32(&p, &rem);
                uint32_t surface_id = read_u32(&p, &rem);
                LOG("{\"ts\":%llu,\"event\":\"keyboard_focus_enter\","
                    "\"surface_id\":%u,\"serial\":%u}",
                    (unsigned long long)ts, surface_id, serial);
            }
            else if (opcode == 2) {
                /* wl_keyboard.leave(serial, surface) */
                uint32_t serial     = read_u32(&p, &rem);
                uint32_t surface_id = read_u32(&p, &rem);
                LOG("{\"ts\":%llu,\"event\":\"keyboard_focus_leave\","
                    "\"surface_id\":%u,\"serial\":%u}",
                    (unsigned long long)ts, surface_id, serial);
            }
        }

        /* ── wl_pointer events ───────────────────────────────────────── */
        else if (iface == IFACE_WL_POINTER) {
            if (opcode == 0) {
                /* wl_pointer.enter(serial, surface, sx: fixed, sy: fixed) */
                uint32_t serial     = read_u32(&p, &rem);
                uint32_t surface_id = read_u32(&p, &rem);
                /* fixed-point: wl_fixed_to_double = val / 256.0 */
                int32_t sx_raw = read_i32(&p, &rem);
                int32_t sy_raw = read_i32(&p, &rem);
                LOG("{\"ts\":%llu,\"event\":\"pointer_enter\","
                    "\"surface_id\":%u,\"sx\":%.3f,\"sy\":%.3f}",
                    (unsigned long long)ts, surface_id,
                    sx_raw / 256.0, sy_raw / 256.0);
            }
            else if (opcode == 1) {
                /* wl_pointer.leave(serial, surface) */
                uint32_t serial     = read_u32(&p, &rem);
                uint32_t surface_id = read_u32(&p, &rem);
                LOG("{\"ts\":%llu,\"event\":\"pointer_leave\","
                    "\"surface_id\":%u}",
                    (unsigned long long)ts, surface_id);
            }
        }

        /* ── wl_buffer events ────────────────────────────────────────── */
        else if (iface == IFACE_WL_BUFFER) {
            if (opcode == 0) {
                /* wl_buffer.release() — compositor is done with this buffer */
                LOG("{\"ts\":%llu,\"event\":\"buffer_release\","
                    "\"buffer_id\":%u}",
                    (unsigned long long)ts, obj_id);
            }
        }
    }
}
