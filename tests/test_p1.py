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
from qvm_guard.dryrun import parse_dryrun_log  # noqa: E402
from qvm_guard.host import Host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.parser import parse_text  # noqa: E402
from qvm_guard.rules import apply_suppressions, lint, summarize  # noqa: E402

HOST = {
    "host": "p1-test",
    "arch": "x86_64",
    "pcpus": 2,
    "memory_bytes": 8 * 1024**3,
    "clusters": {"_cpu-0": [0], "_cpu-1": [1]},
    "devices": {},
    "criticality": {"safety-vm": "safety", "best-vm": "best-effort"},
}


def write_host(root: Path) -> Path:
    path = root / "host.json"
    path.write_text(json.dumps(HOST), encoding="utf-8")
    return path


def run_cli(argv: list[str]) -> tuple[int, str]:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = main(argv)
    return code, output.getvalue()


class IncludeAndShmemParsingTests(unittest.TestCase):
    def test_include_and_suppressions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            common = root / "common.qvmconf"
            common.write_text("cpu cluster _cpu-0 sched 10\n", encoding="utf-8")
            main_path = root / "vm.qvmconf"
            main_path.write_text(
                textwrap.dedent(
                    """
                    system safety-vm
                    # qvm-guard: ignore QVM029 -- safety-case-123
                    ram 0x80000000,2G
                    @common.qvmconf
                    """
                ).lstrip(),
                encoding="utf-8",
            )
            parsed = parse_text(main_path.read_text(), main_path)
            self.assertEqual(parsed.parse_errors, [])
            self.assertIn(common.resolve(), parsed.included_files)
            self.assertEqual(len(parsed.suppressions), 1)
            self.assertEqual(parsed.suppressions[0].rules, ("QVM029",))
            self.assertEqual(parsed.suppressions[0].reason, "safety-case-123")
            self.assertEqual(parsed.suppressions[0].target_line, 3)
            cpu_cluster = [d for d in parsed.directives if d.option == "cluster"][0]
            self.assertEqual(cpu_cluster.file, common.resolve())

            host = Host(
                name="include-test",
                pcpus=2,
                memory_bytes=8 * 1024**3,
                arch="x86_64",
                clusters={"_cpu-0": [0], "_cpu-1": [1]},
            )
            system = build_system([main_path], host)
            vm = system.vms[0]
            self.assertEqual(vm.vcpus[0].clusters, ["_cpu-0"])
            self.assertEqual(vm.vcpus[0].priority, 10)

    def test_missing_and_cyclic_include_are_parse_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            a = root / "a.qvmconf"
            a.write_text("system a\nram 0,1G\n@b.qvmconf\n", encoding="utf-8")
            (root / "b.qvmconf").write_text("@a.qvmconf\n", encoding="utf-8")
            parsed = parse_text(a.read_text(), a)
            self.assertTrue(any("cyclic @include" in error for error in parsed.parse_errors))

            c = root / "c.qvmconf"
            c.write_text("system c\nram 0,1G\n@missing.qvmconf\n", encoding="utf-8")
            parsed = parse_text(c.read_text(), c)
            self.assertTrue(any("include file not found" in error for error in parsed.parse_errors))

    def test_shmem_create_allow_deny_are_parsed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "vm.qvmconf"
            path.write_text(
                textwrap.dedent(
                    """
                    system vm
                    ram 0,1G
                    cpu
                    vdev shmem
                        create TEST1,0xf0000,0666
                        allow test*
                    vdev shmem
                        deny live*
                    """
                ),
                encoding="utf-8",
            )
            system = build_system([path], Host(name="h", pcpus=1, memory_bytes=8 * 1024**3))
            shmem = [v for v in system.vms[0].vdevs if v.type == "shmem"]
            self.assertEqual(len(shmem), 2)
            self.assertEqual(shmem[0].shmem_creates[0].name, "TEST1")
            self.assertEqual(shmem[0].shmem_creates[0].size, 0xF0000)
            self.assertEqual(shmem[0].shmem_allow, ["test*"])
            self.assertEqual(shmem[1].shmem_deny, ["live*"])


