from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from .model import HypervisorSystem

DEFAULT_HORIZON_US = 10_000
DEFAULT_PRIORITY = 10


@dataclass
class Workload:
    vm: str
    vcpu: int
    period_us: int
    exec_us: int
    deadline_us: int
    priority: int
    pcpu: int | None
    policy: str | None = None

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
    priority: int
    period_us: int
    exec_us: int
    deadline_us: int
    jobs: int
    completed: int
    missed: int
    runtime_us: int
    max_response_us: int

    def to_dict(self) -> dict:
        return {
            "vm": self.vm,
            "vcpu": self.vcpu,
            "pcpu": self.pcpu,
            "priority": self.priority,
            "period_us": self.period_us,
            "exec_us": self.exec_us,
            "deadline_us": self.deadline_us,
            "jobs": self.jobs,
            "completed": self.completed,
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
    unmodeled: list[Workload]

    @property
    def total_missed(self) -> int:
        return sum(task.missed for task in self.tasks)

    @property
    def missed_tasks(self) -> list[TaskStats]:
        return [task for task in self.tasks if task.missed]

    def to_dict(self) -> dict:
        return {
            "horizon_us": self.horizon_us,
            "tasks": [task.to_dict() for task in self.tasks],
            "pcpus": [pcpu.to_dict() for pcpu in self.pcpus],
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
            "summary": {
                "modeled": len(self.tasks) - len(self.unmodeled),
                "unmodeled": len(self.unmodeled),
                "missed": self.total_missed,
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

            pcpus = vcpu.pcpus(system.host)
            pcpu = next(iter(pcpus)) if len(pcpus) == 1 else None

            workloads.append(
                Workload(
                    vm=vm.name,
                    vcpu=vcpu.index,
                    period_us=period_us,
                    exec_us=exec_us,
                    deadline_us=deadline_us,
                    priority=vcpu.priority if vcpu.priority is not None else DEFAULT_PRIORITY,
                    pcpu=pcpu,
                    policy=vcpu.policy,
                )
            )

    horizon_us = int(payload.get("horizon_us", 0))
    if horizon_us <= 0:
        max_period = max((workload.period_us for workload in workloads), default=1000)
        horizon_us = max(DEFAULT_HORIZON_US, max_period * 10)

    return workloads, horizon_us


def _simulate_pcpu(pcpu: int, workloads: list[Workload], horizon_us: int) -> tuple[list[Segment], list[TaskStats]]:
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

        if ready:
            job = max(ready, key=lambda item: (item.workload.priority, -item.release, item.job_id))
            if (
                segments
                and segments[-1].vm == job.workload.vm
                and segments[-1].vcpu == job.workload.vcpu
                and segments[-1].end == time
            ):
                segments[-1].end = time + 1
            else:
                segments.append(
                    Segment(
                        pcpu=pcpu,
                        start=time,
                        end=time + 1,
                        vm=job.workload.vm,
                        vcpu=job.workload.vcpu,
                    )
                )
            job.remaining -= 1
            if job.remaining == 0:
                job.completed_at = time + 1

        time += 1

    for job in jobs:
        if job.remaining > 0 and job.deadline <= horizon_us:
            job.missed = True

    stats: list[TaskStats] = []
    for workload in workloads:
        task_jobs = [job for job in jobs if job.workload is workload]
        runtime = sum(
            segment.end - segment.start
            for segment in segments
            if segment.vm == workload.vm and segment.vcpu == workload.vcpu
        )
        completed = [job for job in task_jobs if job.completed_at is not None]
        max_response = 0
        for job in task_jobs:
            if job.completed_at is not None:
                max_response = max(max_response, job.completed_at - job.release)
            elif job.missed and job.deadline <= horizon_us:
                max_response = max(max_response, job.deadline - job.release)

        stats.append(
            TaskStats(
                vm=workload.vm,
                vcpu=workload.vcpu,
                pcpu=pcpu,
                priority=workload.priority,
                period_us=workload.period_us,
                exec_us=workload.exec_us,
                deadline_us=workload.deadline_us,
                jobs=len(task_jobs),
                completed=len(completed),
                missed=sum(1 for job in task_jobs if job.missed),
                runtime_us=runtime,
                max_response_us=max_response,
            )
        )

    return segments, stats


def simulate(system: HypervisorSystem, workloads: list[Workload], horizon_us: int) -> SimulationResult:
    modeled = [workload for workload in workloads if workload.pcpu is not None]
    unmodeled = [workload for workload in workloads if workload.pcpu is None]

    by_pcpu: dict[int, list[Workload]] = {}
    for workload in modeled:
        by_pcpu.setdefault(workload.pcpu, []).append(workload)  # type: ignore[index]

    pcpus: list[PcpuStats] = []
    tasks: list[TaskStats] = []

    for pcpu in range(system.host.pcpus):
        pcpu_workloads = by_pcpu.get(pcpu, [])
        segments, pcpu_tasks = _simulate_pcpu(pcpu, pcpu_workloads, horizon_us)
        utilization = sum(segment.end - segment.start for segment in segments) / horizon_us if horizon_us else 0.0
        pcpus.append(PcpuStats(pcpu=pcpu, utilization=utilization, segments=segments))
        tasks.extend(pcpu_tasks)

    for workload in unmodeled:
        tasks.append(
            TaskStats(
                vm=workload.vm,
                vcpu=workload.vcpu,
                pcpu=None,
                priority=workload.priority,
                period_us=workload.period_us,
                exec_us=workload.exec_us,
                deadline_us=workload.deadline_us,
                jobs=0,
                completed=0,
                missed=0,
                runtime_us=0,
                max_response_us=0,
            )
        )

    tasks.sort(key=lambda task: (task.vm, task.vcpu))
    return SimulationResult(
        horizon_us=horizon_us,
        workloads=workloads,
        tasks=tasks,
        pcpus=pcpus,
        unmodeled=unmodeled,
    )


def render_text(result: SimulationResult) -> str:
    lines = [
        f"Scheduling what-if ({result.horizon_us / 1000:.1f} ms, fixed-priority vCPU model)",
    ]

    if result.unmodeled:
        labels = ", ".join(workload.label() for workload in result.unmodeled)
        lines.append(
            f"  Not modeled (floating or multi-pCPU vCPUs): {labels}. "
            "Pin them to one pCPU for a deadline simulation."
        )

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
            lines.append(
                f"    {task.vm}/vCPU{task.vcpu}  prio {task.priority}  "
                f"{task.exec_us}/{task.period_us}us  "
                f"{task.missed}/{task.jobs} job(s) missed"
            )
    elif active:
        lines.append("  No deadline misses in the modeled horizon.")

    lines.append("")
    lines.append(
        "  Model: per-pCPU fixed-priority preemptive vCPU scheduling; same-priority FIFO; "
        "no interrupts, host threads, cache effects, or guest scheduler."
    )
    return "\n".join(lines)
