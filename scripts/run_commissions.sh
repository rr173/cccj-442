#!/usr/bin/env bash
# Run the self-contained reproduction-commission end-to-end script.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONPATH="${ROOT}/src${PYTHONPATH:+:${PYTHONPATH}}"

exec python3 -I "${ROOT}/scripts/reproduce_commissions.py" "$@"
