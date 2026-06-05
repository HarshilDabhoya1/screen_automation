"""
correlator.py

Reads the JSON log stream from the Phase 1 Wayland proxy (stdin or a file)
and maintains a live mapping:

    surface_id (Wayland)  ←──►  pid / app_name (AT-SPI2)

How the correlation works
─────────────────────────
The proxy emits:
  • set_app_id   → xdg_toplevel app_id   e.g. "org.gtk.Demo4"
  • set_title    → window title          e.g. "GTK4 Demo"
  • configure    → width/height
  • surface_commit → which surface is actively rendering

AT-SPI2 gives us:
  • app.name      e.g. "gtk4-demo"
  • window.name   e.g. "GTK4 Demo"        ← matches xdg title!
  • app.pid       → same PID we forked

Match strategy (in priority order):
  1. PID match  — most reliable when we launched the app ourselves
  2. Title match — window.name == xdg_toplevel title
  3. App-id fuzzy — strip org.*/com.* prefix, lowercase compare

The result is a SurfaceRecord that holds both the Wayland geometry and
the AT-SPI2 tree for one logical window.
"""

import json
import re
import sys
import time
import logging
from dataclasses import dataclass, field
from typing import Optional

log = logging.getLogger(__name__)


# ── Data structures ──────────────────────────────────────────────────────────

@dataclass
class WaylandSurface:
    surface_id:   int
    toplevel_id:  Optional[int]  = None
    xdg_surface_id: Optional[int] = None
    title:        str            = ""
    app_id:       str            = ""
    width:        int            = 0
    height:       int            = 0
    commit_count: int            = 0
    last_commit_ts: float        = 0.0
    buffers:      list           = field(default_factory=list)


@dataclass
class CorrelatedWindow:
    """
    A fully correlated window: Wayland geometry + AT-SPI2 semantic tree.
    This is the unified screen model entry for one application window.
    """
    surface_id:   int
    pid:          int            = -1
    app_name:     str            = ""
    app_id:       str            = ""
    title:        str            = ""
    width:        int            = 0
    height:       int            = 0
    commit_count: int            = 0
    toolkit:      str            = ""
    a11y_tree:    Optional[dict] = None  # from tree_walker.serialize_app()
    last_updated: float          = field(default_factory=time.time)


# ── Correlator ───────────────────────────────────────────────────────────────

