from __future__ import annotations

import contextlib
import io
import json
import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.cli import main  # noqa: E402
from qvm_guard.explain import (  # noqa: E402
    RULE_DOCS,
    get_rule_doc,
    render_explain_text,
    render_rules_list,
)
from qvm_guard.sarif import RULE_TITLES  # noqa: E402


class ExplainAuditTests(unittest.TestCase):
    def test_non_ascii_numeric_rule_ids_raise_value_error(self) -> None:
        for bad in ("²", "¹", "٠", "１２３", "QVM²", "①"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError) as context:
                    get_rule_doc(bad)
                self.assertIn("unknown rule", str(context.exception))

    def test_rule_lookup_normalization_and_cli_error_handling(self) -> None:
        doc = get_rule_doc("  qvm004 ")
        self.assertEqual(doc.rule_id, "QVM004")
        self.assertEqual(get_rule_doc("4").rule_id, "QVM004")
        self.assertEqual(get_rule_doc("004").rule_id, "QVM004")
        self.assertEqual(get_rule_doc("QVM031").rule_id, "QVM031")
        self.assertTrue(render_explain_text("QVM031").startswith("QVM031"))
        self.assertIn("QVM001", render_rules_list())

        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = main(["explain", "²"])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("unknown rule", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_all_rules_have_complete_serializable_docs(self) -> None:
        self.assertEqual(set(RULE_DOCS), set(RULE_TITLES))
        for rule_id, doc in RULE_DOCS.items():
            with self.subTest(rule_id=rule_id):
                payload = doc.to_dict()
                self.assertEqual(payload["rule_id"], rule_id)
                self.assertTrue(payload["title"])
                self.assertTrue(payload["why"].strip())
                self.assertTrue(payload["bad"].strip())
                self.assertTrue(payload["good"].strip())
                self.assertTrue(payload["remediation"].strip())
                self.assertTrue(payload["doc_url"].startswith("https://www.qnx.com/"))
                json.dumps(payload)


if __name__ == "__main__":
    unittest.main()
