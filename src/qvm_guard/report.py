from __future__ import annotations

import html
import json
import os
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .model import HypervisorSystem, VCPU, VM
from .rules import Finding, summarize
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


def render_text(system: HypervisorSystem, findings: list[Finding], stream=sys.stdout) -> str:
    color = _use_color(stream)
    lines: list[str] = []
    host = system.host
    total_vcpus = sum(len(vm.vcpus) for vm in system.vms)
    total_ram = sum(vm.ram_bytes for vm in system.vms)

    lines.append(_paint(f"QVM Guard {__version__}", "info", color))
    lines.append(
        f"Host: {host.name} | {host.pcpus} pCPUs | {format_bytes(host.memory_bytes)}"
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
                location = f" ({finding.file}"
                if finding.line:
                    location += f":{finding.line}"
                location += ")"
            lines.append(
                f"{_paint(f'{label:9}', color_name, color)} "
                f"{finding.rule_id}  {finding.message}{location}"
            )
            if finding.fix:
                lines.append(f"          {_paint('fix:', 'dim', color)} {finding.fix}")

    summary = summarize(findings)
    lines.append("")
    lines.append(
        "Summary: "
        f"{summary['critical']} critical, {summary['error']} error, "
        f"{summary['warning']} warning, {summary['info']} info"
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
            }
            for vdev in vm.vdevs
        ],
        "passthrough": [
            {
                "type": passthrough.type,
                "hostdev": passthrough.hostdev,
                "name": passthrough.name,
            }
            for passthrough in vm.passthrough
        ],
        "loads": [path for path, _, _ in vm.loads],
        "cmdline": vm.cmdline,
    }


def render_json(system: HypervisorSystem, findings: list[Finding]) -> str:
    summary = summarize(findings)
    payload = {
        "tool": "qvm-guard",
        "version": __version__,
        "host": {
            "name": system.host.name,
            "pcpus": system.host.pcpus,
            "memory_bytes": system.host.memory_bytes,
            "clusters": system.host.clusters,
            "devices": system.host.devices,
            "synthetic": system.host.synthetic,
        },
        "vms": [_vm_to_dict(vm, system.host) for vm in system.vms],
        "findings": [finding.to_dict() for finding in findings],
        "summary": summary,
        "exit_code": 2 if summary["critical"] or summary["error"] else (1 if summary["warning"] else 0),
    }
    return json.dumps(payload, indent=2, sort_keys=False)


def _e(value: object) -> str:
    return html.escape(str(value), quote=True)


_VM_COLORS = [
    "#58a6ff",
    "#3fb950",
    "#d29922",
    "#bc8cff",
    "#ff7b72",
    "#39c5cf",
    "#f0883e",
    "#a5d6ff",
]


def _vm_color(system: HypervisorSystem, vm: VM) -> str:
    try:
        index = system.vms.index(vm)
    except ValueError:
        index = 0
    return _VM_COLORS[index % len(_VM_COLORS)]


def _severity_class(severity: str) -> str:
    return severity if severity in {"critical", "error", "warning", "info"} else "info"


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
              <td class="rule">{_e(finding.rule_id)}</td>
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


