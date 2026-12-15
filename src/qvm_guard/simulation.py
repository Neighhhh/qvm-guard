from __future__ import annotations

import heapq
import json
import math
from collections import deque
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

from .model import HypervisorSystem, SporadicParams

DEFAULT_HORIZON_US = 10_000
DEFAULT_PRIORITY = 10
DEFAULT_RR_QUANTUM_US = 4000
HYPERPERIOD_LIMIT = 10_000_000
MAX_SIMULATED_JOBS = 200_000
MAX_EVENT_STEPS = 1_000_000


@dataclass
class Workload:
    vm: str
    vcpu: int
    period_us: int
    exec_us: int
    deadline_us: int
    priority: int
    affinity: list[int]
    policy: str | None = None
    criticality: str | None = None
    partition: str | None = None
    sporadic: SporadicParams | None = None

    def label(self) -> str:
        return f"{self.vm}/vCPU{self.vcpu}"


@dataclass
class Job:
    workload: Workload
    job_id: int
    release: int
    deadline: int
    remaining: int
    completed_at: int | None = None
    missed: bool = False
    last_pcpu: int | None = None
    last_run: int | None = None
    rr_used: int = 0
    workload_index: int = -1
    band_priority: int | None = None


@dataclass
class _SporadicState:
    params: SporadicParams
    budget_remaining: int
    replenishments: deque[tuple[int, int]] = field(default_factory=deque)
    active_start: int | None = None
    active_consumed: int = 0

    def replenish(self, now: int) -> None:
        while self.replenishments and self.replenishments[0][0] <= now:
            _, amount = self.replenishments.popleft()
            self.budget_remaining = min(
                self.params.initial_budget_us, self.budget_remaining + amount
            )

    def flush_active(self) -> None:
        if self.active_start is None or self.active_consumed <= 0:
            self.active_start = None
            self.active_consumed = 0
            return
        repl_time = self.active_start + self.params.replenishment_period_us
        amount = self.active_consumed
        max_repl = max(1, self.params.max_replenishments)
        if len(self.replenishments) >= max_repl and self.replenishments:
            # Coalesce the excess replenishment into the latest pending one
            # instead of accumulating unbounded queue entries.  Never move a
            # replenishment earlier than either its own scheduled time or the
            # entry it is merged with.
            prev_time, prev_amount = self.replenishments.pop()
            self.replenishments.append(
                (max(prev_time, repl_time), prev_amount + amount)
            )
        else:
            self.replenishments.append((repl_time, amount))
        self.active_start = None
        self.active_consumed = 0


@dataclass
class Segment:
    pcpu: int
    start: int
    end: int
    vm: str
    vcpu: int
    workload_index: int = -1

    def to_dict(self) -> dict:
        return {
            "pcpu": self.pcpu,
            "start": self.start,
            "end": self.end,
            "vm": self.vm,
            "vcpu": self.vcpu,
        }


@dataclass
class DeadlineEvent:
    pcpu: int
    time_us: int
    vm: str
    vcpu: int
    missed: bool
    criticality: str | None = None

    def to_dict(self) -> dict:
        return {
            "pcpu": self.pcpu,
            "time_us": self.time_us,
            "vm": self.vm,
            "vcpu": self.vcpu,
            "missed": self.missed,
            "criticality": self.criticality,
        }


@dataclass
class TaskStats:
    vm: str
    vcpu: int
    pcpu: int | None
    affinity: list[int]
    criticality: str | None
    priority: int
    period_us: int
    exec_us: int
    deadline_us: int
    jobs: int
    on_time: int
    late: int
    unfinished: int
    missed: int
    runtime_us: int
    max_response_us: int
    wcrt_us: int | None = None
    slack_us: int = 0
    partition: str | None = None
    policy: str = "r"

    def to_dict(self) -> dict:
        return {
            "vm": self.vm,
            "vcpu": self.vcpu,
            "pcpu": self.pcpu,
            "affinity": self.affinity,
            "criticality": self.criticality,
            "priority": self.priority,
            "period_us": self.period_us,
            "exec_us": self.exec_us,
            "deadline_us": self.deadline_us,
            "jobs": self.jobs,
            "on_time": self.on_time,
            "late": self.late,
            "unfinished": self.unfinished,
            "missed": self.missed,
            "runtime_us": self.runtime_us,
            "max_response_us": self.max_response_us,
            "wcrt_us": self.wcrt_us,
            "slack_us": self.slack_us,
            "partition": self.partition,
            "policy": self.policy,
        }


@dataclass
class PcpuStats:
    pcpu: int
    utilization: float
    segments: list[Segment] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "pcpu": self.pcpu,
            "utilization": self.utilization,
            "segments": [segment.to_dict() for segment in self.segments],
        }


