from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.cli import main  # noqa: E402
from qvm_guard.fixer import write_fixed  # noqa: E402
from qvm_guard.host import Host, parse_qnx_dump  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.report import render_html, render_memory_maps_html, render_topology_graph_svg  # noqa: E402
from qvm_guard.rules import lint  # noqa: E402
from qvm_guard.scaffold import BOARD_PROFILES, scaffold_project  # noqa: E402
from qvm_guard.simulation import Workload, load_workloads, simulate  # noqa: E402
from qvm_guard.studio import analyze_workspace_payload, preview_workspace_fix  # noqa: E402

MIXED = REPO_ROOT / "examples" / "mixed-criticality"


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class AdvancedRealtimeEngineTests(unittest.TestCase):
    def test_aps_sliding_window_protects_safety_and_borrows_free_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "safety.qvmconf").write_text(
                "system safety-vm\nram 0,1G\ncpu cluster _cpu-0 sched 10 r partition safety_aps\n",
                encoding="utf-8",
            )
            (root / "ivi.qvmconf").write_text(
                "system ivi-vm\nram 0,1G\n"
                "cpu cluster _cpu-0 sched 12 r partition ivi_aps\n"
                "cpu cluster _cpu-0 sched 11 r partition ivi_aps\n",
                encoding="utf-8",
            )
            host = Host(
                name="aps-host",
                pcpus=2,
                memory_bytes=8 * 1024**3,
                arch="x86_64",
                clusters={"_cpu-0": [0], "_cpu-1": [1]},
                criticality={"safety-vm": "safety", "ivi-vm": "best-effort"},
                aps_partitions={
                    "safety_aps": {"budget_percent": 70},
                    "ivi_aps": {"budget_percent": 30},
                },
                aps_window_us=1000,
            )
            system = build_system(sorted(root.glob("*.qvmconf")), host)
            workloads = [
                Workload("safety-vm", 0, 1000, 200, 500, 10, [0], "r", "safety", "safety_aps"),
                Workload("ivi-vm", 0, 1000, 350, 1000, 12, [0], "r", "best-effort", "ivi_aps"),
                Workload("ivi-vm", 1, 1000, 350, 1000, 11, [0], "r", "best-effort", "ivi_aps"),
            ]
            result = simulate(system, workloads, 10000)
            self.assertTrue(result.aps_active)
            # Even though IVI has priorities 12/11 > safety 10, 30% APS budget caps
            # IVI at 300us, lets safety run 300..500us on time, then IVI borrows 500..900us!
            self.assertEqual(result.safety_missed, 0)
            self.assertEqual(result.total_missed, 0)
            safety_task = next(t for t in result.tasks if t.vm == "safety-vm")
            self.assertEqual(safety_task.max_response_us, 500)
            self.assertEqual(safety_task.slack_us, 0)

    def test_sporadic_server_drops_priority_when_budget_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "safety.qvmconf").write_text(
                "system safety-vm\nram 0,1G\ncpu cluster _cpu-0 sched 10 r\n",
                encoding="utf-8",
            )
            (root / "burst.qvmconf").write_text(
                "system burst-vm\nram 0,1G\ncpu cluster _cpu-0 sched 15,5,4,1000,150 s\n",
                encoding="utf-8",
            )
            host = Host(
                name="sporadic-host",
                pcpus=1,
                memory_bytes=4 * 1024**3,
                clusters={"_cpu-0": [0]},
                criticality={"safety-vm": "safety", "burst-vm": "best-effort"},
            )
            system = build_system(sorted(root.glob("*.qvmconf")), host)
            burst_vm = next(vm for vm in system.vms if vm.name == "burst-vm")
            self.assertIsNotNone(burst_vm.vcpus[0].sporadic)
            self.assertEqual(burst_vm.vcpus[0].sporadic.low_priority, 5)
            self.assertEqual(burst_vm.vcpus[0].sporadic.initial_budget_us, 150)

            workloads = [
                Workload("safety-vm", 0, 1000, 200, 500, 10, [0], "r", "safety"),
                Workload(
                    "burst-vm",
                    0,
                    1000,
                    600,
                    1000,
                    15,
                    [0],
                    "s",
                    "best-effort",
                    sporadic=burst_vm.vcpus[0].sporadic,
                ),
            ]
            result = simulate(system, workloads, 5000)
            self.assertTrue(result.sporadic_active)
            # Burst runs 150us at prio 15, drops to prio 5, safety runs 150..350us <= 500us!
            self.assertEqual(result.safety_missed, 0)
            safety_task = next(t for t in result.tasks if t.vm == "safety-vm")
            self.assertEqual(safety_task.max_response_us, 350)
            self.assertEqual(safety_task.slack_us, 150)

    def test_analytical_wcrt_hyperperiod_deadline_events_and_switch_overhead(self) -> None:
        from qvm_guard.host import load_host

        host = load_host(MIXED / "host.json")
        system = build_system(sorted(MIXED.glob("*.qvmconf")), host, root=MIXED)
        workloads, horizon = load_workloads(MIXED / "workloads.json", system)
        res = simulate(system, workloads, horizon)
        self.assertEqual(res.hyperperiod_us, 1000)
        self.assertTrue(res.covers_hyperperiod)
        safety0 = next(t for t in res.tasks if t.vm == "safety-vm" and t.vcpu == 0)
        self.assertEqual(safety0.wcrt_us, 900)
        self.assertEqual(safety0.slack_us, -400)
        self.assertTrue(any(ev.missed and ev.vm == "safety-vm" for ev in res.deadline_events))

        res_sw = simulate(system, workloads, 2000, switch_overhead_us=5)
        self.assertEqual(res_sw.switch_overhead_us, 5)
        pcpu0 = next(p for p in res_sw.pcpus if p.pcpu == 0)
        self.assertTrue(any(seg.vm == "__switch__" for seg in pcpu0.segments))


