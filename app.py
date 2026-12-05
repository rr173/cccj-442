#!/usr/bin/env python3
"""Convenience entry point: ``python3 app.py --db data/challenge.db``.

The implementation lives in ``src/rs_challenge``; this shim makes the backend
runnable from the repository root without installing the package or setting
PYTHONPATH.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from rs_challenge.server import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
