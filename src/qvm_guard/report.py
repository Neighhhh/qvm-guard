from __future__ import annotations

import html
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .model import HypervisorSystem, VCPU, VM
from .rules import Finding, SuppressedFinding, summarize
from .simulation import SimulationResult
from .util import format_bytes, severity_label

_ANSI = {
    "critical": "\033[1;31m",
    "error": "\033[31m",
    "warning": "\033[33m",
    "info": "\033[36m",
    "ok": "\033[32m",
    "dim": "\033[2m",
    "reset": "\033[0m",
}


def _use_color(stream) -> bool:
    return stream.isatty() and os.environ.get("NO_COLOR") is None


def _paint(text: str, color: str, enabled: bool) -> str:
    if not enabled:
        return text
    return f"{_ANSI.get(color, '')}{text}{_ANSI['reset']}"


def _display_path(file: str | None) -> str:
    if not file:
        return ""
    path = Path(file)
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except (OSError, ValueError):
        return file


def _source_snippet(file: str | None, line: int | None) -> tuple[str, str] | None:
    if not file or not line or line < 1:
        return None
    path = Path(file)
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    if line > len(lines):
        return None
    raw = lines[line - 1].rstrip()
    if not raw.strip():
        return None
    stripped = raw.lstrip(" \t")
    leading = len(raw) - len(stripped)
    caret = " " * leading + "^" * max(1, len(stripped))
    return raw, caret


def render_text(
    system: HypervisorSystem,
    findings: list[Finding],
    stream=None,
    suppressed: list[SuppressedFinding] | None = None,
    host_source: str | None = None,
    show_snippets: bool = True,
) -> str:
    if stream is None:
        stream = sys.stdout
    color = _use_color(stream)
    lines: list[str] = []
    host = system.host
    total_vcpus = sum(len(vm.vcpus) for vm in system.vms)
    total_ram = sum(vm.ram_bytes for vm in system.vms)

    lines.append(_paint(f"QVM Guard {__version__}", "info", color))
    host_note = f" (from {_display_path(host_source)})" if host_source else ""
    lines.append(
        f"Host: {host.name}{host_note} | {host.pcpus} pCPUs | {format_bytes(host.memory_bytes)}"
    )
    lines.append(
        f"VMs: {len(system.vms)} | vCPUs: {total_vcpus} | guest RAM: {format_bytes(total_ram)}"
    )
    lines.append("")

    if not findings:
        lines.append(_paint("No issues found.", "ok", color))
    else:
        for finding in findings:
            label = severity_label(finding.severity)
            color_name = finding.severity
            location = ""
            if finding.file:
                location = f" ({_display_path(finding.file)}"
                if finding.line:
                    location += f":{finding.line}"
                location += ")"
            lines.append(
                f"{_paint(f'{label:9}', color_name, color)} "
                f"{finding.rule_id}  {finding.message}{location}"
            )
            if show_snippets:
                snippet = _source_snippet(finding.file, finding.line)
                if snippet is not None:
                    src_line, caret = snippet
                    gutter = str(finding.line)
                    pad = " " * max(0, 8 - len(gutter))
                    lines.append(f"{pad}{_paint(gutter, 'dim', color)} {_paint('|', 'dim', color)} {src_line}")
                    lines.append(f"         {_paint('|', 'dim', color)} {_paint(caret, color_name, color)}")
            if finding.fix:
                lines.append(f"          {_paint('fix:', 'dim', color)} {finding.fix}")

    if suppressed:
        lines.append("")
        lines.append(f"Suppressed findings ({len(suppressed)}, not failing):")
        for item in suppressed:
            finding = item.finding
            location = ""
            if finding.file:
                location = f" ({_display_path(finding.file)}"
                if finding.line:
                    location += f":{finding.line}"
                location += ")"
            lines.append(
                f"{_paint('SUPPRESSED', 'dim', color)} {finding.rule_id}  "
                f"{finding.message}{location}"
            )
            lines.append(f"          reason: {item.reason} [{item.source}]")

    summary = summarize(findings)
    lines.append("")
    lines.append(
        "Summary: "
        f"{summary['critical']} critical, {summary['error']} error, "
        f"{summary['warning']} warning, {summary['info']} info"
    )
    if suppressed:
        lines.append(f"Suppressed: {len(suppressed)}")
    if findings:
        lines.append(
            _paint(
                f"Tip: run 'qvm-guard explain {findings[0].rule_id}' for QNX context and examples.",
                "dim",
                color,
            )
        )
    return "\n".join(lines)


def _vm_to_dict(vm: VM, host) -> dict:
    return {
        "name": vm.name,
        "source": str(vm.source),
        "has_system": vm.has_system,
        "system_first": vm.system_first,
        "default_cpu": vm.default_cpu,
        "vcpus": [
            {
                "index": vcpu.index,
                "clusters": vcpu.clusters,
                "runmask": vcpu.runmask,
                "priority": vcpu.priority,
                "policy": vcpu.policy,
                "partition": vcpu.partition,
                "pcpus": sorted(vcpu.pcpus(host)),
                "pinned": vcpu.pinned(),
            }
            for vcpu in vm.vcpus
        ],
        "memory": [
            {
                "kind": region.kind,
                "start": region.start,
                "length": region.length,
                "resolved_start": region.resolved_start,
            }
            for region in vm.memory
        ],
        "ram_bytes": vm.ram_bytes,
        "rom_bytes": vm.rom_bytes,
        "vdevs": [
            {
                "type": vdev.type,
                "name": vdev.name,
                "loc": list(vdev.loc) if vdev.loc else None,
                "loc_raw": vdev.loc_raw,
                "intr": vdev.intr,
                "hostdev": vdev.hostdev,
                "peer": vdev.peer,
                "shmem_creates": [
                    {
                        "name": item.name,
                        "size": item.size,
                        "mode": item.mode,
                        "gid": item.gid,
                        "raw": item.raw,
                    }
                    for item in vdev.shmem_creates
                ],
                "shmem_allow": vdev.shmem_allow,
                "shmem_deny": vdev.shmem_deny,
            }
            for vdev in vm.vdevs
        ],
        "passthrough": [
            {
                "blob_type": passthrough.blob_type,
                "spec": passthrough.spec,
                "loc": passthrough.loc.raw if passthrough.loc is not None else None,
                "locations": [loc.raw for loc in passthrough.locations],
                "intr": passthrough.intr,
                "host_vector": passthrough.host_vector,
                "intrs": [
                    {"guest": guest, "host_vector": host_vector}
                    for guest, host_vector in passthrough.intrs
                ],
                "devid": passthrough.devid,
                "sched": passthrough.sched,
                "name": passthrough.name,
            }
            for passthrough in vm.passthrough
        ],
        "loads": [path for path, _, _ in vm.loads],
        "cmdline": vm.cmdline,
    }


def render_json(
    system: HypervisorSystem,
    findings: list[Finding],
    suppressed: list[SuppressedFinding] | None = None,
) -> str:
    summary = summarize(findings)
    payload = {
        "tool": "qvm-guard",
        "version": __version__,
        "host": {
            "name": system.host.name,
            "pcpus": system.host.pcpus,
            "memory_bytes": system.host.memory_bytes,
            "reserve_bytes": system.host.reserve_bytes,
            "guest_budget_bytes": max(
                0, system.host.memory_bytes - system.host.reserve_bytes
            ),
            "arch": system.host.arch,
            "clusters": system.host.clusters,
            "devices": system.host.devices,
            "criticality": system.host.criticality,
            "synthetic": system.host.synthetic,
        },
        "vms": [_vm_to_dict(vm, system.host) for vm in system.vms],
        "findings": [finding.to_dict() for finding in findings],
        "suppressed_findings": [item.to_dict() for item in (suppressed or [])],
        "summary": summary,
        "exit_code": 2 if summary["critical"] or summary["error"] else (1 if summary["warning"] else 0),
    }
    return json.dumps(payload, indent=2, sort_keys=False)


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


_VM_COLORS = [
    "#d4d4d4",
    "#00ba7c",
    "#f59e0b",
    "#a3a3a3",
    "#fb923c",
    "#e5e5e5",
    "#ff5a65",
    "#737373",
]


def _vm_color(system: HypervisorSystem, vm: VM) -> str:
    try:
        index = system.vms.index(vm)
    except ValueError:
        index = 0
    return _VM_COLORS[index % len(_VM_COLORS)]


