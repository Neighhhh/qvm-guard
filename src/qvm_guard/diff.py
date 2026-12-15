from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field

from .model import HypervisorSystem, VCPU, VM
from .rules import Finding, summarize
from .simulation import SimulationResult
from .util import format_bytes, severity_label, sort_key


def _finding_signature(finding: Finding) -> tuple[str, str, str, str]:
    return (
        finding.rule_id,
        finding.severity,
        finding.vm or "",
        finding.message,
    )


def _placement_label(vcpu: VCPU, host) -> str:
    if not vcpu.pinned():
        return "floating"
    pcpus = sorted(vcpu.pcpus(host))
    if len(pcpus) == 1:
        return f"pCPU {pcpus[0]}"
    return "affinity " + ",".join(str(pcpu) for pcpu in pcpus)


def _placement_rows(before: HypervisorSystem, after: HypervisorSystem) -> list[dict]:
    before_map = {
        (vm.name, vcpu.index): (vm, vcpu)
        for vm in before.vms
        for vcpu in vm.vcpus
    }
    after_map = {
        (vm.name, vcpu.index): (vm, vcpu)
        for vm in after.vms
        for vcpu in vm.vcpus
    }
    rows: list[dict] = []
    for key in sorted(set(before_map) | set(after_map)):
        vm_name, vcpu_index = key
        before_entry = before_map.get(key)
        after_entry = after_map.get(key)
        before_label = (
            _placement_label(before_entry[1], before.host) if before_entry else "absent"
        )
        after_label = (
            _placement_label(after_entry[1], after.host) if after_entry else "removed"
        )
        before_priority = before_entry[1].priority if before_entry else None
        after_priority = after_entry[1].priority if after_entry else None
        rows.append(
            {
                "vm": vm_name,
                "vcpu": vcpu_index,
                "before": before_label,
                "after": after_label,
                "changed": before_label != after_label,
                "before_priority": before_priority,
                "after_priority": after_priority,
                "priority_changed": before_priority != after_priority,
            }
        )
    return rows


def _memory_by_vm(system: HypervisorSystem) -> dict[str, int]:
    return {vm.name: vm.ram_bytes for vm in system.vms}


def _simulation_dict(simulation: SimulationResult | None) -> dict | None:
    if simulation is None:
        return None
    return {
        "horizon_us": simulation.horizon_us,
        "total_missed": simulation.total_missed,
        "safety_missed": simulation.safety_missed,
        "missed_tasks": [
            {
                "vm": task.vm,
                "vcpu": task.vcpu,
                "criticality": task.criticality,
                "missed": task.missed,
            }
            for task in simulation.missed_tasks
        ],
    }


@dataclass
class DiffReport:
    before_system: HypervisorSystem
    after_system: HypervisorSystem
    new_findings: list[Finding]
    resolved_findings: list[Finding]
    unchanged_findings: list[Finding]
    placement: list[dict] = field(default_factory=list)
    before_simulation: SimulationResult | None = None
    after_simulation: SimulationResult | None = None

    @property
    def ram_before(self) -> int:
        return sum(vm.ram_bytes for vm in self.before_system.vms)

    @property
    def ram_after(self) -> int:
        return sum(vm.ram_bytes for vm in self.after_system.vms)

    @property
    def budget_before(self) -> int:
        return max(
            0,
            self.before_system.host.memory_bytes - self.before_system.host.reserve_bytes,
        )

    @property
    def budget_after(self) -> int:
        return max(
            0,
            self.after_system.host.memory_bytes - self.after_system.host.reserve_bytes,
        )

    def to_dict(self) -> dict:
        before_mem = _memory_by_vm(self.before_system)
        after_mem = _memory_by_vm(self.after_system)
        memory_rows = []
        for name in sorted(set(before_mem) | set(after_mem)):
            before_value = before_mem.get(name, 0)
            after_value = after_mem.get(name, 0)
            memory_rows.append(
                {
                    "vm": name,
                    "before_bytes": before_value,
                    "after_bytes": after_value,
                    "delta_bytes": after_value - before_value,
                }
            )
        return {
            "before": {
                "host": self.before_system.host.name,
                "vms": len(self.before_system.vms),
                "guest_ram_bytes": self.ram_before,
                "budget_bytes": self.budget_before,
            },
            "after": {
                "host": self.after_system.host.name,
                "vms": len(self.after_system.vms),
                "guest_ram_bytes": self.ram_after,
                "budget_bytes": self.budget_after,
            },
            "memory": {
                "before_bytes": self.ram_before,
                "after_bytes": self.ram_after,
                "delta_bytes": self.ram_after - self.ram_before,
                "budget_before_bytes": self.budget_before,
                "budget_after_bytes": self.budget_after,
                "budget_delta_bytes": self.budget_after - self.budget_before,
                "vms": memory_rows,
            },
            "findings": {
                "before_summary": summarize(self._before_findings),
                "after_summary": summarize(self._after_findings),
                "new": [finding.to_dict() for finding in self.new_findings],
                "resolved": [finding.to_dict() for finding in self.resolved_findings],
                "unchanged": [finding.to_dict() for finding in self.unchanged_findings],
            },
            "placement_changes": [row for row in self.placement if row["changed"]],
            "priority_changes": [row for row in self.placement if row["priority_changed"]],
            "placement": self.placement,
            "simulation": {
                "before": _simulation_dict(self.before_simulation),
                "after": _simulation_dict(self.after_simulation),
            },
        }

    _before_findings: list[Finding] = field(default_factory=list, repr=False)
    _after_findings: list[Finding] = field(default_factory=list, repr=False)


