"""
reader.py — Phase 2 + 3 main entry point

Runs three concurrent tasks:

  1. PROXY READER   — reads JSON lines from the Phase 1 Wayland proxy
                      on a background thread and feeds them into the
                      Correlator.

  2. ATSPI WATCHER  — subscribes to AT-SPI2 events for new/changed
                      windows, serialises their accessibility trees,
                      and feeds the result into the Correlator.

  3. FALLBACK OCR   — for any window whose AT-SPI2 tree is absent or
                      sparse (< 3 actionable nodes), captures a
                      screenshot via GNOME D-Bus and runs Tesseract OCR
                      to produce a pseudo-tree in the same format.

Every time a window's state changes (new a11y tree, geometry update,
new commit) the unified CorrelatedWindow dict is emitted to stdout as
a JSON line, tagged with "source": "unified".

Usage
─────
  # Terminal 1 — run the proxy, write log to a FIFO
  mkfifo /tmp/proxy.fifo
  ./wayland-proxy gtk4-demo > /tmp/proxy.fifo &

  # Terminal 2 — run the reader, point it at the FIFO
  python3 reader.py --proxy-log /tmp/proxy.fifo

  # Or pipe directly:
  ./wayland-proxy gtk4-demo | python3 reader.py

  # Pretty-print the unified output:
  ./wayland-proxy gtk4-demo | python3 reader.py | jq .

Install deps on GNOME:
  sudo apt install python3-pyatspi python3-dbus tesseract-ocr tesseract-ocr-eng
  pip install pytesseract Pillow
"""

import argparse
import json
import logging
import sys
import threading
import time

import pyatspi

from tree_walker  import serialize_app
from correlator   import Correlator
from fallback     import FallbackOrchestrator

# ── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    stream=sys.stderr,
    level=logging.INFO,
    format="[%(levelname)s %(name)s] %(message)s",
)
log = logging.getLogger("reader")


# ── JSON output ───────────────────────────────────────────────────────────────

def emit(event: str, payload: dict) -> None:
    """Write one JSON line to stdout."""
    payload["event"]  = event
    payload["ts_ms"]  = int(time.monotonic() * 1000)
    print(json.dumps(payload, ensure_ascii=False), flush=True)


# ── Shared correlator (thread-safe via GIL for simple dict ops) ──────────────

_correlator  = Correlator()
_corr_lock   = threading.Lock()
_fallback    = FallbackOrchestrator()


# ── Thread 1: Proxy log reader ────────────────────────────────────────────────

def proxy_reader_thread(proxy_log_path: str | None) -> None:
    """
    Read JSON lines from the proxy.  If proxy_log_path is None, read stdin.
    Each line is fed into the correlator; if it triggers a new correlation
    the unified window is emitted.
    """
    src = open(proxy_log_path) if proxy_log_path else sys.stdin

    log.info("Proxy reader started (source=%s)",
             proxy_log_path or "stdin")

    try:
        for line in src:
            with _corr_lock:
                _correlator.ingest_proxy_line(line)
                # After ingestion try to resolve any pending AT-SPI apps
                resolved = _correlator.retry_pending()
                for cw in resolved:
                    _emit_correlated(cw)
    except Exception as e:
        log.error("Proxy reader error: %s", e)
    finally:
        if proxy_log_path:
            src.close()
        log.info("Proxy reader finished")


def _emit_correlated(cw) -> None:
    emit("unified_window", {
        "surface_id":   cw.surface_id,
        "pid":          cw.pid,
        "app_name":     cw.app_name,
        "app_id":       cw.app_id,
        "title":        cw.title,
        "width":        cw.width,
        "height":       cw.height,
        "commit_count": cw.commit_count,
        "toolkit":      cw.toolkit,
        "a11y_tree":    cw.a11y_tree,
    })


# ── Thread 2 (main thread): AT-SPI2 event loop ───────────────────────────────

