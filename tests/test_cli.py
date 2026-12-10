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
        self.assertEqual(payload["summary"]["critical"], 2)
        self.assertTrue(payload["findings"])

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
