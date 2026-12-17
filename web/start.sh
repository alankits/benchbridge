#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND="${1:-sim}"
if [[ "$BACKEND" != "sim" && "$BACKEND" != "hardware" ]]; then
  echo "Usage: $0 [sim|hardware]" >&2
  exit 2
fi

cd "$ROOT"
export BENCH_BACKEND="$BACKEND"
export BENCH_API_PORT="${BENCH_API_PORT:-8000}"
if [[ -x "$ROOT/.venv/bin/python" ]]; then
  PYTHON="$ROOT/.venv/bin/python"
else
  PYTHON="python3"
fi

# Network exposure: the instruments accept commands without a password, so the
# API listens on loopback only (the Vite proxy and the OpenCode MCP proxy reach
# it there) and the portal listens only on the isolated bench interface.
# Override the portal address with BENCH_PORTAL_HOST (for example 127.0.0.1).
DEFAULT_PORTAL_HOST=192.168.50.10
if [[ "$BACKEND" == "sim" ]]; then
  DEFAULT_PORTAL_HOST=127.0.0.1
fi
PORTAL_HOST="${BENCH_PORTAL_HOST:-$DEFAULT_PORTAL_HOST}"
if [[ "$PORTAL_HOST" != "127.0.0.1" && "$PORTAL_HOST" != "localhost" ]] \
    && ! ip -o -4 addr show | grep -qw "inet ${PORTAL_HOST}/[0-9]*"; then
  echo "Portal address $PORTAL_HOST is not configured on any interface." >&2
  echo "Configure the bench port (192.168.50.10/24) or set BENCH_PORTAL_HOST=127.0.0.1." >&2
  exit 1
fi

# Each simulator launch gets a fresh lease shared by the watchdog and MCP child.
if [[ "$BACKEND" == "sim" ]]; then
  HEARTBEAT_DIR="$(mktemp -d)"
  export BENCH_SIM_HEARTBEAT="$HEARTBEAT_DIR/heartbeat"
fi
"$PYTHON" -m safety.watchdog --backend "$BACKEND" --url "http://127.0.0.1:$BENCH_API_PORT/api/health" &
WATCHDOG_PID=$!

"$PYTHON" -m uvicorn web.api:app --host 127.0.0.1 --port "$BENCH_API_PORT" &
API_PID=$!
# --strictPort: fail loudly if 5173 is taken instead of silently moving to
# 5174+ while the browser keeps talking to an old server.
(cd "$ROOT/web/frontend" && npm run dev -- --host "$PORTAL_HOST" --strictPort) &
FRONTEND_PID=$!

# npm starts sh, which starts the Vite node process; stop the whole tree so no
# Vite server is left running after this script exits.
kill_tree() {
  local pid=$1 child
  for child in $(pgrep -P "$pid" 2>/dev/null); do
    kill_tree "$child"
  done
  kill "$pid" 2>/dev/null || true
}

cleanup() {
  kill_tree "$API_PID"
  kill_tree "$FRONTEND_PID"
  wait "$API_PID" "$FRONTEND_PID" 2>/dev/null || true
  # Stopped last: it sees the API gone and switches every output off.
  kill "$WATCHDOG_PID" 2>/dev/null || true
  wait "$WATCHDOG_PID" 2>/dev/null || true
  if [[ -n "${HEARTBEAT_DIR:-}" ]]; then
    rm -f "$BENCH_SIM_HEARTBEAT" "$HEARTBEAT_DIR/heartbeat.tmp"
    rmdir "$HEARTBEAT_DIR"
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

wait -n "$API_PID" "$FRONTEND_PID" "$WATCHDOG_PID"