class SuppressionTests(unittest.TestCase):
    def test_inline_suppression_clears_finding_and_is_auditable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = write_host(root)
            config = root / "vm.qvmconf"
            config.write_text(
                "system vm\nram 0x80000000,2G  # qvm-guard: ignore QVM029 -- legacy-map\ncpu\n",
                encoding="utf-8",
            )
            code, text = run_cli(
                ["lint", str(config), "--host", str(host), "--format", "text"]
            )
            self.assertEqual(code, 0)
            self.assertIn("Suppressed findings (1, not failing)", text)
            self.assertIn("QVM029", text)
            self.assertIn("legacy-map", text)
            self.assertIn("Summary: 0 critical, 0 error, 0 warning, 0 info", text)

            code, payload_text = run_cli(
                ["lint", str(config), "--host", str(host), "--format", "json"]
            )
            self.assertEqual(code, 0)
            payload = json.loads(payload_text)
            self.assertEqual(payload["summary"]["error"], 0)
            self.assertEqual(len(payload["suppressed_findings"]), 1)
            self.assertEqual(payload["suppressed_findings"][0]["rule_id"], "QVM029")

            code, sarif_text = run_cli(
                ["lint", str(config), "--host", str(host), "--format", "sarif"]
            )
            self.assertEqual(code, 0)
            sarif = json.loads(sarif_text)
            results = sarif["runs"][0]["results"]
            self.assertTrue(any(result.get("suppressions") for result in results))

    def test_cli_ignore_suppresses_without_comment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = write_host(root)
            config = root / "vm.qvmconf"
            config.write_text("system vm\nram 0x80000000,2G\ncpu\n", encoding="utf-8")
            code, text = run_cli(
                ["lint", str(config), "--host", str(host), "--ignore", "QVM029"]
            )
            self.assertEqual(code, 0)
            self.assertIn("ignored by --ignore", text)

    def test_suppression_matches_finding_line_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "vm.qvmconf"
            path.write_text(
                textwrap.dedent(
                    """
                    system vm
                    ram 0,1G
                    cpu  # qvm-guard: ignore QVM029 -- probe
                    vdev ioapic
                        loc 0x20000000
                    """
                ),
                encoding="utf-8",
            )
            host = Host(
                name="h",
                pcpus=1,
                memory_bytes=8 * 1024**3,
                arch="x86_64",
                clusters={"_cpu-0": [0]},
            )
            system = build_system([path], host)
            findings = lint(system)
            active, suppressed = apply_suppressions(system, findings)
            self.assertTrue(any(f.rule_id == "QVM029" for f in active))
            self.assertFalse(suppressed)