@dataclass
class SimulationResult:
    horizon_us: int
    workloads: list[Workload]
    tasks: list[TaskStats]
    pcpus: list[PcpuStats]
    unmodeled: list[Workload] = field(default_factory=list)
    rr_quantum_us: int = DEFAULT_RR_QUANTUM_US
    hyperperiod_us: int = 0
    aps_active: bool = False
    aps_window_us: int = 1000
    sporadic_active: bool = False
    switch_overhead_us: int = 0
    deadline_events: list[DeadlineEvent] = field(default_factory=list)
    hyperperiod_exact: bool = True

    @property
    def hyperperiod_complete(self) -> bool:
        return self.hyperperiod_exact

    @property
    def hyperperiod_truncated(self) -> bool:
        return not self.hyperperiod_exact

    @property
    def hyperperiod_partial(self) -> bool:
        return not self.hyperperiod_exact

    @property
    def total_missed(self) -> int:
        return sum(task.missed for task in self.tasks)

    @property
    def missed_tasks(self) -> list[TaskStats]:
        return [task for task in self.tasks if task.missed]

    @property
    def safety_missed(self) -> int:
        return sum(task.missed for task in self.tasks if task.criticality == "safety")

    @property
    def covers_hyperperiod(self) -> bool:
        if self.hyperperiod_us == 0:
            return True
        return self.hyperperiod_exact and self.horizon_us >= self.hyperperiod_us

    def to_dict(self) -> dict:
        return {
            "horizon_us": self.horizon_us,
            "hyperperiod_us": self.hyperperiod_us,
            "hyperperiod_exact": self.hyperperiod_exact,
            "hyperperiod_complete": self.hyperperiod_exact,
            "hyperperiod_truncated": not self.hyperperiod_exact,
            "hyperperiod_partial": not self.hyperperiod_exact,
            "covers_hyperperiod": self.covers_hyperperiod,
            "aps_active": self.aps_active,
            "aps_window_us": self.aps_window_us,
            "sporadic_active": self.sporadic_active,
            "switch_overhead_us": self.switch_overhead_us,
            "tasks": [task.to_dict() for task in self.tasks],
            "pcpus": [pcpu.to_dict() for pcpu in self.pcpus],
            "deadline_events": [event.to_dict() for event in self.deadline_events],
            "unmodeled": [
                {
                    "vm": workload.vm,
                    "vcpu": workload.vcpu,
                    "priority": workload.priority,
                    "period_us": workload.period_us,
                    "exec_us": workload.exec_us,
                    "deadline_us": workload.deadline_us,
                }
                for workload in self.unmodeled
            ],
            "rr_quantum_us": self.rr_quantum_us,
            "summary": {
                "modeled": len(self.tasks) - len(self.unmodeled),
                "unmodeled": len(self.unmodeled),
                "missed": self.total_missed,
                "safety_missed": self.safety_missed,
                "missed_tasks": len(self.missed_tasks),
                "hyperperiod_us": self.hyperperiod_us,
                "hyperperiod_exact": self.hyperperiod_exact,
                "aps_active": self.aps_active,
                "sporadic_active": self.sporadic_active,
            },
        }


def _lookup(section: dict, vm_name: str, vcpu_index: int) -> dict:
    vm_section = section.get(vm_name, {})
    if not isinstance(vm_section, dict):
        return {}
    vcpus = vm_section.get("vcpus", {})
    if not isinstance(vcpus, dict):
        return {}
    entry = vcpus.get(str(vcpu_index), {})
    return entry if isinstance(entry, dict) else {}


def _reject_json_constant(token: str):
    raise ValueError(f"non-finite JSON number is not allowed: {token}")


def _strict_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{label} must be a finite integer")
    return value


def load_workloads(path: Path, system: HypervisorSystem) -> tuple[list[Workload], int]:
    try:
        payload = json.loads(
            path.read_text(encoding="utf-8"),
            parse_constant=_reject_json_constant,
        )
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"{path}: invalid workload JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: workloads must be a JSON object")

    if "defaults" in payload:
        defaults = payload["defaults"]
        if not isinstance(defaults, dict):
            raise ValueError(f"{path}: 'defaults' must be an object")
    else:
        defaults = {}
    for field_name in ("period_us", "exec_us", "deadline_us"):
        if field_name in defaults:
            parsed = _strict_int(defaults[field_name], f"{path}: defaults.{field_name}")
            if field_name in ("period_us", "deadline_us") and parsed <= 0:
                raise ValueError(
                    f"{path}: defaults.{field_name} must be positive"
                )
            if field_name == "exec_us" and parsed < 0:
                raise ValueError(
                    f"{path}: defaults.exec_us must be non-negative"
                )

    if "vms" in payload:
        vms = payload["vms"]
        if not isinstance(vms, dict):
            raise ValueError(f"{path}: 'vms' must be an object")
    else:
        vms = {}

    # Validate the schema of every declared VM/vCPU entry strictly, even when
    # it does not correspond to a vCPU in the current system model.
    for vm_key, vm_section in vms.items():
        if not isinstance(vm_key, str):
            raise ValueError(f"{path}: VM names in 'vms' must be strings")
        if not isinstance(vm_section, dict):
            raise ValueError(f"{path}: vms[{vm_key!r}] must be an object")
        if "vcpus" in vm_section:
            vcpus_section = vm_section["vcpus"]
            if not isinstance(vcpus_section, dict):
                raise ValueError(
                    f"{path}: vms[{vm_key!r}].vcpus must be an object"
                )
            for vcpu_key, entry in vcpus_section.items():
                if not isinstance(vcpu_key, str):
                    raise ValueError(
                        f"{path}: vms[{vm_key!r}].vcpus keys must be strings"
                    )
                if not isinstance(entry, dict):
                    raise ValueError(
                        f"{path}: vms[{vm_key!r}].vcpus[{vcpu_key!r}] must be an object"
                    )
                for field_name in ("period_us", "exec_us", "deadline_us"):
                    if field_name in entry:
                        parsed = _strict_int(
                            entry[field_name],
                            f"{path}: vms[{vm_key!r}].vcpus[{vcpu_key!r}].{field_name}",
                        )
                        if field_name in ("period_us", "deadline_us") and parsed <= 0:
                            raise ValueError(
                                f"{path}: vms[{vm_key!r}].vcpus[{vcpu_key!r}].{field_name} must be positive"
                            )
                        if field_name == "exec_us" and parsed < 0:
                            raise ValueError(
                                f"{path}: vms[{vm_key!r}].vcpus[{vcpu_key!r}].exec_us must be non-negative"
                            )

    workloads: list[Workload] = []
    for vm in system.vms:
        for vcpu in vm.vcpus:
            entry = _lookup(vms, vm.name, vcpu.index)
            merged = {**defaults, **entry}
            if not merged:
                continue

            label = f"{path}: {vm.name}/vCPU{vcpu.index}"
            period_us = _strict_int(merged.get("period_us", 0), f"{label}.period_us")
            exec_us = _strict_int(merged.get("exec_us", 0), f"{label}.exec_us")
            raw_deadline = merged.get("deadline_us", period_us)
            deadline_us = _strict_int(raw_deadline, f"{label}.deadline_us")
            if period_us <= 0:
                raise ValueError(f"{label} has a non-positive period_us")
            if exec_us < 0:
                raise ValueError(f"{label} has a negative exec_us")
            if deadline_us <= 0:
                raise ValueError(f"{label} has a non-positive deadline_us")

            affinity = sorted(vcpu.pcpus(system.host))
            if not affinity:
                affinity = list(range(system.host.pcpus))

            workloads.append(
                Workload(
                    vm=vm.name,
                    vcpu=vcpu.index,
                    period_us=period_us,
                    exec_us=exec_us,
                    deadline_us=deadline_us,
                    priority=vcpu.priority if vcpu.priority is not None else DEFAULT_PRIORITY,
                    affinity=affinity,
                    policy=vcpu.policy,
                    criticality=system.host.criticality.get(vm.name),
                    partition=vcpu.partition,
                    sporadic=vcpu.sporadic,
                )
            )

    if "horizon_us" in payload:
        horizon_us = _strict_int(payload["horizon_us"], f"{path}: horizon_us")
        if horizon_us <= 0:
            raise ValueError(f"{path}: horizon_us must be positive")
    else:
        max_period = max((workload.period_us for workload in workloads), default=1000)
        horizon_us = max(DEFAULT_HORIZON_US, max_period * 10)

    return workloads, horizon_us