def _on_window_event(event: pyatspi.Event) -> None:
    """
    Called for every window:create / window:activate / window:deactivate event.
    Re-serialises the affected app's accessibility tree and attaches it.
    """
    try:
        acc = event.source
        if acc is None:
            return

        # Walk up to the application node
        app_acc = acc
        while app_acc and app_acc.getRole() != pyatspi.ROLE_APPLICATION:
            parent = app_acc.parent
            if parent is None or parent == app_acc:
                break
            app_acc = parent

        if app_acc is None or app_acc.getRole() != pyatspi.ROLE_APPLICATION:
            return

        # Find this app's index on the desktop
        desktop   = pyatspi.getDesktop(0)
        app_index = 0
        for i in range(desktop.childCount):
            try:
                if desktop.getChildAtIndex(i) == app_acc:
                    app_index = i
                    break
            except Exception:
                pass

        app_data = serialize_app(app_acc, app_index)

        event_name = event.type.split(":")[1] if ":" in event.type else event.type
        log.info("AT-SPI event '%s' for app '%s' (pid=%d)",
                 event_name, app_data["name"], app_data["pid"])

        emit("atspi_snapshot", {
            "app_name": app_data["name"],
            "pid":      app_data["pid"],
            "toolkit":  app_data["toolkit"],
            "trigger":  event.type,
        })

        with _corr_lock:
            cw = _correlator.attach_atspi(app_data)
            if cw:
                # Phase 3: if the a11y tree is sparse, try OCR fallback
                if _fallback.needs_fallback(cw.a11y_tree):
                    ocr_tree = _fallback.maybe_run(
                        surface_id = cw.surface_id,
                        a11y_tree  = cw.a11y_tree,
                        app_acc    = app_acc,
                        win_w      = cw.width,
                        win_h      = cw.height,
                    )
                    if ocr_tree is not None:
                        cw.a11y_tree = ocr_tree
                        emit("ocr_fallback_used", {
                            "surface_id": cw.surface_id,
                            "app_name":   cw.app_name,
                            "nodes":      len(ocr_tree.get("children", [])),
                        })
                _emit_correlated(cw)

    except Exception as e:
        log.debug("Error in _on_window_event: %s", e)


def _on_focus_event(event: pyatspi.Event) -> None:
    """
    Re-emit the current unified state whenever keyboard focus changes.
    Useful for driving the LLM — 'what is the user looking at now?'
    """
    try:
        acc = event.source
        if acc is None:
            return

        extents = None
        try:
            comp    = acc.queryComponent()
            e       = comp.getExtents(pyatspi.DESKTOP_COORDS)
            extents = {"x": e.x, "y": e.y, "w": e.width, "h": e.height}
        except Exception:
            pass

        emit("focus_changed", {
            "role":     acc.getRoleName(),
            "name":     acc.name or "",
            "extents":  extents,
        })

    except Exception as e:
        log.debug("Error in _on_focus_event: %s", e)


def do_initial_snapshot() -> None:
    """
    Snapshot all currently running accessible applications at startup.
    This catches apps that were already running before the reader started.
    """
    log.info("Taking initial AT-SPI2 snapshot of all running apps …")
    try:
        desktop = pyatspi.getDesktop(0)
        for i in range(desktop.childCount):
            try:
                app_acc  = desktop.getChildAtIndex(i)
                if app_acc is None:
                    continue
                app_data = serialize_app(app_acc, i)
                if not app_data["name"]:
                    continue

                emit("atspi_snapshot", {
                    "app_name": app_data["name"],
                    "pid":      app_data["pid"],
                    "toolkit":  app_data["toolkit"],
                    "trigger":  "startup",
                })

                with _corr_lock:
                    cw = _correlator.attach_atspi(app_data)
                    if cw:
                        if _fallback.needs_fallback(cw.a11y_tree):
                            try:
                                app_acc = pyatspi.getDesktop(0).getChildAtIndex(i)
                            except Exception:
                                app_acc = None
                            ocr_tree = _fallback.maybe_run(
                                surface_id = cw.surface_id,
                                a11y_tree  = cw.a11y_tree,
                                app_acc    = app_acc,
                                win_w      = cw.width,
                                win_h      = cw.height,
                            )
                            if ocr_tree is not None:
                                cw.a11y_tree = ocr_tree
                                emit("ocr_fallback_used", {
                                    "surface_id": cw.surface_id,
                                    "app_name":   cw.app_name,
                                    "nodes":      len(ocr_tree.get("children", [])),
                                })
                        _emit_correlated(cw)

            except Exception as e:
                log.debug("Error snapshotting app %d: %s", i, e)

    except Exception as e:
        log.error("Initial snapshot failed: %s", e)


