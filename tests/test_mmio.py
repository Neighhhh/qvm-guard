from __future__ import annotations

import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.rules import lint  # noqa: E402


class MmioTests(unittest.TestCase):
    def _lint(self, body: str):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "mmio.qvmconf"
            path.write_text(textwrap.dedent(body), encoding="utf-8")
            system = build_system([path], load_host(None))
            return lint(system)

    def test_explicit_range_overlap_is_flagged(self) -> None:
        findings = self._lint(
            """
            system mmio-vm
            ram 0,1G
            load /vm/images/a.ifs
            cpu
            vdev a
                loc 0x1000,0x100
            vdev b
                loc 0x1080,0x100
            """
        )
        self.assertTrue(any(finding.rule_id == "QVM011" for finding in findings))

    def test_distinct_point_addresses_are_not_flagged(self) -> None:
        findings = self._lint(
            """
            system mmio-vm
            ram 0,1G
            load /vm/images/a.ifs
            cpu
            vdev a
                loc 0x20
            vdev b
                loc 0xa0
            """
        )
        self.assertFalse(any(finding.rule_id == "QVM011" for finding in findings))

    def test_nested_and_point_separated_overlaps_are_flagged(self) -> None:
        nested = self._lint(
            """
            system mmio-vm
            ram 0,1G
            load /vm/images/a.ifs
            cpu
            vdev wide
                loc 0x1000,0x1000
            vdev inner
                loc 0x1100,0x100
            vdev later
                loc 0x1800,0x100
            """
        )
        self.assertEqual(
            len([finding for finding in nested if finding.rule_id == "QVM011"]), 2
        )

        point = self._lint(
            """
            system mmio-vm
            ram 0,1G
            load /vm/images/a.ifs
            cpu
            vdev wide
                loc 0x1000,0x1000
            vdev point
                loc 0x1200
            vdev later
                loc 0x1800,0x100
            """
        )
        messages = [finding.message for finding in point if finding.rule_id == "QVM011"]
        self.assertEqual(len(messages), 2)
        self.assertTrue(any("wide" in message and "later" in message for message in messages))


if __name__ == "__main__":
    unittest.main()