def _severity_class(severity: str) -> str:
    return severity if severity in {"critical", "error", "warning", "info"} else "info"


def _simulation_has_criticality(simulation: SimulationResult | None) -> bool:
    if simulation is None:
        return False
    return any(task.criticality for task in simulation.tasks)


def _verdict_state(
    findings: list[Finding],
    simulation: SimulationResult | None,
    suppressed: list[SuppressedFinding],
    dryrun=None,
) -> tuple[str, str, str, str]:
    summary = summarize(findings)
    safety_missed = simulation.safety_missed if simulation is not None else 0
    total_missed = simulation.total_missed if simulation is not None else 0
    unclassified_missed = total_missed if simulation is not None and not _simulation_has_criticality(simulation) else 0
    best_effort_missed = total_missed - safety_missed - unclassified_missed
    dryrun_failed = bool(dryrun is not None and not dryrun.ok)
    blocked = bool(
        summary["critical"]
        or summary["error"]
        or safety_missed > 0
        or unclassified_missed > 0
        or dryrun_failed
    )
    warn = bool(not blocked and (summary["warning"] or best_effort_missed > 0))

    details: list[str] = []
    if summary["critical"]:
        details.append(f"{summary['critical']} critical")
    if summary["error"]:
        details.append(f"{summary['error']} error")
    if summary["warning"]:
        details.append(f"{summary['warning']} warning")
    if dryrun_failed:
        details.append(
            f"qvm dryrun {dryrun.verdict()} ({dryrun.failed} failed, {dryrun.unknown} unknown)"
        )
    if safety_missed:
        details.append(
            f"{safety_missed} safety-critical deadline {'miss' if safety_missed == 1 else 'misses'}"
        )
    if unclassified_missed:
        details.append(
            f"{unclassified_missed} deadline {'miss' if unclassified_missed == 1 else 'misses'} (no criticality map)"
        )
    if best_effort_missed:
        details.append(
            f"{best_effort_missed} best-effort deadline {'miss' if best_effort_missed == 1 else 'misses'}"
        )
    if simulation is not None and total_missed == 0 and not dryrun_failed:
        details.append("0 deadline misses")
    if suppressed:
        details.append(f"{len(suppressed)} suppressed (audited)")

    if blocked:
        status_cls = "bad"
        pill = '<span class="badge critical">BLOCKED</span>'
        headline = "Pre-flight check failed: " + ", ".join(details) + "."
        sub = "Resolve blocking conflicts or run qvm-guard fix before deploying to the QNX target."
    elif warn:
        status_cls = "warn"
        pill = '<span class="badge warning">PASS WITH WARNINGS</span>'
        headline = "No blocking errors, but review required: " + ", ".join(details) + "."
        sub = "Document intentional trade-offs with inline # qvm-guard: ignore comments for CI sign-off."
    else:
        status_cls = "good"
        pill = '<span class="badge ok">PASS</span>'
        clean_detail = ", ".join(details) if details else "0 critical, 0 error, 0 warning"
        headline = f"Configuration passed pre-flight checks ({clean_detail})."
        sub = "Ready for on-target qvm dryrun and boot verification."
    return status_cls, pill, headline, sub


def _render_verdict_banner(
    findings: list[Finding],
    simulation: SimulationResult | None,
    suppressed: list[SuppressedFinding],
    dryrun=None,
) -> str:
    status_cls, pill, headline, sub = _verdict_state(findings, simulation, suppressed, dryrun)
    return f"""
    <div class="verdict {status_cls}">
      <div class="verdict-row">{pill}<strong>{_e(headline)}</strong></div>
      <div class="muted small">{_e(sub)}</div>
    </div>
    """


def report_exit_code(
    findings: list[Finding],
    simulation: SimulationResult | None = None,
    dryrun=None,
) -> int:
    """Exit code matching the report verdict banner."""
    status_cls, _, _, _ = _verdict_state(findings, simulation, [], dryrun)
    if status_cls == "bad":
        return 2
    if status_cls == "warn":
        return 1
    return 0


def _render_findings(findings: list[Finding]) -> str:
    if not findings:
        return '<div class="empty">No issues found. The configuration is clean.</div>'

    rows: list[str] = []
    for finding in findings:
        location = ""
        if finding.file:
            location = f"{_e(Path(finding.file).name)}"
            if finding.line:
                location += f":{_e(finding.line)}"
        fix = f'<div class="fix">Fix: {_e(finding.fix)}</div>' if finding.fix else ""
        rows.append(
            f"""
            <tr>
              <td><span class="badge {_severity_class(finding.severity)}">{_e(severity_label(finding.severity))}</span></td>
              <td class="rule" title="Run: qvm-guard explain {_e(finding.rule_id)}">{_e(finding.rule_id)}</td>
              <td>
                <div>{_e(finding.message)}</div>
                {fix}
              </td>
              <td class="loc" title="{_e(finding.file or '')}">{location}</td>
            </tr>
            """
        )
    return f"""
    <table class="findings">
      <thead><tr><th>Severity</th><th>Rule</th><th>Finding</th><th>Location</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
    """


def _render_cpu_topology(system: HypervisorSystem, findings: list[Finding]) -> str:
    pinned: dict[int, list[tuple[VM, VCPU]]] = defaultdict(list)
    floating: list[tuple[VM, VCPU]] = []
    critical_pcpus: set[int] = set()
    warning_pcpus: set[int] = set()
    for finding in findings:
        if finding.rule_id != "QVM004":
            continue
        match = re.search(r"pCPU (\d+)", finding.message)
        if not match:
            continue
        target = critical_pcpus if finding.severity == "critical" else warning_pcpus
        target.add(int(match.group(1)))

    for vm in system.vms:
        for vcpu in vm.vcpus:
            if vcpu.pinned():
                for pcpu in vcpu.pcpus(system.host):
                    if 0 <= pcpu < system.host.pcpus:
                        pinned[pcpu].append((vm, vcpu))
            else:
                floating.append((vm, vcpu))

    columns: list[str] = []
    for pcpu in range(system.host.pcpus):
        entries = pinned.get(pcpu, [])
        conflict = pcpu in critical_pcpus
        warning = pcpu in warning_pcpus and not conflict
        chips: list[str] = []
        for vm, vcpu in sorted(entries, key=lambda item: (item[1].priority or 0), reverse=True):
            priority = vcpu.priority if vcpu.priority is not None else "default"
            chips.append(
                f"""
                <div class="chip" style="border-left-color:{_vm_color(system, vm)}">
                  <div class="chip-vm">{_e(vm.name)}</div>
                  <div class="chip-detail">{_e(vcpu.label())} · prio {_e(priority)}</div>
                </div>
                """
            )
        if not chips:
            chips.append('<div class="chip empty-chip">free</div>')
        if conflict:
            badge = f'<span class="badge critical">{len(entries)} vCPUs</span>'
        elif warning:
            badge = f'<span class="badge warning">{len(entries)} vCPUs</span>'
        elif entries:
            badge = f'<span class="badge info">{len(entries)} vCPU</span>'
        else:
            badge = '<span class="badge muted">idle</span>'
        css_class = "conflict" if conflict else ("warning" if warning else "")
        columns.append(
            f"""
            <div class="cpu-column {css_class}">
              <div class="cpu-head"><span>pCPU {pcpu}</span>{badge}</div>
              {''.join(chips)}
            </div>
            """
        )

    floating_html = ""
    if floating:
        chips = "".join(
            f'<div class="chip" style="border-left-color:{_vm_color(system, vm)}">'
            f'<div class="chip-vm">{_e(vm.name)}</div>'
            f'<div class="chip-detail">{_e(vcpu.label())} · floating</div></div>'
            for vm, vcpu in floating
        )
        floating_html = f'<div class="floating"><h4>Floating vCPUs</h4><div class="chip-row">{chips}</div></div>'

    return f"""
    <div class="cpu-grid">{''.join(columns)}</div>
    {floating_html}
    """


