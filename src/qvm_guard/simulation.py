from __future__ import annotations

import json
import math
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from .model import HypervisorSystem, SporadicParams

DEFAULT_HORIZON_US = 10_000
DEFAULT_PRIORITY = 10
DEFAULT_RR_QUANTUM_US = 4000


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
        if (
            len(self.replenishments) >= self.params.max_replenishments
            and self.replenishments
        ):
            prev_time, prev_amount = self.replenishments.pop()
            self.replenishments.append((max(prev_time, repl_time), prev_amount + amount))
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
        return self.hyperperiod_us == 0 or self.horizon_us >= self.hyperperiod_us

    def to_dict(self) -> dict:
        return {
            "horizon_us": self.horizon_us,
            "hyperperiod_us": self.hyperperiod_us,
            "covers_hyperperiod": self.covers_hyperperiod,
            "aps_active": self.aps_active,
            "aps_window_us": self.aps_window_us,
            "sporadic_active": self.sporadic_active,
            "switch_overhead_us": self.switch_overhead_us,
            "tasks": [task.to_dict() for task in self.tasks],
            "pcpus": [pcpu.to_dict() for pcpu in self.pcpus],
            "deadline_events": [event.to_dict() for event in self.deadline_events],
            "unmodeled": [],
            "rr_quantum_us": self.rr_quantum_us,
            "summary": {
                "modeled": len(self.tasks),
                "unmodeled": 0,
                "missed": self.total_missed,
                "safety_missed": self.safety_missed,
                "missed_tasks": len(self.missed_tasks),
                "hyperperiod_us": self.hyperperiod_us,
                "aps_active": self.aps_active,
                "sporadic_active": self.sporadic_active,
            },
        }


def _lookup(section: dict, vm_name: str, vcpu_index: int) -> dict:
    vm_section = section.get(vm_name, {})
    vcpus = vm_section.get("vcpus", {})
    entry = vcpus.get(str(vcpu_index), {})
    return entry if isinstance(entry, dict) else {}


def load_workloads(path: Path, system: HypervisorSystem) -> tuple[list[Workload], int]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{path}: workloads must be a JSON object")

    defaults = payload.get("defaults", {})
    if not isinstance(defaults, dict):
        defaults = {}
    vms = payload.get("vms", {})
    if not isinstance(vms, dict):
        raise ValueError(f"{path}: 'vms' must be an object")

    workloads: list[Workload] = []
    for vm in system.vms:
        for vcpu in vm.vcpus:
            entry = _lookup(vms, vm.name, vcpu.index)
            merged = {**defaults, **entry}
            if not merged:
                continue

            period_us = int(merged.get("period_us", 0))
            exec_us = int(merged.get("exec_us", 0))
            deadline_us = int(merged.get("deadline_us", period_us))
            if period_us <= 0:
                raise ValueError(f"{path}: {vm.name}/vCPU{vcpu.index} has a non-positive period_us")
            if exec_us < 0:
                raise ValueError(f"{path}: {vm.name}/vCPU{vcpu.index} has a negative exec_us")
            if deadline_us <= 0:
                raise ValueError(f"{path}: {vm.name}/vCPU{vcpu.index} has a non-positive deadline_us")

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

    horizon_us = int(payload.get("horizon_us", 0))
    if horizon_us <= 0:
        max_period = max((workload.period_us for workload in workloads), default=1000)
        horizon_us = max(DEFAULT_HORIZON_US, max_period * 10)

    return workloads, horizon_us


def _append_segment(
    segments: list[Segment],
    last_by_pcpu: dict[int, Segment],
    pcpu: int,
    time: int,
    vm: str,
    vcpu: int,
) -> None:
    last = last_by_pcpu.get(pcpu)
    if (
        last is not None
        and last.vm == vm
        and last.vcpu == vcpu
        and last.end == time
    ):
        last.end = time + 1
    else:
        segment = Segment(pcpu=pcpu, start=time, end=time + 1, vm=vm, vcpu=vcpu)
        segments.append(segment)
        last_by_pcpu[pcpu] = segment


def _is_rr(policy: str | None) -> bool:
    if policy is None:
        return True
    lower = policy.strip().lower()
    return not lower.startswith("f")


def _normalized_policy(policy: str | None) -> str:
    if not policy:
        return "r"
    return policy.strip().lower()[0]


def _compute_hyperperiod(workloads: list[Workload]) -> int:
    periods = sorted({w.period_us for w in workloads if w.period_us > 0})
    if not periods:
        return 0
    value = periods[0]
    for period in periods[1:]:
        value = math.lcm(value, period)
        if value > 10_000_000:
            return value
    return value


