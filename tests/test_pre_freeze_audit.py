"""Regression tests for the final pre-freeze audit fixes (M1-M12 and polish)."""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import sys
import tempfile
import textwrap
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.cli import main  # noqa: E402
from qvm_guard.fixer import write_fixed  # noqa: E402
from qvm_guard.host import Host, load_host, parse_qnx_dump  # noqa: E402
from qvm_guard.model import SporadicParams, build_system  # noqa: E402
from qvm_guard.report import _render_simulation  # noqa: E402
from qvm_guard.rules import lint  # noqa: E402
from qvm_guard.simulation import Workload, simulate  # noqa: E402
from qvm_guard.studio import (  # noqa: E402
    STUDIO_TOKEN_HEADER,
    _STUDIO_HTML,
    _optional_int,
    _read_workspace_files,
    analyze_workspace_payload,
    create_studio_server,
    preview_workspace_fix,
)

HOST_TEXT = json.dumps(
    {
        "host": "pre-freeze-host",
        "arch": "x86_64",
        "pcpus": 2,
        "memory_bytes": 8 * 1024**3,
        "reserve_bytes": 0,
        "clusters": {"_cpu-0": [0], "_cpu-1": [1]},
        "devices": {},
    }
)


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def make_host(root: Path, **overrides) -> Host:
    data = {
        "host": "pre-freeze-host",
        "arch": "x86_64",
        "pcpus": 4,
        "memory_bytes": 16 * 1024**3,
        "reserve_bytes": 0,
        "clusters": {f"_cpu-{index}": [index] for index in range(4)},
        "devices": {},
    }
    data.update(overrides)
    host_path = root / "host.json"
    host_path.write_text(json.dumps(data), encoding="utf-8")
    return load_host(host_path)


def write_configs(root: Path, configs: dict[str, str]) -> list[Path]:
    paths: list[Path] = []
    for rel, content in configs.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(content), encoding="utf-8")
        paths.append(path)
    return paths


def build_lint(root: Path, configs: dict[str, str], **host_overrides):
    make_host(root, **host_overrides)
    (root / "vm" / "images").mkdir(parents=True, exist_ok=True)
    (root / "vm" / "images" / "a.ifs").write_text("", encoding="utf-8")
    paths = write_configs(root, configs)
    host = load_host(root / "host.json")
    system = build_system(sorted(paths), host, root=root)
    return system, lint(system)


