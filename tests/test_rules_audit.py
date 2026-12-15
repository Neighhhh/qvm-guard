from __future__ import annotations

import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import Host, load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.rules import (  # noqa: E402
    apply_suppressions,
    lint,
    parse_ignore_rules,
)

DEFAULT_HOST = {
    "host": "rules-audit",
    "arch": "x86_64",
    "pcpus": 4,
    "memory_bytes": 16 * 1024**3,
    "clusters": {"_cpu-0": [0], "_cpu-1": [1], "_cpu-2": [2], "_cpu-3": [3]},
    "devices": {},
}


def base(system: str = "vm", extra: str = "", cpu: str = "cpu", ram: str = "ram 0,1G") -> str:
    return textwrap.dedent(
        f"""
        system {system}
        {ram}
        load /vm/images/a.ifs
        {cpu}
        {extra}
        """
    )


def build_lint(
    configs: list[str] | dict[str, str],
    *,
    host: dict | None = None,
    root: bool = False,
    files: dict[str, str] | None = None,
):
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        host_data = dict(DEFAULT_HOST)
        if host:
            host_data.update(host)
        host_path = directory / "host.json"
        host_path.write_text(json.dumps(host_data), encoding="utf-8")
        (directory / "vm" / "images").mkdir(parents=True)
        (directory / "vm" / "images" / "a.ifs").write_text("", encoding="utf-8")

        if isinstance(configs, str):
            configs = [configs]
        names: list[str]
        bodies: list[str]
        if isinstance(configs, dict):
            names = list(configs)
            bodies = list(configs.values())
        else:
            names = [f"vm{index}.qvmconf" for index in range(len(configs))]
            bodies = configs
        paths: list[Path] = []
        for name, text in zip(names, bodies):
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(text), encoding="utf-8")
            paths.append(path)
        for name, text in (files or {}).items():
            path = directory / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

        system = build_system(
            sorted(paths), load_host(host_path), root=directory if root else None
        )
        return system, lint(system)


def by_rule(findings, rule_id: str):
    result = []
    for finding in findings:
        candidate = getattr(finding, "finding", finding)
        if candidate.rule_id == rule_id:
            result.append(finding)
    return result


class PassThroughAuditTests(unittest.TestCase):
    def test_host_attrs_are_stripped_from_pass_loc(self) -> None:
        _, findings = build_lint(
            [
                base("a", "pass loc mem:0x1000,0x1000=0xfe000000,rw"),
                base("b", "pass loc mem:0x2000,0x1000=0xfe000000,rw"),
            ]
        )
        conflicts = by_rule(findings, "QVM009")
        self.assertTrue(
            any("Host physical range 0xfe000000" in f.message for f in conflicts),
            [f.message for f in conflicts],
        )

    def test_host_attrs_are_stripped_from_pass_intr(self) -> None:
        _, findings = build_lint(
            [
                base("a", "pass intr 57=57,e"),
                base("b", "pass intr 58=57,e"),
            ]
        )
        conflicts = by_rule(findings, "QVM009")
        self.assertTrue(
            any("Host interrupt vector 57" in f.message for f in conflicts),
            [f.message for f in conflicts],
        )

    def test_pass_devid_subdirective_is_checked(self) -> None:
        _, findings = build_lint(
            [
                base("a", "pass\n    devid 0,0x10000"),
                base("b", "pass\n    devid 0x8000,0x10000"),
            ]
        )
        conflicts = by_rule(findings, "QVM009")
        self.assertTrue(
            any("Device ID range" in f.message for f in conflicts),
            [f.message for f in conflicts],
        )

    def test_single_devid_defaults_to_length_one(self) -> None:
        _, findings = build_lint(
            [
                base("a", "pass devid:0x100"),
                base("b", "pass devid:0x100"),
            ]
        )
        self.assertTrue(by_rule(findings, "QVM009"), [f.message for f in findings])

    def test_devid_host_prefix_is_stripped(self) -> None:
        _, findings = build_lint(
            [
                base("a", "pass devid:0,0x10=devid:0x500"),
                base("b", "pass devid:0,0x10=0x500"),
            ]
        )
        self.assertTrue(
            any("Device ID range 0x500" in f.message for f in by_rule(findings, "QVM009")),
            [f.message for f in findings],
        )

    def test_pci_bdf_is_normalized(self) -> None:
        _, findings = build_lint(
            [
                base("a", "pass loc pci:0:1f.0"),
                base("b", "pass loc pci:00:1F.0"),
            ]
        )
        self.assertTrue(
            any("Host PCI function" in f.message for f in by_rule(findings, "QVM009")),
            [f.message for f in findings],
        )
        _, clean = build_lint(
            [
                base("a", "pass loc pci:0:1f.0"),
                base("b", "pass loc pci:0:1e.0"),
            ]
        )
        self.assertFalse(by_rule(clean, "QVM009"))

    def test_multi_loc_conflict_names_the_colliding_location(self) -> None:
        _, findings = build_lint(
            [
                base(
                    "a",
                    "pass\n    loc pci:0:1f.0\n    loc mem:0x2000,0x100=0xfe100000",
                ),
                base("b", "pass loc pci:0:1f.0"),
            ]
        )
        conflicts = by_rule(findings, "QVM009")
        self.assertTrue(conflicts)
        combined = " ".join(f.message for f in conflicts)
        self.assertIn("pci:0:1f.0", combined)
        pci_messages = [f.message for f in conflicts if "Host PCI function" in f.message]
        self.assertTrue(pci_messages)
        self.assertNotIn("mem:0x2000", pci_messages[0])

    def test_unparseable_pass_specs_emit_qvm027(self) -> None:
        _, findings = build_lint(
            base(
                "vm",
                "pass loc mem:notanumber,0x100\n"
                "pass intr 57=notavector\n"
                "pass devid:nope,0x10",
            )
        )
        self.assertTrue(by_rule(findings, "QVM027"), [f.message for f in findings])


