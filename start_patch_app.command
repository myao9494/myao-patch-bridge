#!/bin/sh
cd "$(dirname "$0")" || exit 1
# Always run with .venv (Python 3.14, see .python-version). When it is missing,
# broken, or made with another Python version, rebuild it from uv.lock with uv.
IS_314='import sys; sys.exit(0 if sys.version_info[:2] == (3, 14) else 1)'
if ! .venv/bin/python -c "$IS_314" >/dev/null 2>&1; then
  if ! command -v uv >/dev/null 2>&1; then
    echo "uv was not found. Install uv, then run: uv sync --frozen --extra dev"
    exit 1
  fi
  echo "Preparing .venv with uv (Python 3.14)..."
  uv sync --frozen --extra dev || exit 1
fi
# Reuse the fixed app port by stopping any previous instance.
# BRIDGE_PORT, not PORT: apps started from the bridge would listen on PORT.
BRIDGE_PORT=17345
PIDS="$(lsof -tiTCP:"$BRIDGE_PORT" -sTCP:LISTEN 2>/dev/null || true)"
if [ -n "$PIDS" ]; then
  echo "Stopping the existing process on port $BRIDGE_PORT..."
  kill $PIDS 2>/dev/null || true
  for _ in $(seq 1 20); do
    if ! lsof -tiTCP:"$BRIDGE_PORT" -sTCP:LISTEN >/dev/null 2>&1; then
      break
    fi
    sleep 0.1
  done
  PIDS="$(lsof -tiTCP:"$BRIDGE_PORT" -sTCP:LISTEN 2>/dev/null || true)"
  if [ -n "$PIDS" ]; then kill -9 $PIDS 2>/dev/null || true; fi
fi

PYTHONPATH="$(pwd)/src" exec .venv/bin/python -m rep_patch "$@"
