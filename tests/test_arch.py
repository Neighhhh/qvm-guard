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


def lint_with_arch(body: str, arch: str):
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        config = root / "arch.qvmconf"
        config.write_text(textwrap.dedent(body), encoding="utf-8")
        host_path = root / "host.json"
        host_path.write_text(
            json.dumps(
                {
                    "host": f"test-{arch}",
                    "arch": arch,
                    "pcpus": 2,
                    "memory_bytes": 8 * 1024**3,
                    "clusters": {"_cpu-0": [0], "_cpu-1": [1]},
                    "devices": {},
                }
            ),
            encoding="utf-8",
        )
        host = load_host(host_path)
        return lint(build_system([config], host))


class ArchitectureTests(unittest.TestCase):
    def test_x86_vdev_on_arm_is_error(self) -> None:
        findings = lint_with_arch(
            """
            system arm-guest
            ram 0,1G
            load /vm/images/a.ifs
            cpu
            vdev 8259
                loc 0x20
            """,
            "aarch64",
        )
        self.assertTrue(any(finding.rule_id == "QVM024" for finding in findings))

    def test_arm_vdev_on_x86_is_error(self) -> None:
        findings = lint_with_arch(
            """
            system x86-guest
            ram 0,1G
            load /vm/images/a.ifs
            cpu
            vdev pl011
                loc 0x1c090000
            """,
            "x86_64",
        )
        self.assertTrue(any(finding.rule_id == "QVM025" for finding in findings))

    def test_matching_arch_is_clean(self) -> None:
        findings = lint_with_arch(
            """
            system x86-guest
            ram 0,1G
            load /vm/images/a.ifs
            cpu
            vdev ioapic
                loc 0xf8000000
                intr apic
                name myioapic
            """,
            "x86_64",
        )
        self.assertFalse(any(finding.rule_id in {"QVM024", "QVM025"} for finding in findings))


if __name__ == "__main__":
    unittest.main()