class PinningAuditTests(unittest.TestCase):
    def test_known_starvation_beats_unknown_priority_fallback(self) -> None:
        _, findings = build_lint(
            [
                base("safety-vm", cpu="cpu cluster _cpu-0 sched 10"),
                base(
                    "best-vm",
                    cpu="cpu cluster _cpu-0 sched 20\ncpu cluster _cpu-0",
                ),
            ],
            host={
                "criticality": {
                    "safety-vm": "safety",
                    "best-vm": "best-effort",
                }
            },
        )
        qvm004 = by_rule(findings, "QVM004")
        self.assertTrue(qvm004)
        self.assertEqual(qvm004[0].severity, "critical")

    def test_safety_only_known_priorities_beat_unknown_fallback(self) -> None:
        _, findings = build_lint(
            base(
                "safety-vm",
                cpu="cpu cluster _cpu-0 sched 10\ncpu cluster _cpu-0 sched 20\ncpu cluster _cpu-0",
            ),
            host={"criticality": {"safety-vm": "safety"}},
        )
        qvm004 = by_rule(findings, "QVM004")
        self.assertTrue(qvm004)
        self.assertEqual(qvm004[0].severity, "critical")

    def test_floating_high_priority_best_effort_is_flagged(self) -> None:
        _, findings = build_lint(
            [
                base("safety-vm", cpu="cpu cluster _cpu-0 sched 10"),
                base("best-vm", cpu="cpu sched 20"),
            ],
            host={
                "criticality": {
                    "safety-vm": "safety",
                    "best-vm": "best-effort",
                }
            },
        )
        self.assertTrue(by_rule(findings, "QVM004"))
        self.assertTrue(by_rule(findings, "QVM030"))

    def test_floating_lower_priority_best_effort_is_not_qvm004(self) -> None:
        _, findings = build_lint(
            [
                base("safety-vm", cpu="cpu cluster _cpu-0 sched 10"),
                base("best-vm", cpu="cpu sched 5"),
            ],
            host={
                "criticality": {
                    "safety-vm": "safety",
                    "best-vm": "best-effort",
                }
            },
        )
        self.assertFalse(by_rule(findings, "QVM004"))


