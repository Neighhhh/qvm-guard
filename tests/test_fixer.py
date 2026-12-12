from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.fixer import write_fixed  # noqa: E402
from qvm_guard.host import load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.rules import lint  # noqa: E402

EXAMPLES = REPO_ROOT / "examples" / "mixed-criticality"


class FixerTests(unittest.TestCase):
    def test_fix_removes_vcpu_memory_and_hostdev_errors(self) -> None:
        host = load_host(EXAMPLES / "host.json")
        system = build_system(sorted(EXAMPLES.glob("*.qvmconf")), host, root=EXAMPLES)

        with tempfile.TemporaryDirectory() as temporary:
            output_dir = Path(temporary) / "fixed"
            result = write_fixed(system, output_dir)

            self.assertTrue(result.files)
            self.assertTrue(result.diff_path and result.diff_path.exists())

            fixed_system = build_system(result.files, host, root=EXAMPLES)
            findings = lint(fixed_system)
            rules = {finding.rule_id for finding in findings}

            self.assertNotIn("QVM004", rules)
            self.assertNotIn("QVM008", rules)
            self.assertNotIn("QVM009", rules)
            self.assertNotIn("QVM028", rules)

            safety = next(vm for vm in fixed_system.vms if vm.name == "safety-vm")
            self.assertEqual(safety.vcpus[0].pcpus(host), {0})
            infotainment = next(vm for vm in fixed_system.vms if vm.name == "infotainment-vm")
            self.assertTrue(infotainment.vcpus[0].pcpus(host).issubset({2, 3}))

            original = (EXAMPLES / "infotainment.qvmconf").read_text(encoding="utf-8")
            fixed = output_dir.joinpath("infotainment-vm.qvmconf").read_text(encoding="utf-8")
            self.assertIn("# BUG: both vCPUs are pinned", fixed)
            self.assertIn("cpu cluster _cpu-2 sched 12", fixed)
            self.assertEqual(len(fixed.splitlines()), len(original.splitlines()))

            diff = result.diff_path.read_text(encoding="utf-8")
            self.assertIn("-cpu cluster _cpu-0 sched 12", diff)
            self.assertNotIn("-# BUG", diff)


    def test_fixer_leaves_a_clean_config_untouched(self) -> None:
        fixed_root = REPO_ROOT / "examples" / "mixed-criticality-fixed"
        host = load_host(fixed_root / "host.json")
        system = build_system(sorted(fixed_root.glob("*.qvmconf")), host, root=fixed_root)

        with tempfile.TemporaryDirectory() as temporary:
            output_dir = Path(temporary) / "fixed"
            result = write_fixed(system, output_dir)
            self.assertEqual(result.applied, [])
            self.assertEqual(result.diff_path.read_text(encoding="utf-8"), "")


if __name__ == "__main__":
    unittest.main()