class NewRuleTests(unittest.TestCase):
    def lint_text(self, text: str, host_data: dict | None = None) -> list:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host_path = root / "host.json"
            host_path.write_text(json.dumps(host_data or HOST), encoding="utf-8")
            config = root / "vm.qvmconf"
            config.write_text(textwrap.dedent(text), encoding="utf-8")
            from qvm_guard.host import load_host

            system = build_system([config], load_host(host_path), root)
            return lint(system)

    def test_aps_same_partition_collision_is_error(self) -> None:
        findings = self.lint_text(
            """
            system safety-vm
            ram 0,1G
            cpu cluster _cpu-0 sched 10
                partition shared
            """
        )
        # Add a second VM file would be needed for a shared pCPU; use two files.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host_path = write_host(root)
            for name, vm, prio, part in (
                ("safety", "safety-vm", 10, "shared"),
                ("best", "best-vm", 8, "shared"),
            ):
                (root / f"{name}.qvmconf").write_text(
                    f"system {vm}\nram 0,1G\ncpu cluster _cpu-0 sched {prio}\n    partition {part}\n",
                    encoding="utf-8",
                )
            from qvm_guard.host import load_host

            system = build_system(sorted(root.glob("*.qvmconf")), load_host(host_path), root)
            rules = [f for f in lint(system) if f.rule_id == "QVM030"]
            self.assertTrue(any(f.severity == "error" and "shared" in f.message for f in rules))
        self.assertIsInstance(findings, list)

    def test_peer_rules_cover_dangling_one_sided_and_host_collision(self) -> None:
        findings = self.lint_text(
            """
            system a
            ram 0,1G
            cpu
            vdev virtio-net
                name left
                peer /dev/qvm/missing/right
            vdev shmem
                allow test*
                deny secret*
            """
        )
        rules = [f for f in findings if f.rule_id == "QVM031"]
        self.assertTrue(any("does not resolve" in f.message for f in rules))
        self.assertTrue(any("mixes shmem" in f.message for f in rules))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host_path = write_host(root)
            (root / "a.qvmconf").write_text(
                "system a\nram 0,1G\ncpu\nvdev virtio-net\n    name left\n    peer /dev/vdevpeers/vp0\n",
                encoding="utf-8",
            )
            (root / "b.qvmconf").write_text(
                "system b\nram 0,1G\ncpu\nvdev virtio-net\n    name right\n    peer /dev/vdevpeers/vp0\n",
                encoding="utf-8",
            )
            from qvm_guard.host import load_host

            system = build_system(sorted(root.glob("*.qvmconf")), load_host(host_path), root)
            rules = [f for f in lint(system) if f.rule_id == "QVM031"]
            self.assertTrue(any("point-to-point" in f.message for f in rules))


class DiffAndDryrunTests(unittest.TestCase):
    def test_diff_between_broken_and_fixed(self) -> None:
        before = REPO_ROOT / "examples" / "mixed-criticality"
        after = REPO_ROOT / "examples" / "mixed-criticality-fixed"
        code, output = run_cli(["diff", str(before), str(after), "--format", "json"])
        self.assertEqual(code, 0)
        payload = json.loads(output)
        self.assertEqual(payload["findings"]["new"], [])
        resolved_rules = {item["rule_id"] for item in payload["findings"]["resolved"]}
        self.assertIn("QVM004", resolved_rules)
        self.assertIn("QVM008", resolved_rules)
        self.assertEqual(payload["memory"]["delta_bytes"], -3 * 1024**3)
        self.assertEqual(payload["simulation"]["before"]["safety_missed"], 10)
        self.assertEqual(payload["simulation"]["after"]["safety_missed"], 0)
        changed = {row["vm"] + "/vCPU" + str(row["vcpu"]) for row in payload["placement_changes"]}
        self.assertEqual(changed, {"infotainment-vm/vCPU0", "infotainment-vm/vCPU1"})

        code, text = run_cli(["diff", str(before), str(after)])
        self.assertEqual(code, 0)
        self.assertIn("pCPU placement changes:", text)
        self.assertIn("pCPU 0 -> pCPU 2", text)
        self.assertIn("Safety-critical misses: 10 -> 0 (-10)", text)

        code, reverse = run_cli(["diff", str(after), str(before), "--format", "json"])
        self.assertEqual(code, 2)
        payload = json.loads(reverse)
        self.assertTrue(any(item["rule_id"] == "QVM004" for item in payload["findings"]["new"]))
        self.assertEqual(payload["simulation"]["after"]["safety_missed"], 10)

    def test_dryrun_log_formats(self) -> None:
        log = parse_dryrun_log(
            (REPO_ROOT / "qnx/runtime/qnx-hypervisor-dryrun-3-vms.log").read_text()
        )
        self.assertEqual((log.total, log.passed, log.failed, log.unknown), (3, 3, 0, 0))
        self.assertTrue(log.ok)
        self.assertEqual([e.name for e in log.entries], ["safety", "infotainment", "cluster"])

        sample = parse_dryrun_log(
            (REPO_ROOT / "qnx/runtime/qnx-hypervisor-dryrun-sample.log").read_text()
        )
        self.assertEqual((sample.total, sample.passed), (1, 1))

        validate = parse_dryrun_log(
            """
            == qvm dryrun: a.qvmconf
            Exiting: dryrun complete
            PASS: a.qvmconf initialized and exited before launching the guest
            == qvm dryrun: b.qvmconf
            FAIL: qvm exited 1 for b.qvmconf
            qvm dryrun exit: 1
            """
        )
        self.assertEqual((validate.total, validate.passed, validate.failed), (2, 1, 1))
        self.assertFalse(validate.ok)

    def test_verify_and_report_side_by_side(self) -> None:
        contrast = REPO_ROOT / "examples" / "dryrun-contrast-qnx"
        log = REPO_ROOT / "qnx/runtime/qnx-hypervisor-dryrun-3-vms.log"
        code, output = run_cli(
            [
                "verify",
                str(contrast),
                "--host",
                str(contrast / "host.json"),
                "--root",
                str(contrast),
                "--qvm-dryrun-log",
                str(log),
            ]
        )
        self.assertEqual(code, 2)
        self.assertIn(
            "Per-VM qvm dryrun: PASS (3/3) | System-level QVM Guard: FAIL (3 critical, 3 warning)",
            output,
        )

        with tempfile.TemporaryDirectory() as temporary:
            report = Path(temporary) / "report.html"
            code, _ = run_cli(
                [
                    "report",
                    str(contrast),
                    "--host",
                    str(contrast / "host.json"),
                    "--root",
                    str(contrast),
                    "--qvm-dryrun-log",
                    str(log),
                    "--html",
                    str(report),
                ]
            )
            self.assertEqual(code, 2)
            html = report.read_text(encoding="utf-8")
            self.assertIn("Runtime vs system verification", html)
            self.assertIn("Per-VM qvm dryrun: PASS (3/3)", html)
            self.assertIn("System-level QVM Guard: FAIL", html)
            self.assertIn("Per-VM qvm dryrun", html)


