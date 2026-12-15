from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.cli import main  # noqa: E402
from qvm_guard.explain import RULE_DOCS  # noqa: E402
from qvm_guard.sarif import RULE_TITLES  # noqa: E402

MIXED = REPO_ROOT / "examples" / "mixed-criticality"
FIXED = REPO_ROOT / "examples" / "mixed-criticality-fixed"


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class ExplainTests(unittest.TestCase):
    def test_every_sarif_rule_has_complete_explain_doc(self) -> None:
        self.assertEqual(set(RULE_DOCS), set(RULE_TITLES))
        for rule_id, doc in RULE_DOCS.items():
            self.assertEqual(doc.rule_id, rule_id)
            self.assertTrue(doc.why.strip(), rule_id)
            self.assertTrue(doc.bad.strip(), rule_id)
            self.assertTrue(doc.good.strip(), rule_id)
            self.assertTrue(doc.remediation.strip(), rule_id)
            self.assertTrue(doc.doc_url.startswith("https://www.qnx.com/"), rule_id)

    def test_explain_cli_text_shorthand_list_and_json(self) -> None:
        code, out, _ = run_cli(["explain", "QVM004"])
        self.assertEqual(code, 0)
        self.assertIn("QVM004", out)
        self.assertIn("Why QNX Hypervisor cares:", out)
        self.assertIn("# qvm-guard: ignore QVM004", out)

        code, out_num, _ = run_cli(["explain", "4"])
        self.assertEqual(code, 0)
        self.assertEqual(out, out_num)

        code, listed, _ = run_cli(["explain", "--list"])
        self.assertEqual(code, 0)
        self.assertIn("QVM001", listed)
        self.assertIn("QVM031", listed)

        code, json_text, _ = run_cli(["explain", "QVM029", "--format", "json"])
        self.assertEqual(code, 0)
        payload = json.loads(json_text)
        self.assertEqual(payload["rule_id"], "QVM029")
        self.assertIn("doc_url", payload)

        code, _, err = run_cli(["explain", "QVM999"])
        self.assertEqual(code, 2)
        self.assertIn("unknown rule", err)


class AutoDiscoveryAndDiagnosticsTests(unittest.TestCase):
    def test_lint_auto_discovers_host_and_renders_source_snippets(self) -> None:
        code, out, _ = run_cli(["lint", str(MIXED)])
        self.assertEqual(code, 2)
        self.assertIn("example-x86_64", out)
        self.assertIn("host.json", out)
        self.assertIn("cpu cluster _cpu-0 sched 12", out)
        self.assertIn("^^^^", out)
        self.assertIn("qvm-guard explain QVM004", out)

    def test_lint_no_auto_falls_back_to_synthetic_host(self) -> None:
        code, out, _ = run_cli(["lint", str(MIXED), "--no-auto", "--format", "json"])
        payload = json.loads(out)
        self.assertTrue(payload["host"]["synthetic"])
        self.assertEqual(code, 2)
        self.assertIn("QVM004", {item["rule_id"] for item in payload["findings"]})

    def test_simulate_auto_discovers_host_and_workloads(self) -> None:
        code, out, _ = run_cli(["simulate", str(MIXED), "--format", "json"])
        self.assertEqual(code, 2)
        payload = json.loads(out)
        self.assertEqual(payload["summary"]["safety_missed"], 10)

        code, out_fixed, _ = run_cli(["simulate", str(FIXED), "--format", "json"])
        self.assertEqual(code, 0)
        payload_fixed = json.loads(out_fixed)
        self.assertEqual(payload_fixed["summary"]["missed"], 0)

    def test_html_report_includes_verdict_banner(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            broken_html = Path(temporary) / "broken.html"
            code, _, _ = run_cli(["report", str(MIXED), "--html", str(broken_html)])
            self.assertEqual(code, 2)
            text = broken_html.read_text(encoding="utf-8")
            self.assertIn("BLOCKED", text)
            self.assertIn("Pre-flight check failed:", text)

            fixed_html = Path(temporary) / "fixed.html"
            code, _, _ = run_cli(["report", str(FIXED), "--html", str(fixed_html)])
            self.assertEqual(code, 0)
            text_fixed = fixed_html.read_text(encoding="utf-8")
            self.assertIn("PASS", text_fixed)
            self.assertIn("Configuration passed pre-flight checks", text_fixed)

    def test_verdict_banner_pass_with_warnings(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "vm.qvmconf").write_text(
                "system warn-vm\nram 0,512M\ncpu\n    sched 10\n    sched 12\n",
                encoding="utf-8",
            )
            html_path = root / "warn.html"
            code, _, _ = run_cli(["report", str(root), "--no-auto", "--html", str(html_path)])
            self.assertEqual(code, 1)
            text = html_path.read_text(encoding="utf-8")
            self.assertIn("PASS WITH WARNINGS", text)
            self.assertIn("QVM022", text)


if __name__ == "__main__":
    unittest.main()