def render_topology_graph_svg(system: HypervisorSystem, findings: list[Finding]) -> str:
    """Render a 3-column SVG architecture graph: VMs <-> pCPUs <-> Host Resources."""
    if not system.vms:
        return ""

    conflict_pcpus: set[int] = set()
    conflict_rules_by_resource: dict[str, str] = {}
    for finding in findings:
        if finding.rule_id == "QVM004":
            match = re.search(r"pCPU (\d+)", finding.message)
            if match:
                conflict_pcpus.add(int(match.group(1)))
        elif finding.rule_id in {"QVM009", "QVM011", "QVM028", "QVM031"}:
            for quote in re.findall(r"'([^']+)'", finding.message):
                conflict_rules_by_resource[quote] = finding.rule_id
            for hx in re.findall(r"0x[0-9a-fA-F]+-0x[0-9a-fA-F]+", finding.message):
                conflict_rules_by_resource[hx] = finding.rule_id
            vec = re.search(r"Host interrupt vector (\d+)", finding.message)
            if vec:
                conflict_rules_by_resource[f"IRQ {vec.group(1)}"] = finding.rule_id

    vm_keys = [f"{idx}:{vm.name}" for idx, vm in enumerate(system.vms)]
    vm_by_key = {vm_keys[idx]: vm for idx, vm in enumerate(system.vms)}
    vm_key_by_name: dict[str, str] = {}
    for key, vm in vm_by_key.items():
        vm_key_by_name.setdefault(vm.name, key)

    # Collect active pCPUs
    used_pcpus: set[int] = set()
    vm_pcpu_edges: list[tuple[str, int, int | None]] = []
    for key, vm in vm_by_key.items():
        for vcpu in vm.vcpus:
            targets = sorted(vcpu.pcpus(system.host)) if vcpu.pinned() else []
            for pcpu in targets:
                if 0 <= pcpu < system.host.pcpus:
                    used_pcpus.add(pcpu)
                    vm_pcpu_edges.append((key, pcpu, vcpu.priority))
    pcpu_nodes = sorted(used_pcpus) if used_pcpus else list(range(min(4, system.host.pcpus)))

    # Collect host resources (backing files, pass-through ranges/vectors, peers, shmem)
    resource_owners: dict[str, list[str]] = defaultdict(list)
    resource_kinds: dict[str, str] = {}
    resource_writable: dict[str, set[str]] = defaultdict(set)
    for key, vm in vm_by_key.items():
        for vdev in vm.vdevs:
            if vdev.hostdev:
                read_only = vdev.hostdev.startswith("<")
                clean = vdev.hostdev[1:] if read_only else vdev.hostdev
                if key not in resource_owners[clean]:
                    resource_owners[clean].append(key)
                resource_kinds[clean] = "disk/file"
                if not read_only:
                    resource_writable[clean].add(key)
            if vdev.peer:
                resource_owners[vdev.peer].append(key)
                resource_kinds[vdev.peer] = "peer"
            for create in vdev.shmem_creates:
                key_name = f"shmem:{create.name}"
                resource_owners[key_name].append(key)
                resource_kinds[key_name] = "shmem"
        for passthrough in vm.passthrough:
            for loc in passthrough.locations:
                if loc.kind in {"mem", "io"} and loc.length:
                    start = loc.host_start if loc.host_start is not None else loc.guest_start
                    if start is not None:
                        label = f"{start:#x}-{start + loc.length - 1:#x}"
                        resource_owners[label].append(key)
                        resource_kinds[label] = f"pass {loc.kind}"
                elif loc.kind == "pci" and (loc.host_bdf or loc.guest_bdf):
                    label = f"pci:{loc.host_bdf or loc.guest_bdf}"
                    resource_owners[label].append(key)
                    resource_kinds[label] = "pass pci"
            for _, host_vec in passthrough.intrs:
                if host_vec is not None:
                    label = f"IRQ {host_vec}"
                    resource_owners[label].append(key)
                    resource_kinds[label] = "pass intr"

    res_nodes = sorted(resource_owners.keys())
    max_rows = max(len(system.vms), len(pcpu_nodes), max(1, len(res_nodes)))
    row_h = 56
    height = max(210, 64 + max_rows * row_h)
    width = 1040

    def y_positions(count: int) -> list[float]:
        if count <= 0:
            return []
        usable = height - 76
        step = usable / count
        return [48 + step * (i + 0.5) for i in range(count)]

    vm_y = {key: y for key, y in zip(vm_keys, y_positions(len(vm_keys)))}
    pcpu_y = {p: y for p, y in zip(pcpu_nodes, y_positions(len(pcpu_nodes)))}
    res_y = {r: y for r, y in zip(res_nodes, y_positions(len(res_nodes)))}

    def resource_conflict(res_name: str, owners: list[str]) -> bool:
        if res_name in conflict_rules_by_resource:
            return True
        kind = resource_kinds.get(res_name, "")
        if kind == "disk/file":
            writable = resource_writable.get(res_name, set())
            writable_vms = {vm_by_key[key].name for key in writable}
            return len(writable_vms) > 1
        return False

    svg_edges: list[str] = []
    seen_vp: set[tuple[str, int]] = set()
    for vm_key, pcpu, _ in vm_pcpu_edges:
        if (vm_key, pcpu) in seen_vp:
            continue
        seen_vp.add((vm_key, pcpu))
        vm = vm_by_key[vm_key]
        is_conflict = pcpu in conflict_pcpus
        stroke = "#f4212e" if is_conflict else _vm_color(system, vm)
        stroke_w = "2.2" if is_conflict else "1.5"
        opacity = "0.95" if is_conflict else "0.65"
        y1 = vm_y[vm_key]
        y2 = pcpu_y[pcpu]
        svg_edges.append(
            f'<path d="M 248 {y1:.1f} C 340 {y1:.1f}, 360 {y2:.1f}, 442 {y2:.1f}" '
            f'fill="none" stroke="{stroke}" stroke-width="{stroke_w}" opacity="{opacity}"/>'
        )

    for res_name in res_nodes:
        owners = resource_owners[res_name]
        unique_owners = list(dict.fromkeys(owners))
        is_conflict = resource_conflict(res_name, unique_owners)
        y2 = res_y[res_name]
        for vm_key in unique_owners:
            vm = vm_by_key[vm_key]
            stroke = "#f4212e" if is_conflict else _vm_color(system, vm)
            stroke_w = "2.2" if is_conflict else "1.4"
            dash = ' stroke-dasharray="5,3"' if is_conflict else ""
            vm_pcpus = [p for vn, p, _ in vm_pcpu_edges if vn == vm_key]
            y1 = pcpu_y[vm_pcpus[0]] if vm_pcpus else vm_y[vm_key]
            x1 = 598 if vm_pcpus else 248
            svg_edges.append(
                f'<path d="M {x1} {y1:.1f} C {x1 + 95} {y1:.1f}, 695 {y2:.1f}, 762 {y2:.1f}" '
                f'fill="none" stroke="{stroke}" stroke-width="{stroke_w}" opacity="0.85"{dash}/>'
            )

    svg_nodes: list[str] = []
    svg_nodes.append('<text x="24" y="24" fill="#808080" font-size="11" font-weight="600" letter-spacing="0.8">GUEST VMS</text>')
    svg_nodes.append('<text x="442" y="24" fill="#808080" font-size="11" font-weight="600" letter-spacing="0.8">HOST PCPUS</text>')
    svg_nodes.append('<text x="762" y="24" fill="#808080" font-size="11" font-weight="600" letter-spacing="0.8">HOST RESOURCES &amp; IPC</text>')

    for key, vm in vm_by_key.items():
        y = vm_y[key]
        color = _vm_color(system, vm)
        crit = system.host.criticality.get(vm.name, "")
        crit_label = f" [{crit}]" if crit else ""
        detail = f"{len(vm.vcpus)} vCPU · {format_bytes(vm.ram_bytes)}"
        svg_nodes.append(
            f'<g>'
            f'<rect x="24" y="{y - 21:.1f}" width="224" height="42" rx="8" fill="#121212" stroke="#2c2c2c" stroke-width="1.2"/>'
            f'<rect x="24" y="{y - 21:.1f}" width="4" height="42" rx="2" fill="{color}"/>'
            f'<text x="38" y="{y - 3:.1f}" fill="#ffffff" font-size="12" font-weight="650">{_e(vm.name)}{_e(crit_label)}</text>'
            f'<text x="38" y="{y + 13:.1f}" fill="#808080" font-size="10.5">{_e(detail)}</text>'
            f'</g>'
        )

    for pcpu in pcpu_nodes:
        y = pcpu_y[pcpu]
        is_conflict = pcpu in conflict_pcpus
        stroke = "#f4212e" if is_conflict else "#2c2c2c"
        fill = "rgba(244,33,46,0.12)" if is_conflict else "#121212"
        users = [
            f"{vm_by_key[vn].name}:p{pr}" if pr is not None else vm_by_key[vn].name
            for vn, p, pr in vm_pcpu_edges
            if p == pcpu
        ]
        sub = f"{len(users)} vCPU · CONFLICT" if is_conflict else (f"{len(users)} vCPU" if users else "idle")
        sub_color = "#ff5a65" if is_conflict else "#808080"
        svg_nodes.append(
            f'<g>'
            f'<rect x="442" y="{y - 19:.1f}" width="156" height="38" rx="8" fill="{fill}" stroke="{stroke}" stroke-width="1.2"/>'
            f'<text x="456" y="{y - 2:.1f}" fill="#ffffff" font-size="12" font-weight="650">pCPU {pcpu}</text>'
            f'<text x="456" y="{y + 12:.1f}" fill="{sub_color}" font-size="10.5">{_e(sub)}</text>'
            f'</g>'
        )

    if not res_nodes:
        y = height / 2
        svg_nodes.append(
            f'<rect x="762" y="{y - 18:.1f}" width="254" height="36" rx="8" fill="#121212" stroke="#2c2c2c" stroke-dasharray="4,3"/>'
            f'<text x="778" y="{y + 4:.1f}" fill="#808080" font-size="11">No shared/pass-through resources</text>'
        )
    else:
        for res_name in res_nodes:
            y = res_y[res_name]
            unique_owners = list(dict.fromkeys(resource_owners[res_name]))
            owner_names = sorted({vm_by_key[key].name for key in unique_owners})
            is_conflict = resource_conflict(res_name, unique_owners)
            stroke = "#f4212e" if is_conflict else "#2c2c2c"
            fill = "rgba(244,33,46,0.12)" if is_conflict else "#121212"
            kind = resource_kinds.get(res_name, "resource")
            tag = conflict_rules_by_resource.get(res_name, "SHARED") if is_conflict else kind
            short_name = res_name if len(res_name) <= 28 else "..." + res_name[-25:]
            sub = f"{tag} · {', '.join(owner_names)}"
            if len(sub) > 36:
                sub = sub[:33] + "..."
            svg_nodes.append(
                f'<g>'
                f'<rect x="762" y="{y - 19:.1f}" width="254" height="38" rx="8" fill="{fill}" stroke="{stroke}" stroke-width="1.2"/>'
                f'<text x="774" y="{y - 2:.1f}" fill="#ffffff" font-size="11.5" font-weight="600" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">{_e(short_name)}</text>'
                f'<text x="774" y="{y + 12:.1f}" fill="{"#ff5a65" if is_conflict else "#808080"}" font-size="10">{_e(sub)}</text>'
                f'</g>'
            )

    return f"""
    <div class="topo-graph">
      <svg viewBox="0 0 {width} {height}" role="img" aria-label="System resource and inter-VM topology graph">
        {''.join(svg_edges)}
        {''.join(svg_nodes)}
      </svg>
    </div>
    """


