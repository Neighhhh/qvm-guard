from __future__ import annotations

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


def lint_body(body: str):
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "ordering.qvmconf"
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        return lint(build_system([path], load_host(None)))


class SinglePassTests(unittest.TestCase):
    def test_shadowed_sched_warns_and_last_wins(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "shadow.qvmconf"
            path.write_text(
                textwrap.dedent(
                    """
                    system shadow
                    ram 0,1G
                    load /vm/images/a.ifs
                    cpu sched 8 sched 6
                    """
                ),
                encoding="utf-8",
            )
            system = build_system([path], load_host(None))
            findings = lint(system)

        self.assertTrue(any(finding.rule_id == "QVM022" for finding in findings))
        self.assertEqual(system.vms[0].vcpus[0].priority, 6)

    def test_separate_cpu_contexts_are_not_shadowed(self) -> None:
        findings = lint_body(
            """
            system two-cpus
            ram 0,1G
            load /vm/images/a.ifs
            cpu sched 8
            cpu sched 6
            """
        )
        self.assertFalse(any(finding.rule_id == "QVM022" for finding in findings))

    def test_forward_interrupt_reference_is_error(self) -> None:
        findings = lint_body(
            """
            system forward
            ram 0,1G
            load /vm/images/a.ifs
            cpu
            vdev ser8250
                intr myioapic:4
            vdev ioapic
                loc 0xf8000000
                intr apic
                name myioapic
            """
        )
        self.assertTrue(any(finding.rule_id == "QVM023" for finding in findings))

    def test_controller_before_use_is_clean(self) -> None:
        findings = lint_body(
            """
            system ordered
            ram 0,1G
            load /vm/images/a.ifs
            cpu
            vdev ioapic
                loc 0xf8000000
                intr apic
                name myioapic
            vdev ser8250
                intr myioapic:4
            """
        )
        self.assertFalse(any(finding.rule_id in {"QVM023", "QVM012"} for finding in findings))


if __name__ == "__main__":
    unittest.main()
