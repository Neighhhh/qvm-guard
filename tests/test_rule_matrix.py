from __future__ import annotations

import json
import sys
import tempfile
import textwrap
import unittest
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.rules import lint  # noqa: E402

DEFAULT_HOST = {
    "host": "rule-matrix",
    "arch": "x86_64",
    "pcpus": 4,
    "memory_bytes": 16 * 1024**3,
    "clusters": {"_cpu-0": [0], "_cpu-1": [1], "_cpu-2": [2], "_cpu-3": [3]},
    "devices": {
        "/dev/hd1t178": {"type": "block"},
        "/dev/hd1t179": {"type": "block"},
    },
}


def base(system: str = "vm", extra: str = "", cpu: str = "cpu") -> str:
    return textwrap.dedent(
        f"""
        system {system}
        ram 0,1G
        load /vm/images/a.ifs
        {cpu}
        {extra}
        """
    )


@dataclass
class Case:
    rule_id: str
    fail: list[str]
    pass_: list[str]
    host: dict = field(default_factory=lambda: DEFAULT_HOST)


CASES = [
    Case(
        "QVM001",
        ["ram 0,1G\nsystem late\nload /vm/images/a.ifs\ncpu\n"],
        [base()],
    ),
    Case(
        "QVM002",
        ["system vm\nload /vm/images/a.ifs\nram 0,1G\ncpu\n"],
        [base()],
    ),
    Case(
        "QVM003",
        [base(cpu="cpu\ncpu")],
        [base(cpu="cpu")],
        host={**DEFAULT_HOST, "pcpus": 1, "clusters": {"_cpu-0": [0]}},
    ),
    Case(
        "QVM004",
        [base(extra="cpu cluster _cpu-0 sched 10\ncpu cluster _cpu-0 sched 8")],
        [base(extra="cpu cluster _cpu-0 sched 10\ncpu cluster _cpu-1 sched 8")],
    ),
    Case(
        "QVM005",
        [base(extra="cpu cluster _cpu-missing sched 10")],
        [base(extra="cpu cluster _cpu-0 sched 10")],
    ),
    Case(
        "QVM006",
        [base(extra="cpu sched 999")],
        [base(extra="cpu sched 10")],
    ),
    Case(
        "QVM007",
        [base().replace("ram 0,1G", "ram 0,2G\nram 1G,1G")],
        [base().replace("ram 0,1G", "ram 0,1G\nram 1G,1G")],
    ),
    Case(
        "QVM008",
        [base("a").replace("ram 0,1G", "ram 0,2G"), base("b").replace("ram 0,1G", "ram 0,2G")],
        [base("a").replace("ram 0,1G", "ram 0,1G"), base("b").replace("ram 0,1G", "ram 0,1G")],
        host={**DEFAULT_HOST, "memory_bytes": 3 * 1024**3},
    ),
    Case(
        "QVM009",
        [
            base("a", "pass\n    loc mem:0xfe200000,0x200000,rn\n    intr 57"),
            base("b", "pass\n    loc mem:0xfe200000,0x200000,rn\n    intr 57"),
        ],
        [
            base("a", "pass\n    loc mem:0xfe200000,0x200000,rn\n    intr 57"),
            base("b", "pass\n    loc mem:0xfe400000,0x200000,rn\n    intr 58"),
        ],
    ),
    Case(
        "QVM010",
        [base(extra="vdev virtio-blk\n    hostdev /dev/hd1t178\nvdev virtio-blk\n    hostdev /dev/hd1t178")],
        [base(extra="vdev virtio-blk\n    hostdev /dev/hd1t178")],
    ),
    Case(
        "QVM011",
        [base(extra="vdev a\n    loc 0x1000,0x100\nvdev b\n    loc 0x1080,0x100")],
        [base(extra="vdev a\n    loc 0x1000,0x100\nvdev b\n    loc 0x2000,0x100")],
    ),
    Case(
        "QVM012",
        [base(extra="vdev ser8250\n    intr missing:4")],
        [base(extra="vdev ioapic\n    loc 0xf8000000\n    intr apic\n    name myioapic\nvdev ser8250\n    intr myioapic:4")],
    ),
    Case(
        "QVM013",
        [base().replace("/vm/images/a.ifs", "/vm/images/missing.ifs")],
        [base()],
    ),
    Case(
        "QVM014",
        [base(extra="vdev ioapic\n    name dup\nvdev ser8250\n    name dup")],
        [base(extra="vdev ioapic\n    name one\nvdev ser8250\n    name two")],
    ),
    Case(
        "QVM015",
        [base(extra="vdev frobnicator")],
        [base(extra="vdev ioapic\n    loc 0xf8000000\n    intr apic\n    name myioapic")],
    ),
    Case(
        "QVM016",
        [base(cpu="")],
        [base()],
    ),
    Case(
        "QVM017",
        [base(cpu="cpu\ncpu")],
        [base(cpu="cpu")],
        host={**DEFAULT_HOST, "pcpus": 1, "clusters": {"_cpu-0": [0]}},
    ),
    Case(
        "QVM018",
        [base(extra="vdev virtio-blk\n    hostdev /dev/not-in-host")],
        [base(extra="vdev virtio-blk\n    hostdev /dev/hd1t178")],
    ),
    Case(
        "QVM019",
        [base("same"), base("same")],
        [base("one"), base("two")],
    ),
    Case(
        "QVM020",
        [base(extra="vdev ioapic\n    name one\n    name two")],
        [base(extra="vdev ioapic\n    name one")],
    ),
    Case(
        "QVM021",
        ["nonsense-token\n"],
        [base()],
    ),
    Case(
        "QVM022",
        [base(extra="cpu sched 8 sched 6")],
        [base(extra="cpu sched 8")],
    ),
    Case(
        "QVM023",
        [base(extra="vdev ser8250\n    intr myioapic:4\nvdev ioapic\n    loc 0xf8000000\n    intr apic\n    name myioapic")],
        [base(extra="vdev ioapic\n    loc 0xf8000000\n    intr apic\n    name myioapic\nvdev ser8250\n    intr myioapic:4")],
    ),
    Case(
        "QVM024",
        [base(extra="vdev 8259\n    loc 0x20")],
        [base(extra="vdev gic")],
        host={**DEFAULT_HOST, "arch": "aarch64"},
    ),
    Case(
        "QVM025",
        [base(extra="vdev pl011\n    loc 0x1c090000")],
        [base(extra="vdev ioapic\n    loc 0xf8000000\n    intr apic\n    name myioapic")],
        host={**DEFAULT_HOST, "arch": "x86_64"},
    ),
    Case(
        "QVM026",
        [base().replace("ram 0,1G", "ram $env{QVM_MISSING},1G")],
        [base()],
    ),
    Case(
        "QVM027",
        [base().replace("ram 0,1G", "ram not-a-number")],
        [base()],
    ),
    Case(
        "QVM028",
        [
            base("a", "vdev virtio-blk\n    hostdev /dev/hd1t178"),
            base("b", "vdev virtio-blk\n    hostdev /dev/hd1t178"),
        ],
        [
            base("a", "vdev virtio-blk\n    hostdev /dev/hd1t178"),
            base("b", "vdev virtio-blk\n    hostdev /dev/hd1t179"),
        ],
    ),
    Case(
        "QVM029",
        [base().replace("ram 0,1G", "ram 0x80000000,2G")],
        [base().replace("ram 0,1G", "ram 0x100000,2G")],
    ),
    Case(
        "QVM030",
        [
            base("safety-vm", cpu="cpu cluster _cpu-0 sched 10"),
            base("infotainment-vm", cpu="cpu cluster _cpu-0 sched 8"),
        ],
        [
            base("safety-vm", cpu="cpu cluster _cpu-0 sched 10\n    partition safety"),
            base("infotainment-vm", cpu="cpu cluster _cpu-0 sched 8\n    partition infotainment"),
        ],
        host={**DEFAULT_HOST, "criticality": {"safety-vm": "safety", "infotainment-vm": "best-effort"}},
    ),
    Case(
        "QVM031",
        [
            base(
                "a",
                "vdev virtio-net\n    name left\n    peer /dev/qvm/b/right",
            ),
            base(
                "b",
                "vdev virtio-net\n    name right\n    peer /dev/vdevpeers/vp0",
            ),
        ],
        [
            base(
                "a",
                "vdev virtio-net\n    name left\n    peer /dev/qvm/b/right",
            ),
            base(
                "b",
                "vdev virtio-net\n    name right\n    peer /dev/qvm/a/left",
            ),
        ],
    ),
]