def render_memory_maps_html(system: HypervisorSystem, findings: list[Finding]) -> str:
    """Render compressed per-VM guest-physical address map SVGs (RAM/ROM/MMIO/LAPIC)."""
    conflict_vms = {
        f.vm for f in findings if f.rule_id in {"QVM007", "QVM011", "QVM029"} and f.vm
    }
    cards: list[str] = []
    for vm in system.vms:
        entries: list[tuple[int, int, str, str, str]] = []
        # (start, end, kind, label, color)
        for region in vm.memory:
            if region.length <= 0:
                continue
            start = region.resolved_start if region.resolved_start is not None else (region.start or 0)
            end = start + region.length
            color = {"ram": "#d4d4d4", "rom": "#8a8a8a", "reserve": "#525252"}.get(region.kind, "#d4d4d4")
            entries.append((start, end, region.kind, f"{region.kind.upper()} {format_bytes(region.length)}", color))
        for vdev in vm.vdevs:
            if vdev.loc is not None:
                start, length = vdev.loc
                if vdev.type == "8259" and start < 0x1000:
                    continue
                end = start + (length if length > 0 else 0x1000)
                entries.append((start, end, "vdev", f"vdev:{vdev.display_name}", "#f59e0b"))
        for passthrough in vm.passthrough:
            for loc in passthrough.locations:
                if loc.kind == "mem" and loc.guest_start is not None and loc.length:
                    entries.append(
                        (
                            loc.guest_start,
                            loc.guest_start + loc.length,
                            "pass",
                            f"pass:{loc.guest_start:#x}",
                            "#00ba7c",
                        )
                    )
        if system.host.arch == "x86_64":
            entries.append((0xFEE00000, 0xFEE01000, "lapic", "x86 LAPIC", "#525252"))
        if not entries:
            continue

        entries.sort(key=lambda item: (item[0], item[1]))
        # Detect overlaps for visual red outline
        overlap_flags = [False] * len(entries)
        for i in range(len(entries)):
            for j in range(i + 1, len(entries)):
                if entries[i][2] == "lapic" and entries[j][2] == "lapic":
                    continue
                if entries[i][0] < entries[j][1] and entries[j][0] < entries[i][1]:
                    if not (entries[i][2] == "lapic" and entries[j][2] not in {"ram", "rom"}):
                        if not (entries[j][2] == "lapic" and entries[i][2] not in {"ram", "rom"}):
                            overlap_flags[i] = True
                            overlap_flags[j] = True

        # Render cleanly as evenly spaced proportional address bands so low/MMIO/high are all readable
        n = len(entries)
        gap = 8
        total_w = 960
        box_w = max(84, (total_w - gap * (n - 1)) / n)
        svg_w = max(total_w, int(n * box_w + gap * (n - 1)))
        blocks: list[str] = []
        for idx, (start, end, kind, label, color) in enumerate(entries):
            x = idx * (box_w + gap)
            is_bad = overlap_flags[idx]
            stroke = "#f4212e" if is_bad else color
            fill = "rgba(244,33,46,0.14)" if is_bad else "#121212"
            short_lbl = label if len(label) <= 18 else label[:15] + "..."
            addr_lbl = f"{start:#x}"
            blocks.append(
                f'<g>'
                f'<rect x="{x:.1f}" y="18" width="{box_w:.1f}" height="40" rx="6" fill="{fill}" stroke="{"#f4212e" if is_bad else "#2c2c2c"}" stroke-width="{"1.6" if is_bad else "1.1"}"/>'
                f'<rect x="{x:.1f}" y="18" width="{box_w:.1f}" height="3" rx="1.5" fill="{stroke}"/>'
                f'<text x="{x + 8:.1f}" y="38" fill="#ffffff" font-size="10.5" font-weight="600">{_e(short_lbl)}</text>'
                f'<text x="{x + 8:.1f}" y="52" fill="{"#ff5a65" if is_bad else "#808080"}" font-size="9.5" font-family="ui-monospace,SFMono-Regular,Menlo,monospace">{_e(addr_lbl)}</text>'
                f'<title>{_e(label)}: {start:#x}..{max(start, end - 1):#x}{" (OVERLAP)" if is_bad else ""}</title>'
                f'</g>'
            )

        has_conflict = vm.name in conflict_vms or any(overlap_flags)
        badge = (
            '<span class="badge critical">address overlap</span>'
            if has_conflict
            else '<span class="badge ok">disjoint map</span>'
        )
        cards.append(
            f"""
            <div class="mem-map-card">
              <div class="mem-map-head">
                <span><span class="dot" style="background:{_vm_color(system, vm)}"></span><strong>{_e(vm.name)}</strong> <span class="muted small">guest-physical address space</span></span>
                {badge}
              </div>
              <svg viewBox="0 0 {svg_w} 68" class="mem-map-svg" role="img" aria-label="{_e(vm.name)} guest physical address map">
                {''.join(blocks)}
              </svg>
            </div>
            """
        )

    if not cards:
        return ""
    return f"""
    <div class="mem-maps">
      {''.join(cards)}
    </div>
    """