def _append_segment_range(
    segments: list[Segment],
    last_by_pcpu: dict[int, Segment],
    pcpu: int,
    start: int,
    end: int,
    vm: str,
    vcpu: int,
    workload_index: int = -1,
) -> None:
    if end <= start:
        return
    last = last_by_pcpu.get(pcpu)
    if (
        last is not None
        and last.vm == vm
        and last.vcpu == vcpu
        and last.workload_index == workload_index
        and last.end == start
    ):
        last.end = end
    else:
        segment = Segment(
            pcpu=pcpu,
            start=start,
            end=end,
            vm=vm,
            vcpu=vcpu,
            workload_index=workload_index,
        )
        segments.append(segment)
        last_by_pcpu[pcpu] = segment


def _is_rr(policy: str | None) -> bool:
    if policy is None:
        return True
    lower = policy.strip().lower()
    if not lower:
        return True
    # Explicit FIFO and sporadic servers are not round-robin timesliced.
    return lower[0] not in ("f", "s")


def _normalized_policy(policy: str | None) -> str:
    if not policy:
        return "r"
    stripped = policy.strip().lower()
    if not stripped:
        return "r"
    return stripped[0]


def _compute_hyperperiod_info(workloads: list[Workload]) -> tuple[int, bool]:
    periods = sorted({w.period_us for w in workloads if w.period_us > 0})
    if not periods:
        return 0, True
    value = periods[0]
    for index, period in enumerate(periods[1:], start=1):
        value = math.lcm(value, period)
        if value > HYPERPERIOD_LIMIT:
            remaining = periods[index + 1 :]
            exact = all(value % rest == 0 for rest in remaining)
            return value, exact
    return value, True


def _compute_hyperperiod(workloads: list[Workload]) -> int:
    return _compute_hyperperiod_info(workloads)[0]


def _compute_analytical_wcrt_by_index(
    workloads: list[Workload],
    aps_active: bool,
    sporadic_active: bool,
    switch_overhead_us: int,
    num_pcpus: int | None = None,
) -> dict[int, int | None]:
    """Compute fixed-priority response-time WCRT for pinned single-pCPU tasks.

    Returns ``None`` when closed-form RTA does not apply (migrating tasks,
    APS/sporadic servers, invalid pCPUs), when the processor is overloaded on
    the task's priority level, or when the fixed point exceeds the task's
    period and would require a level-i busy-period analysis.
    """
    result: dict[int, int | None] = {index: None for index in range(len(workloads))}
    if aps_active or sporadic_active:
        return result

    pcpu_users: dict[object, list[int]] = {}
    for index, workload in enumerate(workloads):
        for pcpu in workload.affinity:
            pcpu_users.setdefault(pcpu, []).append(index)

    for index, workload in enumerate(workloads):
        if len(workload.affinity) != 1:
            result[index] = None
            continue
        pcpu = workload.affinity[0]
        if (
            isinstance(pcpu, bool)
            or not isinstance(pcpu, int)
            or pcpu < 0
            or (num_pcpus is not None and pcpu >= num_pcpus)
        ):
            result[index] = None
            continue
        peers = pcpu_users.get(pcpu, [])
        if any(len(workloads[peer].affinity) != 1 for peer in peers):
            result[index] = None
            continue
        if workload.exec_us == 0:
            result[index] = 0
            continue
        if workload.period_us <= 0 or workload.deadline_us <= 0:
            result[index] = None
            continue

        higher: list[tuple[int, Workload]] = []
        periodic_equal: list[tuple[int, Workload]] = []
        blocking_equal: list[tuple[int, Workload]] = []
        other_peers: list[tuple[int, Workload]] = []
        unschedulable = False
        self_rr = _is_rr(workload.policy)
        for peer_index in peers:
            if peer_index == index:
                continue
            peer = workloads[peer_index]
            if peer.exec_us <= 0:
                continue
            other_peers.append((peer_index, peer))
            if peer.priority > workload.priority:
                higher.append((peer_index, peer))
            elif peer.priority == workload.priority:
                peer_rr = _is_rr(peer.policy)
                if self_rr != peer_rr:
                    # Mixed equal-priority RR and FIFO has no closed-form
                    # fixed-priority RTA bound.
                    unschedulable = True
                    break
                if self_rr:
                    if switch_overhead_us > 0:
                        # Equal-priority RR with non-zero switch overhead needs
                        # a full busy-period analysis.
                        unschedulable = True
                        break
                    periodic_equal.append((peer_index, peer))
                else:
                    # Same-priority FIFO threads are non-preemptive. Include
                    # every same-priority FIFO peer conservatively: without a
                    # known ready-queue order any peer can block one job.
                    blocking_equal.append((peer_index, peer))
        if unschedulable:
            result[index] = None
            continue

        periodic = higher + periodic_equal
        if any(peer.period_us <= 0 for _, peer in periodic):
            result[index] = None
            continue

        overhead = switch_overhead_us
        utilization = Fraction(workload.exec_us + overhead, workload.period_us)
        for _, peer in periodic:
            utilization += Fraction(peer.exec_us + 2 * overhead, peer.period_us)
        if utilization > 1:
            result[index] = None
            continue

        blocking = sum(peer.exec_us for _, peer in blocking_equal)
        if len(blocking_equal) > 1:
            blocking += (len(blocking_equal) - 1) * overhead
        # A task release may land in the middle of another peer's context
        # switch on a shared pCPU and wait up to switch_overhead_us - 1 extra
        # microseconds for that switch to finish.
        mid_switch_blocking = overhead - 1 if overhead > 0 and other_peers else 0

        base_response = workload.exec_us + overhead + blocking + mid_switch_blocking
        response = base_response
        converged = False
        for _ in range(4096):
            interference = 0
            for _, peer in periodic:
                count = (response + peer.period_us - 1) // peer.period_us
                interference += count * (peer.exec_us + 2 * overhead)
            next_response = base_response + interference
            if next_response == response:
                converged = True
                break
            if next_response > workload.period_us:
                break
            response = next_response
        if converged and response <= workload.period_us:
            result[index] = response
        else:
            result[index] = None
    return result


