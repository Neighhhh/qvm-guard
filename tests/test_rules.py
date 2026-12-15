from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.report import render_html  # noqa: E402
from qvm_guard.rules import lint, summarize  # noqa: E402

EXAMPLES = REPO_ROOT / "examples" / "mixed-criticality"


class RuleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.host = load_host(EXAMPLES / "host.json")
        self.system = build_system(sorted(EXAMPLES.glob("*.qvmconf")), self.host, root=EXAMPLES)
        self.findings = lint(self.system)
        self.by_rule = {}
        for finding in self.findings:
            self.by_rule.setdefault(finding.rule_id, []).append(finding)

    def test_expected_rules_fire(self) -> None:
        self.assertIn("QVM004", self.by_rule)
        self.assertIn("QVM008", self.by_rule)
        self.assertIn("QVM028", self.by_rule)
        self.assertIn("QVM030", self.by_rule)
        self.assertNotIn("QVM013", self.by_rule)

    def test_vcpu_conflict_is_critical(self) -> None:
        finding = self.by_rule["QVM004"][0]
        self.assertEqual(finding.severity, "critical")
        self.assertIn("pCPU 0", finding.message)

    def test_memory_budget_is_error(self) -> None:
        finding = self.by_rule["QVM008"][0]
        self.assertEqual(finding.severity, "error")
        self.assertIn("17.0 GiB", finding.message)

    def test_shared_backing_file_is_warning(self) -> None:
        finding = self.by_rule["QVM028"][0]
        self.assertEqual(finding.severity, "warning")
        self.assertIn("/dev/hd1t178", finding.message)

    def test_summary_counts(self) -> None:
        summary = summarize(self.findings)
        self.assertEqual(summary["critical"], 1)
        self.assertEqual(summary["error"], 1)
        self.assertEqual(summary["warning"], 2)

    def test_report_marks_the_critical_pcpu(self) -> None:
        report = render_html(self.system, self.findings)
        self.assertIn("cpu-column conflict", report)


if __name__ == "__main__":
    unittest.main()