def _render_memory(system: HypervisorSystem, findings: list[Finding] | None = None) -> str:
    host_bytes = system.host.memory_bytes
    reserve_bytes = system.host.reserve_bytes
    budget = max(0, host_bytes - reserve_bytes)
    total_ram = sum(vm.ram_bytes for vm in system.vms)
    total_rom = sum(vm.rom_bytes for vm in system.vms)
    ratio = (total_ram / budget * 100) if budget else (100.0 if total_ram > 0 else 0.0)
    over = total_ram > budget
    fill_width = min(100, max(0.0, ratio))

    rows = "".join(
        f"""
        <tr>
          <td><span class="dot" style="background:{_vm_color(system, vm)}"></span>{_e(vm.name)}</td>
          <td>{_e(format_bytes(vm.ram_bytes))}</td>
          <td>{_e(format_bytes(vm.rom_bytes))}</td>
          <td>{len(vm.memory)}</td>
          <td>{len(vm.vcpus)}</td>
          <td>{len(vm.vdevs)}</td>
        </tr>
        """
        for vm in system.vms
    )

    over_label = (
        f'<span class="badge critical">over by {_e(format_bytes(total_ram - budget))}</span>'
        if over
        else f'<span class="badge ok">{ratio:.0f}% used</span>'
    )
    reserve_note = (
        f"Host {_e(format_bytes(host_bytes))} − {_e(format_bytes(reserve_bytes))} reserved "
        f"= {_e(format_bytes(budget))} guest budget."
        if reserve_bytes
        else f"Host budget: {_e(format_bytes(budget))}."
    )

    return f"""
    <div class="memory">
      <div class="memory-head">
        <span>Guest RAM: <strong>{_e(format_bytes(total_ram))}</strong> / {_e(format_bytes(budget))} budget</span>
        {over_label}
      </div>
      <div class="bar"><div class="fill {'over' if over else ''}" style="width:{fill_width:.1f}%"></div></div>
      <div class="muted small">{reserve_note} Guest ROM: {_e(format_bytes(total_rom))}</div>
    </div>
    <table>
      <thead><tr><th>VM</th><th>RAM</th><th>ROM</th><th>Regions</th><th>vCPUs</th><th>vdevs</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
    {render_memory_maps_html(system, findings or [])}
    """


def _render_devices(system: HypervisorSystem) -> str:
    claims: dict[str, list[tuple[VM, str, bool]]] = defaultdict(list)
    for vm in system.vms:
        for vdev in vm.vdevs:
            if vdev.hostdev:
                read_only = vdev.hostdev.startswith("<")
                path = vdev.hostdev[1:] if read_only else vdev.hostdev
                claims[path].append((vm, vdev.display_name, read_only))
    device_paths = set(system.host.devices) | set(claims)
    if not device_paths:
        return '<div class="empty">No host devices are declared or claimed.</div>'

    rows: list[str] = []
    for path in sorted(device_paths):
        owners = claims.get(path, [])
        by_vm: dict[str, list[str]] = defaultdict(list)
        for vm, label, read_only in owners:
            by_vm[vm.name].append(f"{label}{' (ro)' if read_only else ''}")
        writable_vms = {vm.name for vm, _, read_only in owners if not read_only}
        if len(writable_vms) > 1:
            status = '<span class="badge warning">shared file (writable)</span>'
        elif len(by_vm) > 1:
            status = '<span class="badge ok">shared read-only</span>'
        elif len(by_vm) == 1:
            status = '<span class="badge ok">claimed</span>'
        else:
            status = '<span class="badge muted">free</span>'
        owner_text = ", ".join(
            f"{vm_name} ({', '.join(labels)})" for vm_name, labels in sorted(by_vm.items())
        ) or "—"
        meta = system.host.devices.get(path, {})
        rows.append(
            f"""
            <tr>
              <td class="mono">{_e(path)}</td>
              <td>{_e(meta.get('type', 'unknown'))}</td>
              <td>{_e(owner_text)}</td>
              <td>{status}</td>
            </tr>
            """
        )

    return f"""
    <table>
      <thead><tr><th>Host path</th><th>Type</th><th>Used by</th><th>Status</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
    """


def _render_passthrough(system: HypervisorSystem) -> str:
    rows: list[str] = []
    for vm in system.vms:
        for passthrough in vm.passthrough:
            locations = ", ".join(loc.raw for loc in passthrough.locations) or "—"
            interrupts = (
                ", ".join(
                    guest + (f"={host_vector}" if host_vector is not None else "")
                    for guest, host_vector in passthrough.intrs
                    if guest is not None
                )
                or "—"
            )
            rows.append(
                f"""
                <tr>
                  <td>{_e(vm.name)}</td>
                  <td>{_e(passthrough.blob_type or 'pass')}</td>
                  <td class="mono">{_e(locations)}</td>
                  <td class="mono">{_e(interrupts)}</td>
                </tr>
                """
            )

    if not rows:
        return ""

    return f"""
    <h2>Pass-through resources</h2>
    <table>
      <thead><tr><th>VM</th><th>Type</th><th>Location</th><th>Interrupt (guest=host)</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
    <div class="sim-note">Guest interrupt numbers are per-VM namespaces. Only explicit host vectors can collide across VMs.</div>
    """


def _vm_by_name(system: HypervisorSystem, name: str) -> VM | None:
    for vm in system.vms:
        if vm.name == name:
            return vm
    return None