def _compute_analytical_wcrt(
    workloads: list[Workload],
    aps_active: bool,
    sporadic_active: bool,
    switch_overhead_us: int,
    num_pcpus: int | None = None,
) -> dict[tuple[str, int], int | None]:
    """Backward-compatible wrapper keyed by ``(vm, vcpu)``."""
    by_index = _compute_analytical_wcrt_by_index(
        workloads,
        aps_active=aps_active,
        sporadic_active=sporadic_active,
        switch_overhead_us=switch_overhead_us,
        num_pcpus=num_pcpus,
    )
    result: dict[tuple[str, int], int | None] = {}
    for index, workload in enumerate(workloads):
        result[(workload.vm, workload.vcpu)] = by_index[index]
    return result


class _ApsHistory:
    """Sliding-window APS usage for one ``(pcpu, partition)`` pair.

    ``intervals`` stores half-open tick ranges ``[start, end)`` of execution
    within the current sliding window.
    """

    __slots__ = ("intervals", "used")

    def __init__(self) -> None:
        self.intervals: deque[list[int]] = deque()
        self.used = 0

    def advance(self, now: int, window_us: int) -> None:
        low = now - window_us + 1
        intervals = self.intervals
        while intervals and intervals[0][1] <= low:
            start, end = intervals.popleft()
            self.used -= end - start
        if intervals and intervals[0][0] < low:
            old_start = intervals[0][0]
            intervals[0][0] = low
            self.used -= low - old_start

    def record(self, start: int, end: int) -> None:
        if end <= start:
            return
        intervals = self.intervals
        if intervals and intervals[-1][1] >= start:
            if intervals[-1][1] == start:
                intervals[-1][1] = end
                self.used += end - start
            else:
                # Overlap (or out-of-order record) should not normally occur,
                # merge defensively.
                prev = intervals[-1]
                if end > prev[1]:
                    self.used += end - max(start, prev[1])
                    prev[1] = end
        else:
            intervals.append([start, end])
            self.used += end - start

    def count_ticks_le(self, limit: int) -> int:
        total = 0
        for start, end in self.intervals:
            if end - 1 <= limit:
                total += end - start
            elif start <= limit:
                total += limit - start + 1
                break
            else:
                break
        return total

    def kth_oldest_tick(self, kth: int) -> int:
        for start, end in self.intervals:
            count = end - start
            if kth <= count:
                return start + kth - 1
            kth -= count
        raise IndexError("kth tick outside APS history")

    def max_run_ticks(
        self, now: int, budget: int, window_us: int, limit: int
    ) -> int:
        if limit <= 0 or budget <= 0:
            return 0
        # With a sliding window of W ticks, at most W-1 ticks of usage can be
        # active before any tick once the window is full.  If the budget
        # exceeds that, continuous execution is never blocked.
        if budget > window_us - 1:
            return limit
        # For a run of L consecutive ticks starting at ``now``, the last tick
        # is at x = now + L - 1.  Active usage before that tick is monotonic
        # in L and is:
        #   used - #old_ticks <= x-W + (L-1)    (for L <= W)
        # The limit L is therefore found by binary search.
        def allowed(length: int) -> bool:
            if length <= 0:
                return True
            x = now + length - 1
            expired = self.count_ticks_le(x - window_us)
            return (self.used - expired + (length - 1)) < budget

        high = min(limit, window_us)
        if allowed(high):
            # For budget <= W-1, L=W is guaranteed blocked at the latest;
            # high==window_us can only be allowed if limit<W (then return
            # limit) or budget > W-1 (handled above).
            if high == limit:
                return limit
            return window_us - 1
        low = 0
        high_false = high
        while low + 1 < high_false:
            mid = (low + high_false) // 2
            if allowed(mid):
                low = mid
            else:
                high_false = mid
        return low

    def rescue_time(self, now: int, budget: int, window_us: int) -> int | None:
        if budget <= 0:
            return None
        if self.used < budget:
            return now
        needed = self.used - budget + 1
        tick = self.kth_oldest_tick(needed)
        return tick + window_us


