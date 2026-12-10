from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.rules import lint  # noqa: E402

EXAMPLE = REPO_ROOT / "examples" / "qnx-docs" / "qnx8-x86_64-guest.qvmconf"


class QnxDocsExampleTests(unittest.TestCase):
    def test_documented_qnx_example_is_accepted(self) -> None:
        host = load_host(None)
        system = build_system([EXAMPLE], host)
        findings = lint(system)

        self.assertEqual(len(system.vms), 1)
        vm = system.vms[0]
        self.assertEqual(vm.name, "qnx8-x86_64-guest")
        self.assertEqual(len(vm.vcpus), 2)
        self.assertEqual(len(vm.vdevs), 8)
        self.assertEqual(
            sorted(vdev.type for vdev in vm.vdevs),
            ["8259", "8259", "hpet", "ioapic", "ser8250", "timer8254", "virtio-blk", "virtio-net"],
        )

        severe = [finding for finding in findings if finding.severity in {"critical", "error", "warning"}]
        self.assertEqual(severe, [], [finding.message for finding in severe])


if __name__ == "__main__":
    unittest.main()
