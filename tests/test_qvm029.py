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


def lint_body(body: str) -> list:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        config = root / "vm.qvmconf"
        config.write_text(textwrap.dedent(body), encoding="utf-8")
        host_path = root / "host.json"
        host_path.write_text(
            json.dumps(
                {
                    "host": "qvm029-test",
                    "arch": "x86_64",
                    "pcpus": 2,
                    "memory_bytes": 8 * 1024**3,
                    "clusters": {"_cpu-0": [0], "_cpu-1": [1]},
                    "devices": {},
                }
            ),
            encoding="utf-8",
        )
        return lint(build_system([config], load_host(host_path)))


class GuestMemoryConflictTests(unittest.TestCase):
    def test_vdev_loc_inside_guest_ram_is_error(self) -> None:
        findings = lint_body(
            """
            system vm
            ram 0x100000,1G
            cpu
            vdev ioapic
                loc 0x20000000
            """
        )
        self.assertTrue(any(f.rule_id == "QVM029" for f in findings))

    def test_pass_guest_mapping_inside_guest_ram_is_error(self) -> None:
        findings = lint_body(
            """
            system vm
            ram 0x100000,1G
            cpu
            pass
                loc mem:0x20000000,0x1000,rn
            """
        )
        self.assertTrue(any(f.rule_id == "QVM029" for f in findings))

    def test_x86_lapic_overlap_is_error(self) -> None:
        findings = lint_body(
            """
            system vm
            ram 0x80000000,2G
            cpu
            """
        )
        self.assertTrue(any(f.rule_id == "QVM029" for f in findings))

    def test_split_x86_map_and_legacy_8259_are_clean(self) -> None:
        findings = lint_body(
            """
            system vm
            ram 0x100000,2G
            ram 0x100000000,12G
            cpu
            vdev 8259
                loc 0x20
            """
        )
        self.assertFalse(any(f.rule_id == "QVM029" for f in findings))

    def test_x86_io_port_vdevs_are_exempt_from_guest_memory_conflicts(self) -> None:
        findings = lint_body(
            """
            system vm
            ram 0,1G
            cpu
            vdev 8259
                loc 0x20
            vdev ser8250
                loc 0x3f8
            vdev timer8254
                loc 0x40
            vdev mc146818
                loc 0x70
            vdev pckeyboard
                loc 0x60
            """
        )
        self.assertFalse(any(f.rule_id == "QVM029" for f in findings))

    def test_vdev_vs_pass_and_pass_vs_pass_guest_mmio_conflicts(self) -> None:
        findings = lint_body(
            """
            system vm
            ram 0,1G
            cpu
            vdev ioapic
                loc 0x50000000
            pass
                loc mem:0x50000000,0x1000=0xfe000000
            pass
                loc mem:0x50000800,0x1000=0xfe100000
            """
        )
        qvm029 = [f for f in findings if f.rule_id == "QVM029"]
        self.assertTrue(qvm029)
        combined = " ".join(f.message for f in qvm029)
        self.assertNotIn("mem:mem:", combined)
        self.assertTrue(any("vdev ioapic" in f.message and "pass loc" in f.message for f in qvm029))
        self.assertTrue(any("overlaps pass loc" in f.message for f in qvm029))


if __name__ == "__main__":
    unittest.main()