class Correlator:
    """
    Stateful correlator.  Feed proxy log lines via ingest_proxy_line(),
    then call attach_atspi(app_data) when AT-SPI2 reports a new app.

    Query get_correlated_windows() at any time for the current merged state.
    """

    def __init__(self):
        # Wayland state: surface_id → WaylandSurface
        self._surfaces: dict[int, WaylandSurface] = {}

        # toplevel_id → surface_id (reverse lookup)
        self._toplevel_to_surface: dict[int, int] = {}

        # xdg_surface_id → surface_id (reverse lookup)
        self._xdg_to_surface: dict[int, int] = {}

        # PID → CorrelatedWindow (once correlation succeeds)
        self._correlated: dict[int, CorrelatedWindow] = {}

        # Pending AT-SPI apps not yet matched to a Wayland surface
        self._pending_atspi: list[dict] = []

    # ── Proxy log ingestion ──────────────────────────────────────────────────

    def ingest_proxy_line(self, line: str) -> None:
        """Parse one JSON line from the Phase 1 proxy and update state."""
        line = line.strip()
        if not line:
            return
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            log.debug("Non-JSON line from proxy: %s", line)
            return

        event = msg.get("event", "")

        if event == "create_surface":
            sid = msg["surface_id"]
            self._surfaces[sid] = WaylandSurface(surface_id=sid)

        elif event == "get_xdg_surface":
            xdg_id = msg["xdg_surface_id"]
            sid    = msg["wl_surface_id"]
            if sid in self._surfaces:
                self._surfaces[sid].xdg_surface_id = xdg_id
            self._xdg_to_surface[xdg_id] = sid

        elif event == "get_toplevel":
            top_id = msg["toplevel_id"]
            xdg_id = msg["xdg_surface_id"]
            sid    = self._xdg_to_surface.get(xdg_id)
            if sid is not None and sid in self._surfaces:
                self._surfaces[sid].toplevel_id = top_id
            self._toplevel_to_surface[top_id] = sid

        elif event == "set_title":
            sid = self._toplevel_to_surface.get(msg["toplevel_id"])
            if sid and sid in self._surfaces:
                self._surfaces[sid].title = msg.get("title", "")
                self._try_correlate_by_title(sid)

        elif event == "set_app_id":
            sid = self._toplevel_to_surface.get(msg["toplevel_id"])
            if sid and sid in self._surfaces:
                self._surfaces[sid].app_id = msg.get("app_id", "")
                self._try_correlate_by_appid(sid)

        elif event == "configure":
            sid = self._toplevel_to_surface.get(msg["toplevel_id"])
            if sid and sid in self._surfaces:
                self._surfaces[sid].width  = msg.get("width", 0)
                self._surfaces[sid].height = msg.get("height", 0)
                self._sync_geometry(sid)

        elif event == "surface_commit":
            sid = msg.get("surface_id")
            if sid and sid in self._surfaces:
                self._surfaces[sid].commit_count     += 1
                self._surfaces[sid].last_commit_ts    = msg.get("ts", 0) / 1000.0

        elif event == "create_buffer":
            # Track buffer dimensions per surface via the SHM pool parent chain
            # (simple heuristic: largest buffer seen on a surface ≈ its pixel size)
            pass  # extended in Phase 3

        elif event == "destroy":
            iface = msg.get("interface", "")
            obj_id = msg.get("id", 0)
            if iface == "wl_surface" and obj_id in self._surfaces:
                del self._surfaces[obj_id]
            elif iface == "xdg_toplevel":
                sid = self._toplevel_to_surface.pop(obj_id, None)
                if sid and sid in self._surfaces:
                    self._surfaces[sid].toplevel_id = None

    # ── AT-SPI2 attachment ───────────────────────────────────────────────────

    def attach_atspi(self, app_data: dict) -> Optional[CorrelatedWindow]:
        """
        Called when AT-SPI2 reports a new/updated app.
        app_data is the dict from tree_walker.serialize_app().

        Returns the CorrelatedWindow if we matched it to a Wayland surface,
        or None if we queued it as pending.
        """
        pid      = app_data.get("pid", -1)
        name     = app_data.get("name", "")
        toolkit  = app_data.get("toolkit", "")
        tree     = app_data.get("tree")

        # Extract window title from the first FRAME/WINDOW child
        window_title = _extract_window_title(tree)

        # ── Strategy 1: match by PID ──
        for sid, surf in self._surfaces.items():
            # PID matching only works when we launched the app ourselves.
            # If pid is in our known correlated set already, update the tree.
            if pid != -1 and self._pid_matches_surface(pid, sid, surf):
                return self._build_or_update(sid, surf, pid, name, toolkit,
                                             window_title, tree)

        # ── Strategy 2: match by window title ──
        if window_title:
            for sid, surf in self._surfaces.items():
                if surf.title and _titles_match(surf.title, window_title):
                    return self._build_or_update(sid, surf, pid, name, toolkit,
                                                 window_title, tree)

        # ── Strategy 3: fuzzy app-id / name match ──
        for sid, surf in self._surfaces.items():
            if surf.app_id and _appid_matches_name(surf.app_id, name):
                return self._build_or_update(sid, surf, pid, name, toolkit,
                                             window_title, tree)

        # No match yet — queue as pending, retry when more surfaces appear
        log.debug("No Wayland surface matched for AT-SPI app '%s' (pid=%d) — queued",
                  name, pid)
        self._pending_atspi.append(app_data)
        return None

    def retry_pending(self) -> list:
        """
        Try to correlate any previously queued AT-SPI apps.
        Call this after new surfaces/titles arrive from the proxy.
        Returns list of newly correlated CorrelatedWindows.
        """
        still_pending = []
        resolved      = []
        for app_data in self._pending_atspi:
            cw = self.attach_atspi(app_data)
            if cw:
                resolved.append(cw)
            else:
                still_pending.append(app_data)
        self._pending_atspi = still_pending
        return resolved

    # ── Query ────────────────────────────────────────────────────────────────

    def get_correlated_windows(self) -> list:
        return list(self._correlated.values())

    def get_uncorrelated_surfaces(self) -> list:
        """Wayland surfaces with no AT-SPI2 match yet."""
        matched_sids = {cw.surface_id for cw in self._correlated.values()}
        return [s for sid, s in self._surfaces.items()
                if sid not in matched_sids]

    def dump_state(self) -> dict:
        """Return the full current state as a JSON-serialisable dict."""
        return {
            "correlated_windows": [
                {
                    "surface_id":   cw.surface_id,
                    "pid":          cw.pid,
                    "app_name":     cw.app_name,
                    "app_id":       cw.app_id,
                    "title":        cw.title,
                    "width":        cw.width,
                    "height":       cw.height,
                    "commit_count": cw.commit_count,
                    "toolkit":      cw.toolkit,
                    "has_a11y":     cw.a11y_tree is not None,
                    "a11y_tree":    cw.a11y_tree,
                }
                for cw in self._correlated.values()
            ],
            "uncorrelated_surfaces": len(self.get_uncorrelated_surfaces()),
            "pending_atspi_apps":    len(self._pending_atspi),
        }

    # ── Internals ────────────────────────────────────────────────────────────

    def _pid_matches_surface(self, pid: int, sid: int, surf: WaylandSurface) -> bool:
        """Check if a known-PID AT-SPI app already has an entry."""
        cw = self._correlated.get(pid)
        return cw is not None and cw.surface_id == sid

    def _build_or_update(self, sid: int, surf: WaylandSurface,
                         pid: int, name: str, toolkit: str,
                         window_title: str, tree: Optional[dict]) -> CorrelatedWindow:
        cw = self._correlated.get(pid)
        if cw is None:
            cw = CorrelatedWindow(surface_id=sid)
            self._correlated[pid] = cw
            log.info("Correlated AT-SPI app '%s' (pid=%d) ↔ surface_id=%d",
                     name, pid, sid)

        cw.surface_id   = sid
        cw.pid          = pid
        cw.app_name     = name
        cw.app_id       = surf.app_id or ""
        cw.title        = surf.title or window_title
        cw.width        = surf.width
        cw.height       = surf.height
        cw.commit_count = surf.commit_count
        cw.toolkit      = toolkit
        cw.a11y_tree    = tree
        cw.last_updated = time.time()
        return cw

    def _sync_geometry(self, sid: int) -> None:
        """Push latest geometry into already-correlated window."""
        surf = self._surfaces.get(sid)
        if not surf:
            return
        for cw in self._correlated.values():
            if cw.surface_id == sid:
                cw.width  = surf.width
                cw.height = surf.height

    def _try_correlate_by_title(self, sid: int) -> None:
        self.retry_pending()

    def _try_correlate_by_appid(self, sid: int) -> None:
        self.retry_pending()