def lint_case(configs: list[str], host_data: dict) -> set[str]:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        host_path = root / "host.json"
        host_path.write_text(json.dumps(host_data), encoding="utf-8")
        (root / "vm" / "images").mkdir(parents=True)
        (root / "vm" / "images" / "a.ifs").write_text("", encoding="utf-8")

        paths: list[Path] = []
        for index, text in enumerate(configs):
            path = root / f"vm{index}.qvmconf"
            path.write_text(textwrap.dedent(text), encoding="utf-8")
            paths.append(path)

        system = build_system(paths, load_host(host_path), root=root)
        return {finding.rule_id for finding in lint(system)}


class RuleMatrixTests(unittest.TestCase):
    def test_every_rule_has_failing_and_passing_fixture(self) -> None:
        covered = {case.rule_id for case in CASES}
        expected = {f"QVM{index:03d}" for index in range(1, 32)}
        self.assertEqual(covered, expected)

        for case in CASES:
            with self.subTest(rule=case.rule_id, kind="fail"):
                rules = lint_case(case.fail, case.host)
                self.assertIn(
                    case.rule_id,
                    rules,
                    f"{case.rule_id} did not fire on its failing fixture; got {sorted(rules)}",
                )
            with self.subTest(rule=case.rule_id, kind="pass"):
                rules = lint_case(case.pass_, case.host)
                self.assertNotIn(
                    case.rule_id,
                    rules,
                    f"{case.rule_id} fired on its passing fixture; got {sorted(rules)}",
                )

    def test_timer8254_is_x86_only(self) -> None:
        rules = lint_case(
            [base(extra="vdev timer8254\n    loc 0x40")],
            {**DEFAULT_HOST, "arch": "aarch64"},
        )
        self.assertIn("QVM024", rules)

    def test_rule_severity_matrix_for_high_risk_rules(self) -> None:
        cases = {
            "QVM004": [base(extra="cpu cluster _cpu-0 sched 10\ncpu cluster _cpu-0 sched 8")],
            "QVM009": [
                base("a", "pass\n    loc mem:0xfe200000,0x200000,rn"),
                base("b", "pass\n    loc mem:0xfe200000,0x200000,rn"),
            ],
            "QVM028": [
                base("a", "vdev virtio-blk\n    hostdev /dev/hd1t178"),
                base("b", "vdev virtio-blk\n    hostdev /dev/hd1t178"),
            ],
            "QVM029": [base().replace("ram 0,1G", "ram 0x80000000,2G")],
        }
        expected = {
            "QVM004": "critical",
            "QVM009": "critical",
            "QVM028": "warning",
            "QVM029": "error",
        }
        for rule_id, configs in cases.items():
            with self.subTest(rule=rule_id):
                with tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    host_path = root / "host.json"
                    host_path.write_text(json.dumps(DEFAULT_HOST), encoding="utf-8")
                    paths = []
                    for index, text in enumerate(configs):
                        path = root / f"vm{index}.qvmconf"
                        path.write_text(textwrap.dedent(text), encoding="utf-8")
                        paths.append(path)
                    system = build_system(paths, load_host(host_path), root=root)
                    severities = {
                        finding.severity
                        for finding in lint(system)
                        if finding.rule_id == rule_id
                    }
                    self.assertIn(expected[rule_id], severities)


if __name__ == "__main__":
    unittest.main()
