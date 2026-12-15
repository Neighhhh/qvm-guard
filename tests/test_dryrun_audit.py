from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.dryrun import parse_dryrun_log  # noqa: E402


class DryrunAuditTests(unittest.TestCase):
    def test_evidence_summary_does_not_overwrite_last_vm(self) -> None:
        text = """
        == QVM Guard runtime evidence
        uname output
        == qvm-check
        PASS: host check
        qvm-check exit: 0
        == qvm dryrun: a.qvmconf
        Exiting: dryrun complete
        PASS: a.qvmconf initialized and exited before launching the guest
        == qvm dryrun: b.qvmconf
        Exiting: dryrun complete
        PASS: b.qvmconf initialized and exited before launching the guest
        == qvm dryrun summary
        FAIL: at least one step returned a non-zero status
        """
        log = parse_dryrun_log(text)
        self.assertEqual((log.total, log.passed, log.failed, log.unknown), (2, 2, 0, 0))
        self.assertTrue(log.ok)
        self.assertEqual([entry.name for entry in log.entries], ["a.qvmconf", "b.qvmconf"])

    def test_every_header_finalizes_previous_entry(self) -> None:
        text = """
        === QVM DRYRUN START ===
        == qvm dryrun: first
        guest output
        Exiting: dryrun complete
        == qvm dryrun: second
        more output
        Exiting: dryrun complete
        == qvm dryrun: third
        Exiting: dryrun complete
        === QVM DRYRUN END ===
        """
        log = parse_dryrun_log(text)
        self.assertEqual((log.total, log.passed, log.failed, log.unknown), (3, 3, 0, 0))
        self.assertTrue(all(entry.status == "pass" for entry in log.entries))
        self.assertEqual(
            [entry.name for entry in log.entries], ["first", "second", "third"]
        )

    def test_concatenated_headerless_logs_preserve_failure(self) -> None:
        text = """
        Exiting: dryrun complete
        qvm dryrun exit: 1
        Exiting: dryrun complete
        qvm dryrun exit: 0
        """
        log = parse_dryrun_log(text)
        self.assertEqual((log.total, log.passed, log.failed, log.unknown), (2, 1, 1, 0))
        self.assertFalse(log.ok)
        self.assertEqual([entry.status for entry in log.entries], ["fail", "pass"])
        self.assertEqual([entry.exit_code for entry in log.entries], [1, 0])

    def test_missing_config_is_failed_and_preheader_pass_is_ignored(self) -> None:
        text = """
        == qvm-check
        PASS: host preflight
        qvm-check exit: 0
        missing config: /images/gone.qvmconf
        == qvm dryrun: good.qvmconf
        Exiting: dryrun complete
        PASS: good.qvmconf initialized and exited before launching the guest
        """
        log = parse_dryrun_log(text)
        self.assertEqual((log.total, log.passed, log.failed, log.unknown), (2, 1, 1, 0))
        self.assertFalse(log.ok)
        self.assertEqual(log.entries[0].name, "/images/gone.qvmconf")
        self.assertEqual(log.entries[0].status, "fail")
        self.assertEqual(log.entries[1].name, "good.qvmconf")
        self.assertEqual(log.entries[1].status, "pass")

    def test_preheader_pass_only_creates_no_phantom_entry(self) -> None:
        log = parse_dryrun_log("PASS: qvm-check output\nqvm-check exit: 0\n")
        self.assertEqual(log.total, 0)
        self.assertEqual(log.verdict(), "NO RESULTS")

    def test_sample_name_and_multiple_missing_configs(self) -> None:
        sample_text = (REPO_ROOT / "qnx/runtime/qnx-hypervisor-dryrun-sample.log").read_text(
            encoding="utf-8"
        )
        sample = parse_dryrun_log(sample_text)
        self.assertEqual((sample.total, sample.passed, sample.failed), (1, 1, 0))
        self.assertEqual(sample.entries[0].name, "sample")

        missing = parse_dryrun_log(
            "missing config: a.qvmconf\nmissing config: b.qvmconf\n"
        )
        self.assertEqual((missing.total, missing.passed, missing.failed), (2, 0, 2))
        self.assertEqual([entry.name for entry in missing.entries], ["a.qvmconf", "b.qvmconf"])

    def test_failure_is_never_overwritten_by_pass(self) -> None:
        text = """
        == qvm dryrun: broken
        Exiting: dryrun complete
        FAIL: qvm exited 1
        PASS: bogus later pass
        qvm dryrun exit: 0
        """
        log = parse_dryrun_log(text)
        self.assertEqual(log.total, 1)
        self.assertEqual(log.entries[0].status, "fail")
        self.assertFalse(log.ok)


if __name__ == "__main__":
    unittest.main()
