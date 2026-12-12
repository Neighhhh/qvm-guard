from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.rules import lint  # noqa: E402

CONTRAST = REPO_ROOT / "examples" / "dryrun-contrast"


class DryrunContrastTests(unittest.TestCase):
    def setUp(self) -> None:
        self.host = load_host(CONTRAST / "host.json")

    def test_each_vm_is_clean_on_its_own(self) -> None:
        for config in sorted(CONTRAST.glob("*.qvmconf")):
            system = build_system([config], self.host, root=CONTRAST)
            findings = lint(system)
            self.assertEqual(
                findings,
                [],
                f"{config.name} should be individually clean: "
                f"{[finding.message for finding in findings]}",
            )

    def test_cross_vm_collisions_appear_only_when_combined(self) -> None:
        system = build_system(sorted(CONTRAST.glob("*.qvmconf")), self.host, root=CONTRAST)
        rules = {finding.rule_id for finding in lint(system)}
        self.assertIn("QVM004", rules)
        self.assertIn("QVM009", rules)
        self.assertIn("QVM028", rules)


if __name__ == "__main__":
    unittest.main()