def _compute_analytical_wcrt(
    workloads: list[Workload],
    aps_active: bool,
    sporadic_active: bool,
    switch_overhead_us: int,
) -> dict[tuple[str, int], int | None]:
    """Compute exact fixed-priority RTA WCRT for pinned single-pCPU tasks.

    Returns ``None`` for tasks that share a pCPU with migrating/affinity tasks,
    APS partitions, or sporadic servers, where closed-form single-core RTA does
    not apply.
    """
    result: dict[tuple[str, int], int | None] = {}
    if aps_active or sporadic_active:
        for w in workloads:
            result[(w.vm, w.vcpu)] = None
        return result

    pcpu_users: dict[int, list[Workload]] = {}
    for w in workloads:
        for p in w.affinity:
            pcpu_users.setdefault(p, []).append(w)

    for w in workloads:
        key = (w.vm, w.vcpu)
        if len(w.affinity) != 1:
            result[key] = None
            continue
        pcpu = w.affinity[0]
        peers = pcpu_users.get(pcpu, [])
        if any(len(peer.affinity) != 1 for peer in peers):
            result[key] = None
            continue

        # Higher-or-equal priority peers (excluding self) can interfere with w.
        interferers = [
            peer
            for peer in peers
            if peer is not w and peer.priority >= w.priority and peer.exec_us > 0
        ]
        if w.exec_us == 0:
            result[key] = 0
            continue

        cap = max(w.deadline_us * 8, w.period_us * 4, 100_000)
        response = w.exec_us + switch_overhead_us
        converged = False
        for _ in range(128):
            interference = sum(
                math.ceil(response / peer.period_us) * (peer.exec_us + switch_overhead_us)
                for peer in interferers
            )
            next_response = w.exec_us + switch_overhead_us + interference
            if next_response == response:
                converged = True
                break
            if next_response > cap:
                response = next_response
                break
            response = next_response
        result[key] = response if converged else None
    return result


