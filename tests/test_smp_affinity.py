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
from qvm_guard.simulation import load_workloads, simulate  # noqa: E402


def simulate_example(name: str):
    root = REPO_ROOT / "examples" / name
    host = load_host(root / "host.json")
    system = build_system(sorted(root.glob("*.qvmconf")), host, root)
    workloads, horizon = load_workloads(root / "workloads.json", system)
    return system, host, simulate(system, workloads, horizon)


class SmpAffinityTests(unittest.TestCase):
    def test_affinity_starvation_is_modeled(self) -> None:
        _, _, result = simulate_example("affinity-starvation")
        self.assertGreater(result.total_missed, 0)
        missed = {f"{task.vm}/vCPU{task.vcpu}": task for task in result.missed_tasks}
        self.assertIn("safety-vm/vCPU0", missed)
        self.assertEqual(missed["safety-vm/vCPU0"].missed, 10)
        self.assertEqual(missed["safety-vm/vCPU0"].pcpu, 0)

        infotainment = [
            task for task in result.tasks if task.vm == "infotainment-vm"
        ]
        self.assertEqual([task.affinity for task in infotainment], [[0, 1], [0, 1]])

    def test_fixed_affinity_meets_deadlines(self) -> None:
        _, _, result = simulate_example("affinity-starvation-fixed")
        self.assertEqual(result.total_missed, 0)

    def test_fixer_moves_affinity_vcpus_off_the_safety_core(self) -> None:
        broken_root = REPO_ROOT / "examples" / "affinity-starvation"
        host = load_host(broken_root / "host.json")
        system = build_system(sorted(broken_root.glob("*.qvmconf")), host, broken_root)

        with tempfile.TemporaryDirectory() as temporary:
            output_dir = Path(temporary) / "fixed"
            result = write_fixed(system, output_dir)

            fixed_system = build_system(result.files, host, root=broken_root)
            workloads, horizon = load_workloads(broken_root / "workloads.json", fixed_system)
            simulation = simulate(fixed_system, workloads, horizon)

            self.assertEqual(simulation.total_missed, 0)
            safety = next(vm for vm in fixed_system.vms if vm.name == "safety-vm")
            self.assertEqual(safety.vcpus[0].pcpus(host), {0})
            infotainment = next(vm for vm in fixed_system.vms if vm.name == "infotainment-vm")
            self.assertEqual([vcpu.pcpus(host) for vcpu in infotainment.vcpus], [{1}, {3}])


if __name__ == "__main__":
    unittest.main()