def _strict_int_arg(name: str, value: object, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if minimum is not None and value < minimum:
        if minimum == 1:
            raise ValueError(f"{name} must be positive")
        raise ValueError(f"{name} must be at least {minimum}")
    return value


def simulate(
    system: HypervisorSystem,
    workloads: list[Workload],
    horizon_us: int,
    rr_quantum_us: int = DEFAULT_RR_QUANTUM_US,
    aps_window_us: int | None = None,
    switch_overhead_us: int = 0,
) -> SimulationResult:
    horizon_us = _strict_int_arg("horizon_us", horizon_us, minimum=1)
    rr_quantum_us = _strict_int_arg("rr_quantum_us", rr_quantum_us, minimum=1)
    switch_overhead_us = _strict_int_arg(
        "switch_overhead_us", switch_overhead_us, minimum=0
    )

    host = system.host
    num_pcpus = int(getattr(host, "pcpus", 0))
    if num_pcpus < 0:
        raise ValueError("host.pcpus must be non-negative")

    if aps_window_us is None:
        raw_window = getattr(host, "aps_window_us", None)
        window_us = 1000 if raw_window is None else raw_window
    else:
        window_us = aps_window_us
    window_us = _strict_int_arg("aps_window_us", window_us, minimum=1)

    workloads = list(workloads)
    for workload in workloads:
        label = workload.label()
        _strict_int_arg(f"{label}.period_us", workload.period_us, minimum=1)
        _strict_int_arg(f"{label}.exec_us", workload.exec_us, minimum=0)
        _strict_int_arg(f"{label}.deadline_us", workload.deadline_us, minimum=1)
        _strict_int_arg(f"{label}.priority", workload.priority)
        if workload.sporadic is not None:
            _strict_int_arg(
                f"{label}.sporadic.low_priority", workload.sporadic.low_priority
            )
            _strict_int_arg(
                f"{label}.sporadic.max_replenishments",
                workload.sporadic.max_replenishments,
                minimum=0,
            )
            _strict_int_arg(
                f"{label}.sporadic.replenishment_period_us",
                workload.sporadic.replenishment_period_us,
                minimum=1,
            )
            _strict_int_arg(
                f"{label}.sporadic.initial_budget_us",
                workload.sporadic.initial_budget_us,
                minimum=0,
            )

    estimated_jobs = sum(
        (horizon_us + workload.period_us - 1) // workload.period_us
        for workload in workloads
    )
    if estimated_jobs > MAX_SIMULATED_JOBS:
        raise ValueError(
            f"simulation too large: {estimated_jobs} job releases exceeds limit "
            f"{MAX_SIMULATED_JOBS}; reduce horizon_us or increase periods"
        )

    host_aps = getattr(host, "aps_partitions", None) or {}
    if not isinstance(host_aps, dict):
        raise ValueError("host.aps_partitions must be an object")
    aps_pcts: dict[str, float] = {}
    for name, meta in host_aps.items():
        if isinstance(meta, dict):
            raw_pct = meta.get("budget_percent", 0.0)
        else:
            raw_pct = meta
        if isinstance(raw_pct, bool) or not isinstance(raw_pct, (int, float)):
            raise ValueError(
                f"APS partition {name!r} budget_percent must be a finite number"
            )
        try:
            pct = float(raw_pct)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                f"APS partition {name!r} budget_percent must be a finite number"
            ) from exc
        if not math.isfinite(pct) or pct < 0:
            raise ValueError(
                f"APS partition {name!r} budget_percent must be a finite non-negative number"
            )
        aps_pcts[str(name)] = pct

    def _budget_ticks(percent: float) -> int:
        if percent <= 0:
            return 0
        return max(1, int(round(window_us * percent / 100.0)))

    aps_budgets: dict[str, int] = {
        name: _budget_ticks(pct) for name, pct in aps_pcts.items()
    }
    residual_percent = max(0.0, 100.0 - sum(aps_pcts.values()))
    if "System" not in aps_budgets:
        aps_budgets["System"] = _budget_ticks(residual_percent)

    aps_active = bool(host_aps) and any(
        (workload.partition in host_aps)
        or (workload.partition is None and "System" in host_aps)
        for workload in workloads
    )

    def effective_partition(workload: Workload) -> str | None:
        if not aps_active:
            return None
        if workload.partition in aps_budgets:
            return workload.partition
        # Unpartitioned (None) and unknown partition names fall back to the
        # QNX System residual partition, rather than bypassing APS entirely.
        return "System"

    sporadic_states: dict[int, _SporadicState] = {}
    for wi, workload in enumerate(workloads):
        if workload.sporadic is not None:
            sporadic_states[wi] = _SporadicState(
                params=workload.sporadic,
                budget_remaining=max(0, int(workload.sporadic.initial_budget_us)),
            )
    sporadic_active = bool(sporadic_states)

    valid_affinity: list[list[int]] = []
    unmodeled: list[Workload] = []
    for workload in workloads:
        affinity: list[int] = []
        seen: set[int] = set()
        for pcpu in workload.affinity:
            if (
                isinstance(pcpu, bool)
                or not isinstance(pcpu, int)
                or pcpu < 0
                or pcpu >= num_pcpus
                or pcpu in seen
            ):
                continue
            seen.add(pcpu)
            affinity.append(pcpu)
        valid_affinity.append(affinity)
        if not affinity:
            unmodeled.append(workload)

    aps_histories: dict[tuple[int, str], _ApsHistory] = {}

    def aps_in_budget(pcpu: int, partition: str | None, now: int) -> bool:
        if not aps_active or partition is None:
            return True
        budget = aps_budgets.get(partition)
        if budget is None:
            return True
        history = aps_histories.get((pcpu, partition))
        if history is None:
            return budget > 0
        history.advance(now, window_us)
        return history.used < budget

    def aps_record(pcpu: int, partition: str | None, start: int, end: int) -> None:
        if not aps_active or partition is None:
            return
        if partition not in aps_budgets:
            return
        history = aps_histories.get((pcpu, partition))
        if history is None:
            history = _ApsHistory()
            aps_histories[(pcpu, partition)] = history
        history.record(start, end)

    def effective_priority(job: Job) -> int:
        state = sporadic_states.get(job.workload_index)
        if state is not None:
            if state.budget_remaining > 0:
                return job.workload.priority
            return state.params.low_priority
        return job.workload.priority

    jobs_by_wl: list[list[Job]] = [[] for _ in workloads]
    runtime_by_wl = [0] * len(workloads)
    current_jobs: list[Job | None] = [None] * len(workloads)
    waiting_jobs: list[deque[Job]] = [deque() for _ in workloads]
    bands: dict[int, deque[Job]] = {}
    release_heap: list[tuple[int, int]] = [
        (0, wi) for wi in range(len(workloads))
    ]
    heapq.heapify(release_heap)
    job_counter = 0

    def _remove_from_band(job: Job) -> None:
        priority = job.band_priority
        if priority is None:
            return
        band = bands.get(priority)
        if band is not None:
            for idx, candidate in enumerate(band):
                if candidate is job:
                    del band[idx]
                    break
            if not band:
                bands.pop(priority, None)
        job.band_priority = None

    def _add_to_band(job: Job, priority: int) -> None:
        job.band_priority = priority
        bands.setdefault(priority, deque()).append(job)

    def process_releases(now: int) -> None:
        nonlocal job_counter
        while release_heap and release_heap[0][0] <= now:
            release, wi = heapq.heappop(release_heap)
            workload = workloads[wi]
            job = Job(
                workload=workload,
                job_id=job_counter,
                release=release,
                deadline=release + workload.deadline_us,
                remaining=workload.exec_us,
                workload_index=wi,
            )
            job_counter += 1
            jobs_by_wl[wi].append(job)
            if workload.exec_us == 0:
                job.completed_at = release
            else:
                waiting_jobs[wi].append(job)
            next_release = release + workload.period_us
            if next_release < horizon_us:
                heapq.heappush(release_heap, (next_release, wi))

    def admit_waiting(now: int) -> None:
        candidates: list[Job] = []
        for wi in range(len(workloads)):
            if current_jobs[wi] is not None:
                continue
            queue = waiting_jobs[wi]
            if queue:
                candidates.append(queue.popleft())
        candidates.sort(key=lambda item: (item.release, item.job_id))
        for job in candidates:
            current_jobs[job.workload_index] = job
            _add_to_band(job, effective_priority(job))

    def sync_band_priorities() -> None:
        for job in current_jobs:
            if job is None:
                continue
            desired = effective_priority(job)
            if job.band_priority != desired:
                _remove_from_band(job)
                _add_to_band(job, desired)

    segments: list[Segment] = []
    last_segments: dict[int, Segment] = {}
    last_owner: list[int | None] = [None] * num_pcpus
    switch_remaining: list[int] = [0] * num_pcpus
    switch_target: list[int | None] = [None] * num_pcpus

    time = 0
    iterations = 0
    while time < horizon_us:
        iterations += 1
        if iterations > MAX_EVENT_STEPS:
            raise ValueError(
                f"simulation exceeded event limit ({MAX_EVENT_STEPS})"
            )
        now = time
        process_releases(now)
        for state in sporadic_states.values():
            state.replenish(now)
        admit_waiting(now)
        sync_band_priorities()
        for history in aps_histories.values():
            history.advance(now, window_us)

        switching_pcpus = {
            pcpu
            for pcpu in range(num_pcpus)
            if switch_remaining[pcpu] > 0
        }
        reserved_wis = {
            target
            for pcpu, target in enumerate(switch_target)
            if pcpu in switching_pcpus and target is not None
        }
        free_pcpus = {
            pcpu
            for pcpu in range(num_pcpus)
            if switch_remaining[pcpu] == 0
        }

        assignments: dict[int, tuple[Job | None, str]] = {}
        for pcpu in switching_pcpus:
            assignments[pcpu] = (None, "switch")

        order: list[Job] = []
        for priority in sorted(bands.keys(), reverse=True):
            band = bands.get(priority)
            if band:
                order.extend(list(band))

        busy_wis: set[int] = set(reserved_wis)

        def pick_pcpu(job: Job, candidates: list[int]) -> int:
            if job.last_pcpu in candidates:
                return job.last_pcpu  # type: ignore[return-value]
            return min(candidates)

        free = set(free_pcpus)
        # Pass 1: assign only jobs that are in-budget on the specific candidate
        # pCPU for their APS partition, in priority order.
        for job in order:
            wi = job.workload_index
            if wi in busy_wis or job.completed_at is not None or job.remaining <= 0:
                continue
            allowed = [pcpu for pcpu in valid_affinity[wi] if pcpu in free]
            if not allowed:
                continue
            if aps_active:
                part = effective_partition(job.workload)
                allowed = [
                    pcpu for pcpu in allowed if aps_in_budget(pcpu, part, now)
                ]
                if not allowed:
                    continue
                mode = "in_budget"
            else:
                mode = "run"
            pcpu = pick_pcpu(job, allowed)
            free.remove(pcpu)
            busy_wis.add(wi)
            assignments[pcpu] = (job, mode)

        # Pass 2: work-conserving free-time borrowing onto leftover pCPUs for
        # jobs that are out-of-budget on every candidate pCPU.
        for job in order:
            wi = job.workload_index
            if wi in busy_wis or job.completed_at is not None or job.remaining <= 0:
                continue
            allowed = [pcpu for pcpu in valid_affinity[wi] if pcpu in free]
            if not allowed:
                continue
            pcpu = pick_pcpu(job, allowed)
            free.remove(pcpu)
            busy_wis.add(wi)
            assignments[pcpu] = (job, "borrow" if aps_active else "run")

        # Convert assignments whose pCPU owner changes into context-switch
        # transitions.  The switch target is bound to that pCPU and cannot
        # migrate midway through the switch overhead.
        for pcpu in sorted(assignments.keys()):
            job, mode = assignments[pcpu]
            if mode == "switch" or job is None:
                continue
            wi = job.workload_index
            previous = last_owner[pcpu]
            if (
                switch_overhead_us > 0
                and previous is not None
                and previous != wi
            ):
                last_owner[pcpu] = wi
                switch_remaining[pcpu] = switch_overhead_us
                switch_target[pcpu] = wi
                job.last_pcpu = pcpu
                assignments[pcpu] = (job, "switch")
            else:
                if previous != wi:
                    last_owner[pcpu] = wi

        # End any sporadic active interval whose vCPU will not run at normal
        # priority during the upcoming chunk.
        running_normal_wis: set[int] = set()
        for job, mode in assignments.values():
            if job is None or mode == "switch":
                continue
            state = sporadic_states.get(job.workload_index)
            if state is not None and state.budget_remaining > 0:
                running_normal_wis.add(job.workload_index)
        for wi, state in sporadic_states.items():
            if wi not in running_normal_wis and state.active_start is not None:
                state.flush_active()

        step = horizon_us - now
        if release_heap:
            next_release = release_heap[0][0]
            if next_release > now:
                step = min(step, next_release - now)
        for state in sporadic_states.values():
            if state.replenishments:
                due = state.replenishments[0][0]
                event_time = due if due > now else now + 1
                step = min(step, max(1, event_time - now))

        for pcpu in sorted(assignments.keys()):
            job, mode = assignments[pcpu]
            if mode == "switch":
                step = min(step, max(1, switch_remaining[pcpu]))
                continue
            if job is None:
                continue
            wi = job.workload_index
            workload = job.workload
            step = min(step, job.remaining)

            if _is_rr(workload.policy):
                band = bands.get(job.band_priority)
                if band is not None and any(
                    other is not job
                    and pcpu in valid_affinity[other.workload_index]
                    for other in band
                ):
                    remaining_quantum = rr_quantum_us - job.rr_used
                    if remaining_quantum <= 0:
                        remaining_quantum = 1
                    step = min(step, remaining_quantum)

            state = sporadic_states.get(wi)
            if state is not None and state.budget_remaining > 0:
                step = min(step, state.budget_remaining)

            if aps_active and mode == "in_budget":
                part = effective_partition(workload)
                budget = aps_budgets.get(part, 0) if part is not None else 0
                history = aps_histories.get((pcpu, part)) if part is not None else None
                if budget > 0:
                    if history is None:
                        if budget > window_us - 1:
                            max_run = step
                        else:
                            max_run = min(step, budget)
                    else:
                        max_run = history.max_run_ticks(
                            now, budget, window_us, step
                        )
                    step = min(step, max_run)
                else:
                    step = min(step, 1)

        # When an out-of-budget partition's oldest usage ages out, a protected
        # (in-budget) task may become eligible to preempt a running task.  Add
        # these rescue events to the chunk limit.
        if aps_active and aps_histories:
            part_priority_by_pcpu: dict[int, dict[str, int]] = {}
            for job in order:
                wi = job.workload_index
                part = effective_partition(job.workload)
                if part is None:
                    continue
                priority = effective_priority(job)
                for pcpu in valid_affinity[wi]:
                    by_part = part_priority_by_pcpu.setdefault(pcpu, {})
                    if part not in by_part or priority > by_part[part]:
                        by_part[part] = priority
            for (hist_pcpu, part), history in aps_histories.items():
                budget = aps_budgets.get(part, 0)
                if budget <= 0 or history.used < budget:
                    continue
                candidates = part_priority_by_pcpu.get(hist_pcpu, {})
                assignment = assignments.get(hist_pcpu)
                if assignment is None:
                    # Idle pCPU: a ready job of this partition could migrate
                    # here (becoming in-budget) when the history ages out.
                    if part not in candidates:
                        continue
                    rescue = history.rescue_time(now, budget, window_us)
                    if rescue is not None and rescue > now:
                        step = min(step, rescue - now)
                    continue
                job, mode = assignment
                if job is None or mode == "switch":
                    continue
                owner_part = effective_partition(job.workload)
                if part == owner_part:
                    continue
                owner_priority = effective_priority(job)
                candidate_priority = candidates.get(part)
                if candidate_priority is None:
                    continue
                if mode == "borrow" or candidate_priority >= owner_priority:
                    rescue = history.rescue_time(now, budget, window_us)
                    if rescue is not None and rescue > now:
                        step = min(step, rescue - now)

        if step < 1:
            step = 1

        # Apply the chunk.
        for pcpu in sorted(assignments.keys()):
            job, mode = assignments[pcpu]
            if mode == "switch":
                end = now + step
                _append_segment_range(
                    segments,
                    last_segments,
                    pcpu,
                    now,
                    end,
                    "__switch__",
                    -1,
                    -1,
                )
                switch_remaining[pcpu] = max(0, switch_remaining[pcpu] - step)
                if switch_remaining[pcpu] == 0:
                    switch_target[pcpu] = None
                continue
            if job is None:
                continue
            wi = job.workload_index
            workload = job.workload
            end = now + step
            _append_segment_range(
                segments,
                last_segments,
                pcpu,
                now,
                end,
                workload.vm,
                workload.vcpu,
                wi,
            )
            runtime_by_wl[wi] += step
            if aps_active:
                aps_record(
                    pcpu,
                    effective_partition(workload),
                    now,
                    end,
                )

            state = sporadic_states.get(wi)
            if state is not None and state.budget_remaining > 0:
                if state.active_start is None:
                    state.active_start = now
                state.budget_remaining -= step
                state.active_consumed += step
                if state.budget_remaining == 0:
                    state.flush_active()

            job.remaining -= step
            job.last_pcpu = pcpu
            job.last_run = end - 1
            completed = job.remaining == 0
            if _is_rr(workload.policy):
                job.rr_used += step
                if not completed:
                    band = bands.get(job.band_priority)
                    if (
                        band is not None
                        and len(band) > 1
                        and job.rr_used >= rr_quantum_us
                    ):
                        _remove_from_band(job)
                        _add_to_band(job, effective_priority(job))
                        job.rr_used = 0
                    elif job.rr_used >= rr_quantum_us:
                        job.rr_used %= rr_quantum_us
            if completed:
                job.completed_at = end
                # Close the sporadic active interval at the job boundary so
                # back-to-back jobs do not bundle all of their consumed budget
                # into the first job's (earlier) replenishment time.
                state = sporadic_states.get(wi)
                if (
                    state is not None
                    and state.active_start is not None
                    and state.budget_remaining > 0
                ):
                    state.flush_active()
                _remove_from_band(job)
                current_jobs[wi] = None

        time += step

    for task_jobs in jobs_by_wl:
        for job in task_jobs:
            if job.completed_at is not None:
                job.missed = job.completed_at > job.deadline
            else:
                job.missed = job.deadline <= horizon_us

    wcrt_map = _compute_analytical_wcrt_by_index(
        workloads,
        aps_active=aps_active,
        sporadic_active=sporadic_active,
        switch_overhead_us=switch_overhead_us,
        num_pcpus=num_pcpus,
    )
    hyperperiod_us, hyperperiod_exact = _compute_hyperperiod_info(workloads)

    deadline_events: list[DeadlineEvent] = []
    for wi, task_jobs in enumerate(jobs_by_wl):
        workload = workloads[wi]
        for job in task_jobs:
            if job.deadline <= horizon_us:
                event_pcpu = (
                    job.last_pcpu
                    if job.last_pcpu is not None
                    else (
                        workload.affinity[0]
                        if workload.affinity
                        else 0
                    )
                )
                deadline_events.append(
                    DeadlineEvent(
                        pcpu=event_pcpu,
                        time_us=job.deadline,
                        vm=workload.vm,
                        vcpu=workload.vcpu,
                        missed=job.missed,
                        criticality=workload.criticality,
                    )
                )

    tasks: list[TaskStats] = []
    for wi, workload in enumerate(workloads):
        task_jobs = jobs_by_wl[wi]
        runtime = runtime_by_wl[wi]
        on_time: list[Job] = []
        late: list[Job] = []
        unfinished: list[Job] = []
        max_response = 0
        for job in task_jobs:
            if job.completed_at is not None:
                response = job.completed_at - job.release
                if response > max_response:
                    max_response = response
                if job.completed_at <= job.deadline:
                    on_time.append(job)
                else:
                    late.append(job)
            elif job.missed:
                unfinished.append(job)
                # Lower bound on the response time of a job that is still
                # runnable at the horizon: all remaining work occurs after the
                # horizon.  This guarantees strictly negative slack for
                # starved/unfinished jobs instead of falsely reporting +0.
                response = (horizon_us - job.release) + job.remaining
                if response > max_response:
                    max_response = response
        missed = late + unfinished
        slack = workload.deadline_us - max_response
        tasks.append(
            TaskStats(
                vm=workload.vm,
                vcpu=workload.vcpu,
                pcpu=workload.affinity[0] if len(workload.affinity) == 1 else None,
                affinity=workload.affinity,
                criticality=workload.criticality,
                priority=workload.priority,
                period_us=workload.period_us,
                exec_us=workload.exec_us,
                deadline_us=workload.deadline_us,
                jobs=len(task_jobs),
                on_time=len(on_time),
                late=len(late),
                unfinished=len(unfinished),
                missed=len(missed),
                runtime_us=runtime,
                max_response_us=max_response,
                wcrt_us=wcrt_map.get(wi),
                slack_us=slack,
                partition=workload.partition,
                policy=_normalized_policy(workload.policy),
            )
        )

    tasks.sort(key=lambda task: (task.vm, task.vcpu))

    pcpus: list[PcpuStats] = []
    for pcpu in range(num_pcpus):
        pcpu_segments = [segment for segment in segments if segment.pcpu == pcpu]
        utilization = (
            sum(segment.end - segment.start for segment in pcpu_segments)
            / horizon_us
        )
        pcpus.append(PcpuStats(pcpu=pcpu, utilization=utilization, segments=pcpu_segments))

    return SimulationResult(
        horizon_us=horizon_us,
        workloads=workloads,
        tasks=tasks,
        pcpus=pcpus,
        unmodeled=unmodeled,
        rr_quantum_us=rr_quantum_us,
        hyperperiod_us=hyperperiod_us,
        aps_active=aps_active,
        aps_window_us=window_us,
        sporadic_active=sporadic_active,
        switch_overhead_us=switch_overhead_us,
        deadline_events=deadline_events,
        hyperperiod_exact=hyperperiod_exact,
    )


