from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.report import render_html  # noqa: E402
from qvm_guard.rules import lint  # noqa: E402

FIXED = REPO_ROOT / "examples" / "mixed-criticality-fixed"


class FixedExampleTests(unittest.TestCase):
    def test_fixed_example_is_clean(self) -> None:
        host = load_host(FIXED / "host.json")
        system = build_system(sorted(FIXED.glob("*.qvmconf")), host, root=FIXED)
        findings = lint(system)
        self.assertEqual(findings, [], [finding.message for finding in findings])
        report = render_html(system, findings)
        self.assertNotIn("cpu-column conflict", report)
        self.assertNotIn("cpu-column warning", report)


if __name__ == "__main__":
    unittest.main()
