"""
capture.py — Phase 3

Screenshots a rectangular screen region on GNOME/Wayland.

Strategy waterfall (tried in order until one succeeds):
  1. org.gnome.Shell.Screenshot  D-Bus  — no dialog, GNOME-specific
  2. org.freedesktop.portal.Screenshot  — standard portal, may prompt once
  3. gnome-screenshot subprocess         — reliable but slower
  4. scrot subprocess                    — last resort (may fail on pure Wayland)

The caller supplies pixel coordinates (x, y, w, h) in desktop space.
To capture a whole window, pass the extents from AT-SPI2 component query
(pyatspi.DESKTOP_COORDS) on the application frame node.
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

log = logging.getLogger(__name__)


# ── Result type ──────────────────────────────────────────────────────────────

@dataclass
class CaptureResult:
    path:        str           # absolute path to saved PNG
    x:           int
    y:           int
    width:       int
    height:      int
    strategy:    str           # which backend succeeded
    captured_at: float = 0.0  # monotonic timestamp

    def pixel_hash(self) -> str:
        """
        Cheap change-detection hash: downsample to 32×32, SHA-1 the bytes.
        Two captures with the same hash are visually identical — skip re-OCR.
        """
        try:
            from PIL import Image
            with Image.open(self.path) as img:
                thumb = img.resize((32, 32), Image.LANCZOS).convert("L")
                return hashlib.sha1(thumb.tobytes()).hexdigest()
        except Exception:
            return ""


# ── Capturer ─────────────────────────────────────────────────────────────────

class ScreenCapturer:
    """
    Stateless screenshot helper.  Call capture_area() or capture_window().
    """

    def __init__(self) -> None:
        self._gnome_iface  = None   # org.gnome.Shell.Screenshot proxy
        self._portal_iface = None   # org.freedesktop.portal.Screenshot proxy
        self._init_dbus()

    # ── D-Bus init ───────────────────────────────────────────────────────────

    def _init_dbus(self) -> None:
        try:
            import dbus  # noqa: F401  (tested at call time)
            self._dbus_available = True
        except ImportError:
            log.warning("python3-dbus not installed — D-Bus capture unavailable")
            self._dbus_available = False
            return

        self._try_init_gnome_shell()
        self._try_init_portal()

    def _try_init_gnome_shell(self) -> None:
        try:
            import dbus
            bus = dbus.SessionBus()
            obj = bus.get_object(
                "org.gnome.Shell",
                "/org/gnome/Shell/Screenshot",
            )
            self._gnome_iface = dbus.Interface(obj, "org.gnome.Shell.Screenshot")
            log.info("GNOME Shell Screenshot D-Bus ready")
        except Exception as e:
            log.debug("GNOME Shell Screenshot D-Bus unavailable: %s", e)

    def _try_init_portal(self) -> None:
        try:
            import dbus
            bus = dbus.SessionBus()
            obj = bus.get_object(
                "org.freedesktop.portal.Desktop",
                "/org/freedesktop/portal/desktop",
            )
            self._portal_iface = dbus.Interface(
                obj, "org.freedesktop.portal.Screenshot")
            log.info("XDG Screenshot portal ready")
        except Exception as e:
            log.debug("XDG Screenshot portal unavailable: %s", e)

    # ── Public API ───────────────────────────────────────────────────────────

    def capture_area(self, x: int, y: int, w: int, h: int,
                     out_path: Optional[str] = None) -> Optional[CaptureResult]:
        """
        Capture a desktop-coordinate rectangle.
        Returns CaptureResult or None on failure.
        """
        if out_path is None:
            out_path = _tmp_png()

        # Clamp to sane minimums
        if w < 1 or h < 1:
            log.warning("capture_area: degenerate size %dx%d — skipped", w, h)
            return None

        # Strategy 1: GNOME Shell D-Bus
        if self._gnome_iface is not None:
            result = self._gnome_area_dbus(x, y, w, h, out_path)
            if result:
                return result

        # Strategy 2: gnome-screenshot
        result = self._gnome_screenshot_area(x, y, w, h, out_path)
        if result:
            return result

        # Strategy 3: scrot (may fail on pure Wayland)
        return self._scrot_area(x, y, w, h, out_path)

    def capture_full(self, out_path: Optional[str] = None) -> Optional[CaptureResult]:
        """Capture the entire primary display."""
        if out_path is None:
            out_path = _tmp_png()

        if self._gnome_iface is not None:
            result = self._gnome_full_dbus(out_path)
            if result:
                return result

        result = self._gnome_screenshot_full(out_path)
        if result:
            return result

        return self._scrot_full(out_path)

    def capture_active_window(self,
                              out_path: Optional[str] = None) -> Optional[CaptureResult]:
        """Capture whichever window currently has focus."""
        if out_path is None:
            out_path = _tmp_png()

        if self._gnome_iface is not None:
            result = self._gnome_window_dbus(out_path)
            if result:
                return result

        return self._gnome_screenshot_window(out_path)

    # ── Strategy 1: GNOME Shell D-Bus ────────────────────────────────────────

    def _gnome_area_dbus(self, x, y, w, h, path) -> Optional[CaptureResult]:
        try:
            ok, _ = self._gnome_iface.ScreenshotArea(x, y, w, h, False, path)
            if ok and Path(path).exists():
                return _make_result(path, x, y, w, h, "gnome-shell-dbus-area")
        except Exception as e:
            log.debug("GNOME Shell ScreenshotArea failed: %s", e)
        return None

    def _gnome_full_dbus(self, path) -> Optional[CaptureResult]:
        try:
            ok, _ = self._gnome_iface.Screenshot(False, False, path)
            if ok and Path(path).exists():
                w, h = _image_size(path)
                return _make_result(path, 0, 0, w, h, "gnome-shell-dbus-full")
        except Exception as e:
            log.debug("GNOME Shell Screenshot failed: %s", e)
        return None

    def _gnome_window_dbus(self, path) -> Optional[CaptureResult]:
        """Capture the focused window including frame."""
        try:
            ok, _ = self._gnome_iface.ScreenshotWindow(True, False, False, path)
            if ok and Path(path).exists():
                w, h = _image_size(path)
                return _make_result(path, 0, 0, w, h, "gnome-shell-dbus-window")
        except Exception as e:
            log.debug("GNOME Shell ScreenshotWindow failed: %s", e)
        return None

    # ── Strategy 2: gnome-screenshot subprocess ───────────────────────────────

    def _gnome_screenshot_area(self, x, y, w, h, path) -> Optional[CaptureResult]:
        cmd = ["gnome-screenshot", "--area", f"{x},{y},{w},{h}", "--file", path]
        if _run(cmd):
            return _make_result(path, x, y, w, h, "gnome-screenshot-area")
        return None

    def _gnome_screenshot_full(self, path) -> Optional[CaptureResult]:
        if _run(["gnome-screenshot", "--file", path]):
            w, h = _image_size(path)
            return _make_result(path, 0, 0, w, h, "gnome-screenshot-full")
        return None

    def _gnome_screenshot_window(self, path) -> Optional[CaptureResult]:
        if _run(["gnome-screenshot", "--window", "--file", path]):
            w, h = _image_size(path)
            return _make_result(path, 0, 0, w, h, "gnome-screenshot-window")
        return None

    # ── Strategy 3: scrot ────────────────────────────────────────────────────

    def _scrot_area(self, x, y, w, h, path) -> Optional[CaptureResult]:
        cmd = ["scrot", "--area", f"{x},{y},{w},{h}", path]
        if _run(cmd):
            return _make_result(path, x, y, w, h, "scrot-area")
        return None

    def _scrot_full(self, path) -> Optional[CaptureResult]:
        if _run(["scrot", path]):
            w, h = _image_size(path)
            return _make_result(path, 0, 0, w, h, "scrot-full")
        return None


# ── Helpers ──────────────────────────────────────────────────────────────────

def _tmp_png() -> str:
    fd, path = tempfile.mkstemp(suffix=".png", prefix="scrabstract_")
    os.close(fd)
    return path


def _run(cmd: list) -> bool:
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=10)
        return r.returncode == 0
    except FileNotFoundError:
        log.debug("Command not found: %s", cmd[0])
    except subprocess.TimeoutExpired:
        log.debug("Command timed out: %s", cmd[0])
    except Exception as e:
        log.debug("Command error %s: %s", cmd[0], e)
    return False


def _image_size(path: str) -> Tuple[int, int]:
    try:
        from PIL import Image
        with Image.open(path) as img:
            return img.size
    except Exception:
        return (0, 0)


def _make_result(path, x, y, w, h, strategy) -> CaptureResult:
    return CaptureResult(
        path=path,
        x=x, y=y, width=w, height=h,
        strategy=strategy,
        captured_at=time.monotonic(),
    )