class IntervalSweepAuditTests(unittest.TestCase):
    def test_nested_memory_overlaps_are_all_reported(self) -> None:
        _, findings = build_lint(
            base(
                "vm",
                extra="",
                ram=(
                    "ram 0x1000,0x1000\n"
                    "reserve loc 0x1100,0x100\n"
                    "rom 0x1800,0x100"
                ),
            )
        )
        qvm007 = by_rule(findings, "QVM007")
        self.assertEqual(len(qvm007), 2, [f.message for f in qvm007])

    def test_nested_memory_overlap_suppression_does_not_hide_other_pair(self) -> None:
        system, findings = build_lint(
            base(
                "vm",
                ram=(
                    "ram 0x1000,0x1000\n"
                    "reserve loc 0x1100,0x100  # qvm-guard: ignore QVM007 -- nested\n"
                    "rom 0x1800,0x100"
                ),
            )
        )
        active, suppressed = apply_suppressions(system, findings)
        self.assertEqual(len(by_rule(suppressed, "QVM007")), 1)
        self.assertEqual(len(by_rule(active, "QVM007")), 1)
        self.assertIn("0x1800", by_rule(active, "QVM007")[0].message)

    def test_nested_mmio_overlaps_are_all_reported(self) -> None:
        _, findings = build_lint(
            base(
                "vm",
                extra=(
                    "vdev a\n    loc 0x1000,0x1000\n"
                    "vdev b\n    loc 0x1100,0x100\n"
                    "vdev c\n    loc 0x1800,0x100"
                ),
            )
        )
        self.assertEqual(len(by_rule(findings, "QVM011")), 2)

    def test_point_loc_between_nested_ranges_does_not_hide_overlap(self) -> None:
        _, findings = build_lint(
            base(
                "vm",
                extra=(
                    "vdev a\n    loc 0x1000,0x1000\n"
                    "vdev point\n    loc 0x1200\n"
                    "vdev c\n    loc 0x1800,0x100"
                ),
            )
        )
        messages = [f.message for f in by_rule(findings, "QVM011")]
        self.assertEqual(len(messages), 2, messages)
        self.assertTrue(any("a" in message and "c" in message for message in messages))


class OrderingAndInterruptAuditTests(unittest.TestCase):
    def test_qvm023_uses_expanded_declaration_order_not_line_numbers(self) -> None:
        # Include supplies the controller before use even though its line
        # numbers are larger than the main file's line numbers.
        include_before = (
            "\n" * 12
            + "vdev ioapic\n"
            + "    loc 0xf8000000\n"
            + "    intr apic\n"
            + "    name myioapic\n"
        )
        system, findings = build_lint(
            {
                "a.qvmconf": (
                    "system vm\n"
                    "ram 0,1G\n"
                    "load /vm/images/a.ifs\n"
                    "cpu\n"
                    "@inc.qvmconf\n"
                    "vdev ser8250\n"
                    "    intr myioapic:4\n"
                ),
                "inc.qvmconf": include_before,
            }
        )
        self.assertFalse(
            by_rule(findings, "QVM023") or by_rule(findings, "QVM012"),
            [f.message for f in findings],
        )

        # Controller included after use; its line number is 1, smaller than the
        # referencing vdev line 6, but declaration order is forward.
        include_after = (
            "vdev ioapic\n"
            "    loc 0xf8000000\n"
            "    intr apic\n"
            "    name myioapic\n"
        )
        _, findings = build_lint(
            {
                "a.qvmconf": (
                    "system vm\n"
                    "ram 0,1G\n"
                    "load /vm/images/a.ifs\n"
                    "cpu\n"
                    "vdev ser8250\n"
                    "    intr myioapic:4\n"
                    "@inc.qvmconf\n"
                ),
                "inc.qvmconf": include_after,
            }
        )
        self.assertTrue(by_rule(findings, "QVM023"), [f.message for f in findings])

    def test_qvm023_same_line_declarations_are_ordered(self) -> None:
        _, findings = build_lint(
            base(
                "vm",
                extra=(
                    "vdev ser8250 intr myioapic:4 "
                    "vdev ioapic loc 0xf8000000 intr apic name myioapic"
                ),
            )
        )
        self.assertTrue(by_rule(findings, "QVM023"), [f.message for f in findings])

    def test_pass_intr_controller_references_are_validated(self) -> None:
        _, findings = build_lint(
            base(
                "vm",
                extra=(
                    "pass\n    intr myioapic:57=57\n"
                    "vdev ioapic\n    loc 0xf8000000\n    intr apic\n    name myioapic"
                ),
            )
        )
        self.assertTrue(by_rule(findings, "QVM023"), [f.message for f in findings])

        _, unknown = build_lint(
            base("vm", extra="pass\n    intr missing-ioapic:57=57")
        )
        self.assertTrue(by_rule(unknown, "QVM012"), [f.message for f in unknown])

        _, non_controller = build_lint(
            base(
                "vm",
                extra=(
                    "vdev ser8250\n    name uart\n"
                    "vdev virtio-net\n    name nic\n    intr uart:4"
                ),
            )
        )
        self.assertTrue(by_rule(non_controller, "QVM012"))

        _, self_reference = build_lint(
            base("vm", extra="vdev ser8250\n    intr ser8250:4")
        )
        self.assertTrue(by_rule(self_reference, "QVM012"))
        self.assertIn("itself", " ".join(f.message for f in by_rule(self_reference, "QVM012")))