def _render_simulation(system: HypervisorSystem, simulation: SimulationResult | None) -> str:
    if simulation is None:
        return (
            '<div class="empty">Attach a <span class="mono">--workloads</span> file '
            "to see a deadline simulation. The demo includes one.</div>"
        )

    modeled = len(simulation.tasks)
    missed = simulation.total_missed
    missed_tasks = simulation.missed_tasks
    horizon_us = max(1, simulation.horizon_us)
    horizon_ms = horizon_us / 1000

    cards = f"""
    <div class="sim-cards">
      <div class="sim-card"><div class="num">{modeled}</div><div class="label">modeled vCPUs</div></div>
      <div class="sim-card {'bad' if missed else 'good'}"><div class="num">{missed}</div><div class="label">deadline misses</div></div>
      <div class="sim-card"><div class="num">{horizon_ms:.0f} ms</div><div class="label">simulated horizon</div></div>
    </div>
    """

    if missed:
        names = ", ".join(f"{task.vm}/vCPU{task.vcpu}" for task in missed_tasks)
        late = sum(task.late for task in simulation.tasks)
        unfinished = sum(task.unfinished for task in simulation.tasks)
        safety_note = (
            f" <b>{simulation.safety_missed} safety-critical "
            f"{'miss' if simulation.safety_missed == 1 else 'misses'}.</b>"
            if simulation.safety_missed
            else " No safety-critical misses; the remaining failures are best-effort."
        )
        miss_label = "deadline miss" if missed == 1 else "deadline misses"
        task_label = "task" if len(missed_tasks) == 1 else "tasks"
        callout = (
            f'<div class="callout bad"><b>{missed} {miss_label}</b> across '
            f"{len(missed_tasks)} {task_label} in {horizon_ms:.0f} ms: {_e(names)} "
            f"({late} late, {unfinished} unfinished).{safety_note}</div>"
        )
    else:
        callout = (
            f'<div class="callout good"><b>No deadline misses</b> in the modeled '
            f"{horizon_ms:.0f} ms horizon.</div>"
        )

    active = [pcpu for pcpu in simulation.pcpus if pcpu.segments]
    gantt_rows: list[str] = []
    for pcpu in active:
        missed_here = sum(
            task.missed
            for task in simulation.tasks
            if task.missed and pcpu.pcpu in task.affinity
        )
        badge = (
            f'<span class="badge critical">{missed_here} '
            f'{"miss" if missed_here == 1 else "misses"}</span>'
            if missed_here
            else f'<span class="badge {"ok" if pcpu.utilization < 1.0 else "warning"}">{pcpu.utilization * 100:.0f}%</span>'
        )
        grid = "".join(
            f'<line x1="{x}" y1="0" x2="{x}" y2="28" stroke="#262626" stroke-width="0.6"/>'
            for x in (0, 250, 500, 750, 1000)
        )
        rects: list[str] = []
        for segment in pcpu.segments:
            if segment.vm == "__switch__":
                color = "#525252"
                title = f"context switch {segment.start}-{segment.end} us"
            else:
                vm = _vm_by_name(system, segment.vm)
                color = _vm_color(system, vm) if vm else "#808080"
                title = f"{segment.vm}/vCPU{segment.vcpu} {segment.start}-{segment.end} us"
            x = segment.start / horizon_us * 1000
            width = max(0.4, (segment.end - segment.start) / horizon_us * 1000)
            rects.append(
                f'<rect x="{x:.2f}" y="4" width="{width:.2f}" height="20" rx="2" '
                f'fill="{color}"><title>{_e(title)}</title></rect>'
            )
        # Overlay crisp vertical red dashed cutoff markers for missed deadlines on this pCPU
        markers: list[str] = []
        for ev in getattr(simulation, "deadline_events", []):
            if ev.pcpu == pcpu.pcpu and ev.missed and ev.time_us <= horizon_us:
                dx = ev.time_us / horizon_us * 1000
                markers.append(
                    f'<line x1="{dx:.2f}" y1="0" x2="{dx:.2f}" y2="28" stroke="#f4212e" '
                    f'stroke-width="1.3" stroke-dasharray="2.2,1.6">'
                    f'<title>MISSED DEADLINE: {_e(ev.vm)}/vCPU{ev.vcpu} at {ev.time_us} us</title></line>'
                    f'<polygon points="{dx - 2.6:.2f},0 {dx + 2.6:.2f},0 {dx:.2f},4.2" fill="#f4212e"/>'
                )
        gantt_rows.append(
            f"""
            <div class="gantt-row">
              <div class="gantt-label">pCPU {pcpu.pcpu} {badge}</div>
              <div class="gantt-track">
                <svg viewBox="0 0 1000 28" preserveAspectRatio="none" role="img"
                     aria-label="pCPU {pcpu.pcpu} scheduling timeline">
                  <rect x="0" y="0" width="1000" height="28" fill="#141414" rx="4"/>
                  {grid}
                  {''.join(rects)}
                  {''.join(markers)}
                </svg>
              </div>
            </div>
            """
        )

    gantt = ""
    if gantt_rows:
        gantt = f"""
        <div class="gantt">
          <div class="gantt-axis"><span>0 ms</span><span>{horizon_ms / 2:.1f} ms</span><span>{horizon_ms:.1f} ms</span></div>
          {''.join(gantt_rows)}
        </div>
        """

    legend_items: list[str] = []
    seen_vms: set[str] = set()
    for workload in simulation.workloads:
        if workload.vm in seen_vms:
            continue
        seen_vms.add(workload.vm)
        vm = _vm_by_name(system, workload.vm)
        color = _vm_color(system, vm) if vm else "#808080"
        legend_items.append(
            f'<span><i class="dot" style="background:{color}"></i>{_e(workload.vm)}</span>'
        )
    if any(ev.missed for ev in getattr(simulation, "deadline_events", [])):
        legend_items.append(
            '<span><i class="dot" style="background:#f4212e"></i>missed deadline cutoff</span>'
        )
    legend = f'<div class="legend">{"".join(legend_items)}</div>' if legend_items else ""

    rows: list[str] = []
    for task in simulation.tasks:
        if task.pcpu is not None:
            pcpu_text = f"pCPU {task.pcpu}"
        elif set(task.affinity) == set(range(system.host.pcpus)):
            pcpu_text = "floating"
        else:
            pcpu_text = "affinity " + ",".join(str(pcpu) for pcpu in task.affinity)
        utilization = f"{task.runtime_us / horizon_us * 100:.1f}%"
        row_class = ' class="miss-row"' if task.missed else ""
        wcrt_text = (
            f"{task.wcrt_us} us"
            if task.wcrt_us is not None
            else ("n/a" if task.missed == 0 else "unschedulable")
        )
        if task.slack_us is None:
            slack_cls = "slack-bad"
            slack_text = "unschedulable"
        else:
            slack_cls = "slack-bad" if (task.slack_us < 0 or task.unfinished > 0 or task.missed) else "slack-ok"
            slack_text = f"{task.slack_us:+d} us"
        policy_text = task.policy or "r"
        rows.append(
            f"""
            <tr{row_class}>
              <td>{_e(task.vm)}</td>
              <td>vCPU{task.vcpu}</td>
              <td>{_e(pcpu_text)}</td>
              <td>{task.priority}{_e(policy_text)}</td>
              <td>{task.period_us} us</td>
              <td>{task.exec_us} us</td>
              <td>{task.jobs}</td>
              <td>{task.on_time}</td>
              <td>{task.late}</td>
              <td>{task.unfinished}</td>
              <td>{task.missed}</td>
              <td>{utilization}</td>
              <td>{task.max_response_us} us</td>
              <td>{wcrt_text}</td>
              <td class="{slack_cls}">{slack_text}</td>
            </tr>
            """
        )

    table = (
        f"""
        <table class="sim-table">
          <thead><tr>
            <th>VM</th><th>vCPU</th><th>pCPU</th><th>Prio</th>
            <th>Period</th><th>Exec</th><th>Jobs</th><th>On time</th><th>Late</th>
            <th>Unfinished</th><th>Misses</th>
            <th>Util</th><th>Max resp</th><th>WCRT (RTA)</th><th>Slack</th>
          </tr></thead>
          <tbody>{''.join(rows)}</tbody>
        </table>
        """
        if rows
        else '<div class="empty">No workloads matched the configured vCPUs.</div>'
    )

    meta_pills: list[str] = []
    if simulation.hyperperiod_us:
        meta_pills.append(
            f'<span class="badge {"ok" if simulation.covers_hyperperiod else "warning"}">'
            f'Hyperperiod {simulation.hyperperiod_us} us</span>'
        )
    if simulation.aps_active:
        meta_pills.append(
            f'<span class="badge info">APS active ({simulation.aps_window_us} us window)</span>'
        )
    if simulation.sporadic_active:
        meta_pills.append('<span class="badge info">Sporadic server active</span>')
    if simulation.switch_overhead_us:
        meta_pills.append(
            f'<span class="badge muted">Switch overhead {simulation.switch_overhead_us} us</span>'
        )
    meta_bar = f'<div class="meta-pills">{"".join(meta_pills)}</div>' if meta_pills else ""

    affinity_note = ""
    if any(len(task.affinity) > 1 for task in simulation.tasks):
        affinity_note = (
            '<div class="sim-note">Multi-pCPU affinity vCPUs are simulated with migration; '
            "the Gantt shows where each vCPU actually ran.</div>"
        )

    return f"""
    {cards}
    {meta_bar}
    {callout}
    {gantt}
    {legend}
    {table}
    <div class="sim-note">
      Global fixed-priority preemptive vCPU model with affinity; unspecified policy defaults to
      round-robin (timeslice {simulation.rr_quantum_us} us), explicit f is FIFO, o is round-robin,
      s models QNX sporadic budget depletion/replenishment, and APS partitions enforce sliding-window
      budgets when declared in host.json. WCRT is exact fixed-priority Response-Time Analysis for
      pinned single-core tasks. Excludes hardware interrupts, host service threads, cache effects,
      and guest-internal schedulers.
    </div>
    {affinity_note}
    """


def _render_suppressed(suppressed: list[SuppressedFinding]) -> str:
    if not suppressed:
        return ""
    rows: list[str] = []
    for item in suppressed:
        finding = item.finding
        location = ""
        if finding.file:
            location = f"{_e(Path(finding.file).name)}"
            if finding.line:
                location += f":{_e(finding.line)}"
        rows.append(
            f"""
            <tr>
              <td><span class="badge muted">SUPPRESSED</span></td>
              <td class="rule">{_e(finding.rule_id)}</td>
              <td>{_e(finding.message)}</td>
              <td>{_e(item.reason)}</td>
              <td class="loc">{_e(item.source)}</td>
              <td class="loc" title="{_e(finding.file or '')}">{location}</td>
            </tr>
            """
        )
    return f"""
    <h2>Suppressed findings ({len(suppressed)}, not failing)</h2>
    <table class="findings">
      <thead><tr><th>Status</th><th>Rule</th><th>Finding</th><th>Reason</th><th>Source</th><th>Location</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
    """


