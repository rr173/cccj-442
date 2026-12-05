"""Run the reproduction-commission end-to-end script as a regression test."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "reproduce_commissions.py"


class CommissionScriptTests(unittest.TestCase):
    def test_end_to_end_commissions_pass(self) -> None:
        result = subprocess.run(
            [sys.executable, "-I", str(SCRIPT)],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=180,
        )
        if result.returncode != 0:
            self.fail(
                "reproduce_commissions.py failed\nSTDOUT:\n"
                f"{result.stdout[-4000:]}\nSTDERR:\n{result.stderr[-4000:]}"
            )
        self.assertIn("ALL COMMISSION CHECKS PASSED", result.stdout)
        self.assertIn("Reproduced mandate:", result.stdout)
        self.assertIn("Not reproduced mandate:", result.stdout)


if __name__ == "__main__":
    unittest.main()
