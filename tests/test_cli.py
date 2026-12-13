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

EXAMPLES = REPO_ROOT / "examples" / "mixed-criticality"


class CliTests(unittest.TestCase):
    def test_lint_json_exit_code(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(
                [
                    "lint",
                    str(EXAMPLES),
                    "--host",
                    str(EXAMPLES / "host.json"),
                    "--root",
                    str(EXAMPLES),
                    "--format",
                    "json",
                ]
            )

        self.assertEqual(code, 2)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["tool"], "qvm-guard")
        self.assertEqual(payload["summary"]["critical"], 1)
        self.assertTrue(payload["findings"])

    def test_lint_sarif(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(
                [
                    "lint",
                    str(EXAMPLES),
                    "--host",
                    str(EXAMPLES / "host.json"),
                    "--root",
                    str(EXAMPLES),
                    "--format",
                    "sarif",
                ]
            )

        self.assertEqual(code, 2)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["version"], "2.1.0")
        results = payload["runs"][0]["results"]
        self.assertTrue(any(result["ruleId"] == "QVM004" for result in results))
        self.assertTrue(all("physicalLocation" in result["locations"][0] for result in results))

    def test_simulate_broken_exit_code(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(
                [
                    "simulate",
                    str(EXAMPLES),
                    "--host",
                    str(EXAMPLES / "host.json"),
                    "--workloads",
                    str(EXAMPLES / "workloads.json"),
                    "--format",
                    "json",
                ]
            )

        self.assertEqual(code, 2)
        payload = json.loads(output.getvalue())
        self.assertGreater(payload["summary"]["missed"], 0)
        self.assertEqual(payload["summary"]["modeled"], 6)

    def test_simulate_fixed_exit_code(self) -> None:
        fixed = REPO_ROOT / "examples" / "mixed-criticality-fixed"
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(
                [
                    "simulate",
                    str(fixed),
                    "--host",
                    str(fixed / "host.json"),
                    "--workloads",
                    str(fixed / "workloads.json"),
                    "--format",
                    "json",
                ]
            )

        self.assertEqual(code, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["summary"]["missed"], 0)

    def test_best_effort_miss_does_not_fail_simulate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "safety.qvmconf").write_text(
                textwrap.dedent(
                    """
                    system safety-vm
                    ram 0,1G
                    cpu cluster _cpu-0 sched 20
                    """
                ),
                encoding="utf-8",
            )
            (root / "best.qvmconf").write_text(
                textwrap.dedent(
                    """
                    system best-vm
                    ram 0,1G
                    cpu cluster _cpu-0 sched 10
                    """
                ),
                encoding="utf-8",
            )
            (root / "host.json").write_text(
                json.dumps(
                    {
                        "host": "best-effort-test",
                        "pcpus": 1,
                        "memory_bytes": 8 * 1024**3,
                        "reserve_bytes": 0,
                        "clusters": {"_cpu-0": [0]},
                        "criticality": {
                            "safety-vm": "safety",
                            "best-vm": "best-effort",
                        },
                    }
                ),
                encoding="utf-8",
            )
            (root / "workloads.json").write_text(
                json.dumps(
                    {
                        "horizon_us": 1000,
                        "vms": {
                            "safety-vm": {
                                "vcpus": {
                                    "0": {
                                        "period_us": 1000,
                                        "exec_us": 100,
                                        "deadline_us": 500,
                                    }
                                }
                            },
                            "best-vm": {
                                "vcpus": {
                                    "0": {
                                        "period_us": 1000,
                                        "exec_us": 900,
                                        "deadline_us": 500,
                                    }
                                }
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main(
                    [
                        "simulate",
                        str(root),
                        "--host",
                        str(root / "host.json"),
                        "--workloads",
                        str(root / "workloads.json"),
                        "--format",
                        "json",
                    ]
                )

        self.assertEqual(code, 0)
        payload = json.loads(output.getvalue())
        self.assertGreater(payload["summary"]["missed"], 0)
        self.assertEqual(payload["summary"]["safety_missed"], 0)

    def test_report_lists_pass_through_resources(self) -> None:
        contrast = REPO_ROOT / "examples" / "dryrun-contrast"
        with tempfile.TemporaryDirectory() as temporary:
            report = Path(temporary) / "report.html"
            with contextlib.redirect_stdout(io.StringIO()):
                code = main(
                    [
                        "report",
                        str(contrast),
                        "--host",
                        str(contrast / "host.json"),
                        "--root",
                        str(contrast),
                        "--html",
                        str(report),
                    ]
                )
            self.assertEqual(code, 2)
            html = report.read_text(encoding="utf-8")
            self.assertIn("Pass-through resources", html)
            self.assertIn("pass intr infotainment-ioapic:58=57", html)

    def test_report_with_workloads_includes_simulation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            report = Path(temporary) / "report.html"
            with contextlib.redirect_stdout(io.StringIO()):
                code = main(
                    [
                        "report",
                        str(EXAMPLES),
                        "--host",
                        str(EXAMPLES / "host.json"),
                        "--root",
                        str(EXAMPLES),
                        "--workloads",
                        str(EXAMPLES / "workloads.json"),
                        "--html",
                        str(report),
                    ]
                )

            self.assertEqual(code, 2)
            html = report.read_text(encoding="utf-8")
            self.assertIn("Scheduling what-if", html)
            self.assertIn("deadline miss", html)
            self.assertIn("safety-vm/vCPU0", html)

    def test_demo_affinity_scenario(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "demo"
            with contextlib.redirect_stdout(io.StringIO()):
                code = main(["demo", "--scenario", "affinity", "--out", str(out)])

            self.assertEqual(code, 0)
            report = (out / "report.html").read_text(encoding="utf-8")
            self.assertIn("affinity 0,1", report)
            self.assertIn("safety-vm/vCPU0", report)
            self.assertTrue((out / "fixed" / "diff.patch").exists())

    def test_report_writes_html(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            report = Path(temporary) / "report.html"
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main(
                    [
                        "report",
                        str(EXAMPLES),
                        "--host",
                        str(EXAMPLES / "host.json"),
                        "--root",
                        str(EXAMPLES),
                        "--html",
                        str(report),
                    ]
                )

            self.assertEqual(code, 2)
            html = report.read_text(encoding="utf-8")
            self.assertIn("QVM Guard report", html)
            self.assertIn("QVM004", html)
            self.assertIn("pCPU 0", html)


if __name__ == "__main__":
    unittest.main()