class StudioPreFreezeTests(unittest.TestCase):
    def test_optional_int_accepts_integral_float_and_rejects_nonfinite(self) -> None:
        self.assertEqual(_optional_int({"x": 4000.0}, "x", default=1), 4000)
        self.assertEqual(_optional_int({"x": "4000"}, "x", default=1), 4000)
        for bad in (4000.5, float("nan"), float("inf"), float("-inf"), True, "4.5"):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    _optional_int({"x": bad}, "x", default=1)
        with self.assertRaises(ValueError):
            _optional_int({"x": 0}, "x", default=1, minimum=1)

    def test_analyze_http_accepts_integral_float_and_rejects_nan(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            (workspace / "vm.qvmconf").write_text(
                "system vm\nram 0,512M\n", encoding="utf-8"
            )
            server = create_studio_server(workspace, port=0)
            port = server.server_address[1]
            token = server.studio_token
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                def post(value: float) -> tuple[int, dict]:
                    payload = json.dumps(
                        {
                            "configs": {"vm.qvmconf": "system vm\nram 0,512M\n"},
                            "rr_quantum_us": value,
                        }
                    ).encode("utf-8")
                    connection = http.client.HTTPConnection(
                        "127.0.0.1", port, timeout=5
                    )
                    connection.request(
                        "POST",
                        "/api/analyze",
                        body=payload,
                        headers={
                            "Content-Type": "application/json",
                            STUDIO_TOKEN_HEADER: token,
                            "Origin": f"http://127.0.0.1:{port}",
                        },
                    )
                    response = connection.getresponse()
                    data = json.loads(response.read().decode("utf-8"))
                    connection.close()
                    return response.status, data

                status, data = post(4000.0)
                self.assertEqual(status, 200, data)
                self.assertIn("findings", data)

                for bad in (float("nan"), 4000.5):
                    with self.subTest(value=bad):
                        status, data = post(bad)
                        self.assertEqual(status, 400, data)
                        self.assertEqual(data["error"], "rr_quantum_us must be an integer")
                        self.assertNotIn("isfinite", data["error"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)

    def test_studio_python_api_blocks_outside_includes_without_root(self) -> None:
        marker = "OUTSIDE_SECRET_MARKER_42"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            outside = root / "secret.inc"
            outside.write_text(
                f"system victim\nload /{marker}\n", encoding="utf-8"
            )
            configs = {
                "vm.qvmconf": f"system vm\nram 0,512M\n@{outside}\n",
            }
            analysis = analyze_workspace_payload(
                configs=configs, host_text=HOST_TEXT, root=None
            )
            self.assertNotIn(marker, json.dumps(analysis))
            preview = preview_workspace_fix(
                configs=configs, host_text=HOST_TEXT, root=None
            )
            self.assertNotIn(marker, json.dumps(preview))
            self.assertIn("remaining_summary", preview)

    def test_studio_missing_local_include_reports_not_found(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            (workspace / "vm.qvmconf").write_text(
                "system vm\nram 0,512M\n@missing_local.inc\n", encoding="utf-8"
            )
            analysis = analyze_workspace_payload(
                configs={
                    "vm.qvmconf": "system vm\nram 0,512M\n@missing_local.inc\n"
                },
                host_text=HOST_TEXT,
                root=workspace,
            )
            messages = [item["message"] for item in analysis["findings"]]
            self.assertTrue(
                any("include file not found: 'missing_local.inc'" in msg for msg in messages),
                messages,
            )
            self.assertFalse(
                any("outside include root" in msg for msg in messages), messages
            )

    def test_read_workspace_files_skips_stray_directory_named_qvmconf(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            (workspace / "vm.qvmconf").write_text(
                "system vm\nram 0,512M\n", encoding="utf-8"
            )
            (workspace / "stray.qvmconf").mkdir()
            configs, host_text, workloads_text = _read_workspace_files(workspace)
            self.assertEqual(set(configs), {"vm.qvmconf"})
            self.assertIsNone(host_text)
            self.assertIsNone(workloads_text)

    def test_studio_analyze_js_sends_null_for_cleared_aps_input(self) -> None:
        self.assertIn('apsRaw === "" ? null : Number(apsRaw)', _STUDIO_HTML)
        self.assertIn("Number.isFinite(apsWindow) ? apsWindow : null", _STUDIO_HTML)


class FixerCliPreFreezeTests(unittest.TestCase):
    def test_fix_in_place_creates_missing_artifact_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "vm" / "images").mkdir(parents=True)
            (root / "vm" / "images" / "a.ifs").write_text("", encoding="utf-8")
            config = root / "vm.qvmconf"
            config.write_text(
                "system only\nload /vm/images/a.ifs\nram 0x100000,1G\n",
                encoding="utf-8",
            )
            artifacts = root / "artifacts" / "nested"
            code, out, err = run_cli(
                [
                    "fix",
                    str(config),
                    "--in-place",
                    "--out",
                    str(artifacts),
                    "--no-auto",
                    "--root",
                    str(root),
                ]
            )
            self.assertEqual(code, 0, err)
            self.assertNotIn("Traceback", err)
            self.assertIn("Updated 1 config(s) in place", out)
            self.assertEqual(
                config.read_text(encoding="utf-8"),
                "system only\nram 0x100000,1G\nload /vm/images/a.ifs\n",
            )
            diff_path = artifacts / "diff.patch"
            fixes_path = artifacts / "fixes.json"
            self.assertTrue(diff_path.is_file())
            diff_text = diff_path.read_text(encoding="utf-8")
            self.assertIn("+ram 0x100000,1G", diff_text)
            self.assertIn("-ram 0x100000,1G", diff_text)
            fixes = json.loads(fixes_path.read_text(encoding="utf-8"))
            self.assertEqual(fixes["strategy"], "isolate")
            self.assertTrue(fixes["applied"])
            self.assertTrue(
                all(
                    item["severity"] == "info" for item in fixes["remaining"]
                ),
                fixes["remaining"],
            )

    def test_verify_returns_blocked_exit_for_safety_miss_with_valid_dryrun(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "vm.qvmconf"
            config.write_text(
                "system vm\nram 0x100000,1G\ncpu cluster _cpu-0 sched 10\n",
                encoding="utf-8",
            )
            (root / "host.json").write_text(
                json.dumps(
                    {
                        "host": "h",
                        "pcpus": 1,
                        "memory_bytes": 8 * 1024**3,
                        "clusters": {"_cpu-0": [0]},
                        "criticality": {"vm": "safety"},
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
                                    "0": {
                                        "period_us": 1000,
                                        "exec_us": 1500,
                                        "deadline_us": 500,
                                    }
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            log = root / "dryrun.log"
            log.write_text(
                "== qvm dryrun: vm\nExiting: dryrun complete\nPASS: ok\n",
                encoding="utf-8",
            )
            report = root / "verify.html"
            code, out, err = run_cli(
                [
                    "verify",
                    str(config),
                    "--host",
                    str(root / "host.json"),
                    "--workloads",
                    str(root / "workloads.json"),
                    "--qvm-dryrun-log",
                    str(log),
                    "--html",
                    str(report),
                ]
            )
            self.assertEqual(code, 2, err)
            self.assertIn("Per-VM qvm dryrun: PASS (1/1)", out)
            self.assertIn("Safety-critical misses: 1", out)
            self.assertIn("BLOCKED", report.read_text(encoding="utf-8"))

    def test_fix_cli_and_result_respect_inline_suppressions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                pcpus=2,
                clusters={"c0": [0], "c1": [1]},
                criticality={"safe": "safety", "best": "best-effort"},
                aps_partitions={
                    "safety_aps": {"budget_percent": 70},
                    "ivi_aps": {"budget_percent": 30},
                },
            )
            (root / "vm" / "images").mkdir(parents=True)
            (root / "vm" / "images" / "a.ifs").write_text("", encoding="utf-8")
            paths = write_configs(
                root,
                {
                    "s.qvmconf": (
                        "system safe\nram 0x100000,1G\nload /vm/images/a.ifs\n"
                        "cpu cluster c0 sched 20 partition safety_aps\n"
                    ),
                    "b.qvmconf": (
                        "system best\nram 0x100000,1G\nload /vm/images/a.ifs\n"
                        "cpu cluster c0 sched 10 partition ivi_aps "
                        "# qvm-guard: ignore QVM004 -- accepted\n"
                    ),
                },
            )
            system = build_system(sorted(paths), host, root=root)
            result = write_fixed(system, root / "fixed-api")
            self.assertEqual(result.applied, [])
            self.assertEqual(result.remaining, [])

            code, out, err = run_cli(
                ["lint", str(root), "--root", str(root)]
            )
            self.assertEqual(code, 0, err)
            self.assertIn("Suppressed: 1", out)

            code, out, err = run_cli(
                [
                    "fix",
                    str(root),
                    "--out",
                    str(root / "fixed-cli"),
                    "--root",
                    str(root),
                ]
            )
            self.assertEqual(code, 0, err)
            self.assertIn("No automatic fixes were applied.", out)
            self.assertIn("0 critical, 0 error, 0 warning", out)

    def test_fixer_include_does_not_overwrite_root_on_basename_collision(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                pcpus=2,
                clusters={"c0": [0], "c1": [1]},
            )
            (root / "vm" / "images").mkdir(parents=True)
            (root / "vm" / "images" / "a.ifs").write_text("", encoding="utf-8")
            write_configs(
                root,
                {
                    "01-safety.qvmconf": (
                        "system safety-vm\nram 0x100000,1G\n"
                        "load /vm/images/a.ifs\n@safety-vm.qvmconf\n"
                    ),
                    "safety-vm.qvmconf": "cpu cluster c0 sched 20\n",
                },
            )
            system = build_system([root / "01-safety.qvmconf"], host, root=root)
            result = write_fixed(system, root / "out")
            self.assertEqual(result.remaining, [])
            root_text = (root / "out" / "safety-vm.qvmconf").read_text(
                encoding="utf-8"
            )
            include_text = (root / "out" / "safety-vm-2.qvmconf").read_text(
                encoding="utf-8"
            )
            self.assertTrue(root_text.startswith("system safety-vm\n"))
            self.assertIn("@safety-vm-2.qvmconf", root_text)
            self.assertEqual(include_text, "cpu cluster c0 sched 20\n")
            fixed = build_system(
                [root / "out" / "safety-vm.qvmconf"], host, root=root / "out"
            )
            self.assertEqual(fixed.vms[0].name, "safety-vm")
            self.assertEqual(fixed.vms[0].vcpus[0].clusters, ["c0"])
            self.assertEqual(fixed.vms[0].vcpus[0].priority, 20)


class RulesHostPreFreezeTests(unittest.TestCase):
    def test_host_parse_aps_rows_with_dashes_and_percent(self) -> None:
        host = parse_qnx_dump(
            textwrap.dedent(
                """
                QNX pre-freeze-target
                Processor0: X86_64
                aps show
                System 50% -- 0ms
                safety 30% 10% 5ms
                idle 20% --
                """
            )
        )
        self.assertEqual(host.aps_partitions["System"]["budget_percent"], 50.0)
        self.assertEqual(host.aps_partitions["safety"]["budget_percent"], 30.0)
        self.assertEqual(host.aps_partitions["idle"]["budget_percent"], 20.0)

    def test_malformed_pass_intr_emits_qvm027_not_false_qvm010(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            _, findings = build_lint(
                Path(temporary),
                {
                    "vm.qvmconf": (
                        "system vm\nram 0,1G\nload /vm/images/a.ifs\ncpu\n"
                        "pass\n"
                        "    intr myioapic:57=57\n"
                        "    intr myioapic:58=bogus\n"
                    )
                },
            )
            rule_ids = {finding.rule_id for finding in findings}
            self.assertIn("QVM027", rule_ids)
            self.assertNotIn("QVM010", rule_ids)

    def test_qvm011_separates_io_and_memory_address_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            _, findings = build_lint(
                Path(temporary),
                {
                    "vm.qvmconf": (
                        "system vm\nram 0x100000,1G\nload /vm/images/a.ifs\ncpu\n"
                        "vdev ser8250\n    loc io:0x3f8,8\n"
                        "vdev virtio-blk\n    loc mem:0x3f8,8\n"
                    )
                },
            )
            self.assertFalse(any(f.rule_id == "QVM011" for f in findings))

        with tempfile.TemporaryDirectory() as temporary:
            _, findings = build_lint(
                Path(temporary),
                {
                    "vm.qvmconf": (
                        "system vm\nram 0x100000,1G\nload /vm/images/a.ifs\ncpu\n"
                        "vdev ser8250\n    loc io:0x3f8,8\n"
                        "vdev virtio-blk\n    loc io:0x3f8,8\n"
                    )
                },
            )
            self.assertTrue(any(f.rule_id == "QVM011" for f in findings))

    def test_qvm029_explicit_mem_prefix_is_not_exempt_as_io_port(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            _, findings = build_lint(
                Path(temporary),
                {
                    "vm.qvmconf": (
                        "system vm\nram 0,1G\nload /vm/images/a.ifs\ncpu\n"
                        "vdev ser8250\n    loc mem:0x8000,8\n"
                    )
                },
            )
            self.assertTrue(any(f.rule_id == "QVM029" for f in findings))

        with tempfile.TemporaryDirectory() as temporary:
            _, findings = build_lint(
                Path(temporary),
                {
                    "vm.qvmconf": (
                        "system vm\nram 0,1G\nload /vm/images/a.ifs\ncpu\n"
                        "vdev ser8250\n    loc 0x8000,8\n"
                    )
                },
            )
            self.assertFalse(any(f.rule_id == "QVM029" for f in findings))


class SchedulerPreFreezeTests(unittest.TestCase):
    def _system(self, **host_kwargs):
        host = Host(
            name="scheduler-pre-freeze",
            pcpus=host_kwargs.pop("pcpus", 1),
            memory_bytes=8 * 1024**3,
            **host_kwargs,
        )
        return SimpleNamespace(host=host)

    def test_wcrt_none_for_mixed_equal_priority_and_equal_rr_overhead(self) -> None:
        system = self._system(pcpus=1)
        mixed = simulate(
            system,
            [
                Workload("rr", 0, 1000, 100, 1000, 10, [0], "r"),
                Workload("fifo", 0, 1000, 100, 1000, 10, [0], "f"),
            ],
            100,
        )
        self.assertEqual([task.wcrt_us for task in mixed.tasks], [None, None])

        rr_overhead = simulate(
            system,
            [
                Workload("r1", 0, 1000, 100, 1000, 10, [0], "r"),
                Workload("r2", 0, 1000, 100, 1000, 10, [0], "r"),
            ],
            100,
            switch_overhead_us=10,
        )
        self.assertEqual([task.wcrt_us for task in rr_overhead.tasks], [None, None])

    def test_aps_idle_pcpu_rescue_event_prevents_false_safety_miss(self) -> None:
        system = self._system(
            pcpus=2,
            clusters={"c0": [0], "c1": [1]},
            aps_partitions={
                "safety_aps": {"budget_percent": 50},
                "ivi_aps": {"budget_percent": 10},
            },
            aps_window_us=50,
        )
        workloads = [
            Workload(
                "t0", 0, 500, 150, 500, 20, [0, 1], "f", "safety", "safety_aps"
            ),
            Workload(
                "t1", 0, 200, 60, 200, 30, [1], "f", "safety", "safety_aps"
            ),
            Workload(
                "t2", 0, 1000, 20, 150, 10, [0], "r", "safety", "safety_aps"
            ),
        ]
        result = simulate(system, workloads, 300)
        self.assertEqual(result.safety_missed, 0)
        self.assertEqual(result.total_missed, 0)
        t2 = next(task for task in result.tasks if task.vm == "t2")
        self.assertEqual(t2.max_response_us, 105)
        pcpu0 = next(entry for entry in result.pcpus if entry.pcpu == 0)
        pcpu1 = next(entry for entry in result.pcpus if entry.pcpu == 1)
        self.assertIn((85, 105, "t2"), [(s.start, s.end, s.vm) for s in pcpu0.segments])
        self.assertIn((85, 130, "t0"), [(s.start, s.end, s.vm) for s in pcpu1.segments])

    def test_report_renders_n_a_for_healthy_unbounded_wcrt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "vm.qvmconf"
            path.write_text(
                "system vm\nram 0x100000,1G\ncpu cluster _cpu-0 sched 10\n",
                encoding="utf-8",
            )
            host = make_host(
                root,
                pcpus=2,
                clusters={"_cpu-0": [0], "_cpu-1": [1]},
            )
            system = build_system([path], host, root=root)
            healthy = simulate(
                system,
                [Workload("vm", 0, 1000, 100, 500, 10, [0, 1], "f")],
                1000,
            )
            self.assertIsNone(healthy.tasks[0].wcrt_us)
            self.assertEqual(healthy.tasks[0].missed, 0)
            html = _render_simulation(system, healthy)
            self.assertIn("<td>n/a</td>", html)
            self.assertNotIn("<td>unschedulable</td>", html)

            missed = simulate(
                system,
                [Workload("vm", 0, 1000, 1500, 500, 10, [0, 1], "f")],
                1000,
            )
            self.assertIsNone(missed.tasks[0].wcrt_us)
            self.assertGreater(missed.tasks[0].missed, 0)
            self.assertIn("<td>unschedulable</td>", _render_simulation(system, missed))

    def test_rr_quantum_lookahead_ignores_disjoint_pcpu_peers(self) -> None:
        system = self._system(
            pcpus=2,
            clusters={"c0": [0], "c1": [1]},
        )
        result = simulate(
            system,
            [
                Workload("a", 0, 5_000_000, 1_100_000, 5_000_000, 10, [0], "r"),
                Workload("b", 0, 5_000_000, 1_100_000, 5_000_000, 10, [1], "r"),
            ],
            1_100_000,
            rr_quantum_us=1,
        )
        self.assertEqual(result.total_missed, 0)
        runtimes = {task.vm: task.runtime_us for task in result.tasks}
        self.assertEqual(runtimes, {"a": 1_100_000, "b": 1_100_000})

    def test_simulate_rejects_invalid_sporadic_parameters(self) -> None:
        system = self._system(pcpus=1)
        workload = Workload("s", 0, 1000, 10, 1000, 10, [0], "s")
        invalid = [
            SporadicParams(5.0, 2, 1000, 10),
            SporadicParams(5, -1, 1000, 10),
            SporadicParams(5, 2, 0, 10),
            SporadicParams(5, 2, 1000, -1),
        ]
        for params in invalid:
            with self.subTest(params=params):
                workload.sporadic = params
                with self.assertRaises(ValueError):
                    simulate(system, [workload], 100)

        workload.sporadic = SporadicParams(5, 2, 1000, 10)
        result = simulate(system, [workload], 100)
        self.assertEqual(result.total_missed, 0)


class RepoSurfacePreFreezeTests(unittest.TestCase):
    def test_interactive_dryrun_aps_preset_and_gitignore_fixed(self) -> None:
        page = (REPO_ROOT / "docs" / "interactive.html").read_text(encoding="utf-8")
        self.assertIn(
            '{ vm: "cluster-vm", vcpu: 0, partition: "safety_aps" }', page
        )
        gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8")
        self.assertIn("fixed/", gitignore.splitlines())

    def test_host_from_qnx_reserve_exceeding_memory_is_rejected_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dump = root / "dump.txt"
            dump.write_text(
                "QNX target\nProcessor0: x86_64\nFreeMem: 1M/64M\n",
                encoding="utf-8",
            )
            valid_out = root / "valid.json"
            code, _, err = run_cli(
                [
                    "host",
                    "--out",
                    str(valid_out),
                    "--from-qnx",
                    str(dump),
                    "--reserve-mib",
                    "16",
                ]
            )
            self.assertEqual(code, 0, err)
            self.assertEqual(
                json.loads(valid_out.read_text(encoding="utf-8"))["reserve_bytes"],
                16 * 1024**2,
            )

            bad_out = root / "bad.json"
            code, _, err = run_cli(
                [
                    "host",
                    "--out",
                    str(bad_out),
                    "--from-qnx",
                    str(dump),
                    "--reserve-mib",
                    "1024",
                ]
            )
            self.assertEqual(code, 2)
            self.assertNotIn("Traceback", err)
            self.assertIn("host reserve", err)
            self.assertFalse(bad_out.exists())


if __name__ == "__main__":
    unittest.main()
