from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .model import HypervisorSystem, VCPU
from .rules import Finding, summarize
from .simulation import SimulationResult
from .util import format_bytes, severity_label, sort_key

_NUMERIC_TOKEN = re.compile(r"\b0[xX][0-9a-fA-F]+\b|\b\d+(?:\.\d+)?\b")
_MARKDOWN_SPECIAL = set("\\`*_{}[]()#+-!|<>")


def _normalize_message(message: str) -> str:
    normalized = _NUMERIC_TOKEN.sub("#", message or "")
    return re.sub(r"\s+", " ", normalized).strip()


def _finding_signature(finding: Finding) -> tuple[str, str, str, str]:
    """Return a semantic finding signature.

    Numeric magnitudes in messages (for example ``8.0 GiB`` -> ``6.0 GiB`` in a
    partially improved QVM008) are normalized so partial improvements remain
    matched as the same finding instead of appearing as brand-new blockers.
    """
    return (
        finding.rule_id,
        finding.severity,
        finding.vm or "",
        _normalize_message(finding.message),
    )


def discover_companion(input_path: str | Path, filename: str) -> Path | None:
    """Locate ``filename`` next to a directory or single ``.qvmconf`` file.

    Helper for CLI/diff callers so single-file inputs still auto-discover
    sibling ``host.json`` / ``workloads.json`` files.
    """
    path = Path(input_path)
    directory = path if path.is_dir() else path.parent
    candidate = directory / filename
    return candidate if candidate.is_file() else None


def discover_companions(
    input_path: str | Path,
    *,
    host_name: str = "host.json",
    workloads_name: str = "workloads.json",
) -> tuple[Path | None, Path | None]:
    return (
        discover_companion(input_path, host_name),
        discover_companion(input_path, workloads_name),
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
        before_partition = before_entry[1].partition if before_entry else None
        after_partition = after_entry[1].partition if after_entry else None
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
                "before_partition": before_partition,
                "after_partition": after_partition,
                "partition_changed": before_partition != after_partition,
            }
        )
    return rows


def _memory_by_vm(system: HypervisorSystem) -> dict[str, int]:
    """Aggregate guest RAM by VM name, including duplicate-named VMs."""
    totals: dict[str, int] = {}
    for vm in system.vms:
        totals[vm.name] = totals.get(vm.name, 0) + vm.ram_bytes
    return totals


def _partition_label(value: object) -> str:
    if value is None:
        return "(none)"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{key}={value[key]}" for key in sorted(value)) + "}"
    return str(value)


def _aps_delta(report: "DiffReport") -> dict:
    before_host = report.before_system.host
    after_host = report.after_system.host
    before_parts = before_host.aps_partitions or {}
    after_parts = after_host.aps_partitions or {}
    host_changes = []
    for name in sorted(set(before_parts) | set(after_parts)):
        before_value = before_parts.get(name)
        after_value = after_parts.get(name)
        if before_value != after_value:
            host_changes.append(
                {
                    "name": name,
                    "before": before_value,
                    "after": after_value,
                }
            )
    vcpu_changes = [
        {
            "vm": row["vm"],
            "vcpu": row["vcpu"],
            "before": row["before_partition"],
            "after": row["after_partition"],
        }
        for row in report.placement
        if row["partition_changed"]
    ]
    return {
        "before": {
            "window_us": before_host.aps_window_us,
            "partitions": before_parts,
        },
        "after": {
            "window_us": after_host.aps_window_us,
            "partitions": after_parts,
        },
        "window_changed": before_host.aps_window_us != after_host.aps_window_us,
        "host_partition_changes": host_changes,
        "vcpu_partition_changes": vcpu_changes,
    }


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
            "aps": _aps_delta(self),
            "placement": self.placement,
            "simulation": {
                "before": _simulation_dict(self.before_simulation),
                "after": _simulation_dict(self.after_simulation),
            },
        }

    _before_findings: list[Finding] = field(default_factory=list, repr=False)
    _after_findings: list[Finding] = field(default_factory=list, repr=False)


