from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.rules import lint  # noqa: E402

QNX = REPO_ROOT / "examples" / "dryrun-contrast-qnx"


class QnxRuntimeCopyTests(unittest.TestCase):
    def test_each_runtime_copy_is_clean_alone(self) -> None:
        host = load_host(QNX / "host.json")
        for config in sorted(QNX.glob("*.qvmconf")):
            findings = lint(build_system([config], host, root=QNX))
            self.assertEqual(findings, [], f"{config.name}: {[f.message for f in findings]}")

    def test_system_level_conflicts_remain(self) -> None:
        host = load_host(QNX / "host.json")
        system = build_system(sorted(QNX.glob("*.qvmconf")), host, root=QNX)
        rules = {finding.rule_id for finding in lint(system)}
        self.assertTrue({"QVM004", "QVM009", "QVM028", "QVM003"}.issubset(rules))


if __name__ == "__main__":
    unittest.main()
