from __future__ import annotations

import json
import os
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


def build_with(body: str, asinfo: dict | None = None):
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        config = root / "subst.qvmconf"
        config.write_text(textwrap.dedent(body), encoding="utf-8")
        host_path = root / "host.json"
        host_path.write_text(
            json.dumps(
                {
                    "host": "subst-test",
                    "arch": "x86_64",
                    "pcpus": 2,
                    "memory_bytes": 8 * 1024**3,
                    "clusters": {"_cpu-0": [0], "_cpu-1": [1]},
                    "devices": {},
                    "asinfo": asinfo or {},
                }
            ),
            encoding="utf-8",
        )
        host = load_host(host_path)
        return build_system([config], host)


class SubstitutionTests(unittest.TestCase):
    def test_asinfo_start_and_length(self) -> None:
        system = build_with(
            """
            system subst
            ram $asinfo_start{ram},$asinfo_length{ram}
            load /vm/images/a.ifs
            cpu
            """,
            asinfo={"ram": {"start": "0x80000000", "length": "2G"}},
        )
        region = system.vms[0].memory[0]
        self.assertEqual(region.resolved_start, 0x80000000)
        self.assertEqual(region.length, 2 * 1024**3)
        self.assertFalse(any(finding.rule_id == "QVM026" for finding in lint(system)))

    def test_env_substitution_in_load(self) -> None:
        os.environ["QVM_TEST_IMAGE"] = "/vm/images/env.ifs"
        try:
            system = build_with(
                """
                system subst
                ram 0,1G
                load $env{QVM_TEST_IMAGE}
                cpu
                """
            )
        finally:
            os.environ.pop("QVM_TEST_IMAGE", None)

        self.assertEqual(system.vms[0].loads[0][0], "/vm/images/env.ifs")
        self.assertFalse(any(finding.rule_id == "QVM026" for finding in lint(system)))

    def test_unresolved_substitution_warns(self) -> None:
        system = build_with(
            """
            system subst
            ram $asinfo_start{missing},1G
            load /vm/images/a.ifs
            cpu
            """
        )
        findings = lint(system)
        self.assertTrue(any(finding.rule_id == "QVM026" for finding in findings))


if __name__ == "__main__":
    unittest.main()
