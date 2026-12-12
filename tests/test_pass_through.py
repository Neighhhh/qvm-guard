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

BASE = """
    system {name}
    ram 0,1G
    load /vm/images/a.ifs
    cpu
    {extra}
"""


def make_host(root: Path) -> Path:
    path = root / "host.json"
    path.write_text(
        json.dumps(
            {
                "host": "pass-test",
                "arch": "x86_64",
                "pcpus": 2,
                "memory_bytes": 8 * 1024**3,
                "clusters": {"_cpu-0": [0], "_cpu-1": [1]},
                "devices": {},
            }
        ),
        encoding="utf-8",
    )
    return path


def lint_bodies(bodies: list[tuple[str, str]]):
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        paths = []
        for filename, body in bodies:
            path = root / filename
            path.write_text(textwrap.dedent(body), encoding="utf-8")
            paths.append(path)
        host = load_host(make_host(root))
        return build_system(sorted(paths), host)


class PassThroughTests(unittest.TestCase):
    def test_inline_loc_and_host_vector_are_parsed(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra="pass loc mem:0xfe000000,0x1000,rn intr 57=57",
                    ),
                )
            ]
        )
        passthrough = system.vms[0].passthrough[0]
        self.assertEqual(passthrough.loc.kind, "mem")
        self.assertEqual(passthrough.loc.guest_start, 0xFE000000)
        self.assertEqual(passthrough.loc.length, 0x1000)
        self.assertEqual(passthrough.intr, "57")
        self.assertEqual(passthrough.host_vector, 57)

    def test_blob_type_prefix_is_parsed(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra="acpi pass\n    loc mem:0xfe100000,0x1000,rn",
                    ),
                )
            ]
        )
        self.assertEqual(system.vms[0].passthrough[0].blob_type, "acpi")

    def test_overlapping_pass_ranges_across_vms_are_critical(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra="pass\n    loc mem:0xfe200000,0x200000,rn",
                    ),
                ),
                (
                    "b.qvmconf",
                    BASE.format(
                        name="guest-b",
                        extra="pass\n    loc mem:0xfe300000,0x200000,rn",
                    ),
                ),
            ]
        )
        findings = lint(system)
        conflicts = [finding for finding in findings if finding.rule_id == "QVM009"]
        self.assertTrue(any("Host physical range" in finding.message for finding in conflicts))
        self.assertTrue(all(finding.severity == "critical" for finding in conflicts))
        self.assertFalse(any(finding.rule_id == "QVM022" for finding in findings))

    def test_same_guest_interrupt_without_host_vector_is_not_a_conflict(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra="pass\n    loc mem:0xfe200000,0x1000,rn\n    intr 57",
                    ),
                ),
                (
                    "b.qvmconf",
                    BASE.format(
                        name="guest-b",
                        extra="pass\n    loc mem:0xfe400000,0x1000,rn\n    intr 57",
                    ),
                ),
            ]
        )
        self.assertFalse(any(finding.rule_id == "QVM009" for finding in lint(system)))

    def test_same_host_vector_across_vms_is_critical(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra="pass\n    loc mem:0xfe200000,0x1000,rn\n    intr 57=57",
                    ),
                ),
                (
                    "b.qvmconf",
                    BASE.format(
                        name="guest-b",
                        extra="pass\n    loc mem:0xfe400000,0x1000,rn\n    intr 58=57",
                    ),
                ),
            ]
        )
        findings = [finding for finding in lint(system) if finding.rule_id == "QVM009"]
        self.assertTrue(any("Host interrupt vector 57" in finding.message for finding in findings))

    def test_multiple_intr_options_in_one_pass_are_checked(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra=(
                            "pass\n"
                            "    loc mem:0xfe200000,0x1000,rn\n"
                            "    intr 57=57\n"
                            "    intr 58=58"
                        ),
                    ),
                ),
                (
                    "b.qvmconf",
                    BASE.format(
                        name="guest-b",
                        extra=(
                            "pass\n"
                            "    loc mem:0xfe400000,0x1000,rn\n"
                            "    intr 59=58"
                        ),
                    ),
                ),
            ]
        )
        findings = [finding for finding in lint(system) if finding.rule_id == "QVM009"]
        self.assertTrue(
            any("Host interrupt vector 58" in finding.message for finding in findings)
        )

    def test_memory_and_io_ranges_are_separate_address_spaces(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra="pass\n    loc mem:0x1000,0x100,rw",
                    ),
                ),
                (
                    "b.qvmconf",
                    BASE.format(
                        name="guest-b",
                        extra="pass\n    loc io:0x1000,0x100,rw",
                    ),
                ),
            ]
        )
        self.assertFalse(any(finding.rule_id == "QVM009" for finding in lint(system)))

    def test_host_location_prefix_is_stripped(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra="pass\n    loc mem:0x2000,0x1000,rw=mem:0x1000",
                    ),
                )
            ]
        )
        loc = system.vms[0].passthrough[0].loc
        self.assertEqual(loc.host_start, 0x1000)

    def test_multiple_loc_options_in_one_pass_are_checked(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra=(
                            "pass\n"
                            "    loc mem:0xfe200000,0x1000,rn\n"
                            "    loc mem:0xfe300000,0x1000,rn"
                        ),
                    ),
                ),
                (
                    "b.qvmconf",
                    BASE.format(
                        name="guest-b",
                        extra="pass\n    loc mem:0xfe300800,0x1000,rn",
                    ),
                ),
            ]
        )
        findings = lint(system)
        conflicts = [finding for finding in findings if finding.rule_id == "QVM009"]
        self.assertTrue(
            any("0xfe300000" in finding.message for finding in conflicts)
        )
        self.assertFalse(any(finding.rule_id == "QVM022" for finding in findings))

    def test_same_device_id_range_across_vms_is_critical(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra="pass devid:0,0x10000",
                    ),
                ),
                (
                    "b.qvmconf",
                    BASE.format(
                        name="guest-b",
                        extra="pass devid:0x8000,0x10000",
                    ),
                ),
            ]
        )
        findings = [finding for finding in lint(system) if finding.rule_id == "QVM009"]
        self.assertTrue(any("Device ID range" in finding.message for finding in findings))

    def test_same_host_pci_function_across_vms_is_critical(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra="pass\n    loc pci:0:1f.0",
                    ),
                ),
                (
                    "b.qvmconf",
                    BASE.format(
                        name="guest-b",
                        extra="pass\n    loc pci:0:1f.0",
                    ),
                ),
            ]
        )
        findings = [finding for finding in lint(system) if finding.rule_id == "QVM009"]
        self.assertTrue(any("Host PCI function" in finding.message for finding in findings))

    def test_duplicate_range_inside_one_vm_is_qvm010(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra=(
                            "pass\n    loc mem:0xfe200000,0x200000,rn\n"
                            "pass\n    loc mem:0xfe300000,0x1000,rn"
                        ),
                    ),
                )
            ]
        )
        rules = {finding.rule_id for finding in lint(system)}
        self.assertIn("QVM010", rules)
        self.assertNotIn("QVM009", rules)

    def test_shared_backing_file_is_qvm028_not_passthrough(self) -> None:
        system = lint_bodies(
            [
                (
                    "a.qvmconf",
                    BASE.format(
                        name="guest-a",
                        extra="vdev virtio-blk\n    hostdev /dev/hd1t178\n    name a-disk",
                    ),
                ),
                (
                    "b.qvmconf",
                    BASE.format(
                        name="guest-b",
                        extra="vdev virtio-blk\n    hostdev /dev/hd1t178\n    name b-disk",
                    ),
                ),
            ]
        )
        rules = {finding.rule_id for finding in lint(system)}
        self.assertIn("QVM028", rules)
        self.assertNotIn("QVM009", rules)


if __name__ == "__main__":
    unittest.main()
