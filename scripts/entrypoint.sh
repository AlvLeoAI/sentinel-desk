#!/usr/bin/env sh
set -eu

ROLE="${SENTINEL_ROLE:-api}"
PORT="${PORT:-8080}"

if [ "$ROLE" = "ui" ]; then
  exec .venv/bin/streamlit run ui/cockpit.py \
    --server.address 0.0.0.0 \
    --server.port "$PORT" \
    --server.headless true \
    --browser.gatherUsageStats false
else
  exec .venv/bin/uvicorn sentinel_desk.api.main:app \
    --host 0.0.0.0 \
    --port "$PORT" \
    --workers 1
fi