# ── Periodic re-sync ─────────────────────────────────────────────────────────

def periodic_sync_thread(interval_s: float = 5.0) -> None:
    """
    Every N seconds dump the full correlated state.
    This acts as a heartbeat so the consumer always has fresh data
    even if no AT-SPI events fired.
    """
    while True:
        time.sleep(interval_s)
        with _corr_lock:
            state = _correlator.dump_state()
        emit("state_sync", state)


# ── CLI ───────────────────────────────────────────────────────────────────────

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Phase 2 AT-SPI2 reader — merges Wayland proxy events "
                    "with accessibility trees into a unified screen model.")
    p.add_argument(
        "--proxy-log", metavar="PATH",
        help="Path to proxy JSON log file or FIFO.  "
             "Omit to read proxy output from stdin.")
    p.add_argument(
        "--sync-interval", type=float, default=5.0, metavar="SECONDS",
        help="How often to emit a full state_sync snapshot (default: 5s).")
    p.add_argument(
        "--no-initial-snapshot", action="store_true",
        help="Skip the startup snapshot of all running apps.")
    p.add_argument(
        "--debug", action="store_true",
        help="Enable debug logging.")
    return p.parse_args()


def main() -> None:
    args = parse_args()

    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)

    # ── 1. Start proxy reader thread ──
    t_proxy = threading.Thread(
        target=proxy_reader_thread,
        args=(args.proxy_log,),
        daemon=True,
        name="proxy-reader",
    )
    t_proxy.start()

    # ── 2. Start periodic sync thread ──
    t_sync = threading.Thread(
        target=periodic_sync_thread,
        args=(args.sync_interval,),
        daemon=True,
        name="sync-thread",
    )
    t_sync.start()

    # ── 3. Initial AT-SPI2 snapshot (before registering event listeners) ──
    if not args.no_initial_snapshot:
        do_initial_snapshot()

    # ── 4. Register AT-SPI2 event listeners ──
    log.info("Registering AT-SPI2 event listeners …")

    # Window lifecycle
    pyatspi.Registry.registerEventListener(_on_window_event, "window:create")
    pyatspi.Registry.registerEventListener(_on_window_event, "window:activate")
    pyatspi.Registry.registerEventListener(_on_window_event, "window:deactivate")
    pyatspi.Registry.registerEventListener(_on_window_event, "window:destroy")

    # Focus — lightweight, fires on every widget focus change
    pyatspi.Registry.registerEventListener(
        _on_focus_event, "object:state-changed:focused")

    log.info("Listening for AT-SPI2 events.  Press Ctrl-C to stop.")
    emit("reader_ready", {"proxy_log": args.proxy_log or "stdin"})

    # ── 5. Run the AT-SPI2 GLib main loop (blocks until Ctrl-C) ──
    try:
        pyatspi.Registry.start(async_=True, gil=False)
    except KeyboardInterrupt:
        log.info("Interrupted")
    finally:
        pyatspi.Registry.stop()
        pyatspi.Registry.deregisterEventListener(
            _on_window_event, "window:create")
        pyatspi.Registry.deregisterEventListener(
            _on_window_event, "window:activate")
        pyatspi.Registry.deregisterEventListener(
            _on_window_event, "window:deactivate")
        pyatspi.Registry.deregisterEventListener(
            _on_window_event, "window:destroy")
        pyatspi.Registry.deregisterEventListener(
            _on_focus_event, "object:state-changed:focused")
        log.info("Stopped")


if __name__ == "__main__":
    main()
