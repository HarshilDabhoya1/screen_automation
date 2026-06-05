"""
fallback.py — Phase 3

Decides WHEN to use screenshot+OCR and orchestrates the
capture → preprocess → OCR → tree pipeline.

Trigger condition
─────────────────
A CorrelatedWindow triggers the fallback when:
  (a) its a11y_tree is None  — app exposes no AT-SPI2 tree at all, OR
  (b) its a11y_tree has fewer than MIN_ACTIONABLE_NODES actionable
      nodes (buttons, entries, etc.) — tree is present but nearly empty,
      which happens with some Electron/Flutter apps that only partially
      implement AT-SPI2.

Change detection
────────────────
OCR is expensive (~0.5-2 s per capture).  We skip it when the captured
image is visually identical to the last run for the same surface, using
a 32×32 thumbnail hash.  This avoids re-processing static screens.

Window position
───────────────
Wayland hides window positions from clients (by design).  We get the
on-screen rectangle from one of three sources:
  1. AT-SPI2 component extents of the application frame  ← most reliable
  2. Stored geometry from a previous successful lookup
  3. Full-screen capture with no crop                    ← fallback

Output
──────
Returns a dict in tree_walker.py format so the correlator treats it
identically to a real AT-SPI2 tree.  Nodes are tagged with "source":"ocr"
so the LLM planner can weight them accordingly.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Optional

import pyatspi

from capture import ScreenCapturer, CaptureResult
from ocr     import run_ocr

log = logging.getLogger(__name__)


# ── Config ────────────────────────────────────────────────────────────────────

MIN_ACTIONABLE_NODES = 3     # below this, treat the AT-SPI tree as empty
COOLDOWN_SECONDS     = 2.0   # minimum interval between OCR runs per surface
CACHE_MAX_AGE        = 30.0  # force re-OCR after this many seconds


# ── Actionable role set (mirrors _INCLUDE_ROLES from tree_walker.py) ─────────

_ACTIONABLE = {
    "push button", "toggle button", "check box", "radio button",
    "menu item", "check menu item", "radio menu item",
    "entry", "password text", "combo box",
    "list item", "tree item", "table cell",
    "spin button", "slider", "link",
    "tab", "page tab",
}


# ── Per-surface cache ─────────────────────────────────────────────────────────

class _SurfaceCache:
    __slots__ = ("last_hash", "last_ocr_ts", "last_win_x", "last_win_y")

    def __init__(self):
        self.last_hash:   str   = ""
        self.last_ocr_ts: float = 0.0
        self.last_win_x:  int   = 0
        self.last_win_y:  int   = 0


# ── FallbackOrchestrator ──────────────────────────────────────────────────────

class FallbackOrchestrator:
    """
    One instance shared across the whole reader session.
    Call maybe_run(correlated_window, atspi_app_acc) to get an OCR tree
    when the AT-SPI2 tree is missing or sparse.
    """

    def __init__(self) -> None:
        self._capturer: ScreenCapturer = ScreenCapturer()
        self._cache:    dict[int, _SurfaceCache] = {}   # keyed by surface_id

    # ── Public ───────────────────────────────────────────────────────────────

    def needs_fallback(self, a11y_tree: Optional[dict]) -> bool:
        """
        True if the AT-SPI2 tree is absent or too sparse to be useful.
        """
        if a11y_tree is None:
            return True
        return _count_actionable(a11y_tree) < MIN_ACTIONABLE_NODES

    def maybe_run(self,
                  surface_id: int,
                  a11y_tree:  Optional[dict],
                  app_acc:    Optional[object] = None,
                  win_w:      int = 0,
                  win_h:      int = 0) -> Optional[dict]:
        """
        If the AT-SPI2 tree is sparse/missing, capture the window and OCR it.

        app_acc  : the pyatspi Application accessible (used to get window pos)
        win_w/h  : compositor-reported width/height (from Phase 1 configure event)

        Returns an OCR tree dict, or None if capture/OCR failed or was skipped
        because nothing changed.
        """
        if not self.needs_fallback(a11y_tree):
            return None

        cache = self._cache.setdefault(surface_id, _SurfaceCache())
        now   = time.monotonic()

        # Cooldown guard
        if now - cache.last_ocr_ts < COOLDOWN_SECONDS:
            log.debug("surface %d: OCR cooldown active, skipping", surface_id)
            return None

        # ── Get window bounding box ──
        x, y, w, h = self._get_window_rect(
            app_acc, cache, win_w, win_h)

        # ── Capture ──
        result = self._capture(x, y, w, h)
        if result is None:
            log.warning("surface %d: capture failed", surface_id)
            return None

        # ── Change detection ──
        img_hash = result.pixel_hash()
        age      = now - cache.last_ocr_ts

        if img_hash and img_hash == cache.last_hash and age < CACHE_MAX_AGE:
            log.debug("surface %d: image unchanged (hash=%s), skipping OCR",
                      surface_id, img_hash[:8])
            _cleanup(result.path)
            return None

        cache.last_hash   = img_hash
        cache.last_ocr_ts = now
        cache.last_win_x  = x
        cache.last_win_y  = y

        log.info("surface %d: running OCR on %dx%d capture via %s",
                 surface_id, result.width, result.height, result.strategy)

        # ── OCR ──
        tree = run_ocr(result.path, region_x=result.x, region_y=result.y)
        _cleanup(result.path)

        if tree is None:
            log.warning("surface %d: OCR returned nothing", surface_id)
            return None

        node_count = len(tree.get("children", []))
        log.info("surface %d: OCR found %d text nodes", surface_id, node_count)
        return tree

    # ── Internals ─────────────────────────────────────────────────────────────

    def _get_window_rect(self,
                         app_acc,
                         cache:  _SurfaceCache,
                         win_w:  int,
                         win_h:  int) -> tuple[int, int, int, int]:
        """
        Return (x, y, w, h) in desktop coordinates for the window.

        Priority:
          1. AT-SPI2 frame component extents  — most accurate
          2. Cached position + compositor size
          3. Full-screen (x=0, y=0, w=0, h=0 → capture_full())
        """
        if app_acc is not None:
            rect = _get_frame_extents(app_acc)
            if rect:
                x, y, w, h = rect
                # If compositor told us a size, prefer it (frame extents
                # include window decorations which inflate the size slightly)
                if win_w > 0 and win_h > 0:
                    w, h = win_w, win_h
                return x, y, w, h

        # Use cached position with compositor size
        if cache.last_win_x or cache.last_win_y:
            return cache.last_win_x, cache.last_win_y, win_w, win_h

        # We have no position info — will fall through to capture_full()
        return 0, 0, win_w, win_h

    def _capture(self, x: int, y: int, w: int, h: int) -> Optional[CaptureResult]:
        if w > 0 and h > 0:
            result = self._capturer.capture_area(x, y, w, h)
            if result:
                return result
            # Area capture failed — try full screen
            log.debug("Area capture failed, falling back to full screen")

        return self._capturer.capture_full()


# ── Helpers ───────────────────────────────────────────────────────────────────

def _count_actionable(tree: dict, depth: int = 0) -> int:
    """Recursively count actionable nodes in a tree dict."""
    if depth > 15:
        return 0
    count = 1 if tree.get("role", "") in _ACTIONABLE else 0
    for child in tree.get("children", []):
        count += _count_actionable(child, depth + 1)
    return count


def _get_frame_extents(app_acc) -> Optional[tuple[int, int, int, int]]:
    """
    Walk the AT-SPI application's children looking for a FRAME/WINDOW
    node and return its desktop-absolute extents (x, y, w, h).
    """
    try:
        for i in range(min(app_acc.childCount, 20)):
            child = app_acc.getChildAtIndex(i)
            if child is None:
                continue
            role = child.getRole()
            if role in (pyatspi.ROLE_FRAME,
                        pyatspi.ROLE_DIALOG,
                        pyatspi.ROLE_WINDOW,
                        pyatspi.ROLE_ALERT):
                comp = child.queryComponent()
                e    = comp.getExtents(pyatspi.DESKTOP_COORDS)
                if e.width > 0 and e.height > 0:
                    return (e.x, e.y, e.width, e.height)
    except Exception as ex:
        log.debug("_get_frame_extents failed: %s", ex)
    return None


def _cleanup(path: str) -> None:
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except Exception:
        pass
