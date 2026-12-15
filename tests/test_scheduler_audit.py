from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import Host  # noqa: E402
from qvm_guard.model import SporadicParams  # noqa: E402
from qvm_guard.simulation import (  # noqa: E402
    Workload,
    _compute_hyperperiod,
    _normalized_policy,
    load_workloads,
    render_text,
    simulate,
)


def simple_host(pcpus: int = 1, **kwargs) -> Host:
    return Host(name="audit-host", pcpus=pcpus, memory_bytes=8 * 1024**3, **kwargs)


def system_for(host: Host):
    return SimpleNamespace(host=host)


class _FakeVCPU:
    def __init__(self) -> None:
        self.index = 0
        self.priority = 10
        self.policy = None
        self.partition = None
        self.sporadic = None

    def pcpus(self, host: Host) -> set[int]:
        return {0}


class _FakeVM:
    def __init__(self, name: str = "vm") -> None:
        self.name = name
        self.vcpus = [_FakeVCPU()]


class SchedulerAuditTests(unittest.TestCase):
    # ------------------------------------------------------------------ C3
    def test_aps_multipcpu_budget_enforced_per_pcpu(self) -> None:
        host = simple_host(
            pcpus=2,
            clusters={"_cpu-0": [0], "_cpu-1": [1]},
            aps_partitions={
                "safety_aps": {"budget_percent": 70},
                "ivi_aps": {"budget_percent": 30},
            },
            aps_window_us=1000,
        )
        workloads = [
            Workload(
                "safety", 0, 1000, 200, 500, 10, [0], "f", "safety", "safety_aps"
            ),
            Workload(
                "ivi", 0, 1000, 350, 1000, 12, [0, 1], "f", "best-effort", "ivi_aps"
            ),
            Workload(
                "blocker", 0, 1000, 1000, 1000, 20, [1], "f", "best-effort", None
            ),
        ]
        result = simulate(system_for(host), workloads, 3000)
        safety = next(task for task in result.tasks if task.vm == "safety")
        ivi = next(task for task in result.tasks if task.vm == "ivi")
        self.assertEqual(safety.missed, 0)
        self.assertGreater(safety.runtime_us, 0)
        self.assertEqual(result.safety_missed, 0)
        # Free-time borrowing still lets IVI execute (work-conserving).
        self.assertGreater(ivi.runtime_us, 0)
        # Safety must actually run on pCPU 0 after IVI's protected 300us.
        pcpu0 = next(p for p in result.pcpus if p.pcpu == 0)
        self.assertTrue(
            any(
                segment.vm == "safety" and segment.start >= 300
                for segment in pcpu0.segments
            )
        )

    # ------------------------------------------------------------------ C4
    def test_wcrt_overload_returns_none(self) -> None:
        host = simple_host(pcpus=1)
        workloads = [
            Workload("low", 0, 100, 60, 100, 10, [0], "f"),
            Workload("high", 0, 100, 50, 100, 20, [0], "f"),
        ]
        result = simulate(system_for(host), workloads, 100)
        low = next(task for task in result.tasks if task.vm == "low")
        self.assertIsNone(low.wcrt_us)

        single = [Workload("over", 0, 100, 110, 100, 10, [0], "f")]
        result_single = simulate(system_for(host), single, 100)
        self.assertIsNone(result_single.tasks[0].wcrt_us)

    def test_wcrt_charges_double_switch_overhead_and_integer_ceiling(self) -> None:
        host = simple_host(pcpus=1)
        workloads = [
            Workload("low", 0, 1000, 100, 500, 10, [0], "f"),
            Workload("high", 0, 500, 50, 500, 20, [0], "f"),
        ]
        result = simulate(
            system_for(host), workloads, 1000, switch_overhead_us=10
        )
        low = next(task for task in result.tasks if task.vm == "low")
        # base = 100 + 10 + 9 (mid-switch blocking); one high job = 50 + 2*10 -> 189.
        self.assertEqual(low.wcrt_us, 189)
        # The analytical bound must not be below the modeled response time.
        self.assertGreaterEqual(low.wcrt_us, low.max_response_us)

        # Regression matching the audit reproduction: old 1x overhead yielded
        # 170 us while the modeled response was 200 us (deadline 180 us).
        audit_workloads = [
            Workload("audit-low", 0, 400, 55, 180, 10, [0], "f"),
            Workload("audit-high", 0, 67, 25, 67, 20, [0], "f"),
        ]
        audit_result = simulate(
            system_for(host), audit_workloads, 800, switch_overhead_us=10
        )
        audit_low = next(
            task for task in audit_result.tasks if task.vm == "audit-low"
        )
        self.assertEqual(audit_low.max_response_us, 200)
        self.assertEqual(audit_low.wcrt_us, 254)
        self.assertGreaterEqual(audit_low.wcrt_us, audit_low.max_response_us)
        self.assertGreater(audit_low.wcrt_us, 180)

    def test_wcrt_handles_equal_priority_fifo_without_periodic_preemption(self) -> None:
        host = simple_host(pcpus=1)
        workloads = [
            Workload("first", 0, 1000, 100, 1000, 10, [0], "f"),
            Workload("peer", 0, 100, 50, 100, 10, [0], "f"),
        ]
        result = simulate(system_for(host), workloads, 200)
        first = next(task for task in result.tasks if task.vm == "first")
        # Without a known FIFO ready-queue order, every same-priority FIFO
        # peer is conservatively counted as one blocking job.
        self.assertEqual(first.wcrt_us, 150)

        swapped = [
            Workload("peer", 0, 100, 50, 100, 10, [0], "f"),
            Workload("second", 0, 1000, 100, 1000, 10, [0], "f"),
        ]
        result_swapped = simulate(system_for(host), swapped, 200)
        second = next(task for task in result_swapped.tasks if task.vm == "second")
        # Peer can block at most one job; conservative bound matches the first
        # ordering because queue order is not assumed.
        self.assertEqual(second.wcrt_us, 150)

    def test_wcrt_invalid_pcpu_returns_none(self) -> None:
        host = simple_host(pcpus=1)
        workloads = [Workload("bad", 0, 100, 10, 100, 10, [99], "f")]
        result = simulate(system_for(host), workloads, 200)
        task = result.tasks[0]
        self.assertIsNone(task.wcrt_us)
        self.assertEqual(result.unmodeled, workloads)
        self.assertEqual(result.to_dict()["summary"]["unmodeled"], 1)
        self.assertEqual(result.to_dict()["unmodeled"][0]["vm"], "bad")

    def test_wcrt_response_exceeding_period_returns_none(self) -> None:
        host = simple_host(pcpus=1)
        workloads = [
            Workload("low", 0, 100, 90, 100, 10, [0], "f"),
            Workload("high", 0, 200, 15, 200, 20, [0], "f"),
        ]
        result = simulate(system_for(host), workloads, 200)
        low = next(task for task in result.tasks if task.vm == "low")
        self.assertIsNone(low.wcrt_us)

    # ------------------------------------------------------------------ C5
    def test_starved_unfinished_task_has_negative_slack(self) -> None:
        host = simple_host(pcpus=1)
        workloads = [
            Workload("safety", 0, 1000, 100, 500, 10, [0], "f", "safety"),
            Workload("hog", 0, 1000, 1000, 1000, 20, [0], "f", "best-effort"),
        ]
        result = simulate(system_for(host), workloads, 2000)
        safety = next(task for task in result.tasks if task.vm == "safety")
        self.assertEqual(safety.missed, 2)
        self.assertEqual(safety.unfinished, 2)
        self.assertIsNotNone(safety.slack_us)
        self.assertLess(safety.slack_us, 0)
        text = render_text(result)
        self.assertNotIn("slack +0us", text)
        self.assertIn("slack -", text)

    # ------------------------------------------------------------------ H18
    def test_fifo_not_preempted_by_equal_priority_rr(self) -> None:
        host = simple_host(pcpus=1)
        workloads = [
            Workload("fifo", 0, 1000, 10, 1000, 10, [0], "f"),
            Workload("rr", 0, 1000, 10, 1000, 10, [0], "r"),
        ]
        result = simulate(
            system_for(host), workloads, 20, rr_quantum_us=1
        )
        fifo_segments = [
            segment for segment in result.pcpus[0].segments if segment.vm == "fifo"
        ]
        self.assertEqual(len(fifo_segments), 1)
        self.assertEqual(
            (fifo_segments[0].start, fifo_segments[0].end), (0, 10)
        )
        runtimes = {task.vm: task.runtime_us for task in result.tasks}
        self.assertEqual(runtimes, {"fifo": 10, "rr": 10})
        self.assertEqual(result.total_missed, 0)

    # ------------------------------------------------------------------ H19
    def test_same_vcpu_overrunning_jobs_stay_in_order_under_rr(self) -> None:
        host = simple_host(pcpus=1)
        workloads = [
            Workload("a", 0, 5, 8, 9, 10, [0], "r"),
        ]
        result = simulate(
            system_for(host), workloads, 10, rr_quantum_us=1
        )
        task = result.tasks[0]
        self.assertEqual(task.missed, 0)
        self.assertEqual(task.max_response_us, 8)
        self.assertEqual(task.runtime_us, 10)

    # ------------------------------------------------------------------ H20
    def test_zero_percent_aps_partition_gets_only_free_time(self) -> None:
        host = simple_host(
            pcpus=1,
            aps_partitions={
                "safety_aps": {"budget_percent": 70},
                "ivi_aps": {"budget_percent": 0},
            },
            aps_window_us=1000,
        )
        workloads = [
            Workload(
                "safety", 0, 1000, 200, 500, 10, [0], "f", "safety", "safety_aps"
            ),
            Workload(
                "ivi", 0, 1000, 700, 1000, 20, [0], "f", "best-effort", "ivi_aps"
            ),
        ]
        result = simulate(system_for(host), workloads, 2000)
        self.assertTrue(result.aps_active)
        self.assertEqual(result.safety_missed, 0)
        self.assertEqual(result.total_missed, 0)
        safety = next(task for task in result.tasks if task.vm == "safety")
        self.assertEqual(safety.max_response_us, 200)
        ivi = next(task for task in result.tasks if task.vm == "ivi")
        self.assertEqual(ivi.runtime_us, 1400)

    def test_unpartitioned_vcpu_uses_system_residual_aps_budget(self) -> None:
        host = simple_host(
            pcpus=1,
            aps_partitions={"safety_aps": {"budget_percent": 70}},
            aps_window_us=1000,
        )
        workloads = [
            Workload(
                "safety", 0, 1000, 200, 500, 10, [0], "f", "safety", "safety_aps"
            ),
            Workload("ivi", 0, 1000, 700, 1000, 20, [0], "f", "best-effort", None),
        ]
        result = simulate(system_for(host), workloads, 2000)
        self.assertTrue(result.aps_active)
        self.assertEqual(result.safety_missed, 0)
        safety = next(task for task in result.tasks if task.vm == "safety")
        # IVI receives the 30% System residual before safety runs.
        self.assertEqual(safety.max_response_us, 500)
        ivi = next(task for task in result.tasks if task.vm == "ivi")
        self.assertEqual(ivi.runtime_us, 1400)

    # ------------------------------------------------------------------ H21
    def test_large_horizon_is_fast(self) -> None:
        host = simple_host(pcpus=1)
        workloads = [
            Workload("fast", 0, 100, 10, 100, 10, [0], "r"),
            Workload("slow", 0, 10000, 100, 10000, 9, [0], "r"),
        ]
        started = time.monotonic()
        result = simulate(system_for(host), workloads, 100_000)
        elapsed = time.monotonic() - started
        self.assertEqual(result.total_missed, 0)
        self.assertLess(elapsed, 5.0)

    def test_simulation_job_guard(self) -> None:
        host = simple_host(pcpus=1)
        workloads = [Workload("tiny", 0, 1, 1, 1, 10, [0], "f")]
        with self.assertRaises(ValueError):
            simulate(system_for(host), workloads, 10_000_000)

    # ------------------------------------------------------------------ H22
    def test_simulation_parameter_validation(self) -> None:
        host = simple_host(pcpus=1)
        system = system_for(host)
        workloads = [Workload("a", 0, 100, 10, 100, 10, [0], "f")]
        for kwargs in (
            {"horizon_us": 0},
            {"horizon_us": -100},
            {"horizon_us": 100, "rr_quantum_us": 0},
            {"horizon_us": 100, "rr_quantum_us": -1},
            {"horizon_us": 100, "aps_window_us": 0},
            {"horizon_us": 100, "aps_window_us": -1},
            {"horizon_us": 100, "switch_overhead_us": -1},
            {"horizon_us": True},
            {"horizon_us": 100.0},
        ):
            with self.subTest(kwargs=kwargs):
                params = dict(kwargs)
                horizon = params.pop("horizon_us", 100)
                with self.assertRaises(ValueError):
                    simulate(system, workloads, horizon, **params)

        bad_workloads = [
            Workload("a", 0, 0, 10, 100, 10, [0], "f"),
            Workload("a", 0, 100, -1, 100, 10, [0], "f"),
            Workload("a", 0, 100, 10, 0, 10, [0], "f"),
        ]
        for workload in bad_workloads:
            with self.subTest(workload=workload):
                with self.assertRaises(ValueError):
                    simulate(system, [workload], 100)

        # aps_window_us=None is valid and uses the host/default window.
        result = simulate(system, workloads, 100, aps_window_us=None)
        self.assertEqual(result.horizon_us, 100)

    def _load_payload(self, text: str):
        host = simple_host(pcpus=1)
        system = SimpleNamespace(host=host, vms=[_FakeVM("vm")])
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "workloads.json"
            path.write_text(text, encoding="utf-8")
            return load_workloads(path, system)

    def test_load_workloads_schema_validation(self) -> None:
        valid = {
            "horizon_us": 1000,
            "vms": {
                "vm": {
                    "vcpus": {
                        "0": {
                            "period_us": 100,
                            "exec_us": 10,
                            "deadline_us": 100,
                        }
                    }
                }
            },
        }
        workloads, horizon = self._load_payload(json.dumps(valid))
        self.assertEqual(len(workloads), 1)
        self.assertEqual(horizon, 1000)

        invalid_payloads = [
            "[]",
            json.dumps({"defaults": [], "vms": {}}),
            json.dumps({"defaults": None, "vms": {}}),
            json.dumps({"vms": None}),
            json.dumps({"vms": {"vm": None}}),
            json.dumps({"vms": {"vm": {"vcpus": []}}}),
            json.dumps({"vms": {"vm": {"vcpus": {"0": None}}}}),
            json.dumps(
                {"vms": {"vm": {"vcpus": {"0": {"period_us": True}}}}}
            ),
            json.dumps(
                {"vms": {"vm": {"vcpus": {"0": {"period_us": 100.0}}}}}
            ),
            json.dumps(
                {"vms": {"vm": {"vcpus": {"0": {"period_us": None}}}}}
            ),
            json.dumps(
                {"vms": {"vm": {"vcpus": {"0": {"exec_us": False}}}}}
            ),
            json.dumps(
                {"vms": {"vm": {"vcpus": {"0": {"deadline_us": True}}}}}
            ),
            json.dumps(
                {
                    "horizon_us": True,
                    "vms": {
                        "vm": {
                            "vcpus": {
                                "0": {
                                    "period_us": 100,
                                    "exec_us": 10,
                                    "deadline_us": 100,
                                }
                            }
                        }
                    },
                }
            ),
            json.dumps(
                {
                    "horizon_us": 0,
                    "vms": {
                        "vm": {
                            "vcpus": {
                                "0": {
                                    "period_us": 100,
                                    "exec_us": 10,
                                    "deadline_us": 100,
                                }
                            }
                        }
                    },
                }
            ),
            '{"horizon_us": 1000, "vms": {"vm": {"vcpus": {"0": '
            '{"period_us": NaN, "exec_us": 10, "deadline_us": 10}}}}}',
            '{"horizon_us": 1000, "vms": {"vm": {"vcpus": {"0": '
            '{"period_us": 100, "exec_us": 10, "deadline_us": Infinity}}}}}',
        ]
        for raw in invalid_payloads:
            with self.subTest(payload=raw):
                with self.assertRaises(ValueError):
                    self._load_payload(raw)

    # -------------------------------------------------------- Medium 22
    def test_sporadic_policy_is_not_timesliced_as_round_robin(self) -> None:
        host = simple_host(pcpus=1)
        params = SporadicParams(
            low_priority=5,
            max_replenishments=4,
            replenishment_period_us=1000,
            initial_budget_us=10,
        )
        workloads = [
            Workload("sporadic", 0, 1000, 10, 1000, 10, [0], "s", sporadic=params),
            Workload("rr", 0, 1000, 10, 1000, 10, [0], "r"),
        ]
        result = simulate(
            system_for(host), workloads, 20, rr_quantum_us=1
        )
        sporadic_segments = [
            segment
            for segment in result.pcpus[0].segments
            if segment.vm == "sporadic"
        ]
        self.assertEqual(len(sporadic_segments), 1)
        self.assertEqual(
            (sporadic_segments[0].start, sporadic_segments[0].end), (0, 10)
        )
        self.assertEqual(result.total_missed, 0)
        sporadic_task = next(task for task in result.tasks if task.vm == "sporadic")
        self.assertEqual(sporadic_task.policy, "s")

    def test_sporadic_replenishment_restores_budget_after_period(self) -> None:
        host = simple_host(pcpus=1)
        params = SporadicParams(
            low_priority=5,
            max_replenishments=4,
            replenishment_period_us=1000,
            initial_budget_us=70,
        )
        workloads = [
            Workload("burst", 0, 1000, 200, 1000, 15, [0], "s", sporadic=params),
            Workload("safety", 0, 1000, 50, 200, 10, [0], "f"),
        ]
        result = simulate(system_for(host), workloads, 2000)
        safety = next(task for task in result.tasks if task.vm == "safety")
        self.assertEqual(safety.max_response_us, 120)
        self.assertEqual(result.total_missed, 0)
        safety_segments = [
            (segment.start, segment.end)
            for segment in result.pcpus[0].segments
            if segment.vm == "safety"
        ]
        self.assertEqual(safety_segments, [(70, 120), (1070, 1120)])

    def test_sporadic_back_to_back_jobs_do_not_bundle_replenishments_early(self) -> None:
        host = simple_host(pcpus=1)
        params = SporadicParams(
            low_priority=5,
            max_replenishments=4,
            replenishment_period_us=1000,
            initial_budget_us=100,
        )
        workloads = [
            Workload("burst", 0, 40, 40, 1000, 15, [0], "s", sporadic=params),
            Workload("safety", 0, 1000, 50, 500, 10, [0], "f"),
        ]
        result = simulate(system_for(host), workloads, 1200)
        safety = next(task for task in result.tasks if task.vm == "safety")
        # With per-job replenishment scheduling, only the first job's 40us is
        # restored at 1000us; safety must still get to run before its deadline.
        self.assertEqual(result.safety_missed, 0)
        self.assertLessEqual(safety.max_response_us, 500)
        burst = next(task for task in result.tasks if task.vm == "burst")
        self.assertGreater(burst.runtime_us, 0)

    def test_migrating_switch_cooldown_does_not_create_phantom_ticks(self) -> None:
        host = simple_host(pcpus=2)
        workloads = [
            Workload("b", 0, 1000, 5, 1000, 20, [0], "f"),
            Workload("c", 0, 1000, 6, 1000, 20, [1], "f"),
            Workload("a", 0, 1000, 20, 1000, 10, [0, 1], "f"),
        ]
        result = simulate(
            system_for(host), workloads, 30, switch_overhead_us=3
        )
        pcpu0 = next(p for p in result.pcpus if p.pcpu == 0)
        pcpu1 = next(p for p in result.pcpus if p.pcpu == 1)
        self.assertEqual(
            [(segment.start, segment.end, segment.vm) for segment in pcpu1.segments],
            [(0, 6, "c")],
        )
        switches = [
            segment for segment in pcpu0.segments if segment.vm == "__switch__"
        ]
        self.assertEqual(len(switches), 1)
        self.assertEqual((switches[0].start, switches[0].end), (5, 8))
        a_task = next(task for task in result.tasks if task.vm == "a")
        self.assertEqual(a_task.runtime_us, 20)
        a_segments = [
            (segment.start, segment.end)
            for segment in pcpu0.segments
            if segment.vm == "a"
        ]
        self.assertEqual(a_segments, [(8, 28)])

    def test_hyperperiod_partial_product_is_flagged(self) -> None:
        host = simple_host(pcpus=1)
        workloads = [
            Workload("a", 0, 3, 0, 3, 10, [0], "f"),
            Workload("b", 0, 4_000_000, 0, 4_000_000, 10, [0], "f"),
            Workload("c", 0, 5_000_000, 0, 5_000_000, 10, [0], "f"),
        ]
        self.assertEqual(_compute_hyperperiod(workloads), 12_000_000)
        result = simulate(system_for(host), workloads, 100)
        self.assertEqual(result.hyperperiod_us, 12_000_000)
        self.assertFalse(result.hyperperiod_exact)
        self.assertTrue(result.hyperperiod_truncated)
        self.assertFalse(result.covers_hyperperiod)
        payload = result.to_dict()
        self.assertFalse(payload["hyperperiod_exact"])
        self.assertFalse(payload["covers_hyperperiod"])

    def test_duplicate_vm_names_are_scheduled_independently(self) -> None:
        host = simple_host(pcpus=2)
        workloads = [
            Workload("dup", 0, 1000, 100, 500, 10, [0], "f"),
            Workload("dup", 0, 1000, 100, 500, 10, [1], "f"),
        ]
        result = simulate(system_for(host), workloads, 200)
        tasks = [task for task in result.tasks if task.vm == "dup"]
        self.assertEqual(len(tasks), 2)
        self.assertEqual([task.runtime_us for task in tasks], [100, 100])
        self.assertEqual([task.max_response_us for task in tasks], [100, 100])
        self.assertEqual(result.total_missed, 0)
        for task in tasks:
            self.assertEqual(task.affinity, [0] if task.pcpu == 0 else [1])

    def test_unmodeled_workloads_are_reported_in_result_and_json(self) -> None:
        host = simple_host(pcpus=1)
        workloads = [
            Workload("good", 0, 100, 10, 100, 10, [0], "f"),
            Workload("floating", 0, 100, 10, 100, 10, [], "f"),
            Workload("ghost", 0, 100, 10, 100, 10, [7], "f"),
        ]
        result = simulate(system_for(host), workloads, 200)
        self.assertEqual(
            {workload.vm for workload in result.unmodeled},
            {"floating", "ghost"},
        )
        payload = result.to_dict()
        self.assertEqual(payload["summary"]["unmodeled"], 2)
        self.assertEqual(payload["summary"]["modeled"], 1)
        self.assertEqual(
            {entry["vm"] for entry in payload["unmodeled"]}, {"floating", "ghost"}
        )

    # ------------------------------------------------------------- Low 5
    def test_normalized_policy_handles_whitespace(self) -> None:
        self.assertEqual(_normalized_policy("   "), "r")
        self.assertEqual(_normalized_policy(None), "r")
        self.assertEqual(_normalized_policy(" F "), "f")
        self.assertEqual(_normalized_policy(" S "), "s")

    def test_render_text_counts_migrating_task_in_per_pcpu_misses(self) -> None:
        host = simple_host(pcpus=2)
        workloads = [
            Workload("hog0", 0, 100, 100, 100, 20, [0], "f"),
            Workload("hog1", 0, 100, 100, 100, 20, [1], "f"),
            Workload("mig", 0, 100, 50, 40, 10, [0, 1], "f"),
        ]
        result = simulate(system_for(host), workloads, 100)
        mig = next(task for task in result.tasks if task.vm == "mig")
        self.assertEqual(mig.missed, 1)
        text = render_text(result)
        p0_line = next(line for line in text.splitlines() if "pCPU 0:" in line)
        p1_line = next(line for line in text.splitlines() if "pCPU 1:" in line)
        self.assertIn("missed job(s)", p0_line)
        self.assertIn("missed job(s)", p1_line)


if __name__ == "__main__":
    unittest.main()
