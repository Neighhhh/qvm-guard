from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.cli import _dryrun_coverage, main  # noqa: E402
from qvm_guard.dryrun import DryrunEntry, DryrunLog  # noqa: E402
from qvm_guard.host import Host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.report import (  # noqa: E402
    _render_devices,
    _render_verdict_banner,
    render_memory_maps_html,
    render_topology_graph_svg,
    report_exit_code,
)
from qvm_guard.rules import lint  # noqa: E402

EXAMPLES = REPO_ROOT / "examples" / "mixed-criticality"


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def simple_host(**overrides) -> Host:
    base = dict(
        name="audit-host",
        pcpus=2,
        memory_bytes=8 * 1024**3,
        reserve_bytes=0,
        arch="x86_64",
        clusters={"_cpu-0": [0], "_cpu-1": [1]},
        devices={"/dev/hd1": {"type": "block"}, "/dev/hd2": {"type": "block"}},
        criticality={},
    )
    base.update(overrides)
    return Host(**base)


class VerdictAndReportTests(unittest.TestCase):
    def test_report_exit_code_matches_blocked_banner(self) -> None:
        critical = SimpleNamespace(
            rule_id="QVM004", severity="critical", message="x", file=None, line=None, vm=None, fix=None
        )
        self.assertEqual(report_exit_code([critical]), 2)

        no_crit = SimpleNamespace(
            tasks=[SimpleNamespace(criticality=None)],
            safety_missed=0,
            total_missed=3,
            horizon_us=1000,
            aps_active=False,
            sporadic_active=False,
            switch_overhead_us=0,
            hyperperiod_us=0,
            covers_hyperperiod=True,
        )
        self.assertEqual(report_exit_code([], no_crit), 2)
        banner = _render_verdict_banner([], no_crit, [])
        self.assertIn("BLOCKED", banner)
        self.assertIn("no criticality map", banner)
        self.assertNotIn("best-effort deadline", banner)

        best_effort = SimpleNamespace(
            tasks=[SimpleNamespace(criticality="safety"), SimpleNamespace(criticality="best-effort")],
            safety_missed=0,
            total_missed=2,
            horizon_us=1000,
            aps_active=False,
            sporadic_active=False,
            switch_overhead_us=0,
            hyperperiod_us=0,
            covers_hyperperiod=True,
        )
        self.assertEqual(report_exit_code([], best_effort), 1)
        self.assertIn("PASS WITH WARNINGS", _render_verdict_banner([], best_effort, []))
        self.assertIn("best-effort deadline misses", _render_verdict_banner([], best_effort, []))

        failed_dryrun = DryrunLog(entries=[DryrunEntry(name="vm", status="fail")])
        self.assertEqual(report_exit_code([], None, failed_dryrun), 2)
        self.assertIn("BLOCKED", _render_verdict_banner([], None, [], failed_dryrun))

    def test_report_cli_exits_blocked_for_safety_or_unclassified_miss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "vm.qvmconf").write_text(
                "system vm\nram 0,1G\ncpu cluster _cpu-0 sched 10\n", encoding="utf-8"
            )
            (root / "host.json").write_text(
                json.dumps(
                    {
                        "host": "h",
                        "pcpus": 1,
                        "memory_bytes": 8 * 1024**3,
                        "clusters": {"_cpu-0": [0]},
                    }
                ),
                encoding="utf-8",
            )
            (root / "workloads.json").write_text(
                json.dumps(
                    {
                        "horizon_us": 1000,
                        "vms": {
                            "vm": {
                                "vcpus": {
                                    "0": {"period_us": 1000, "exec_us": 1500, "deadline_us": 500}
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            report = root / "report.html"
            code, out, err = run_cli(
                ["report", str(root), "--host", str(root / "host.json"), "--workloads", str(root / "workloads.json"), "--html", str(report)]
            )
            self.assertEqual(code, 2, err)
            html = report.read_text(encoding="utf-8")
            self.assertIn("BLOCKED", html)
            self.assertIn("no criticality map", html)
            self.assertNotIn("best-effort deadline", html)

            report2 = root / "report2.html"
            log = root / "dryrun.log"
            log.write_text("== qvm dryrun: vm\nFAIL: qvm exited 1 for vm\nqvm dryrun exit: 1\n", encoding="utf-8")
            code, _, _ = run_cli(
                ["report", str(root), "--host", str(root / "host.json"), "--qvm-dryrun-log", str(log), "--html", str(report2)]
            )
            self.assertEqual(code, 2)
            html2 = report2.read_text(encoding="utf-8")
            self.assertIn("BLOCKED", html2)
            self.assertIn("qvm dryrun", html2)

    def test_memory_map_ignores_legacy_8259_io_port(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "vm.qvmconf"
            path.write_text(
                "system vm\nram 0x100000,1G\ncpu\nvdev 8259\n    loc 0x20\n",
                encoding="utf-8",
            )
            system = build_system([path], simple_host())
            html = render_memory_maps_html(system, lint(system))
            self.assertIn("disjoint map", html)
            self.assertNotIn("address overlap", html)
            self.assertNotIn("vdev:8259", html)

    def test_devices_read_only_sharing_is_not_warning_and_shmem_topology_not_red(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for idx, name in enumerate(("a", "b")):
                (root / f"{name}.qvmconf").write_text(
                    textwrap.dedent(
                        f"""
                        system {name}-vm
                        ram 0x100000,1G
                        cpu cluster _cpu-{idx} sched 10
                        vdev virtio-blk
                            hostdev </dev/hd1
                            name disk
                        vdev shmem
                            create SHM,0x1000
                        """
                    ),
                    encoding="utf-8",
                )
            system = build_system(sorted(root.glob("*.qvmconf")), simple_host())
            self.assertIn(
                "shared read-only",
                _render_devices(system),
            )
            self.assertNotIn("shared file (writable)", _render_devices(system))
            topo = render_topology_graph_svg(system, lint(system))
            self.assertIn("shmem:SHM", topo)
            self.assertNotIn('stroke="#f85149"', topo)


class CliAuditTests(unittest.TestCase):
    def test_load_paths_deduplicates_relative_and_absolute_paths(self) -> None:
        cfg = EXAMPLES / "safety.qvmconf"
        relative = cfg.relative_to(Path.cwd()) if cfg.is_relative_to(Path.cwd()) else cfg
        code, out, _ = run_cli(
            [
                "lint",
                str(EXAMPLES),
                str(cfg),
                str(cfg.resolve()),
                "--format",
                "json",
            ]
        )
        payload = json.loads(out)
        self.assertEqual(len(payload["vms"]), 3)
        self.assertEqual(code, 2)

    def test_negative_horizon_is_rejected_without_traceback(self) -> None:
        code, _, err = run_cli(
            [
                "simulate",
                str(EXAMPLES),
                "--horizon-us",
                "-100",
                "--format",
                "json",
            ]
        )
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", err)
        self.assertIn("qvm-guard: error:", err)

    def test_malformed_host_json_is_clean_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "vm.qvmconf"
            cfg.write_text("system vm\nram 0,1G\ncpu\n", encoding="utf-8")
            host = root / "host.json"
            host.write_text("[]", encoding="utf-8")
            code, _, err = run_cli(["lint", str(cfg), "--host", str(host)])
            self.assertEqual(code, 2)
            self.assertNotIn("Traceback", err)
            self.assertIn("qvm-guard: error:", err)

    def test_host_name_and_reserve_flags_apply_to_synthetic_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "sub" / "host.json"
            code, _, err = run_cli(
                [
                    "host",
                    "--out",
                    str(output),
                    "--name",
                    "my-target",
                    "--reserve-mib",
                    "256",
                ]
            )
            self.assertEqual(code, 0, err)
            payload = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(payload["host"], "my-target")
            self.assertEqual(payload["reserve_bytes"], 256 * 1024**2)

            code, _, err = run_cli(["host", "--out", str(output), "--reserve-mib", "-1"])
            self.assertEqual(code, 2)
            self.assertNotIn("Traceback", err)

    def test_watch_once_validates_interval_and_supports_sim_flags(self) -> None:
        code, _, err = run_cli(["watch", str(EXAMPLES), "--once", "--interval", "inf"])
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", err)

        code, out, err = run_cli(
            ["watch", str(EXAMPLES), "--once", "--horizon-us", "2000", "--switch-overhead-us", "0"]
        )
        self.assertEqual(code, 0, err)
        self.assertIn("[watch]", out)
        self.assertIn("QVM004", out)

    def test_verify_checks_dryrun_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "alpha.qvmconf"
            cfg.write_text("system alpha-vm\nram 0,1G\ncpu cluster _cpu-0 sched 10\n", encoding="utf-8")
            host = root / "host.json"
            host.write_text(
                json.dumps(
                    {
                        "host": "h",
                        "pcpus": 1,
                        "memory_bytes": 8 * 1024**3,
                        "clusters": {"_cpu-0": [0]},
                    }
                ),
                encoding="utf-8",
            )
            good = root / "good.log"
            good.write_text(
                "== qvm dryrun: alpha\nExiting: dryrun complete\nPASS: ok\n",
                encoding="utf-8",
            )
            code, out, err = run_cli(
                [
                    "verify",
                    str(cfg),
                    "--host",
                    str(host),
                    "--qvm-dryrun-log",
                    str(good),
                ]
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("dryrun coverage", out)

            bad = root / "bad.log"
            bad.write_text(
                "== qvm dryrun: beta\nExiting: dryrun complete\nPASS: ok\n",
                encoding="utf-8",
            )
            code, out, _ = run_cli(
                [
                    "verify",
                    str(cfg),
                    "--host",
                    str(host),
                    "--qvm-dryrun-log",
                    str(bad),
                ]
            )
            self.assertEqual(code, 2)
            self.assertIn("dryrun coverage: 0/1 VMs", out)

    def test_dryrun_coverage_unit(self) -> None:
        system = SimpleNamespace(vms=[SimpleNamespace(name="safety-vm", source="safety.qvmconf")])
        covered, uncovered = _dryrun_coverage(
            system, DryrunLog(entries=[DryrunEntry(name="safety.dryrun.qvmconf", status="pass")])
        )
        self.assertEqual((covered, uncovered), (1, []))


if __name__ == "__main__":
    unittest.main()
