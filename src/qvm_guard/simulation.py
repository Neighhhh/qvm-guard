from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .model import HypervisorSystem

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

    @property
    def total_missed(self) -> int:
        return sum(task.missed for task in self.tasks)

    @property
    def missed_tasks(self) -> list[TaskStats]:
        return [task for task in self.tasks if task.missed]

    @property
    def safety_missed(self) -> int:
        return sum(task.missed for task in self.tasks if task.criticality == "safety")

    def to_dict(self) -> dict:
        return {
            "horizon_us": self.horizon_us,
            "tasks": [task.to_dict() for task in self.tasks],
            "pcpus": [pcpu.to_dict() for pcpu in self.pcpus],
            "unmodeled": [],
            "rr_quantum_us": self.rr_quantum_us,
            "summary": {
                "modeled": len(self.tasks),
                "unmodeled": 0,
                "missed": self.total_missed,
                "safety_missed": self.safety_missed,
                "missed_tasks": len(self.missed_tasks),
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
                # An undefined cluster is a lint error; keep the simulation useful.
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
    workload: Workload,
) -> None:
    last = last_by_pcpu.get(pcpu)
    if (
        last is not None
        and last.vm == workload.vm
        and last.vcpu == workload.vcpu
        and last.end == time
    ):
        last.end = time + 1
    else:
        segment = Segment(
            pcpu=pcpu, start=time, end=time + 1, vm=workload.vm, vcpu=workload.vcpu
        )
        segments.append(segment)
        last_by_pcpu[pcpu] = segment


def _is_rr(policy: str | None) -> bool:
    # QNX sched defaults to round-robin when no policy is specified. The
    # configured 'o' policy is treated as round-robin as well; only explicit
    # 'f' selects FIFO.
    if policy is None:
        return True
    return not policy.strip().lower().startswith("f")


def simulate(
    system: HypervisorSystem,
    workloads: list[Workload],
    horizon_us: int,
    rr_quantum_us: int = DEFAULT_RR_QUANTUM_US,
) -> SimulationResult:
    if rr_quantum_us <= 0:
        raise ValueError("rr_quantum_us must be positive")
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

    segments: list[Segment] = []
    last_segments: dict[int, Segment] = {}
    time = 0
    while time < horizon_us:
        for job in jobs:
            if job.remaining > 0 and job.completed_at is None and not job.missed and time >= job.deadline:
                job.missed = True

        ready = [
            job
            for job in jobs
            if job.release <= time and job.remaining > 0 and job.completed_at is None
        ]
        ready.sort(key=lambda item: -item.workload.priority)

        for job in ready:
            if _is_rr(job.workload.policy) and job.rr_used >= rr_quantum_us:
                job.rr_used = 0

        ordered: list[Job] = []
        index = 0
        while index < len(ready):
            priority = ready[index].workload.priority
            group = [job for job in ready if job.workload.priority == priority]
            if any(_is_rr(job.workload.policy) for job in group):
                # QNX round-robin: the running vCPU keeps its timeslice until
                # rr_quantum_us expires, then an equal-priority ready vCPU is
                # selected least-recently-run first. Explicit 'f' is FIFO.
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

        free_pcpus = set(range(system.host.pcpus))
        busy_vcpus: set[tuple[str, int]] = set()
        for job in ready:
            vcpu_key = (job.workload.vm, job.workload.vcpu)
            if vcpu_key in busy_vcpus:
                continue
            allowed = [pcpu for pcpu in job.workload.affinity if pcpu in free_pcpus]
            if not allowed:
                continue
            pcpu = job.last_pcpu if job.last_pcpu in allowed else min(allowed)
            free_pcpus.remove(pcpu)
            busy_vcpus.add(vcpu_key)

            _append_segment(segments, last_segments, pcpu, time, job.workload)
            job.remaining -= 1
            job.last_pcpu = pcpu
            job.last_run = time
            if _is_rr(job.workload.policy):
                job.rr_used += 1
            if job.remaining == 0:
                job.completed_at = time + 1

        time += 1

    for job in jobs:
        if job.remaining > 0 and job.deadline <= horizon_us:
            job.missed = True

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
    )


def render_text(result: SimulationResult) -> str:
    lines = [
        f"Scheduling what-if ({result.horizon_us / 1000:.1f} ms, global fixed-priority vCPU model)",
    ]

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
            lines.append(
                f"    {task.vm}/vCPU{task.vcpu}{tag}  prio {task.priority}  {affinity}  "
                f"{task.exec_us}/{task.period_us}us  "
                f"{task.missed}/{task.jobs} job(s) missed{detail}"
            )

        if result.safety_missed:
            lines.append(f"  Safety-critical misses: {result.safety_missed}")
        else:
            lines.append(
                f"  No safety-critical misses; {result.total_missed} best-effort job(s) missed."
            )
    elif active:
        lines.append("  No deadline misses in the modeled horizon.")

    lines.append("")
    lines.append(
        "  Model: global fixed-priority preemptive vCPU scheduling with affinity; "
        f"unspecified policy defaults to round-robin (quantum {result.rr_quantum_us} us), "
        "explicit 'f' is FIFO, and 'o' is treated as round-robin; "
        "no interrupts, host threads, cache effects, context-switch cost, or guest scheduler."
    )
    return "\n".join(lines)
