#!/usr/bin/env bash
# run.sh — Wire Phase 1 (proxy) + Phase 2 (AT-SPI2 reader) together
#
# Usage:
#   ./run.sh <app> [app-args...]
#
# Examples:
#   ./run.sh gtk4-demo
#   ./run.sh gnome-calculator
#   ./run.sh gedit myfile.txt
#
# Output:
#   Unified JSON lines on stdout (pipe to jq for pretty output)
#   Diagnostic logs on stderr
#
# How it works:
#   1. Creates a named FIFO so proxy output flows into the reader
#   2. Launches the Phase 1 proxy (writing JSON to the FIFO)
#   3. Launches the Phase 2 reader (reading JSON from the FIFO)
#   4. Cleans up FIFO on exit

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROXY_BIN="$SCRIPT_DIR/wayland-proxy/wayland-proxy"
READER_DIR="$SCRIPT_DIR/at-spi2-reader"
FIFO_PATH="/tmp/screen_abstractor_proxy.fifo"

# ── Dependency checks ─────────────────────────────────────────────────────

if [[ ! -x "$PROXY_BIN" ]]; then
    echo "[run.sh] Proxy binary not found. Building..." >&2
    make -C "$SCRIPT_DIR/wayland-proxy" >&2
fi

if ! python3 -c "import pyatspi" 2>/dev/null; then
    echo "[run.sh] pyatspi not found. Install with:" >&2
    echo "         sudo apt install python3-pyatspi" >&2
    exit 1
fi

if [[ $# -lt 1 ]]; then
    echo "Usage: $0 <app> [args...]" >&2
    exit 1
fi

# ── Setup FIFO ────────────────────────────────────────────────────────────

cleanup() {
    echo "[run.sh] Cleaning up..." >&2
    rm -f "$FIFO_PATH"
    # Kill background jobs
    kill %1 %2 2>/dev/null || true
    wait 2>/dev/null || true
}
trap cleanup EXIT INT TERM

rm -f "$FIFO_PATH"
mkfifo "$FIFO_PATH"
echo "[run.sh] FIFO created: $FIFO_PATH" >&2

# ── Launch proxy (background) ─────────────────────────────────────────────
# Proxy writes JSON lines → FIFO

echo "[run.sh] Starting proxy for: $*" >&2
"$PROXY_BIN" "$@" > "$FIFO_PATH" &
PROXY_PID=$!
echo "[run.sh] Proxy PID: $PROXY_PID" >&2

# Brief pause to let the proxy socket be created before the reader starts
sleep 0.3

# ── Launch reader (foreground, output to stdout) ──────────────────────────
# Reader reads from FIFO + AT-SPI2, writes unified JSON to stdout

echo "[run.sh] Starting AT-SPI2 reader..." >&2
cd "$READER_DIR"
exec python3 reader.py --proxy-log "$FIFO_PATH"
