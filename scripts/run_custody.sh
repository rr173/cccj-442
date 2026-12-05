#!/usr/bin/env bash
# Run the self-contained end-to-end equipment custody/handover/recall verification.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"

exec python3 -I "${ROOT}/scripts/reproduce_custody.py" "$@"
