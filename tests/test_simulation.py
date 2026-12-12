from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.simulation import load_workloads, simulate  # noqa: E402


def simulate_example(name: str):
    root = REPO_ROOT / "examples" / name
    host = load_host(root / "host.json")
    system = build_system(sorted(root.glob("*.qvmconf")), host, root)
    workloads, horizon = load_workloads(root / "workloads.json", system)
    return simulate(system, workloads, horizon)


class SimulationTests(unittest.TestCase):
    def test_broken_example_misses_deadlines(self) -> None:
        result = simulate_example("mixed-criticality")

        self.assertGreater(result.total_missed, 0)
        missed = {f"{task.vm}/vCPU{task.vcpu}": task for task in result.missed_tasks}
        self.assertIn("infotainment-vm/vCPU0", missed)
        self.assertEqual(missed["infotainment-vm/vCPU0"].missed, 10)
        self.assertEqual(missed["infotainment-vm/vCPU0"].pcpu, 0)

    def test_fixed_example_meets_deadlines(self) -> None:
        result = simulate_example("mixed-criticality-fixed")
        self.assertEqual(result.total_missed, 0)
        self.assertEqual(result.missed_tasks, [])

    def test_json_summary(self) -> None:
        payload = simulate_example("mixed-criticality").to_dict()
        self.assertEqual(payload["summary"]["modeled"], 6)
        self.assertEqual(payload["summary"]["unmodeled"], 0)
        self.assertGreater(payload["summary"]["missed"], 0)
        self.assertEqual(payload["pcpus"][0]["pcpu"], 0)
        self.assertTrue(payload["pcpus"][0]["segments"])


if __name__ == "__main__":
    unittest.main()