def simulate(
    system: HypervisorSystem,
    workloads: list[Workload],
    horizon_us: int,
    rr_quantum_us: int = DEFAULT_RR_QUANTUM_US,
    aps_window_us: int | None = None,
    switch_overhead_us: int = 0,
) -> SimulationResult:
    if rr_quantum_us <= 0:
        raise ValueError("rr_quantum_us must be positive")
    if switch_overhead_us < 0:
        raise ValueError("switch_overhead_us must be non-negative")

    host_aps = system.host.aps_partitions
    window_us = aps_window_us or system.host.aps_window_us or 1000
    aps_budgets: dict[str, int] = {}
    for part_name, meta in host_aps.items():
        pct = float(meta.get("budget_percent", 0.0))
        if pct > 0:
            aps_budgets[part_name] = max(1, int(round(window_us * pct / 100.0)))
    aps_active = bool(aps_budgets and any(w.partition in aps_budgets for w in workloads))

    sporadic_states: dict[tuple[str, int], _SporadicState] = {}
    for w in workloads:
        if w.sporadic is not None:
            sporadic_states[(w.vm, w.vcpu)] = _SporadicState(
                params=w.sporadic,
                budget_remaining=w.sporadic.initial_budget_us,
            )
    sporadic_active = bool(sporadic_states)

    jobs: list[Job] = []
    job_id = 0
    for workload in workloads:
        release = 0
        while release < horizon_us:
            job = Job(
                workload=workload,
                job_id=job_id,
                release=release,
                deadline=release + workload.deadline_us,
                remaining=workload.exec_us,
            )
            if workload.exec_us == 0:
                job.completed_at = release
            jobs.append(job)
            job_id += 1
            release += workload.period_us

    # APS sliding-window usage per (pcpu, partition) -> deque of run timestamps
    aps_history: dict[tuple[int, str], deque[int]] = {}

    def aps_in_budget(pcpu: int, partition: str | None, now: int) -> bool:
        if not aps_active or not partition or partition not in aps_budgets:
            return True
        hist = aps_history.get((pcpu, partition))
        if hist is None:
            return True
        cutoff = now - window_us
        while hist and hist[0] <= cutoff:
            hist.popleft()
        return len(hist) < aps_budgets[partition]

    def aps_record(pcpu: int, partition: str | None, now: int) -> None:
        if not aps_active or not partition or partition not in aps_budgets:
            return
        hist = aps_history.setdefault((pcpu, partition), deque())
        cutoff = now - window_us
        while hist and hist[0] <= cutoff:
            hist.popleft()
        hist.append(now)

    segments: list[Segment] = []
    last_segments: dict[int, Segment] = {}
    last_owner_on_pcpu: dict[int, tuple[str, int] | None] = {
        p: None for p in range(system.host.pcpus)
    }
    switch_cooldown: dict[int, int] = {p: 0 for p in range(system.host.pcpus)}

    time = 0
    while time < horizon_us:
        for state in sporadic_states.values():
            state.replenish(time)

        for job in jobs:
            if job.remaining > 0 and job.completed_at is None and not job.missed and time >= job.deadline:
                job.missed = True

        ready = [
            job
            for job in jobs
            if job.release <= time and job.remaining > 0 and job.completed_at is None
        ]

        for job in ready:
            if _is_rr(job.workload.policy) and job.rr_used >= rr_quantum_us:
                job.rr_used = 0

        def effective_priority(job: Job) -> int:
            key = (job.workload.vm, job.workload.vcpu)
            sp = sporadic_states.get(key)
            if sp is not None:
                return job.workload.priority if sp.budget_remaining > 0 else sp.params.low_priority
            return job.workload.priority

        def has_any_aps_budget(job: Job) -> int:
            if not aps_active:
                return 0
            part = job.workload.partition
            if not part or part not in aps_budgets:
                return 0
            return 0 if any(aps_in_budget(p, part, time) for p in job.workload.affinity) else 1

        # Group by (aps_out_of_budget, -effective_priority) so in-budget APS
        # partitions preempt out-of-budget partitions under contention, while
        # still allowing work-conserving free-time borrowing when idle.
        ready.sort(key=lambda item: (has_any_aps_budget(item), -effective_priority(item)))

        ordered: list[Job] = []
        index = 0
        while index < len(ready):
            band = (has_any_aps_budget(ready[index]), effective_priority(ready[index]))
            group = [
                job
                for job in ready
                if (has_any_aps_budget(job), effective_priority(job)) == band
            ]
            if any(_is_rr(job.workload.policy) for job in group):
                group.sort(
                    key=lambda item: (
                        0 if (_is_rr(item.workload.policy) and item.rr_used > 0) else 1,
                        item.last_run if item.last_run is not None else -1,
                        item.release,
                        item.job_id,
                    )
                )
            else:
                group.sort(key=lambda item: (item.release, item.job_id))
            ordered.extend(group)
            index += len(group)
        ready = ordered

        free_pcpus: set[int] = set()
        for p in range(system.host.pcpus):
            if switch_cooldown[p] > 0:
                switch_cooldown[p] -= 1
                _append_segment(segments, last_segments, p, time, "__switch__", -1)
            else:
                free_pcpus.add(p)

        busy_vcpus: set[tuple[str, int]] = set()
        ran_normal_sporadic: set[tuple[str, int]] = set()

        for job in ready:
            vcpu_key = (job.workload.vm, job.workload.vcpu)
            if vcpu_key in busy_vcpus:
                continue
            allowed = [pcpu for pcpu in job.workload.affinity if pcpu in free_pcpus]
            if not allowed:
                continue
            if aps_active and job.workload.partition in aps_budgets:
                in_budget_pcpus = [
                    p for p in allowed if aps_in_budget(p, job.workload.partition, time)
                ]
                candidates = in_budget_pcpus or allowed
            else:
                candidates = allowed

            pcpu = job.last_pcpu if job.last_pcpu in candidates else min(candidates)
            free_pcpus.remove(pcpu)
            busy_vcpus.add(vcpu_key)

            prev_owner = last_owner_on_pcpu[pcpu]
            if switch_overhead_us > 0 and prev_owner is not None and prev_owner != vcpu_key:
                # Consume 1 tick of context-switch overhead now and queue any remainder.
                _append_segment(segments, last_segments, pcpu, time, "__switch__", -1)
                last_owner_on_pcpu[pcpu] = vcpu_key
                if switch_overhead_us > 1:
                    switch_cooldown[pcpu] = switch_overhead_us - 1
                continue

            last_owner_on_pcpu[pcpu] = vcpu_key
            _append_segment(segments, last_segments, pcpu, time, job.workload.vm, job.workload.vcpu)
            aps_record(pcpu, job.workload.partition, time)

            sp = sporadic_states.get(vcpu_key)
            if sp is not None and sp.budget_remaining > 0:
                if sp.active_start is None:
                    sp.active_start = time
                sp.budget_remaining -= 1
                sp.active_consumed += 1
                ran_normal_sporadic.add(vcpu_key)
                if sp.budget_remaining == 0:
                    sp.flush_active()

            job.remaining -= 1
            job.last_pcpu = pcpu
            job.last_run = time
            if _is_rr(job.workload.policy):
                job.rr_used += 1
            if job.remaining == 0:
                job.completed_at = time + 1

        for key, sp in sporadic_states.items():
            if key not in ran_normal_sporadic and sp.active_start is not None:
                sp.flush_active()

        time += 1

    for job in jobs:
        if job.remaining > 0 and job.deadline <= horizon_us:
            job.missed = True

    wcrt_map = _compute_analytical_wcrt(
        workloads, aps_active=aps_active, sporadic_active=sporadic_active, switch_overhead_us=switch_overhead_us
    )
    hyperperiod_us = _compute_hyperperiod(workloads)

    deadline_events: list[DeadlineEvent] = []
    for job in jobs:
        if job.deadline <= horizon_us:
            event_pcpu = (
                job.last_pcpu
                if job.last_pcpu is not None
                else (job.workload.affinity[0] if job.workload.affinity else 0)
            )
            deadline_events.append(
                DeadlineEvent(
                    pcpu=event_pcpu,
                    time_us=job.deadline,
                    vm=job.workload.vm,
                    vcpu=job.workload.vcpu,
                    missed=job.missed,
                    criticality=job.workload.criticality,
                )
            )

    tasks: list[TaskStats] = []
    for workload in workloads:
        task_jobs = [job for job in jobs if job.workload is workload]
        runtime = sum(
            segment.end - segment.start
            for segment in segments
            if segment.vm == workload.vm and segment.vcpu == workload.vcpu
        )
        on_time = [
            job
            for job in task_jobs
            if job.completed_at is not None and job.completed_at <= job.deadline
        ]
        late = [
            job
            for job in task_jobs
            if job.completed_at is not None and job.completed_at > job.deadline
        ]
        unfinished = [
            job
            for job in task_jobs
            if job.completed_at is None and job.missed
        ]
        missed = late + unfinished
        max_response = 0
        for job in task_jobs:
            if job.completed_at is not None:
                max_response = max(max_response, job.completed_at - job.release)
            elif job.missed and job.deadline <= horizon_us:
                max_response = max(max_response, job.deadline - job.release)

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
                wcrt_us=wcrt_map.get((workload.vm, workload.vcpu)),
                slack_us=slack,
                partition=workload.partition,
                policy=_normalized_policy(workload.policy),
            )
        )

    tasks.sort(key=lambda task: (task.vm, task.vcpu))

    pcpus: list[PcpuStats] = []
    for pcpu in range(system.host.pcpus):
        pcpu_segments = [segment for segment in segments if segment.pcpu == pcpu]
        utilization = (
            sum(segment.end - segment.start for segment in pcpu_segments) / horizon_us
            if horizon_us
            else 0.0
        )
        pcpus.append(PcpuStats(pcpu=pcpu, utilization=utilization, segments=pcpu_segments))

    return SimulationResult(
        horizon_us=horizon_us,
        workloads=workloads,
        tasks=tasks,
        pcpus=pcpus,
        unmodeled=[],
        rr_quantum_us=rr_quantum_us,
        hyperperiod_us=hyperperiod_us,
        aps_active=aps_active,
        aps_window_us=window_us,
        sporadic_active=sporadic_active,
        switch_overhead_us=switch_overhead_us,
        deadline_events=deadline_events,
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
        lines.append(f"  Hyperperiod: {result.hyperperiod_us} us ({coverage})")

    active = [pcpu for pcpu in result.pcpus if pcpu.segments]
    for pcpu in active:
        missed_here = [
            task for task in result.tasks if task.pcpu == pcpu.pcpu and task.missed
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
            lines.append(
                f"    {task.vm}/vCPU{task.vcpu}{tag}  prio {task.priority}  {affinity}  "
                f"{task.exec_us}/{task.period_us}us  "
                f"{task.missed}/{task.jobs} job(s) missed{detail}  "
                f"slack {task.slack_us:+d}us{wcrt_note}"
            )

        if result.safety_missed:
            lines.append(f"  Safety-critical misses: {result.safety_missed}")
        else:
            lines.append(
                f"  No safety-critical misses; {result.total_missed} best-effort job(s) missed."
            )
    elif active:
        min_safety_slack = min(
            (task.slack_us for task in result.tasks if task.criticality == "safety"),
            default=None,
        )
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
