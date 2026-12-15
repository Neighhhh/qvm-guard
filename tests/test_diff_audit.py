from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.diff import (  # noqa: E402
    build_diff,
    diff_exit_code,
    discover_companion,
    discover_companions,
    render_diff_markdown,
    render_diff_text,
)
from qvm_guard.host import Host  # noqa: E402
from qvm_guard.model import (  # noqa: E402
    HypervisorSystem,
    MemoryRegion,
    VCPU,
    VM,
)
from qvm_guard.rules import Finding  # noqa: E402
from qvm_guard.simulation import SimulationResult, TaskStats  # noqa: E402


def _host(**overrides) -> Host:
    values = {
        "name": "diff-host",
        "pcpus": 2,
        "memory_bytes": 8 * 1024**3,
        "reserve_bytes": 0,
        "arch": "x86_64",
        "clusters": {"_cpu-0": [0], "_cpu-1": [1]},
    }
    values.update(overrides)
    return Host(**values)


def _system(host: Host, vms: list[VM] | None = None) -> HypervisorSystem:
    return HypervisorSystem(host=host, vms=list(vms or []), parsed_files=[])


def _vm(
    name: str,
    *,
    cluster: str = "_cpu-0",
    priority: int = 10,
    partition: str | None = None,
    ram: list[int] | None = None,
) -> VM:
    vm = VM(
        name=name,
        source=Path(f"{name}.qvmconf"),
        directives=[],
        vcpus=[
            VCPU(
                index=0,
                clusters=[cluster],
                priority=priority,
                partition=partition,
                source=Path(f"{name}.qvmconf"),
                line=3,
            )
        ],
    )
    for index, length in enumerate(ram or []):
        vm.memory.append(
            MemoryRegion(
                kind="ram",
                start=index * 1024**3,
                length=length,
                source=Path(f"{name}.qvmconf"),
                line=2,
            )
        )
    return vm


def _task(
    vm: str,
    *,
    missed: int,
    criticality: str | None = None,
) -> TaskStats:
    return TaskStats(
        vm=vm,
        vcpu=0,
        pcpu=0,
        affinity=[0],
        criticality=criticality,
        priority=10,
        period_us=1000,
        exec_us=100,
        deadline_us=500,
        jobs=max(missed, 1),
        on_time=0,
        late=missed,
        unfinished=0,
        missed=missed,
        runtime_us=0,
        max_response_us=600 if missed else 100,
    )


def _simulation(tasks: list[TaskStats]) -> SimulationResult:
    return SimulationResult(horizon_us=1000, workloads=[], tasks=tasks, pcpus=[])