def _static_verdict(summary: dict[str, int]) -> tuple[str, str, str]:
    if summary["critical"] or summary["error"]:
        badge = "critical"
        parts = []
        if summary["critical"]:
            parts.append(f"{summary['critical']} critical")
        if summary["error"]:
            parts.append(f"{summary['error']} error")
        if summary["warning"]:
            parts.append(f"{summary['warning']} warning")
        return "FAIL", badge, ", ".join(parts)
    if summary["warning"]:
        return "WARN", "warning", f"{summary['warning']} warning"
    return "PASS", "ok", "0 critical, 0 error, 0 warning"


def _render_dryrun_panel(findings: list[Finding], dryrun) -> str:
    summary = summarize(findings)
    static_label, static_badge, static_detail = _static_verdict(summary)
    dry_label = "PASS" if dryrun.ok else "FAIL"
    dry_badge = "ok" if dryrun.ok else "critical"
    dry_detail = f"{dryrun.passed}/{dryrun.total} VMs passed"
    if dryrun.failed:
        dry_detail += f", {dryrun.failed} failed"
    if dryrun.unknown:
        dry_detail += f", {dryrun.unknown} unknown"
    one_line = (
        f"Per-VM qvm dryrun: {dryrun.verdict()} | "
        f"System-level QVM Guard: {static_label} ({static_detail})"
    )
    rows = []
    for entry in dryrun.entries:
        badge = {"pass": "ok", "fail": "critical"}.get(entry.status, "warning")
        status = {"pass": "PASS", "fail": "FAIL"}.get(entry.status, "UNKNOWN")
        exit_text = "—" if entry.exit_code is None else str(entry.exit_code)
        rows.append(
            f"""
            <tr>
              <td>{_e(entry.name)}</td>
              <td><span class="badge {badge}">{status}</span></td>
              <td>{_e(exit_text)}</td>
              <td>{_e(entry.detail)}</td>
            </tr>
            """
        )
    return f"""
    <h2>Runtime vs system verification</h2>
    <div class="callout {"bad" if (not dryrun.ok or static_label == "FAIL") else "good"}">
      <b>{_e(one_line)}</b>
    </div>
    <table class="verification">
      <thead><tr><th>Check</th><th>Verdict</th><th>Detail</th></tr></thead>
      <tbody>
        <tr>
          <td>Per-VM qvm dryrun</td>
          <td><span class="badge {dry_badge}">{dry_label}</span></td>
          <td>{_e(dry_detail)}</td>
        </tr>
        <tr>
          <td>System-level QVM Guard</td>
          <td><span class="badge {static_badge}">{static_label}</span></td>
          <td>{_e(static_detail)}</td>
        </tr>
      </tbody>
    </table>
    <table style="margin-top:12px">
      <thead><tr><th>Dryrun target</th><th>Status</th><th>Exit</th><th>Detail</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
    <div class="sim-note">A per-VM <span class="mono">qvm dryrun</span> checks each VM process in isolation; it cannot see cross-VM pCPU, host memory, pass-through, or backing-file conflicts.</div>
    """


def _render_shmem(system: HypervisorSystem) -> str:
    rows: list[str] = []
    for vm in system.vms:
        for vdev in vm.vdevs:
            if vdev.type != "shmem":
                continue
            creates = ", ".join(item.raw for item in vdev.shmem_creates) or "—"
            allow = ", ".join(vdev.shmem_allow) or "—"
            deny = ", ".join(vdev.shmem_deny) or "—"
            rows.append(
                f"""
                <tr>
                  <td>{_e(vm.name)}</td>
                  <td>{_e(vdev.display_name)}</td>
                  <td class="mono">{_e(creates)}</td>
                  <td class="mono">{_e(allow)}</td>
                  <td class="mono">{_e(deny)}</td>
                </tr>
                """
            )
    if not rows:
        return ""
    return f"""
    <h2>Shared-memory vdevs</h2>
    <table>
      <thead><tr><th>VM</th><th>vdev</th><th>create</th><th>allow</th><th>deny</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
    """