class PeerTopologyAuditTests(unittest.TestCase):
    def test_cross_criticality_warning_is_deduplicated_and_correctly_labelled(self) -> None:
        _, findings = build_lint(
            [
                base("safety-vm", "vdev virtio-net\n    name left\n    peer /dev/qvm/best-vm/right"),
                base("best-vm", "vdev virtio-net\n    name right\n    peer /dev/qvm/safety-vm/left"),
            ],
            host={
                "criticality": {
                    "safety-vm": "safety",
                    "best-vm": "best-effort",
                }
            },
        )
        warnings = [
            f
            for f in by_rule(findings, "QVM031")
            if "Cross-criticality" in f.message
        ]
        self.assertEqual(len(warnings), 1, [f.message for f in warnings])
        message = warnings[0].message
        self.assertIn("safety VM safety-vm", message)
        self.assertIn("best-effort VM best-vm", message)
        self.assertNotIn("safety VM best-vm", message)

    def test_cross_criticality_detects_unlisted_vm(self) -> None:
        _, findings = build_lint(
            [
                base("safety-vm", "vdev virtio-net\n    name left\n    peer /dev/qvm/unknown-vm/right"),
                base("unknown-vm", "vdev virtio-net\n    name right\n    peer /dev/qvm/safety-vm/left"),
            ],
            host={"criticality": {"safety-vm": "safety"}},
        )
        self.assertTrue(
            any("Cross-criticality" in f.message for f in by_rule(findings, "QVM031")),
            [f.message for f in by_rule(findings, "QVM031")],
        )

    def test_same_vm_duplicate_host_peer_is_flagged(self) -> None:
        _, findings = build_lint(
            base(
                "vm",
                extra=(
                    "vdev virtio-net\n    name one\n    peer /dev/vdevpeers/vp0\n"
                    "vdev virtio-net\n    name two\n    peer /dev/vdevpeers/vp0"
                ),
            )
        )
        self.assertTrue(
            any("point-to-point" in f.message for f in by_rule(findings, "QVM031")),
            [f.message for f in by_rule(findings, "QVM031")],
        )

    def test_target_peer_is_stripped(self) -> None:
        _, findings = build_lint(
            [
                base("a", "vdev virtio-net\n    name left\n    peer /dev/qvm/b/right"),
                base(
                    "b",
                    'vdev virtio-net\n    name right\n    peer " /dev/qvm/a/left "',
                ),
            ]
        )
        qvm031 = by_rule(findings, "QVM031")
        self.assertFalse(
            any("one-sided" in f.message for f in qvm031),
            [f.message for f in qvm031],
        )


