"""Run the equipment custody end-to-end script as a regression test."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "reproduce_custody.py"


class CustodyScriptTests(unittest.TestCase):
    def test_end_to_end_custody_workflow_passes(self) -> None:
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode != 0:
            self.fail(
                "reproduce_custody.py failed\nSTDOUT:\n"
                f"{result.stdout[-4000:]}\nSTDERR:\n{result.stderr[-4000:]}"
            )
        self.assertIn("ALL CUSTODY CHECKS PASSED", result.stdout)
        self.assertIn("Report written", result.stdout)


if __name__ == "__main__":
    unittest.main()