def render_html(
    system: HypervisorSystem,
    findings: list[Finding],
    simulation: SimulationResult | None = None,
    suppressed: list[SuppressedFinding] | None = None,
    dryrun=None,
) -> str:
    summary = summarize(findings)
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    total_vcpus = sum(len(vm.vcpus) for vm in system.vms)

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>QVM Guard report — {_e(system.host.name)}</title>
<style>
  :root {{
    --bg:#000000; --panel:#0a0a0a; --panel2:#141414; --border:#262626;
    --text:#e5e5e5; --heading:#ffffff; --muted:#808080; --critical:#f4212e; --error:#ff5a65;
    --warning:#f59e0b; --info:#d4d4d4; --ok:#00ba7c;
  }}
  * {{ box-sizing:border-box; }}
  html {{ background:#000000; color-scheme:dark; }}
  body {{ margin:0; background:#000000; color:var(--text);
    font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
    -webkit-font-smoothing:antialiased; }}
  .wrap {{ max-width:1180px; margin:0 auto; padding:26px 22px 60px; }}
  header {{ display:flex; justify-content:space-between; gap:20px; align-items:flex-start;
    border-bottom:1px solid var(--border); padding-bottom:18px; margin-bottom:20px; }}
  h1 {{ margin:0; font-size:22px; font-weight:700; letter-spacing:-.025em; color:var(--heading); }}
  h1 span {{ color:var(--heading); }}
  h2 {{ font-size:12px; font-weight:600; text-transform:uppercase; letter-spacing:.08em; margin:30px 0 11px; color:#8e8e8e; }}
  h3, h4 {{ margin:0 0 8px; color:var(--heading); }}
  .muted {{ color:var(--muted); }}
  .small {{ font-size:12px; }}
  .mono {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; }}
  .cards {{ display:grid; grid-template-columns:repeat(4,1fr); gap:10px; margin:16px 0 8px; }}
  .card {{ background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:13px 15px; }}
  .card .num {{ font-size:26px; font-weight:700; line-height:1.1; font-variant-numeric:tabular-nums; color:var(--heading); }}
  .card .label {{ color:var(--muted); font-size:11px; font-weight:600; text-transform:uppercase; letter-spacing:.07em; margin-top:4px; }}
  .card.critical .num {{ color:var(--critical); }}
  .card.error .num {{ color:var(--error); }}
  .card.warning .num {{ color:var(--warning); }}
  .card.info .num {{ color:var(--heading); }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:9999px; font-size:10.5px;
    font-weight:700; letter-spacing:.04em; white-space:nowrap; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }}
  .badge.critical {{ background:rgba(244,33,46,.15); color:var(--critical); border:1px solid rgba(244,33,46,.38); }}
  .badge.error {{ background:rgba(255,90,101,.14); color:var(--error); border:1px solid rgba(255,90,101,.34); }}
  .badge.warning {{ background:rgba(245,158,11,.14); color:var(--warning); border:1px solid rgba(245,158,11,.36); }}
  .badge.info {{ background:rgba(255,255,255,.08); color:#d4d4d4; border:1px solid #3a3a3a; }}
  .badge.ok {{ background:rgba(0,186,124,.14); color:var(--ok); border:1px solid rgba(0,186,124,.36); }}
  .badge.muted {{ background:rgba(255,255,255,.06); color:var(--muted); border:1px solid var(--border); }}
  table {{ width:100%; border-collapse:collapse; background:var(--panel);
    border:1px solid var(--border); border-radius:14px; overflow:hidden; }}
  th, td {{ text-align:left; padding:9px 11px; border-bottom:1px solid var(--border); vertical-align:top; font-variant-numeric:tabular-nums; }}
  th {{ background:var(--panel2); color:var(--muted); font-size:10.5px; text-transform:uppercase;
    letter-spacing:.06em; font-weight:600; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }}
  tr:last-child td {{ border-bottom:none; }}
  td.rule {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; color:var(--heading); font-weight:600; white-space:nowrap; }}
  td.loc {{ color:var(--muted); font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; white-space:nowrap; }}
  .fix {{ color:var(--muted); font-size:12px; margin-top:4px; }}
  .empty {{ background:var(--panel); border:1px dashed var(--border); border-radius:14px;
    padding:18px; color:var(--muted); }}
  .cpu-grid {{ display:grid; grid-template-columns:repeat(8,minmax(0,1fr)); gap:10px; align-items:start; }}
  .cpu-column {{ background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:10px; min-height:92px; }}
  .cpu-column.conflict {{ border-color:rgba(244,33,46,.6); box-shadow:0 0 0 1px rgba(244,33,46,.22) inset; }}
  .cpu-column.warning {{ border-color:rgba(245,158,11,.6); box-shadow:0 0 0 1px rgba(245,158,11,.2) inset; }}
  .cpu-head {{ display:flex; justify-content:space-between; align-items:center; gap:4px;
    font-size:11px; color:var(--muted); margin-bottom:8px; white-space:nowrap; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }}
  .chip {{ background:var(--panel2); border-left:3px solid #d4d4d4; border-radius:8px;
    padding:7px 8px; margin:6px 0; }}
  .chip-vm {{ font-weight:650; font-size:11px; color:var(--heading); overflow-wrap:anywhere; }}
  .chip-detail {{ color:var(--muted); font-size:10px; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }}
  .empty-chip {{ border-left-color:var(--border); color:var(--muted); font-size:12px; }}
  .chip-row {{ display:flex; flex-wrap:wrap; gap:8px; }}
  .floating {{ margin-top:12px; }}
  .floating .chip {{ min-width:160px; }}
  .memory {{ background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:14px; margin-bottom:12px; }}
  .memory-head {{ display:flex; justify-content:space-between; align-items:center; gap:10px; margin-bottom:10px; }}
  .bar {{ height:12px; background:var(--panel2); border-radius:999px; overflow:hidden; }}
  .bar .fill {{ height:100%; background:#ffffff; border-radius:999px; }}
  .bar .fill.over {{ background:var(--critical); }}
  .dot {{ display:inline-block; width:8px; height:8px; border-radius:2px; margin-right:7px; }}
  .sim-cards {{ display:grid; grid-template-columns:repeat(3,1fr); gap:10px; margin-bottom:12px; }}
  .sim-card {{ background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:12px 14px; }}
  .sim-card .num {{ font-size:24px; font-weight:700; line-height:1.1; font-variant-numeric:tabular-nums; color:var(--heading); }}
  .sim-card .label {{ color:var(--muted); font-size:10.5px; font-weight:600; text-transform:uppercase; letter-spacing:.07em; margin-top:3px; }}
  .sim-card.bad .num {{ color:var(--critical); }}
  .sim-card.good .num {{ color:var(--ok); }}
  .gantt {{ background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:13px 15px; }}
  .gantt-axis {{ display:flex; justify-content:space-between; color:var(--muted); font-size:11px;
    margin:0 0 7px 134px; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }}
  .gantt-row {{ display:flex; align-items:center; gap:10px; margin:8px 0; }}
  .gantt-label {{ width:124px; flex:none; font-size:12px; color:var(--muted); white-space:nowrap; display:flex; justify-content:space-between; align-items:center; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }}
  .gantt-label .badge {{ margin-left:4px; }}
  .gantt-track {{ flex:1; min-width:0; }}
  .gantt-track svg {{ display:block; width:100%; height:28px; }}
  .legend {{ display:flex; flex-wrap:wrap; gap:14px; margin-top:10px; color:var(--muted); font-size:12px; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }}
  .legend span {{ display:inline-flex; align-items:center; gap:6px; }}
  .miss-row td {{ background:rgba(244,33,46,.08); }}
  .miss-row td:first-child {{ border-left:2px solid var(--critical); }}
  .sim-note {{ color:var(--muted); font-size:12px; margin-top:10px; line-height:1.5; }}
  .callout {{ border-radius:12px; padding:11px 14px; margin:10px 0 14px; border:1px solid var(--border); border-left-width:3px; background:var(--panel); }}
  .callout.bad {{ border-color:rgba(244,33,46,.4); border-left-color:var(--critical); background:rgba(244,33,46,.07); }}
  .callout.good {{ border-color:rgba(0,186,124,.38); border-left-color:var(--ok); background:rgba(0,186,124,.07); }}
  .callout b {{ color:var(--heading); }}
  .verdict {{ border-radius:14px; padding:13px 16px; margin:0 0 16px; border:1px solid var(--border); border-left-width:3px; background:var(--panel); }}
  .verdict.bad {{ border-color:rgba(244,33,46,.45); border-left-color:var(--critical); background:rgba(244,33,46,.08); }}
  .verdict.warn {{ border-color:rgba(245,158,11,.42); border-left-color:var(--warning); background:rgba(245,158,11,.07); }}
  .verdict.good {{ border-color:rgba(0,186,124,.42); border-left-color:var(--ok); background:rgba(0,186,124,.07); }}
  .verdict-row {{ display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:4px; color:var(--heading); }}
  .meta-pills {{ display:flex; flex-wrap:wrap; gap:8px; margin:0 0 10px; }}
  .slack-bad {{ color:var(--critical); font-weight:700; white-space:nowrap; }}
  .slack-ok {{ color:var(--ok); font-weight:600; white-space:nowrap; }}
  table.sim-table th, table.sim-table td {{ white-space:nowrap; padding:8px 8px; font-size:12px; }}
  .topo-graph {{ background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:13px 15px; overflow-x:auto; }}
  .topo-graph svg {{ display:block; width:100%; height:auto; min-width:680px; }}
  .mem-maps {{ display:flex; flex-direction:column; gap:10px; margin-top:14px; }}
  .mem-map-card {{ background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:11px 14px; overflow-x:auto; }}
  .mem-map-head {{ display:flex; justify-content:space-between; align-items:center; gap:10px; margin-bottom:6px; }}
  .mem-map-head strong {{ color:var(--heading); }}
  .mem-map-svg {{ display:block; width:100%; height:68px; min-width:640px; }}
  footer {{ margin-top:40px; color:var(--muted); font-size:12px; border-top:1px solid var(--border); padding-top:14px; }}
  @media (max-width:1000px) {{ .cpu-grid {{ grid-template-columns:repeat(4,minmax(0,1fr)); }} }}
  @media (max-width:720px) {{
    .cards {{ grid-template-columns:repeat(2,1fr); }}
    header {{ flex-direction:column; }}
    .cpu-grid {{ grid-template-columns:repeat(2,minmax(0,1fr)); }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1>QVM <span>Guard</span> report</h1>
      <div class="muted">{_e(system.host.name)} · {system.host.pcpus} pCPUs · {_e(format_bytes(system.host.memory_bytes))} · {len(system.vms)} VMs · {total_vcpus} vCPUs</div>
    </div>
    <div class="muted small">Generated {_e(generated)}<br>qvm-guard {_e(__version__)}</div>
  </header>

  {_render_verdict_banner(findings, simulation, suppressed or [], dryrun)}

  <div class="cards">
    <div class="card critical"><div class="num">{summary['critical']}</div><div class="label">Critical</div></div>
    <div class="card error"><div class="num">{summary['error']}</div><div class="label">Errors</div></div>
    <div class="card warning"><div class="num">{summary['warning']}</div><div class="label">Warnings</div></div>
    <div class="card info"><div class="num">{summary['info']}</div><div class="label">Info</div></div>
  </div>

  {_render_dryrun_panel(findings, dryrun) if dryrun is not None else ""}

  <h2>Findings</h2>
  {_render_findings(findings)}

  {_render_suppressed(suppressed or [])}

  <h2>System resource &amp; inter-VM topology</h2>
  {render_topology_graph_svg(system, findings)}

  <h2>CPU topology</h2>
  {_render_cpu_topology(system, findings)}

  <h2>Scheduling what-if</h2>
  {_render_simulation(system, simulation)}

  <h2>Memory budget &amp; guest-physical address maps</h2>
  {_render_memory(system, findings)}

  <h2>Host paths and vdev backends</h2>
  {_render_devices(system)}

  {_render_passthrough(system)}

  {_render_shmem(system)}

  <footer>
    QVM Guard validates QNX Hypervisor configuration statically. It is not a substitute for booting the system with <span class="mono">qvm</span>.
    Rules are based on the QNX Hypervisor 8.0 User's Guide.
  </footer>
</div>
</body>
</html>
"""


def write_report(
    path: Path,
    system: HypervisorSystem,
    findings: list[Finding],
    simulation: SimulationResult | None = None,
    suppressed: list[SuppressedFinding] | None = None,
    dryrun=None,
) -> None:
    if path.exists() and path.is_dir():
        raise IsADirectoryError(f"report output path is a directory: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        render_html(system, findings, simulation, suppressed=suppressed, dryrun=dryrun),
        encoding="utf-8",
    )