def render_text(result: SimulationResult) -> str:
    extras: list[str] = []
    if result.aps_active:
        extras.append(f"APS window {result.aps_window_us} us")
    if result.sporadic_active:
        extras.append("sporadic server")
    if result.switch_overhead_us:
        extras.append(f"switch overhead {result.switch_overhead_us} us")
    extra_note = f", {', '.join(extras)}" if extras else ""
    lines = [
        f"Scheduling what-if ({result.horizon_us / 1000:.1f} ms, global fixed-priority vCPU model{extra_note})",
    ]
    if result.hyperperiod_us:
        coverage = "covers hyperperiod" if result.covers_hyperperiod else "shorter than hyperperiod"
        exact_note = "" if result.hyperperiod_exact else ", partial product (capped)"
        lines.append(
            f"  Hyperperiod: {result.hyperperiod_us} us ({coverage}{exact_note})"
        )
    if result.unmodeled:
        labels = ", ".join(workload.label() for workload in result.unmodeled)
        lines.append(
            f"  Not modeled (no valid host pCPU in affinity): {labels}"
        )

    active = [pcpu for pcpu in result.pcpus if pcpu.segments]
    for pcpu in active:
        missed_here = [
            task
            for task in result.tasks
            if task.missed and pcpu.pcpu in task.affinity
        ]
        suffix = f"; {sum(task.missed for task in missed_here)} missed job(s)" if missed_here else ""
        lines.append(f"  pCPU {pcpu.pcpu}: {pcpu.utilization * 100:.1f}% utilized{suffix}")

    if result.total_missed:
        lines.append("")
        lines.append("  Deadline misses:")
        for task in result.missed_tasks:
            affinity = (
                f"pCPU {task.pcpu}"
                if task.pcpu is not None
                else "affinity " + ",".join(str(pcpu) for pcpu in task.affinity)
            )
            tag = " [safety]" if task.criticality == "safety" else ""
            detail = (
                f" ({task.late} late, {task.unfinished} unfinished)"
                if task.missed
                else ""
            )
            wcrt_note = f"  WCRT {task.wcrt_us}us" if task.wcrt_us is not None else ""
            slack_note = (
                f"slack {task.slack_us:+d}us"
                if task.slack_us is not None
                else "slack n/a"
            )
            lines.append(
                f"    {task.vm}/vCPU{task.vcpu}{tag}  prio {task.priority}  {affinity}  "
                f"{task.exec_us}/{task.period_us}us  "
                f"{task.missed}/{task.jobs} job(s) missed{detail}  "
                f"{slack_note}{wcrt_note}"
            )

        if result.safety_missed:
            lines.append(f"  Safety-critical misses: {result.safety_missed}")
        else:
            lines.append(
                f"  No safety-critical misses; {result.total_missed} best-effort job(s) missed."
            )
    elif active:
        safety_slacks = [
            task.slack_us
            for task in result.tasks
            if task.criticality == "safety" and task.slack_us is not None
        ]
        min_safety_slack = min(safety_slacks, default=None)
        slack_note = (
            f" (minimum safety slack: {min_safety_slack:+d} us)"
            if min_safety_slack is not None
            else ""
        )
        lines.append(f"  No deadline misses in the modeled horizon.{slack_note}")

    lines.append("")
    lines.append(
        "  Model: global fixed-priority preemptive vCPU scheduling with affinity; "
        f"unspecified policy defaults to round-robin (quantum {result.rr_quantum_us} us), "
        "explicit 'f' is FIFO, 'o' is round-robin, 's' models sporadic budget depletion/replenishment, "
        "and APS partitions enforce sliding-window budgets when configured in host.json; "
        "excludes interrupts, host service threads, cache effects, and guest-internal schedulers."
    )
    return "\n".join(lines)
