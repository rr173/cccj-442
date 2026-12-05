#!/usr/bin/env bash
# Start the RS challenge HTTP backend with the source tree on PYTHONPATH.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"

DB_PATH="${RS_DB:-${ROOT}/data/challenge.db}"
HOST="${RS_HOST:-127.0.0.1}"
PORT="${RS_PORT:-8000}"
ADMIN_TOKEN="${RS_ADMIN_TOKEN:-rs-admin-dev-token}"

exec python3 -m rs_challenge.server \
  --db "${DB_PATH}" \
  --host "${HOST}" \
  --port "${PORT}" \
  --admin-token "${ADMIN_TOKEN}" \
  "$@"