class DiffAuditTests(unittest.TestCase):
    def test_duplicate_finding_counts_are_disjoint(self) -> None:
        before_system = _system(_host())
        after_system = _system(_host())
        before = [
            Finding(
                "QVM022",
                "warning",
                "repeated option is shadowed",
                file="vm.qvmconf",
                line=10,
                vm="vm",
            )
        ]
        after = [
            Finding(
                "QVM022",
                "warning",
                "repeated option is shadowed",
                file="vm.qvmconf",
                line=5,
                vm="vm",
            ),
            Finding(
                "QVM022",
                "warning",
                "repeated option is shadowed",
                file="vm.qvmconf",
                line=10,
                vm="vm",
            ),
        ]
        report = build_diff(before_system, after_system, before, after)
        self.assertEqual([f.line for f in report.new_findings], [5])
        self.assertEqual([f.line for f in report.unchanged_findings], [10])
        self.assertEqual(report.resolved_findings, [])

        reverse = build_diff(after_system, before_system, after, before)
        self.assertEqual([f.line for f in reverse.resolved_findings], [5])
        self.assertEqual([f.line for f in reverse.unchanged_findings], [10])
        self.assertEqual(reverse.new_findings, [])

        duplicate_before = [before[0]]
        duplicate_after = [
            before[0],
            Finding(
                "QVM022",
                "warning",
                "repeated option is shadowed",
                file="vm.qvmconf",
                line=10,
                vm="vm",
            ),
        ]
        dup_report = build_diff(
            before_system, after_system, duplicate_before, duplicate_after
        )
        self.assertEqual(len(dup_report.new_findings), 1)
        self.assertEqual(len(dup_report.unchanged_findings), 1)
        self.assertIsNot(
            dup_report.new_findings[0], dup_report.unchanged_findings[0]
        )

    def test_partial_improvement_uses_semantic_signature(self) -> None:
        before_system = _system(_host())
        after_system = _system(_host())
        before = [
            Finding(
                "QVM008",
                "error",
                "Guest RAM totals 8.0 GiB, but the host budget is 4.0 GiB after reserving 0.0 GiB for the host.",
                file=None,
            )
        ]
        after = [
            Finding(
                "QVM008",
                "error",
                "Guest RAM totals 6.0 GiB, but the host budget is 4.0 GiB after reserving 0.0 GiB for the host.",
                file=None,
            )
        ]
        report = build_diff(before_system, after_system, before, after)
        self.assertEqual(report.new_findings, [])
        self.assertEqual(report.resolved_findings, [])
        self.assertEqual(len(report.unchanged_findings), 1)
        self.assertEqual(diff_exit_code(report), 0)

    def test_exit_code_blocks_deadline_miss_regression_without_criticality(self) -> None:
        host = _host(criticality={})
        before_system = _system(host)
        after_system = _system(host)
        report = build_diff(
            before_system,
            after_system,
            [],
            [],
            before_simulation=_simulation([]),
            after_simulation=_simulation([_task("vm", missed=9)]),
        )
        self.assertEqual(diff_exit_code(report), 2)

        labeled_host = _host(criticality={"vm": "best-effort"})
        best_effort = build_diff(
            _system(labeled_host),
            _system(labeled_host),
            [],
            [],
            before_simulation=_simulation([]),
            after_simulation=_simulation(
                [_task("vm", missed=9, criticality="best-effort")]
            ),
        )
        self.assertEqual(diff_exit_code(best_effort), 0)

        safety = build_diff(
            _system(_host(criticality={"vm": "safety"})),
            _system(_host(criticality={"vm": "safety"})),
            [],
            [],
            before_simulation=_simulation([]),
            after_simulation=_simulation(
                [_task("vm", missed=9, criticality="safety")]
            ),
        )
        self.assertEqual(diff_exit_code(safety), 2)

    def test_markdown_escapes_table_links_and_html(self) -> None:
        host = _host()
        before_system = _system(host, [_vm("evil|vm")])
        after_system = _system(
            host, [_vm("evil|vm", cluster="_cpu-1", priority=20)]
        )
        malicious = Finding(
            "QVM004",
            "error",
            "bad | [click](https://evil.example) <img src=x>\nsecond line `tick`",
            file="vm.qvmconf",
            line=4,
            vm="evil|vm",
        )
        report = build_diff(before_system, after_system, [], [malicious])
        markdown = render_diff_markdown(report)
        self.assertNotIn("<img", markdown)
        self.assertNotIn("](https://evil.example)", markdown)
        self.assertIn("&lt;img", markdown)
        self.assertIn("evil\\|vm", markdown)
        self.assertIn("\\|", markdown)
        # Table rows must still be structurally valid (no raw pipes from data).
        for line in markdown.splitlines():
            if line.startswith("|"):
                unescaped = line.replace("\\|", "")
                self.assertEqual(unescaped.count("|") >= 2, True)
        json.dumps(report.to_dict())

    def test_priority_changes_with_placement_and_aps_deltas(self) -> None:
        before_host = _host(
            aps_partitions={
                "ivi_aps": {"budget_percent": 50},
                "old_aps": {"budget_percent": 10},
            },
            aps_window_us=1000,
        )
        after_host = _host(
            aps_partitions={
                "safety_aps": {"budget_percent": 80},
                "ivi_aps": {"budget_percent": 40},
            },
            aps_window_us=4000,
        )
        before_system = _system(
            before_host,
            [_vm("vm", cluster="_cpu-0", priority=10, partition="ivi_aps")],
        )
        after_system = _system(
            after_host,
            [
                _vm(
                    "vm",
                    cluster="_cpu-1",
                    priority=20,
                    partition="safety_aps",
                )
            ],
        )
        report = build_diff(before_system, after_system, [], [])
        payload = report.to_dict()
        self.assertEqual(len(payload["placement_changes"]), 1)
        self.assertEqual(len(payload["priority_changes"]), 1)
        self.assertTrue(payload["priority_changes"][0]["priority_changed"])
        self.assertEqual(payload["priority_changes"][0]["before_priority"], 10)
        self.assertEqual(payload["priority_changes"][0]["after_priority"], 20)
        aps = payload["aps"]
        self.assertTrue(aps["window_changed"])
        self.assertEqual(aps["before"]["window_us"], 1000)
        self.assertEqual(aps["after"]["window_us"], 4000)
        host_changes = {change["name"] for change in aps["host_partition_changes"]}
        self.assertEqual(host_changes, {"ivi_aps", "old_aps", "safety_aps"})
        self.assertEqual(
            aps["vcpu_partition_changes"],
            [
                {
                    "vm": "vm",
                    "vcpu": 0,
                    "before": "ivi_aps",
                    "after": "safety_aps",
                }
            ],
        )

        text = render_diff_text(report)
        self.assertIn("Priority changes:", text)
        self.assertIn("prio 10 -> 20", text)
        self.assertIn("APS changes:", text)
        self.assertIn("APS window: 1000 us -> 4000 us", text)
        self.assertIn("host partition ivi_aps", text)
        self.assertIn("host partition safety_aps", text)
        self.assertIn("vm/vCPU0: partition ivi_aps -> safety_aps", text)

        markdown = render_diff_markdown(report)
        self.assertIn("### Priority Changes", markdown)
        self.assertIn("### APS Changes", markdown)
        self.assertIn("ivi_aps", markdown)
        self.assertIn("safety_aps", markdown)
        self.assertIn("4000 us", markdown)

    def test_duplicate_vm_memory_is_aggregated(self) -> None:
        before_system = _system(
            _host(),
            [_vm("dup", ram=[1 * 1024**3]), _vm("dup", ram=[2 * 1024**3])],
        )
        after_system = _system(
            _host(),
            [_vm("dup", ram=[2 * 1024**3]), _vm("dup", ram=[3 * 1024**3])],
        )
        report = build_diff(before_system, after_system, [], [])
        payload = report.to_dict()
        rows = {row["vm"]: row for row in payload["memory"]["vms"]}
        self.assertEqual(rows["dup"]["before_bytes"], 3 * 1024**3)
        self.assertEqual(rows["dup"]["after_bytes"], 5 * 1024**3)
        self.assertEqual(rows["dup"]["delta_bytes"], 2 * 1024**3)
        self.assertEqual(
            payload["memory"]["delta_bytes"],
            payload["memory"]["after_bytes"] - payload["memory"]["before_bytes"],
        )
        self.assertEqual(payload["memory"]["before_bytes"], 3 * 1024**3)
        self.assertEqual(payload["memory"]["after_bytes"], 5 * 1024**3)
        self.assertIn("dup: 3.0 GiB -> 5.0 GiB", render_diff_text(report))

    def test_single_file_companion_discovery_helper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "vm.qvmconf"
            config.write_text("system vm\n", encoding="utf-8")
            host = root / "host.json"
            host.write_text("{}", encoding="utf-8")
            workloads = root / "workloads.json"
            workloads.write_text("{}", encoding="utf-8")
            self.assertEqual(discover_companion(config, "host.json"), host)
            self.assertEqual(
                discover_companions(config), (host, workloads)
            )
            self.assertEqual(discover_companion(root, "workloads.json"), workloads)
            self.assertIsNone(discover_companion(config, "missing.json"))


if __name__ == "__main__":
    unittest.main()