def _match_findings(
    before_findings: list[Finding],
    after_findings: list[Finding],
) -> tuple[list[Finding], list[Finding], list[Finding]]:
    """Split findings into disjoint new, resolved, and unchanged lists.

    Matching is done per semantic signature and pairs exact source lines first,
    preventing the same duplicate finding from appearing in both ``new`` and
    ``unchanged``.
    """
    before_groups: dict[tuple, list[Finding]] = defaultdict(list)
    after_groups: dict[tuple, list[Finding]] = defaultdict(list)
    for finding in before_findings:
        before_groups[_finding_signature(finding)].append(finding)
    for finding in after_findings:
        after_groups[_finding_signature(finding)].append(finding)

    new_findings: list[Finding] = []
    resolved_findings: list[Finding] = []
    unchanged_findings: list[Finding] = []

    for signature in set(before_groups) | set(after_groups):
        before_group = sorted(before_groups.get(signature, []), key=sort_key)
        after_group = sorted(after_groups.get(signature, []), key=sort_key)
        used_before: set[int] = set()
        used_after: set[int] = set()
        pairs: list[tuple[int, int]] = []

        # Pair identical line numbers (and matching basenames) first.
        for before_index, before_finding in enumerate(before_group):
            if before_finding.line is None:
                continue
            before_name = Path(before_finding.file).name if before_finding.file else ""
            for after_index, after_finding in enumerate(after_group):
                if after_index in used_after:
                    continue
                if after_finding.line != before_finding.line:
                    continue
                after_name = Path(after_finding.file).name if after_finding.file else ""
                if after_name and before_name and after_name != before_name:
                    continue
                pairs.append((before_index, after_index))
                used_before.add(before_index)
                used_after.add(after_index)
                break

        # Pair remaining occurrences in sorted order.
        remaining_before = [
            index for index in range(len(before_group)) if index not in used_before
        ]
        remaining_after = [
            index for index in range(len(after_group)) if index not in used_after
        ]
        for before_index, after_index in zip(remaining_before, remaining_after):
            pairs.append((before_index, after_index))
            used_before.add(before_index)
            used_after.add(after_index)

        unchanged_findings.extend(
            after_group[after_index] for _, after_index in sorted(pairs, key=lambda p: p[1])
        )
        resolved_findings.extend(
            before_group[index]
            for index in range(len(before_group))
            if index not in used_before
        )
        new_findings.extend(
            after_group[index]
            for index in range(len(after_group))
            if index not in used_after
        )

    new_findings.sort(key=sort_key)
    resolved_findings.sort(key=sort_key)
    unchanged_findings.sort(key=sort_key)
    return new_findings, resolved_findings, unchanged_findings


