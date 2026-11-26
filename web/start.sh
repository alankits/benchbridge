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
(cd "$ROOT/web/frontend" && npm run dev -- --host 0.0.0.0) &
FRONTEND_PID=$!

cleanup() {
  kill "$API_PID" "$FRONTEND_PID" 2>/dev/null || true
  wait "$API_PID" "$FRONTEND_PID" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

wait -n "$API_PID" "$FRONTEND_PID"