class QnxDumpAndVisualTests(unittest.TestCase):
    def test_qnx_dump_extracts_aps_and_devices(self) -> None:
        dump = textwrap.dedent(
            """
            QNX cockpit-soc 8.0.0 x86pc x86_64
            CPU:X86_64 Release:8.0.0 FreeMem:7800MB/8192MB
            Processor1: 686 AMD 2400MHz
            Processor2: 686 AMD 2400MHz
            APS window size: 100 ms
            safety_aps  60%   0ms
            ivi_aps     40%   0ms
            /dev/hd0t178
            /dev/ser1
            /dev/vdevpeers/vp0
            """
        )
        host = parse_qnx_dump(dump)
        self.assertEqual(host.aps_window_us, 100_000)
        self.assertEqual(host.aps_partitions["safety_aps"]["budget_percent"], 60.0)
        self.assertEqual(host.aps_partitions["ivi_aps"]["budget_percent"], 40.0)
        self.assertEqual(host.devices["/dev/hd0t178"]["type"], "block")
        self.assertEqual(host.devices["/dev/ser1"]["type"], "serial")
        self.assertEqual(host.devices["/dev/vdevpeers/vp0"]["type"], "peer")

    def test_html_visualizations_render_topology_memory_maps_and_deadline_markers(self) -> None:
        from qvm_guard.host import load_host

        host = load_host(MIXED / "host.json")
        system = build_system(sorted(MIXED.glob("*.qvmconf")), host, root=MIXED)
        findings = lint(system)
        workloads, horizon = load_workloads(MIXED / "workloads.json", system)
        sim = simulate(system, workloads, horizon)

        topo = render_topology_graph_svg(system, findings)
        self.assertIn("GUEST VMS", topo)
        self.assertIn("HOST RESOURCES", topo)
        self.assertIn("/dev/hd1t178", topo)

        maps = render_memory_maps_html(system, findings)
        self.assertIn("x86 LAPIC", maps)
        self.assertIn("disjoint map", maps)

        html = render_html(system, findings, sim)
        self.assertIn("MISSED DEADLINE:", html)
        self.assertIn("WCRT (RTA)", html)
        self.assertIn("-400 us", html)