def build_diff(
    before: HypervisorSystem,
    after: HypervisorSystem,
    before_findings: list[Finding],
    after_findings: list[Finding],
    before_simulation: SimulationResult | None = None,
    after_simulation: SimulationResult | None = None,
) -> DiffReport:
    new_findings, resolved_findings, unchanged_findings = _match_findings(
        before_findings, after_findings
    )
    report = DiffReport(
        before_system=before,
        after_system=after,
        new_findings=new_findings,
        resolved_findings=resolved_findings,
        unchanged_findings=unchanged_findings,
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


def _md_text(text: object) -> str:
    value = str(text).replace("\r\n", "\n").replace("\r", "\n")
    value = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    escaped: list[str] = []
    for char in value:
        if char == "\n":
            escaped.append("<br>")
        elif char in _MARKDOWN_SPECIAL and char not in "<>":
            escaped.append("\\" + char)
        else:
            escaped.append(char)
    return "".join(escaped)


def _md_code(text: object) -> str:
    value = str(text).replace("\r", " ").replace("\n", " ")
    value = value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    value = value.replace("`", "&#96;").replace("|", "\\|")
    return f"`{value}`"


def _row_vcpu_label(row: dict) -> str:
    return f"{row['vm']}/vCPU{row['vcpu']}"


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
    changed_priority = [row for row in report.placement if row["priority_changed"]]
    if changed_priority:
        lines.append("Priority changes:")
        for row in changed_priority:
            lines.append(
                f"  {row['vm']}/vCPU{row['vcpu']}: "
                f"prio {row['before_priority']} -> {row['after_priority']}"
            )

    aps = _aps_delta(report)
    if (
        aps["window_changed"]
        or aps["host_partition_changes"]
        or aps["vcpu_partition_changes"]
    ):
        lines.append("APS changes:")
        if aps["window_changed"]:
            lines.append(
                f"  APS window: {aps['before']['window_us']} us -> "
                f"{aps['after']['window_us']} us"
            )
        for change in aps["host_partition_changes"]:
            lines.append(
                f"  host partition {change['name']}: "
                f"{_partition_label(change['before'])} -> {_partition_label(change['after'])}"
            )
        for change in aps["vcpu_partition_changes"]:
            lines.append(
                f"  {change['vm']}/vCPU{change['vcpu']}: partition "
                f"{change['before'] or '(none)'} -> {change['after'] or '(none)'}"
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
            lines.append(
                f"- **`{severity_label(f.severity)}` `{f.rule_id}`** — "
                f"{_md_text(f.message)}"
            )
    if report.resolved_findings:
        lines.extend(["", "### Resolved Findings"])
        for f in report.resolved_findings:
            lines.append(f"- ~~`{f.rule_id}`~~ — {_md_text(f.message)}")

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
            lines.append(
                f"| {_md_code(_row_vcpu_label(row))} | "
                f"{_md_text(row['before'])} | {_md_text(row['after'])} |"
            )

    changed_priority = [row for row in report.placement if row["priority_changed"]]
    if changed_priority:
        lines.extend(
            [
                "",
                "### Priority Changes",
                "| VM / vCPU | Before | After |",
                "|---|---|---|",
            ]
        )
        for row in changed_priority:
            lines.append(
                f"| {_md_code(_row_vcpu_label(row))} | "
                f"{_md_text(row['before_priority'])} | {_md_text(row['after_priority'])} |"
            )

    aps = _aps_delta(report)
    if (
        aps["window_changed"]
        or aps["host_partition_changes"]
        or aps["vcpu_partition_changes"]
    ):
        lines.extend(
            [
                "",
                "### APS Changes",
                "| Scope | Before | After |",
                "|---|---|---|",
            ]
        )
        if aps["window_changed"]:
            lines.append(
                f"| APS window | {aps['before']['window_us']} us | "
                f"{aps['after']['window_us']} us |"
            )
        for change in aps["host_partition_changes"]:
            lines.append(
                f"| host partition {_md_code(change['name'])} | "
                f"{_md_text(_partition_label(change['before']))} | "
                f"{_md_text(_partition_label(change['after']))} |"
            )
        for change in aps["vcpu_partition_changes"]:
            scope = _md_code(f"{change['vm']}/vCPU{change['vcpu']} partition")
            lines.append(
                f"| {scope} | "
                f"{_md_text(change['before'] or '(none)')} | "
                f"{_md_text(change['after'] or '(none)')} |"
            )

    return "\n".join(lines)


def _critical_misses(system: HypervisorSystem, simulation: SimulationResult) -> int:
    if system.host.criticality:
        return simulation.safety_missed
    return simulation.total_missed


def diff_exit_code(report: DiffReport) -> int:
    summary = summarize(report.new_findings)
    if summary["critical"] or summary["error"]:
        return 2
    if report.before_simulation is not None and report.after_simulation is not None:
        before_misses = _critical_misses(
            report.before_system, report.before_simulation
        )
        after_misses = _critical_misses(report.after_system, report.after_simulation)
        if (
            after_misses > before_misses
            or report.after_simulation.safety_missed
            > report.before_simulation.safety_missed
        ):
            return 2
    if summary["warning"]:
        return 1
    return 0