# ── String matching helpers ───────────────────────────────────────────────────

def _extract_window_title(tree: Optional[dict]) -> str:
    """
    Walk the top two levels of a serialised AT-SPI tree looking for
    a FRAME or WINDOW node whose name is the window title.
    """
    if not tree:
        return ""
    for child in tree.get("children", []):
        role = child.get("role", "")
        if role in ("frame", "dialog", "window", "alert"):
            return child.get("name", "")
    return tree.get("name", "")


def _titles_match(wayland_title: str, atspi_title: str) -> bool:
    """
    Fuzzy title match: exact, or one contains the other (case-insensitive).
    """
    a = wayland_title.strip().lower()
    b = atspi_title.strip().lower()
    if not a or not b:
        return False
    return a == b or a in b or b in a


def _appid_matches_name(app_id: str, app_name: str) -> bool:
    """
    Match e.g. "org.gnome.Calculator" with "gnome-calculator".
    Strip reverse-DNS prefix, normalise hyphens/dots, compare.
    """
    # Take last component of reverse-DNS: "org.gnome.Calculator" → "calculator"
    short = app_id.split(".")[-1].lower().replace("-", "").replace("_", "")
    norm  = app_name.lower().replace("-", "").replace("_", "")
    return short == norm or short in norm or norm in short