def build_diff(
    before: HypervisorSystem,
    after: HypervisorSystem,
    before_findings: list[Finding],
    after_findings: list[Finding],
    before_simulation: SimulationResult | None = None,
    after_simulation: SimulationResult | None = None,
) -> DiffReport:
    before_counter = Counter(_finding_signature(finding) for finding in before_findings)
    after_counter = Counter(_finding_signature(finding) for finding in after_findings)

    new_counts = after_counter - before_counter
    resolved_counts = before_counter - after_counter
    common_counts = before_counter & after_counter

    def take(findings: list[Finding], counts: Counter) -> list[Finding]:
        remaining = Counter(counts)
        selected: list[Finding] = []
        for finding in sorted(findings, key=sort_key):
            signature = _finding_signature(finding)
            if remaining[signature] > 0:
                selected.append(finding)
                remaining[signature] -= 1
        return selected

    report = DiffReport(
        before_system=before,
        after_system=after,
        new_findings=take(after_findings, new_counts),
        resolved_findings=take(before_findings, resolved_counts),
        unchanged_findings=take(after_findings, common_counts),
        placement=_placement_rows(before, after),
        before_simulation=before_simulation,
        after_simulation=after_simulation,
        _before_findings=list(before_findings),
        _after_findings=list(after_findings),
    )
    return report


def _signed_bytes(delta: int) -> str:
    if delta == 0:
        return format_bytes(0)
    sign = "+" if delta > 0 else "-"
    return f"{sign}{format_bytes(abs(delta))}"


def _format_finding_line(finding: Finding) -> str:
    location = ""
    if finding.file:
        location = f" ({finding.file}"
        if finding.line:
            location += f":{finding.line}"
        location += ")"
    return f"{severity_label(finding.severity):9} {finding.rule_id}  {finding.message}{location}"


