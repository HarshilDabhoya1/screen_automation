/*
 * object_map.c
 *
 * Simple array-backed object registry.  Linear scan is fine for
 * the hundreds of objects a typical GUI app creates.
 */

#include "object_map.h"
#include <string.h>
#include <stdio.h>

/* ── Init ───────────────────────────────────────────────────────────────── */

void object_map_init(ObjectMap *map)
{
    memset(map, 0, sizeof(*map));

    /*
     * Two objects exist from the very first byte of every Wayland connection:
     *   ID 1 → wl_display   (the root connection object)
     *   ID 2 → wl_registry  (created by the first wl_display.get_registry call)
     * Pre-register them so we can parse those early messages correctly.
     */
    object_map_set(map, 1, IFACE_WL_DISPLAY,  0);
    object_map_set(map, 2, IFACE_WL_REGISTRY, 1);
}

/* ── Set ────────────────────────────────────────────────────────────────── */

void object_map_set(ObjectMap *map, uint32_t id,
                    InterfaceType type, uint32_t parent_id)
{
    /* Update existing slot if ID is already tracked */
    for (int i = 0; i < OBJECT_MAP_MAX; i++) {
        if (map->entries[i].active && map->entries[i].id == id) {
            map->entries[i].type      = type;
            map->entries[i].parent_id = parent_id;
            return;
        }
    }

    /* Find an empty slot */
    for (int i = 0; i < OBJECT_MAP_MAX; i++) {
        if (!map->entries[i].active) {
            memset(&map->entries[i], 0, sizeof(map->entries[i]));
            map->entries[i].id        = id;
            map->entries[i].type      = type;
            map->entries[i].parent_id = parent_id;
            map->entries[i].active    = 1;
            return;
        }
    }

    fprintf(stderr, "[object_map] WARNING: map full, cannot register id=%u\n", id);
}

/* ── Get ────────────────────────────────────────────────────────────────── */

ObjectEntry *object_map_get(ObjectMap *map, uint32_t id)
{
    for (int i = 0; i < OBJECT_MAP_MAX; i++) {
        if (map->entries[i].active && map->entries[i].id == id)
            return &map->entries[i];
    }
    return NULL;
}

/* ── Remove ─────────────────────────────────────────────────────────────── */

void object_map_remove(ObjectMap *map, uint32_t id)
{
    for (int i = 0; i < OBJECT_MAP_MAX; i++) {
        if (map->entries[i].active && map->entries[i].id == id) {
            map->entries[i].active = 0;
            return;
        }
    }
}

/* ── String ↔ Enum ──────────────────────────────────────────────────────── */

InterfaceType iface_from_string(const char *name)
{
    if (!name) return IFACE_UNKNOWN;

    /* Core Wayland */
    if (strcmp(name, "wl_compositor")       == 0) return IFACE_WL_COMPOSITOR;
    if (strcmp(name, "wl_surface")          == 0) return IFACE_WL_SURFACE;
    if (strcmp(name, "wl_shm")              == 0) return IFACE_WL_SHM;
    if (strcmp(name, "wl_shm_pool")         == 0) return IFACE_WL_SHM_POOL;
    if (strcmp(name, "wl_buffer")           == 0) return IFACE_WL_BUFFER;
    if (strcmp(name, "wl_seat")             == 0) return IFACE_WL_SEAT;
    if (strcmp(name, "wl_keyboard")         == 0) return IFACE_WL_KEYBOARD;
    if (strcmp(name, "wl_pointer")          == 0) return IFACE_WL_POINTER;
    if (strcmp(name, "wl_touch")            == 0) return IFACE_WL_TOUCH;
    if (strcmp(name, "wl_output")           == 0) return IFACE_WL_OUTPUT;
    if (strcmp(name, "wl_callback")         == 0) return IFACE_WL_CALLBACK;

    /* xdg-shell (stable) */
    if (strcmp(name, "xdg_wm_base")        == 0) return IFACE_XDG_WM_BASE;
    if (strcmp(name, "xdg_surface")        == 0) return IFACE_XDG_SURFACE;
    if (strcmp(name, "xdg_toplevel")       == 0) return IFACE_XDG_TOPLEVEL;
    if (strcmp(name, "xdg_popup")          == 0) return IFACE_XDG_POPUP;
    if (strcmp(name, "xdg_positioner")     == 0) return IFACE_XDG_POSITIONER;

    /* Linux DMA-BUF */
    if (strcmp(name, "zwp_linux_dmabuf_v1") == 0) return IFACE_ZWP_LINUX_DMABUF;

    /* GNOME / Mutter specifics */
    if (strcmp(name, "gtk_shell1")         == 0) return IFACE_GTK_SHELL1;
    if (strcmp(name, "gtk_surface1")       == 0) return IFACE_GTK_SURFACE1;
    if (strcmp(name, "mutter_x11_interop") == 0) return IFACE_MUTTER_X11_INTEROP;

    return IFACE_UNKNOWN;
}

const char *iface_to_string(InterfaceType type)
{
    switch (type) {
        case IFACE_WL_DISPLAY:        return "wl_display";
        case IFACE_WL_REGISTRY:       return "wl_registry";
        case IFACE_WL_COMPOSITOR:     return "wl_compositor";
        case IFACE_WL_SURFACE:        return "wl_surface";
        case IFACE_WL_SHM:            return "wl_shm";
        case IFACE_WL_SHM_POOL:       return "wl_shm_pool";
        case IFACE_WL_BUFFER:         return "wl_buffer";
        case IFACE_WL_SEAT:           return "wl_seat";
        case IFACE_WL_KEYBOARD:       return "wl_keyboard";
        case IFACE_WL_POINTER:        return "wl_pointer";
        case IFACE_WL_TOUCH:          return "wl_touch";
        case IFACE_WL_OUTPUT:         return "wl_output";
        case IFACE_WL_CALLBACK:       return "wl_callback";
        case IFACE_XDG_WM_BASE:       return "xdg_wm_base";
        case IFACE_XDG_SURFACE:       return "xdg_surface";
        case IFACE_XDG_TOPLEVEL:      return "xdg_toplevel";
        case IFACE_XDG_POPUP:         return "xdg_popup";
        case IFACE_XDG_POSITIONER:    return "xdg_positioner";
        case IFACE_ZWP_LINUX_DMABUF:  return "zwp_linux_dmabuf_v1";
        case IFACE_GTK_SHELL1:        return "gtk_shell1";
        case IFACE_GTK_SURFACE1:      return "gtk_surface1";
        case IFACE_MUTTER_X11_INTEROP:return "mutter_x11_interop";
        default:                       return "unknown";
    }
}