if __name__ == "__main__":
    unittest.main()


class InteractiveAndCodelabTests(unittest.TestCase):
    def test_interactive_demo_features(self) -> None:
        html = (REPO_ROOT / "docs" / "interactive.html").read_text(encoding="utf-8")
        self.assertNotIn('class="primary" data-preset="broken"', html)
        self.assertIn('data-scenario="dryrun"', html)
        self.assertIn("Live lint findings", html)
        self.assertIn("Paste / Edit .qvmconf", html)
        self.assertIn("Copy Diff", html)
        self.assertIn("Download Patch", html)
        self.assertIn("0xfe200000", html)
        self.assertIn("QVM031", html)

    def test_codelab_notebook_has_rendered_outputs_and_checkpoints(self) -> None:
        notebook = json.loads(
            (REPO_ROOT / "codelab" / "QVM_Guard_Colab.ipynb").read_text(encoding="utf-8")
        )
        markdown = "\n".join(
            "".join(cell.get("source", []))
            for cell in notebook["cells"]
            if cell["cell_type"] == "markdown"
        )
        self.assertIn("Open In Colab", markdown)
        self.assertIn("Try It Yourself #1", markdown)
        self.assertIn("Try It Yourself #2", markdown)
        self.assertIn("<details>", markdown)
        self.assertIn("QNX microkernel scheduler", markdown)

        code_cells = [cell for cell in notebook["cells"] if cell["cell_type"] == "code"]
        self.assertTrue(all(cell.get("execution_count") is not None for cell in code_cells))
        self.assertTrue(all(cell.get("outputs") for cell in code_cells))
        for cell in code_cells:
            for output in cell["outputs"]:
                self.assertNotEqual(output.get("output_type"), "error")
        stream_text = "\n".join(
            "".join(output.get("text", []))
            for cell in code_cells
            for output in cell.get("outputs", [])
            if output.get("output_type") == "stream"
        )
        self.assertIn("IIIS", stream_text)
        self.assertIn("SARIF results", stream_text)
        self.assertIn("--- examples/mixed-criticality/infotainment.qvmconf", stream_text)
