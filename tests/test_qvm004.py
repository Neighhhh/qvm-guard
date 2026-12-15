from __future__ import annotations

import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.rules import lint  # noqa: E402


def lint_pair(
    safety_sched: str,
    best_sched: str,
    *,
    isolated: bool = False,
    floating_best: bool = False,
):
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        safety = root / "safety.qvmconf"
        safety.write_text(
            textwrap.dedent(
                f"""
                system safety-vm
                ram 0,1G
                cpu cluster _cpu-0 {safety_sched}
                """
            ),
            encoding="utf-8",
        )
        best = root / "best.qvmconf"
        target = "cpu" if floating_best else (
            "cpu cluster _cpu-1" if isolated else "cpu cluster _cpu-0"
        )
        best.write_text(
            textwrap.dedent(
                f"""
                system best-vm
                ram 0,1G
                {target} {best_sched}
                """
            ),
            encoding="utf-8",
        )
        host_path = root / "host.json"
        host_path.write_text(
            json.dumps(
                {
                    "host": "qvm004-test",
                    "pcpus": 2,
                    "memory_bytes": 8 * 1024**3,
                    "clusters": {"_cpu-0": [0], "_cpu-1": [1]},
                    "criticality": {
                        "safety-vm": "safety",
                        "best-vm": "best-effort",
                    },
                }
            ),
            encoding="utf-8",
        )
        return lint(build_system(sorted(root.glob("*.qvmconf")), load_host(host_path)))


class CriticalityTests(unittest.TestCase):
    def test_unspecified_safety_priority_is_a_warning(self) -> None:
        findings = lint_pair("", "sched 5")
        qvm004 = [finding for finding in findings if finding.rule_id == "QVM004"]
        self.assertEqual(len(qvm004), 1)
        self.assertEqual(qvm004[0].severity, "warning")
        self.assertIn("no explicit 'sched' priority", qvm004[0].message)

    def test_safety_above_best_effort_still_warns_about_sharing(self) -> None:
        findings = lint_pair("sched 20", "sched 5")
        qvm004 = [finding for finding in findings if finding.rule_id == "QVM004"]
        self.assertEqual(len(qvm004), 1)
        self.assertEqual(qvm004[0].severity, "warning")
        self.assertIn("isolation is safer", qvm004[0].message)

    def test_best_effort_above_safety_is_critical(self) -> None:
        findings = lint_pair("sched 10", "sched 12")
        qvm004 = [finding for finding in findings if finding.rule_id == "QVM004"]
        self.assertEqual(len(qvm004), 1)
        self.assertEqual(qvm004[0].severity, "critical")

    def test_isolated_placement_is_clean(self) -> None:
        findings = lint_pair("sched 10", "sched 12", isolated=True)
        self.assertFalse(any(finding.rule_id == "QVM004" for finding in findings))

    def test_known_starvation_is_critical_even_with_unspecified_peer(self) -> None:
        findings = lint_pair("sched 10", "sched 20\ncpu cluster _cpu-0")
        qvm004 = [finding for finding in findings if finding.rule_id == "QVM004"]
        self.assertEqual(len(qvm004), 1)
        self.assertEqual(qvm004[0].severity, "critical")

    def test_floating_high_priority_best_effort_is_flagged(self) -> None:
        findings = lint_pair("sched 10", "sched 20", floating_best=True)
        qvm004 = [finding for finding in findings if finding.rule_id == "QVM004"]
        self.assertTrue(qvm004)
        self.assertEqual(qvm004[0].severity, "critical")


if __name__ == "__main__":
    unittest.main()