def render_diff_text(report: DiffReport) -> str:
    lines = [
        "QVM Guard diff",
        f"Before: {report.before_system.host.name} | {len(report.before_system.vms)} VMs | "
        f"{format_bytes(report.ram_before)} guest RAM",
        f"After:  {report.after_system.host.name} | {len(report.after_system.vms)} VMs | "
        f"{format_bytes(report.ram_after)} guest RAM",
        "",
        f"Findings: {len(report.new_findings)} new, {len(report.resolved_findings)} resolved, "
        f"{len(report.unchanged_findings)} unchanged",
    ]
    if report.new_findings:
        lines.append("")
        lines.append("New findings:")
        for finding in report.new_findings:
            lines.append(f"  {_format_finding_line(finding)}")
            if finding.fix:
                lines.append(f"            fix: {finding.fix}")
    if report.resolved_findings:
        lines.append("")
        lines.append("Resolved findings:")
        for finding in report.resolved_findings:
            lines.append(f"  {_format_finding_line(finding)}")

    lines.extend(["", "Memory:"])
    delta = report.ram_after - report.ram_before
    lines.append(
        f"  Guest RAM: {format_bytes(report.ram_before)} -> {format_bytes(report.ram_after)} "
        f"({_signed_bytes(delta)})"
    )
    lines.append(
        f"  Guest budget: {format_bytes(report.budget_before)} -> "
        f"{format_bytes(report.budget_after)} ({_signed_bytes(report.budget_after - report.budget_before)})"
    )
    before_mem = _memory_by_vm(report.before_system)
    after_mem = _memory_by_vm(report.after_system)
    for name in sorted(set(before_mem) | set(after_mem)):
        before_value = before_mem.get(name, 0)
        after_value = after_mem.get(name, 0)
        if before_value != after_value:
            lines.append(
                f"  {name}: {format_bytes(before_value)} -> {format_bytes(after_value)} "
                f"({_signed_bytes(after_value - before_value)})"
            )

    lines.extend(["", "pCPU placement changes:"])
    changed_placement = [row for row in report.placement if row["changed"]]
    if changed_placement:
        for row in changed_placement:
            lines.append(
                f"  {row['vm']}/vCPU{row['vcpu']}: {row['before']} -> {row['after']}"
            )
    else:
        lines.append("  (none)")
    changed_priority = [
        row
        for row in report.placement
        if row["priority_changed"] and not row["changed"]
    ]
    if changed_priority:
        lines.append("Priority changes:")
        for row in changed_priority:
            lines.append(
                f"  {row['vm']}/vCPU{row['vcpu']}: "
                f"prio {row['before_priority']} -> {row['after_priority']}"
            )

    lines.extend(["", "Deadline misses:"])
    if report.before_simulation is None or report.after_simulation is None:
        lines.append("  Not modeled (pass --workloads or --before-workloads/--after-workloads).")
    else:
        before_sim = report.before_simulation
        after_sim = report.after_simulation
        safety_delta = after_sim.safety_missed - before_sim.safety_missed
        total_delta = after_sim.total_missed - before_sim.total_missed
        lines.append(
            f"  Safety-critical misses: {before_sim.safety_missed} -> {after_sim.safety_missed} "
            f"({safety_delta:+d})"
        )
        lines.append(
            f"  Total deadline misses: {before_sim.total_missed} -> {after_sim.total_missed} "
            f"({total_delta:+d})"
        )
        lines.append(
            "  Model: global fixed-priority vCPU scheduling; "
            f"round-robin timeslice {after_sim.rr_quantum_us} us."
        )
    return "\n".join(lines)


def render_diff_markdown(report: DiffReport) -> str:
    """Render a concise GitHub Pull Request comment summary in Markdown."""
    code = diff_exit_code(report)
    verdict = "PASS" if code == 0 else ("PASS WITH WARNINGS" if code == 1 else "BLOCKED")
    ram_delta = report.ram_after - report.ram_before
    lines = [
        f"## QVM Guard Diff — **{verdict}**",
        "",
        "| Metric | Before | After | Delta |",
        "|---|---:|---:|---:|",
        f"| Active findings | {len(report._before_findings)} | {len(report._after_findings)} | "
        f"{len(report.new_findings)} new, {len(report.resolved_findings)} resolved |",
        f"| Guest RAM | {format_bytes(report.ram_before)} | {format_bytes(report.ram_after)} | "
        f"{_signed_bytes(ram_delta)} (budget {format_bytes(report.budget_after)}) |",
    ]
    if report.before_simulation is not None and report.after_simulation is not None:
        b_sim = report.before_simulation
        a_sim = report.after_simulation
        lines.append(
            f"| Safety-critical misses | {b_sim.safety_missed} | {a_sim.safety_missed} | "
            f"{a_sim.safety_missed - b_sim.safety_missed:+d} |"
        )
        lines.append(
            f"| Total deadline misses | {b_sim.total_missed} | {a_sim.total_missed} | "
            f"{a_sim.total_missed - b_sim.total_missed:+d} |"
        )

    if report.new_findings:
        lines.extend(["", "### New Findings"])
        for f in report.new_findings:
            lines.append(f"- **`{severity_label(f.severity)}` `{f.rule_id}`** — {f.message}")
    if report.resolved_findings:
        lines.extend(["", "### Resolved Findings"])
        for f in report.resolved_findings:
            lines.append(f"- ~~`{f.rule_id}`~~ — {f.message}")

    changed_placement = [row for row in report.placement if row["changed"]]
    if changed_placement:
        lines.extend(
            [
                "",
                "### pCPU Placement Changes",
                "| VM / vCPU | Before | After |",
                "|---|---|---|",
            ]
        )
        for row in changed_placement:
            lines.append(f"| `{row['vm']}/vCPU{row['vcpu']}` | {row['before']} | {row['after']} |")

    return "\n".join(lines)


def diff_exit_code(report: DiffReport) -> int:
    summary = summarize(report.new_findings)
    if summary["critical"] or summary["error"]:
        return 2
    if (
        report.before_simulation is not None
        and report.after_simulation is not None
        and report.after_simulation.safety_missed > report.before_simulation.safety_missed
    ):
        return 2
    if summary["warning"]:
        return 1
    return 0
