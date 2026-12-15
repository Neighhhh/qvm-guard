from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from types import SimpleNamespace  # noqa: E402

from qvm_guard.host import Host, load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.simulation import Workload, load_workloads, simulate  # noqa: E402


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
        self.assertIn("safety-vm/vCPU0", missed)
        self.assertEqual(missed["safety-vm/vCPU0"].missed, 10)
        self.assertEqual(missed["safety-vm/vCPU0"].pcpu, 0)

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

    def test_one_vcpu_cannot_run_on_two_pcpus_in_the_same_tick(self) -> None:
        host = Host(name="overlap", pcpus=2, memory_bytes=8 * 1024**3)
        system = SimpleNamespace(host=host)
        workloads = [
            Workload(
                vm="a", vcpu=0, period_us=100, exec_us=150, deadline_us=500,
                priority=10, affinity=[0, 1],
            )
        ]
        result = simulate(system, workloads, 200)
        task = result.tasks[0]
        self.assertLessEqual(task.runtime_us, 200)

        segments = [
            segment
            for pcpu in result.pcpus
            for segment in pcpu.segments
            if segment.vm == "a" and segment.vcpu == 0
        ]
        for index, segment in enumerate(segments):
            for other in segments[index + 1 :]:
                self.assertFalse(
                    segment.start < other.end and other.start < segment.end,
                    "one vCPU ran two jobs at the same time",
                )

    def test_round_robin_shares_a_pcpu(self) -> None:
        host = Host(name="rr", pcpus=1, memory_bytes=8 * 1024**3)
        system = SimpleNamespace(host=host)
        workloads = [
            Workload(
                vm="a", vcpu=0, period_us=1000, exec_us=100, deadline_us=1000,
                priority=10, affinity=[0], policy=None,
            ),
            Workload(
                vm="b", vcpu=0, period_us=1000, exec_us=100, deadline_us=1000,
                priority=10, affinity=[0], policy=None,
            ),
        ]
        # Default policy is now QNX-accurate round-robin with a 4000 us quantum.
        default = simulate(system, workloads, 100)
        self.assertEqual({task.vm: task.runtime_us for task in default.tasks}, {"a": 100, "b": 0})
        # A one-microsecond quantum exercises the round-robin rotation itself.
        result = simulate(system, workloads, 100, rr_quantum_us=1)
        runtimes = {task.vm: task.runtime_us for task in result.tasks}
        self.assertEqual(runtimes, {"a": 50, "b": 50})
        self.assertEqual(result.total_missed, 0)


if __name__ == "__main__":
    unittest.main()
