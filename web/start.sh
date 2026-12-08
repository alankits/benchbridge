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
if [[ -x "$ROOT/.venv/bin/python" ]]; then
  PYTHON="$ROOT/.venv/bin/python"
else
  PYTHON="python3"
fi

"$PYTHON" -m uvicorn web.api:app --host 0.0.0.0 --port 8000 &
API_PID=$!
# --strictPort: fail loudly if 5173 is taken instead of silently moving to
# 5174+ while the browser keeps talking to an old server.
(cd "$ROOT/web/frontend" && npm run dev -- --host 0.0.0.0 --strictPort) &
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
}
trap cleanup EXIT INT TERM

wait -n "$API_PID" "$FRONTEND_PID"
