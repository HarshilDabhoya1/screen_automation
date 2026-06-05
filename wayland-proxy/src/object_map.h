/*
 * object_map.h
 *
 * Tracks live Wayland objects seen in the protocol stream.
 * Every wl_surface, xdg_toplevel, wl_buffer etc. that the client creates
 * gets registered here so we can look up its interface by ID when we
 * see a later message addressed to it.
 *
 * Wayland object IDs are assigned by the client (starting at 2).
 * ID 1 is always wl_display.
 * Server-created objects use IDs >= 0xff000000.
 */

#pragma once

#include <stdint.h>
#include <stddef.h>

/* ── Interface enum ─────────────────────────────────────────────────────── */

typedef enum {
    IFACE_UNKNOWN = 0,
    IFACE_WL_DISPLAY,
    IFACE_WL_REGISTRY,
    IFACE_WL_COMPOSITOR,
    IFACE_WL_SURFACE,
    IFACE_WL_SHM,
    IFACE_WL_SHM_POOL,
    IFACE_WL_BUFFER,
    IFACE_WL_SEAT,
    IFACE_WL_KEYBOARD,
    IFACE_WL_POINTER,
    IFACE_WL_TOUCH,
    IFACE_WL_CALLBACK,
    IFACE_WL_OUTPUT,
    IFACE_XDG_WM_BASE,
    IFACE_XDG_SURFACE,
    IFACE_XDG_TOPLEVEL,
    IFACE_XDG_POPUP,
    IFACE_XDG_POSITIONER,
    IFACE_ZWP_LINUX_DMABUF,
    /* GNOME/Mutter-specific */
    IFACE_GTK_SHELL1,
    IFACE_GTK_SURFACE1,
    IFACE_MUTTER_X11_INTEROP,
} InterfaceType;

/* ── Object entry ───────────────────────────────────────────────────────── */

#define TITLE_MAX   256
#define APP_ID_MAX  256
#define OBJECT_MAP_MAX 2048   /* max simultaneous live objects */

typedef struct {
    uint32_t      id;
    InterfaceType type;
    uint32_t      parent_id;       /* which object spawned this one */
    char          title[TITLE_MAX];
    char          app_id[APP_ID_MAX];
    int           active;          /* 1 = slot is in use */
} ObjectEntry;

/* ── Map ────────────────────────────────────────────────────────────────── */

typedef struct {
    ObjectEntry entries[OBJECT_MAP_MAX];
} ObjectMap;

/* ── API ─────────────────────────────────────────────────────────────────── */

void          object_map_init   (ObjectMap *map);
void          object_map_set    (ObjectMap *map, uint32_t id,
                                 InterfaceType type, uint32_t parent_id);
ObjectEntry  *object_map_get    (ObjectMap *map, uint32_t id);
void          object_map_remove (ObjectMap *map, uint32_t id);

/* Convert between string interface name and enum */
InterfaceType iface_from_string (const char *name);
const char   *iface_to_string   (InterfaceType type);