class VcpuLocationAndSuppressionAuditTests(unittest.TestCase):
    def test_include_location_is_used_for_vcpu_rules(self) -> None:
        configs = {
            "a.qvmconf": (
                "system safety-vm\n"
                "ram 0,1G\n"
                "load /vm/images/a.ifs\n"
                "cpu cluster _cpu-0 sched 10\n"
                "cpu cluster _cpu-0 sched 9 partition typo\n"
            ),
            "best.qvmconf": (
                "system best-vm\n"
                "ram 0,1G\n"
                "load /vm/images/a.ifs\n"
                "cpu cluster _cpu-0 sched 8\n"
            ),
        }
        system, findings = build_lint(
            configs,
            host={
                "criticality": {
                    "safety-vm": "safety",
                    "best-vm": "best-effort",
                },
                "aps_partitions": {"safety_aps": {"budget_percent": 70}},
            },
        )
        # QVM030 unknown partition uses the vcpu's own line.
        qvm030 = [
            f for f in by_rule(findings, "QVM030") if "not defined" in f.message
        ]
        self.assertTrue(qvm030)
        self.assertEqual(Path(qvm030[0].file).resolve(), Path(system.vms[0].source).resolve())

        # Include file supplies the QVM006 / QVM005 locations.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host_path = root / "host.json"
            host_path.write_text(json.dumps(DEFAULT_HOST), encoding="utf-8")
            (root / "cpu.qvmconf").write_text(
                "cpu cluster _cpu-missing sched 999\n",
                encoding="utf-8",
            )
            main = root / "main.qvmconf"
            main.write_text(
                "system vm\nram 0,1G\nload /vm/images/a.ifs\n@cpu.qvmconf\n",
                encoding="utf-8",
            )
            system = build_system([main], load_host(host_path))
            findings = lint(system)
            included = (root / "cpu.qvmconf").resolve()
            qvm005 = by_rule(findings, "QVM005")
            qvm006 = by_rule(findings, "QVM006")
            self.assertTrue(qvm005)
            self.assertTrue(qvm006)
            self.assertEqual(Path(qvm005[0].file).resolve(), included)
            self.assertEqual(Path(qvm006[0].file).resolve(), included)

    def test_line_less_rules_are_suppressible_inline(self) -> None:
        system, findings = build_lint(
            "load /vm/images/a.ifs  # qvm-guard: ignore QVM002 -- x\n"
            "system late  # qvm-guard: ignore QVM001 -- x\nram 0,1G\ncpu\n"
        )
        active, suppressed = apply_suppressions(system, findings)
        self.assertFalse(by_rule(active, "QVM001"))
        self.assertFalse(by_rule(active, "QVM002"))
        self.assertTrue(by_rule(suppressed, "QVM001"))
        self.assertTrue(by_rule(suppressed, "QVM002"))

        # QVM008 is system-level but relates to its ram line for suppression.
        system, findings = build_lint(
            base("vm", ram="ram 0,10G  # qvm-guard: ignore QVM008 -- budget"),
            host={"memory_bytes": 4 * 1024**3},
        )
        active, suppressed = apply_suppressions(system, findings)
        self.assertFalse(by_rule(active, "QVM008"))
        self.assertTrue(by_rule(suppressed, "QVM008"))

    def test_cross_vm_participants_and_block_sublines_suppress(self) -> None:
        system, findings = build_lint(
            [
                base("a", "pass\n    loc mem:0xfe200000,0x200000,rn  # qvm-guard: ignore QVM009 -- ok"),
                base("b", "pass\n    loc mem:0xfe200000,0x200000,rn"),
            ]
        )
        active, suppressed = apply_suppressions(system, findings)
        self.assertFalse(by_rule(active, "QVM009"))
        self.assertTrue(by_rule(suppressed, "QVM009"))

        system, findings = build_lint(
            base(
                "vm",
                extra="vdev ioapic\n    loc 0x20000000  # qvm-guard: ignore QVM029 -- ok",
            )
        )
        active, suppressed = apply_suppressions(system, findings)
        self.assertFalse(by_rule(active, "QVM029"))
        self.assertTrue(by_rule(suppressed, "QVM029"))

    def test_case_insensitive_set_ignore_and_unknown_ignore(self) -> None:
        system, findings = build_lint(
            base("vm", ram="ram 0x80000000,2G")
        )
        active, suppressed = apply_suppressions(system, findings, {"qvm029"})
        self.assertFalse(by_rule(active, "QVM029"))
        self.assertTrue(by_rule(suppressed, "QVM029"))
        self.assertEqual(parse_ignore_rules(["all", "qvm029"]), {"ALL", "QVM029"})
        with self.assertRaises(ValueError):
            parse_ignore_rules(["QVM999"])
        with self.assertRaises(ValueError):
            apply_suppressions(system, findings, {"QVM999"})

    def test_qvm014_and_qvm021_suppressions_use_available_lines(self) -> None:
        system, findings = build_lint(
            base(
                "vm",
                extra=(
                    "vdev ser8250\n    name dup\n"
                    "vdev ioapic\n    name dup  # qvm-guard: ignore QVM014 -- ok"
                ),
            )
        )
        active, suppressed = apply_suppressions(system, findings)
        self.assertFalse(by_rule(active, "QVM014"))
        self.assertTrue(by_rule(suppressed, "QVM014"))

        system, findings = build_lint(
            "nonsense  # qvm-guard: ignore QVM021 -- ok\n"
        )
        active, suppressed = apply_suppressions(system, findings)
        self.assertFalse(by_rule(active, "QVM021"))
        self.assertTrue(by_rule(suppressed, "QVM021"))


