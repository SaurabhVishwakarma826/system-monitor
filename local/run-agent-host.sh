#!/usr/bin/env bash
# Run hb-agent natively on this host against the local ingest container.
#
# Why you would want this: inside the compose network the agent has no
# nvidia-smi, so it reports "gpu": []. Run it here and the heartbeat
# carries real GPU/VRAM/temperature numbers from this machine -- which is
# the only way to verify the GPU collector before it reaches Calicut.
#
# Stop the containerised agent first so you are not writing two
# heartbeats for the same site_id:
#   docker compose stop agent
#
# Usage: ./run-agent-host.sh
set -euo pipefail

cd "$(dirname "$0")"
VENV="${VENV:-/tmp/hb-agent-venv}"

if [[ ! -x "$VENV/bin/python" ]]; then
  echo "creating venv at $VENV"
  python3 -m venv "$VENV"
  "$VENV/bin/pip" install -q -r ../agent/requirements.txt
fi

export HB_SITE_ID="${HB_SITE_ID:-calicut}"
export HB_INGEST_URL="${HB_INGEST_URL:-http://localhost:8080/v1/heartbeat}"
export HB_TOKEN="${HB_TOKEN:-local-dev-token-not-for-production}"
export HB_TICK_SECONDS="${HB_TICK_SECONDS:-5}"
export HB_HTTP_TIMEOUT_S="${HB_HTTP_TIMEOUT_S:-3}"
export HB_DISK_MOUNTS="${HB_DISK_MOUNTS:-/}"
export HB_DEBUG_PAYLOAD="${HB_DEBUG_PAYLOAD:-1}"

echo "agent -> $HB_INGEST_URL  (ctrl-c to stop)"
# PYTHONPATH is cleared because a ROS install on this box puts its own
# packages ahead of the venv's.
exec env -u PYTHONPATH "$VENV/bin/python" ../agent/hb_agent.py