class SmartFixerScaffoldStudioTests(unittest.TestCase):
    def test_fixer_strategies_and_ordering_lapic_repairs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            broken = root / "broken.qvmconf"
            broken.write_text(
                textwrap.dedent(
                    """
                    # ordering + x86 APIC hole bugs
                    load /vm/images/guest.ifs
                    ram 0x80000000,2G
                    system broken-vm
                    cpu cluster _cpu-0 sched 10
                    vdev ioapic
                        loc 0xf8000000
                        intr apic
                    """
                ).lstrip(),
                encoding="utf-8",
            )
            host = Host(
                name="x86",
                pcpus=2,
                memory_bytes=8 * 1024**3,
                arch="x86_64",
                clusters={"_cpu-0": [0], "_cpu-1": [1]},
            )
            system = build_system([broken], host)
            before_ids = {f.rule_id for f in lint(system)}
            self.assertTrue({"QVM001", "QVM002", "QVM029"}.issubset(before_ids))

            res = write_fixed(system, None, strategy="isolate", dry_run=True)
            after_ids = {f.rule_id for f in res.remaining}
            self.assertNotIn("QVM001", after_ids)
            self.assertNotIn("QVM002", after_ids)
            self.assertNotIn("QVM029", after_ids)
            self.assertIn("ram 0x80000000,1G", res.diff_text)
            self.assertIn("ram 0x100000000,1G", res.diff_text)

        code, out, _ = run_cli(["fix", str(MIXED), "--strategy", "aps", "--dry-run"])
        self.assertEqual(code, 2)  # QVM004 still critical when only APS partitions are added
        self.assertIn("partition safety_aps", out)
        self.assertIn("partition ivi_aps", out)

    def test_init_scaffolds_all_boards_cleanly(self) -> None:
        for board in BOARD_PROFILES:
            with tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / board
                written = scaffold_project(target, board=board)
                self.assertTrue(any(p.name == "host.json" for p in written))
                self.assertTrue(any(p.name == "qvm-guard.yml" for p in written))

                lint_code, lint_out, _ = run_cli(["lint", str(target), "--root", str(target)])
                self.assertEqual(lint_code, 0, f"{board} lint failed:\n{lint_out}")

                sim_code, sim_out, _ = run_cli(["simulate", str(target)])
                self.assertEqual(sim_code, 0, f"{board} simulate failed:\n{sim_out}")
                self.assertIn("No deadline misses", sim_out)

    def test_studio_api_watch_once_and_action_yml(self) -> None:
        configs = {p.name: p.read_text(encoding="utf-8") for p in sorted(MIXED.glob("*.qvmconf"))}
        host_text = (MIXED / "host.json").read_text(encoding="utf-8")
        wl_text = (MIXED / "workloads.json").read_text(encoding="utf-8")

        analysis = analyze_workspace_payload(
            configs=configs, host_text=host_text, workloads_text=wl_text, root=MIXED
        )
        self.assertEqual(analysis["summary"]["critical"], 1)
        self.assertEqual(analysis["simulation"]["summary"]["safety_missed"], 10)
        self.assertIn("GUEST VMS", analysis["html"]["topology_graph"])
        self.assertIn("QVM004", analysis["rules"])

        preview = preview_workspace_fix(
            configs=configs, host_text=host_text, strategy="isolate", root=MIXED
        )
        self.assertEqual(preview["remaining_summary"]["critical"], 0)
        self.assertEqual(preview["remaining_summary"]["error"], 0)
        self.assertTrue(preview["diff"].strip())

        aps_preview = preview_workspace_fix(
            configs=configs, host_text=host_text, strategy="aps", root=MIXED
        )
        aps_analysis = analyze_workspace_payload(
            configs=aps_preview["configs"], host_text=host_text, workloads_text=wl_text, root=MIXED
        )
        self.assertEqual(aps_analysis["simulation"]["summary"]["safety_missed"], 0)
        self.assertEqual(aps_analysis["simulation"]["summary"]["missed"], 0)

        code, watch_out, _ = run_cli(["watch", str(MIXED), "--once"])
        self.assertEqual(code, 0)
        self.assertIn("[watch]", watch_out)
        self.assertIn("QVM004", watch_out)

        action_text = (REPO_ROOT / "action.yml").read_text(encoding="utf-8")
        self.assertIn("using: \"composite\"", action_text)
        self.assertIn("qvm-guard.sarif", action_text)

    def test_diff_markdown_output(self) -> None:
        fixed = REPO_ROOT / "examples" / "mixed-criticality-fixed"
        code, out, err = run_cli(["diff", str(MIXED), str(fixed), "--format", "markdown"])
        self.assertEqual(code, 0, err)
        self.assertIn("## QVM Guard Diff — **PASS**", out)
        self.assertIn("| Safety-critical misses | 10 | 0 | -10 |", out)
        self.assertIn("### Resolved Findings", out)
        self.assertIn("### pCPU Placement Changes", out)
        self.assertIn("`infotainment-vm/vCPU0`", out)


if __name__ == "__main__":
    unittest.main()