class MiscRuleAuditTests(unittest.TestCase):
    def test_qvm022_repeated_cluster_describes_union(self) -> None:
        system, findings = build_lint(
            "system vm\nram 0,1G\nload /vm/images/a.ifs\ncpu\n    cluster _cpu-0\n    cluster _cpu-1\n"
        )
        qvm022 = by_rule(findings, "QVM022")
        self.assertTrue(qvm022)
        self.assertIn("unions", qvm022[0].message)
        self.assertEqual(system.vms[0].vcpus[0].clusters, ["_cpu-0", "_cpu-1"])

    def test_qvm013_confines_paths_and_rejects_directories_and_nul(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "root"
            root.mkdir()
            outside = Path(temporary) / "outside.ifs"
            outside.write_text("", encoding="utf-8")
            host_path = root / "host.json"
            host_path.write_text(json.dumps(DEFAULT_HOST), encoding="utf-8")
            config = root / "vm.qvmconf"
            config.write_text(
                textwrap.dedent(
                    """
                    system vm
                    ram 0,1G
                    load ../outside.ifs
                    load /
                    """
                ).lstrip()
                + "load /vm/\x00bad.ifs\n",
                encoding="utf-8",
            )
            system = build_system([config], load_host(host_path), root=root)
            findings = lint(system)
            qvm013 = by_rule(findings, "QVM013")
            self.assertGreaterEqual(len(qvm013), 3, [f.message for f in qvm013])
            combined = " ".join(f.message for f in qvm013)
            self.assertIn("outside", combined)
            self.assertIn("bad.ifs", combined)

            config.write_text(
                "system vm\nram 0,1G\nload /vm/images/a.ifs\ncpu\n",
                encoding="utf-8",
            )
            (root / "vm" / "images").mkdir(parents=True)
            (root / "vm" / "images" / "a.ifs").write_text("", encoding="utf-8")
            system = build_system([config], load_host(host_path), root=root)
            self.assertFalse(by_rule(lint(system), "QVM013"))

    def test_qvm029_x86_io_port_vdevs_are_exempt(self) -> None:
        _, findings = build_lint(
            base(
                "vm",
                extra=(
                    "vdev 8259\n    loc 0x20\n"
                    "vdev ser8250\n    loc 0x3f8\n"
                    "vdev timer8254\n    loc 0x40\n"
                    "vdev mc146818\n    loc 0x70\n"
                    "vdev pckeyboard\n    loc 0x60"
                ),
            )
        )
        self.assertFalse(by_rule(findings, "QVM029"), [f.message for f in findings])

    def test_qvm029_pass_message_has_no_double_prefix_and_cross_checks(self) -> None:
        _, findings = build_lint(
            base(
                "vm",
                ram="ram 0,1G",
                extra=(
                    "vdev ioapic\n    loc 0x50000000\n"
                    "pass\n    loc mem:0x50000000,0x1000=0xfe000000\n"
                    "    loc mem:0x50000800,0x1000=0xfe100000"
                ),
            )
        )
        qvm029 = by_rule(findings, "QVM029")
        self.assertTrue(qvm029)
        combined = " ".join(f.message for f in qvm029)
        self.assertNotIn("mem:mem:", combined)
        self.assertTrue(any("vdev ioapic" in f.message and "pass loc" in f.message for f in qvm029))
        self.assertTrue(any("overlaps pass loc" in f.message for f in qvm029))

        _, mem_message = build_lint(
            base("vm", extra="pass\n    loc mem:0x200000,0x1000,rn")
        )
        messages = [f.message for f in by_rule(mem_message, "QVM029")]
        self.assertTrue(messages)
        self.assertNotIn("mem:mem:", " ".join(messages))

    def test_qvm006_strict_sched_validation(self) -> None:
        invalid_specs = [
            "sched 10z",
            "sched 10garbage",
            "sched",
            "sched 10,5,0,1000,150 s",
            "sched 10,0,4,1000,150",
            "sched 10,5,4,0,150 s",
            "sched 10,5,4,1000,0 s",
            "sched 300,5,4,1000,150",
        ]
        for spec in invalid_specs:
            with self.subTest(spec=spec):
                _, findings = build_lint(base("vm", extra=f"cpu {spec}"))
                self.assertTrue(by_rule(findings, "QVM006"), [f.message for f in findings])

        valid_specs = [
            "sched 0d10",
            "sched 10r",
            "sched 10 r",
            "sched 15,5,4,1000,150 s",
        ]
        for spec in valid_specs:
            with self.subTest(spec=spec):
                _, findings = build_lint(base("vm", extra=f"cpu {spec}"))
                self.assertFalse(by_rule(findings, "QVM006"), [f.message for f in findings])

        _, pass_bad = build_lint(base("vm", extra="pass\n    sched 999"))
        self.assertTrue(by_rule(pass_bad, "QVM006"), [f.message for f in pass_bad])
        _, pass_good = build_lint(base("vm", extra="pass\n    sched 10"))
        self.assertFalse(by_rule(pass_good, "QVM006"), [f.message for f in pass_good])

    def test_qvm005_empty_runmask_and_cluster_range(self) -> None:
        for runmask in ("runmask", "runmask ,"):
            with self.subTest(runmask=runmask):
                _, findings = build_lint(base("vm", extra=f"cpu\n    {runmask}"))
                self.assertTrue(by_rule(findings, "QVM005"), [f.message for f in findings])

        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "vm.qvmconf"
            path.write_text(base("vm", extra="cpu cluster _cpu-0 sched 10"), encoding="utf-8")
            host = Host(
                name="bad-cluster-host",
                pcpus=2,
                memory_bytes=8 * 1024**3,
                clusters={"_cpu-0": [0, 9]},
            )
            findings = lint(build_system([path], host))
            self.assertTrue(
                any("outside" in f.message for f in by_rule(findings, "QVM005")),
                [f.message for f in findings],
            )

    def test_qvm002_load_without_memory_and_reserve_is_not_memory(self) -> None:
        _, findings = build_lint(
            "system vm\nreserve loc 0x1000,0x1000\nload /vm/images/a.ifs\ncpu\n"
        )
        self.assertTrue(by_rule(findings, "QVM002"), [f.message for f in findings])

        _, findings = build_lint(
            "system vm\nreserve loc 0x1000,0x1000\nram 0,1G\nload /vm/images/a.ifs\ncpu\n"
        )
        self.assertFalse(by_rule(findings, "QVM002"))

    def test_qvm030_partition_validation_and_best_effort_collision(self) -> None:
        _, findings = build_lint(
            [
                base("safety-vm", cpu="cpu cluster _cpu-0 sched 10 partition safety_aps"),
                base("best-vm", cpu="cpu cluster _cpu-0 sched 8 partition typo_aps"),
            ],
            host={
                "criticality": {
                    "safety-vm": "safety",
                    "best-vm": "best-effort",
                },
                "aps_partitions": {
                    "safety_aps": {"budget_percent": 70},
                    "ivi_aps": {"budget_percent": 30},
                },
            },
        )
        self.assertTrue(
            any("not defined" in f.message for f in by_rule(findings, "QVM030")),
            [f.message for f in findings],
        )

        # No host APS table: arbitrary partition names are not false positives.
        _, clean = build_lint(
            base("vm", cpu="cpu cluster _cpu-0 sched 10 partition custom_name")
        )
        self.assertFalse(by_rule(clean, "QVM030"))

        _, collision = build_lint(
            [
                base("safety-vm", cpu="cpu cluster _cpu-0 sched 10 partition safety_aps"),
                base("best-a", cpu="cpu cluster _cpu-0 sched 8\n    partition ivi_aps"),
                base("best-b", cpu="cpu cluster _cpu-0 sched 7\n    partition ivi_aps"),
            ],
            host={
                "criticality": {
                    "safety-vm": "safety",
                    "best-a": "best-effort",
                    "best-b": "best-effort",
                },
                "aps_partitions": {
                    "safety_aps": {"budget_percent": 70},
                    "ivi_aps": {"budget_percent": 30},
                },
            },
        )
        self.assertTrue(
            any(
                "partition name 'ivi_aps'" in f.message
                and f.severity == "warning"
                for f in by_rule(collision, "QVM030")
            ),
            [f.message for f in by_rule(collision, "QVM030")],
        )

    def test_timer8254_is_x86_only_and_pass_duplicate_name_is_qvm020(self) -> None:
        _, findings = build_lint(
            base("vm", extra="vdev timer8254\n    loc 0x40"),
            host={"arch": "aarch64"},
        )
        self.assertTrue(by_rule(findings, "QVM024"), [f.message for f in findings])

        _, findings = build_lint(
            base("vm", extra="pass\n    name one\n    name two")
        )
        self.assertTrue(by_rule(findings, "QVM020"), [f.message for f in findings])


if __name__ == "__main__":
    unittest.main()