def _render_cpu_topology(system: HypervisorSystem) -> str:
    pinned: dict[int, list[tuple[VM, VCPU]]] = defaultdict(list)
    floating: list[tuple[VM, VCPU]] = []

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
        conflict = len(entries) > 1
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
        badge = (
            f'<span class="badge critical">{len(entries)} vCPUs</span>'
            if conflict
            else (f'<span class="badge info">{len(entries)} vCPU</span>' if entries else '<span class="badge muted">idle</span>')
        )
        columns.append(
            f"""
            <div class="cpu-column {'conflict' if conflict else ''}">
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


def _render_memory(system: HypervisorSystem) -> str:
    host_bytes = system.host.memory_bytes
    total_ram = sum(vm.ram_bytes for vm in system.vms)
    total_rom = sum(vm.rom_bytes for vm in system.vms)
    ratio = (total_ram / host_bytes * 100) if host_bytes else 0
    over = total_ram > host_bytes
    fill_width = min(100, ratio)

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
        f'<span class="badge critical">over by {_e(format_bytes(total_ram - host_bytes))}</span>'
        if over
        else f'<span class="badge ok">{ratio:.0f}% used</span>'
    )

    return f"""
    <div class="memory">
      <div class="memory-head">
        <span>Guest RAM: <strong>{_e(format_bytes(total_ram))}</strong> / {_e(format_bytes(host_bytes))}</span>
        {over_label}
      </div>
      <div class="bar"><div class="fill {'over' if over else ''}" style="width:{fill_width:.1f}%"></div></div>
      <div class="muted small">Guest ROM: {_e(format_bytes(total_rom))}</div>
    </div>
    <table>
      <thead><tr><th>VM</th><th>RAM</th><th>ROM</th><th>Regions</th><th>vCPUs</th><th>vdevs</th></tr></thead>
      <tbody>{rows}</tbody>
    </table>
    """


def _render_devices(system: HypervisorSystem) -> str:
    claims: dict[str, list[tuple[VM, str]]] = defaultdict(list)
    for vm in system.vms:
        for vdev in vm.vdevs:
            if vdev.hostdev:
                claims[vdev.hostdev].append((vm, vdev.display_name))
        for passthrough in vm.passthrough:
            if passthrough.hostdev:
                claims[passthrough.hostdev].append((vm, passthrough.name or passthrough.type))

    device_paths = set(system.host.devices) | set(claims)
    if not device_paths:
        return '<div class="empty">No host devices are declared or claimed.</div>'

    rows: list[str] = []
    for path in sorted(device_paths):
        owners = claims.get(path, [])
        by_vm: dict[str, list[str]] = defaultdict(list)
        for vm, label in owners:
            by_vm[vm.name].append(label)
        if len(by_vm) > 1:
            status = '<span class="badge critical">conflict</span>'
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
      <thead><tr><th>Host device</th><th>Type</th><th>Claimed by</th><th>Status</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>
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

    modeled = len(simulation.workloads) - len(simulation.unmodeled)
    missed = simulation.total_missed
    missed_tasks = simulation.missed_tasks
    horizon_ms = simulation.horizon_us / 1000

    cards = f"""
    <div class="sim-cards">
      <div class="sim-card"><div class="num">{modeled}</div><div class="label">modeled vCPUs</div></div>
      <div class="sim-card {'bad' if missed else 'good'}"><div class="num">{missed}</div><div class="label">deadline misses</div></div>
      <div class="sim-card"><div class="num">{horizon_ms:.0f} ms</div><div class="label">simulated horizon</div></div>
    </div>
    """

    if missed:
        names = ", ".join(f"{task.vm}/vCPU{task.vcpu}" for task in missed_tasks)
        callout = (
            f'<div class="callout bad"><b>{missed} deadline miss(es)</b> across '
            f"{len(missed_tasks)} task(s) in {horizon_ms:.0f} ms: {_e(names)}. "
            "The lowest-priority vCPU on an overcommitted pCPU may never finish a period.</div>"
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
            1 for task in simulation.tasks if task.pcpu == pcpu.pcpu and task.missed
        )
        badge = (
            f'<span class="badge critical">{missed_here} miss</span>'
            if missed_here
            else f'<span class="badge {"ok" if pcpu.utilization < 1.0 else "warning"}">{pcpu.utilization * 100:.0f}%</span>'
        )
        grid = "".join(
            f'<line x1="{x}" y1="0" x2="{x}" y2="28" stroke="#30363d" stroke-width="0.6"/>'
            for x in (0, 250, 500, 750, 1000)
        )
        rects: list[str] = []
        for segment in pcpu.segments:
            vm = _vm_by_name(system, segment.vm)
            color = _vm_color(system, vm) if vm else "#8b949e"
            x = segment.start / simulation.horizon_us * 1000
            width = max(0.4, (segment.end - segment.start) / simulation.horizon_us * 1000)
            title = (
                f"{segment.vm}/vCPU{segment.vcpu} "
                f"{segment.start}-{segment.end} us"
            )
            rects.append(
                f'<rect x="{x:.2f}" y="3" width="{width:.2f}" height="22" rx="2" '
                f'fill="{color}"><title>{_e(title)}</title></rect>'
            )
        gantt_rows.append(
            f"""
            <div class="gantt-row">
              <div class="gantt-label">pCPU {pcpu.pcpu} {badge}</div>
              <div class="gantt-track">
                <svg viewBox="0 0 1000 28" preserveAspectRatio="none" role="img"
                     aria-label="pCPU {pcpu.pcpu} scheduling timeline">
                  <rect x="0" y="0" width="1000" height="28" fill="#1c2330" rx="3"/>
                  {grid}
                  {''.join(rects)}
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
        color = _vm_color(system, vm) if vm else "#8b949e"
        legend_items.append(
            f'<span><i class="dot" style="background:{color}"></i>{_e(workload.vm)}</span>'
        )
    legend = f'<div class="legend">{"".join(legend_items)}</div>' if legend_items else ""

    rows: list[str] = []
    for task in simulation.tasks:
        pcpu_text = f"pCPU {task.pcpu}" if task.pcpu is not None else "not modeled"
        utilization = (
            f"{task.runtime_us / simulation.horizon_us * 100:.1f}%"
            if task.pcpu is not None
            else "—"
        )
        row_class = ' class="miss-row"' if task.missed else ""
        rows.append(
            f"""
            <tr{row_class}>
              <td>{_e(task.vm)}</td>
              <td>vCPU{task.vcpu}</td>
              <td>{_e(pcpu_text)}</td>
              <td>{task.priority}</td>
              <td>{task.period_us} us</td>
              <td>{task.exec_us} us</td>
              <td>{task.jobs if task.pcpu is not None else '—'}</td>
              <td>{task.completed if task.pcpu is not None else '—'}</td>
              <td>{task.missed if task.pcpu is not None else '—'}</td>
              <td>{utilization}</td>
              <td>{task.max_response_us} us</td>
            </tr>
            """
        )

    table = (
        f"""
        <table>
          <thead><tr>
            <th>VM</th><th>vCPU</th><th>pCPU</th><th>Prio</th>
            <th>Period</th><th>Exec</th><th>Jobs</th><th>Done</th><th>Missed</th>
            <th>Util</th><th>Max response</th>
          </tr></thead>
          <tbody>{''.join(rows)}</tbody>
        </table>
        """
        if rows
        else '<div class="empty">No workloads matched the configured vCPUs.</div>'
    )

    unmodeled_note = ""
    if simulation.unmodeled:
        labels = ", ".join(workload.label() for workload in simulation.unmodeled)
        unmodeled_note = (
            f'<div class="sim-note">Not modeled (floating or multi-pCPU vCPUs): '
            f"{_e(labels)}. Pin each to one pCPU to include it.</div>"
        )

    return f"""
    {cards}
    {callout}
    {gantt}
    {legend}
    {table}
    <div class="sim-note">
      Approximate fixed-priority preemptive vCPU-only model; same-priority jobs are FIFO.
      It does not model interrupts, host threads, cache effects, or the guest scheduler.
      Use it to compare placements, not as a QNX timing guarantee.
    </div>
    {unmodeled_note}
    """


def render_html(
    system: HypervisorSystem,
    findings: list[Finding],
    simulation: SimulationResult | None = None,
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
    --bg:#0d1117; --panel:#161b22; --panel2:#1c2330; --border:#30363d;
    --text:#c9d1d9; --muted:#8b949e; --critical:#f85149; --error:#ff7b72;
    --warning:#d29922; --info:#58a6ff; --ok:#3fb950;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; background:var(--bg); color:var(--text);
    font:14px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif; }}
  .wrap {{ max-width:1180px; margin:0 auto; padding:28px 20px 60px; }}
  header {{ display:flex; justify-content:space-between; gap:20px; align-items:flex-start;
    border-bottom:1px solid var(--border); padding-bottom:20px; margin-bottom:24px; }}
  h1 {{ margin:0; font-size:24px; letter-spacing:-.02em; }}
  h1 span {{ color:var(--info); }}
  h2 {{ font-size:16px; margin:34px 0 12px; color:#e6edf3; }}
  h3, h4 {{ margin:0 0 8px; }}
  .muted {{ color:var(--muted); }}
  .small {{ font-size:12px; }}
  .mono {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; }}
  .cards {{ display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin:18px 0 8px; }}
  .card {{ background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:14px; }}
  .card .num {{ font-size:26px; font-weight:700; line-height:1.1; }}
  .card .label {{ color:var(--muted); font-size:12px; text-transform:uppercase; letter-spacing:.08em; }}
  .card.critical .num {{ color:var(--critical); }}
  .card.error .num {{ color:var(--error); }}
  .card.warning .num {{ color:var(--warning); }}
  .card.info .num {{ color:var(--info); }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px;
    font-weight:700; letter-spacing:.04em; white-space:nowrap; }}
  .badge.critical {{ background:rgba(248,81,73,.16); color:var(--critical); border:1px solid rgba(248,81,73,.35); }}
  .badge.error {{ background:rgba(255,123,114,.14); color:var(--error); border:1px solid rgba(255,123,114,.35); }}
  .badge.warning {{ background:rgba(210,153,34,.14); color:var(--warning); border:1px solid rgba(210,153,34,.35); }}
  .badge.info {{ background:rgba(88,166,255,.14); color:var(--info); border:1px solid rgba(88,166,255,.35); }}
  .badge.ok {{ background:rgba(63,185,80,.14); color:var(--ok); border:1px solid rgba(63,185,80,.35); }}
  .badge.muted {{ background:rgba(139,148,158,.12); color:var(--muted); border:1px solid rgba(139,148,158,.3); }}
  table {{ width:100%; border-collapse:collapse; background:var(--panel);
    border:1px solid var(--border); border-radius:10px; overflow:hidden; }}
  th, td {{ text-align:left; padding:10px 12px; border-bottom:1px solid var(--border); vertical-align:top; }}
  th {{ background:var(--panel2); color:var(--muted); font-size:11px; text-transform:uppercase;
    letter-spacing:.08em; font-weight:600; }}
  tr:last-child td {{ border-bottom:none; }}
  td.rule {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; color:var(--info); white-space:nowrap; }}
  td.loc {{ color:var(--muted); font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; white-space:nowrap; }}
  .fix {{ color:var(--muted); font-size:12px; margin-top:4px; }}
  .empty {{ background:var(--panel); border:1px dashed var(--border); border-radius:10px;
    padding:18px; color:var(--muted); }}
  .cpu-grid {{ display:grid; grid-template-columns:repeat(8,minmax(0,1fr)); gap:10px; align-items:start; }}
  .cpu-column {{ background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:10px; min-height:92px; }}
  .cpu-column.conflict {{ border-color:rgba(248,81,73,.65); box-shadow:0 0 0 1px rgba(248,81,73,.25) inset; }}
  .cpu-head {{ display:flex; justify-content:space-between; align-items:center; gap:6px;
    font-size:12px; color:var(--muted); margin-bottom:8px; }}
  .chip {{ background:var(--panel2); border-left:3px solid var(--info); border-radius:7px;
    padding:7px 8px; margin:6px 0; }}
  .chip-vm {{ font-weight:650; font-size:11px; overflow-wrap:anywhere; }}
  .chip-detail {{ color:var(--muted); font-size:10px; }}
  .empty-chip {{ border-left-color:var(--border); color:var(--muted); font-size:12px; }}
  .chip-row {{ display:flex; flex-wrap:wrap; gap:8px; }}
  .floating {{ margin-top:12px; }}
  .floating .chip {{ min-width:160px; }}
  .memory {{ background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:14px; margin-bottom:12px; }}
  .memory-head {{ display:flex; justify-content:space-between; align-items:center; gap:10px; margin-bottom:10px; }}
  .bar {{ height:14px; background:var(--panel2); border-radius:999px; overflow:hidden; }}
  .bar .fill {{ height:100%; background:var(--info); border-radius:999px; }}
  .bar .fill.over {{ background:var(--critical); }}
  .dot {{ display:inline-block; width:8px; height:8px; border-radius:50%; margin-right:7px; }}
  .sim-cards {{ display:grid; grid-template-columns:repeat(3,1fr); gap:12px; margin-bottom:12px; }}
  .sim-card {{ background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:12px 14px; }}
  .sim-card .num {{ font-size:24px; font-weight:700; line-height:1.1; }}
  .sim-card .label {{ color:var(--muted); font-size:11px; text-transform:uppercase; letter-spacing:.08em; }}
  .sim-card.bad .num {{ color:var(--critical); }}
  .sim-card.good .num {{ color:var(--ok); }}
  .gantt {{ background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:12px 14px; }}
  .gantt-axis {{ display:flex; justify-content:space-between; color:var(--muted); font-size:11px;
    margin:0 0 6px 96px; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }}
  .gantt-row {{ display:flex; align-items:center; gap:10px; margin:9px 0; }}
  .gantt-label {{ width:86px; flex:none; font-size:12px; color:var(--muted); }}
  .gantt-label .badge {{ margin-left:4px; }}
  .gantt-track {{ flex:1; min-width:0; }}
  .gantt-track svg {{ display:block; width:100%; height:28px; }}
  .legend {{ display:flex; flex-wrap:wrap; gap:14px; margin-top:10px; color:var(--muted); font-size:12px; }}
  .legend span {{ display:inline-flex; align-items:center; gap:6px; }}
  .miss-row td {{ background:rgba(248,81,73,.08); }}
  .miss-row td:first-child {{ border-left:2px solid var(--critical); }}
  .sim-note {{ color:var(--muted); font-size:12px; margin-top:10px; line-height:1.5; }}
  .callout {{ border-radius:10px; padding:12px 14px; margin:10px 0 14px; border:1px solid var(--border); }}
  .callout.bad {{ border-color:rgba(248,81,73,.45); background:rgba(248,81,73,.08); }}
  .callout.good {{ border-color:rgba(63,185,80,.4); background:rgba(63,185,80,.07); }}
  .callout b {{ color:#e6edf3; }}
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

  <div class="cards">
    <div class="card critical"><div class="num">{summary['critical']}</div><div class="label">Critical</div></div>
    <div class="card error"><div class="num">{summary['error']}</div><div class="label">Errors</div></div>
    <div class="card warning"><div class="num">{summary['warning']}</div><div class="label">Warnings</div></div>
    <div class="card info"><div class="num">{summary['info']}</div><div class="label">Info</div></div>
  </div>

  <h2>Findings</h2>
  {_render_findings(findings)}

  <h2>CPU topology</h2>
  {_render_cpu_topology(system)}

  <h2>Scheduling what-if</h2>
  {_render_simulation(system, simulation)}

  <h2>Memory budget</h2>
  {_render_memory(system)}

  <h2>Host devices</h2>
  {_render_devices(system)}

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
) -> None:
    path.write_text(render_html(system, findings, simulation), encoding="utf-8")
