from __future__ import annotations

import difflib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .model import HypervisorSystem, VCPU, VDev, VM, build_system
from .rules import Finding, lint
from .util import format_bytes


@dataclass
class FixResult:
    output_dir: Path
    files: list[Path] = field(default_factory=list)
    diff_path: Path | None = None
    applied: list[str] = field(default_factory=list)
    remaining: list[Finding] = field(default_factory=list)


def _safe_name(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "-", name).strip("-")
    return cleaned or "vm"


def _cluster_for_pcpu(system: HypervisorSystem, pcpu: int) -> str | None:
    for name, pcpus in system.host.clusters.items():
        if pcpus == [pcpu]:
            return name
    return None


def _assign_vcpu(system: HypervisorSystem, vm: VM, vcpu: VCPU, target: int, reason: str, applied: list[str]) -> None:
    cluster = _cluster_for_pcpu(system, target)
    if cluster:
        vcpu.clusters = [cluster]
        vcpu.runmask = None
        applied.append(f"{reason} -> {cluster} (pCPU {target}).")
    else:
        vcpu.clusters = []
        vcpu.runmask = [target]
        applied.append(f"{reason} -> runmask pCPU {target}.")


def _apply_vcpu_fixes_safety(system: HypervisorSystem, applied: list[str]) -> None:
    safety_vcpus = [
        (vm, vcpu)
        for vm in system.vms
        for vcpu in vm.vcpus
        if system.host.criticality.get(vm.name) == "safety"
    ]
    reserved: set[int] = set()
    for _, vcpu in safety_vcpus:
        reserved.update(vcpu.pcpus(system.host))

    used = set(reserved)
    free = [pcpu for pcpu in range(system.host.pcpus) if pcpu not in used]

    for vm in system.vms:
        if system.host.criticality.get(vm.name) == "safety":
            continue
        for vcpu in vm.vcpus:
            affinity = vcpu.pcpus(system.host)
            if not affinity:
                continue
            if affinity & used:
                if not free:
                    applied.append(
                        f"Could not move {vm.name}/{vcpu.label()} off affinity "
                        f"{sorted(affinity)}: no free pCPU."
                    )
                    continue
                target = free.pop(0)
                used.add(target)
                _assign_vcpu(
                    system,
                    vm,
                    vcpu,
                    target,
                    f"Moved {vm.name}/{vcpu.label()} from affinity {sorted(affinity)} to pCPU {target}",
                    applied,
                )
            else:
                used.update(affinity)


def _apply_vcpu_fixes_priority(system: HypervisorSystem, applied: list[str]) -> None:
    entries: dict[int, list[tuple[VM, VCPU]]] = defaultdict(list)
    used: set[int] = set()

    for vm in system.vms:
        for vcpu in vm.vcpus:
            if not vcpu.pinned():
                continue
            pcpus = vcpu.pcpus(system.host)
            used.update(pcpus)
            if len(pcpus) == 1:
                entries[next(iter(pcpus))].append((vm, vcpu))

    free = [pcpu for pcpu in range(system.host.pcpus) if pcpu not in used]

    for pcpu in sorted(entries):
        group = entries[pcpu]
        if len(group) < 2:
            continue
        group.sort(
            key=lambda item: (
                1 if system.host.criticality.get(item[0].name) == "safety" else 0,
                item[1].priority or 0,
            ),
            reverse=True,
        )
        for vm, vcpu in group[1:]:
            if not free:
                applied.append(
                    f"Could not move {vm.name}/{vcpu.label()} off pCPU {pcpu}: no free pCPU."
                )
                continue
            target = free.pop(0)
            cluster = _cluster_for_pcpu(system, target)
            if cluster:
                vcpu.clusters = [cluster]
                vcpu.runmask = None
                applied.append(
                    f"Moved {vm.name}/{vcpu.label()} from pCPU {pcpu} to {cluster} (pCPU {target})."
                )
            else:
                vcpu.clusters = []
                vcpu.runmask = [target]
                applied.append(
                    f"Moved {vm.name}/{vcpu.label()} from pCPU {pcpu} to runmask {target}."
                )


def _apply_vcpu_fixes(system: HypervisorSystem, applied: list[str]) -> None:
    if any(value == "safety" for value in system.host.criticality.values()):
        _apply_vcpu_fixes_safety(system, applied)
    else:
        _apply_vcpu_fixes_priority(system, applied)


def _device_claims(system: HypervisorSystem) -> dict[str, list[tuple[VM, VDev, bool]]]:
    claims: dict[str, list[tuple[VM, VDev, bool]]] = defaultdict(list)
    for vm in system.vms:
        for vdev in vm.vdevs:
            if not vdev.hostdev:
                continue
            path = vdev.hostdev
            read_only = path.startswith("<")
            if read_only:
                path = path[1:]
            claims[path].append((vm, vdev, read_only))
    return claims


def _apply_hostdev_fixes(system: HypervisorSystem, applied: list[str]) -> None:
    claims = _device_claims(system)
    used_devices = set(claims)

    for hostdev, owners in sorted(claims.items()):
        by_vm: dict[str, list[tuple[VM, VDev, bool]]] = defaultdict(list)
        for vm, vdev, read_only in owners:
            by_vm[vm.name].append((vm, vdev, read_only))
        if len(by_vm) <= 1:
            continue
        if all(read_only for _, _, read_only in owners):
            continue

        keep_vm = next(iter(by_vm))
        for vm_name, vm_owners in by_vm.items():
            if vm_name == keep_vm:
                continue
            for vm, vdev, read_only in vm_owners:
                if read_only:
                    continue
                replacement = None
                for candidate, meta in system.host.devices.items():
                    if candidate in used_devices:
                        continue
                    if meta.get("type") == system.host.devices.get(hostdev, {}).get("type"):
                        replacement = candidate
                        break
                if replacement is None:
                    applied.append(
                        f"Could not move {vm.name}/{vdev.display_name} "
                        f"off {hostdev}: no free device of the same type."
                    )
                    continue
                vdev.hostdev = replacement
                used_devices.add(replacement)
                applied.append(
                    f"Reassigned {vm.name}/{vdev.display_name} from {hostdev} to {replacement}."
                )


def _apply_memory_fixes(system: HypervisorSystem, applied: list[str]) -> None:
    mib = 1024 * 1024
    budget = max(0, system.host.memory_bytes - system.host.reserve_bytes)
    total = sum(vm.ram_bytes for vm in system.vms)
    if total <= budget:
        return

    over = total - budget
    applied.append(
        f"Guest RAM exceeds the host budget by {format_bytes(over)} "
        f"(host reserve {format_bytes(system.host.reserve_bytes)}); reducing the largest guest RAM region."
    )

    for _ in range(32):
        if over <= 0:
            break
        candidates = [
            (vm, region)
            for vm in system.vms
            for region in vm.memory
            if region.kind == "ram" and region.length > mib
        ]
        if not candidates:
            break
        vm, region = max(candidates, key=lambda item: item[1].length)
        reduction = min(over, region.length - mib)
        new_length = max(mib, ((region.length - reduction) // mib) * mib)
        actual = region.length - new_length
        region.length = new_length
        over = sum(vm.ram_bytes for vm in system.vms) - budget
        applied.append(
            f"Reduced {vm.name} RAM by {format_bytes(actual)} to fit the host budget."
        )


def apply_fixes(system: HypervisorSystem) -> list[str]:
    applied: list[str] = []
    findings = lint(system)
    if any(finding.rule_id == "QVM004" for finding in findings):
        _apply_vcpu_fixes(system, applied)
    _apply_hostdev_fixes(system, applied)
    _apply_memory_fixes(system, applied)
    return applied


def _format_qnx_length(value: int) -> str:
    for suffix, unit in (("G", 1024**3), ("M", 1024**2), ("K", 1024)):
        if value >= unit and value % unit == 0:
            return f"{value // unit}{suffix}"
    return str(value)


def _line_indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


@dataclass
class _VcpuState:
    clusters: tuple[str, ...]
    runmask: tuple[int, ...] | None
    priority: int | None
    policy: str | None


@dataclass
class _VMState:
    vcpus: dict[int, _VcpuState]
    regions: dict[int, int]
    vdevs: dict[int, str | None]


def _snapshot_vm(vm: VM) -> _VMState:
    return _VMState(
        vcpus={
            id(vcpu): _VcpuState(
                tuple(vcpu.clusters),
                tuple(vcpu.runmask) if vcpu.runmask is not None else None,
                vcpu.priority,
                vcpu.policy,
            )
            for vcpu in vm.vcpus
        },
        regions={id(region): region.length for region in vm.memory},
        vdevs={id(vdev): vdev.hostdev for vdev in vm.vdevs},
    )


@dataclass
class _LineEdits:
    replace: dict[int, str] = field(default_factory=dict)
    insert_after: dict[int, list[str]] = field(default_factory=dict)


def _affinity_line(vcpu: VCPU) -> str:
    if vcpu.clusters:
        return "cluster " + ",".join(vcpu.clusters)
    if vcpu.runmask is not None:
        return "runmask " + ",".join(str(pcpu) for pcpu in vcpu.runmask)
    return ""


def _replace_affinity(line: str, desired: str) -> str:
    """Replace affinity tokens on a line without touching sched or comments."""
    code, marker, comment = line.partition("#")
    suffix = marker + comment if marker else ""
    if re.search(r"\b(?:cluster|runmask)\b", code):
        return re.sub(r"\b(?:cluster|runmask)\s+\S+", desired, code) + suffix
    match = re.match(r"^(\s*cpu)\s+\S+(.*)$", code)
    if match:
        return f"{match.group(1)} {desired}{match.group(2)}{suffix}"
    return _line_indent(code) + desired + suffix


def _length_replacement(line: str, region) -> str:
    match = re.match(r"^(\s*(?:ram|rom)\s+\S+?\s*,\s*)(\S+)(.*)$", line)
    if match:
        return match.group(1) + _format_qnx_length(region.length) + match.group(3)
    start = region.resolved_start if region.resolved_start is not None else region.start or 0
    return (
        f"{_line_indent(line)}{region.kind} 0x{start:x},"
        f"{_format_qnx_length(region.length)}"
    )


def _compute_line_edits(vm: VM, state: _VMState, text: str) -> _LineEdits:
    edits = _LineEdits()
    lines = text.splitlines()
    if not lines:
        return edits

    for vcpu in vm.vcpus:
        old = state.vcpus.get(id(vcpu))
        if old is None:
            continue
        current = _VcpuState(
            tuple(vcpu.clusters),
            tuple(vcpu.runmask) if vcpu.runmask is not None else None,
            vcpu.priority,
            vcpu.policy,
        )
        if current == old:
            continue
        desired = _affinity_line(vcpu)
        if not desired:
            continue

        affinity_directives = [
            directive
            for directive in vcpu.directives
            if directive.option in {"cluster", "runmask"}
        ]
        if affinity_directives:
            directive = affinity_directives[-1]
            line = lines[directive.line - 1] if directive.line <= len(lines) else ""
            edits.replace[directive.line] = _replace_affinity(line, desired)
            continue

        base = vcpu.directive
        if base is None:
            system_line = next(
                (directive.line for directive in vm.directives if directive.option == "system"),
                1,
            )
            edits.insert_after.setdefault(system_line, []).append("    " + desired)
            continue

        base_line = lines[base.line - 1] if base.line <= len(lines) else ""
        if base.args:
            # Shorthand `cpu <cluster>` is replaced with an explicit option so
            # the original line stays intact apart from the affinity token.
            edits.replace[base.line] = _replace_affinity(base_line, desired)
        indent = "    "
        for directive in vcpu.directives:
            if directive.line <= len(lines):
                indent = _line_indent(lines[directive.line - 1])
                break
        if not base.args:
            edits.insert_after.setdefault(base.line, []).append(indent + desired)

    for region in vm.memory:
        if state.regions.get(id(region)) == region.length:
            continue
        if region.kind != "ram":
            continue
        line = lines[region.line - 1] if region.line <= len(lines) else ""
        edits.replace[region.line] = _length_replacement(line, region)

    for vdev in vm.vdevs:
        if state.vdevs.get(id(vdev)) == vdev.hostdev:
            continue
        if not vdev.hostdev:
            continue
        hostdev_directives = [
            directive for directive in vdev.directives if directive.option == "hostdev"
        ]
        if hostdev_directives:
            directive = hostdev_directives[-1]
            line = lines[directive.line - 1] if directive.line <= len(lines) else ""
            edits.replace[directive.line] = _line_indent(line) + f"hostdev {vdev.hostdev}"
        else:
            line = lines[vdev.line - 1] if vdev.line <= len(lines) else ""
            edits.insert_after.setdefault(vdev.line, []).append(
                _line_indent(line) + f"    hostdev {vdev.hostdev}"
            )

    return edits


def _merge_line_edits(target: _LineEdits, source: _LineEdits) -> None:
    target.replace.update(source.replace)
    for line, insertions in source.insert_after.items():
        target.insert_after.setdefault(line, []).extend(insertions)


def _apply_line_edits(text: str, edits: _LineEdits) -> str:
    lines = text.splitlines(keepends=True)
    output: list[str] = []
    for number, line in enumerate(lines, 1):
        ending = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        if number in edits.replace:
            output.append(edits.replace[number] + ending)
        else:
            output.append(line)
        for insertion in edits.insert_after.get(number, []):
            output.append(insertion + (ending or "\n"))
    return "".join(output)


def write_fixed(system: HypervisorSystem, output_dir: Path) -> FixResult:
    output_dir.mkdir(parents=True, exist_ok=True)

    originals: dict[Path, str] = {}
    states: dict[int, _VMState] = {}
    for vm in system.vms:
        if vm.source not in originals:
            try:
                originals[vm.source] = vm.source.read_text(encoding="utf-8")
            except OSError:
                originals[vm.source] = ""
        states[id(vm)] = _snapshot_vm(vm)

    applied = apply_fixes(system)

    result = FixResult(output_dir=output_dir, applied=applied)
    diff_chunks: list[str] = []

    by_source: dict[Path, list[VM]] = defaultdict(list)
    for vm in system.vms:
        by_source[vm.source].append(vm)

    for source, vms in sorted(by_source.items(), key=lambda item: str(item[0])):
        original = originals.get(source, "")
        edits = _LineEdits()
        for vm in vms:
            _merge_line_edits(edits, _compute_line_edits(vm, states[id(vm)], original))
        patched = _apply_line_edits(original, edits) if edits.replace or edits.insert_after else original

        if len(vms) == 1:
            filename = f"{_safe_name(vms[0].name)}.qvmconf"
        else:
            filename = source.name
        output_path = output_dir / filename
        output_path.write_text(patched, encoding="utf-8")
        result.files.append(output_path)

        diff = difflib.unified_diff(
            original.splitlines(),
            patched.splitlines(),
            fromfile=str(source),
            tofile=str(output_path),
            lineterm="",
        )
        chunk = "\n".join(diff)
        if chunk:
            diff_chunks.append(chunk)

    diff_path = output_dir / "diff.patch"
    diff_path.write_text("\n\n".join(diff_chunks) + ("\n" if diff_chunks else ""), encoding="utf-8")
    result.diff_path = diff_path
    result.remaining = lint(build_system(result.files, system.host, system.root))

    (output_dir / "fixes.json").write_text(
        json.dumps(
            {
                "applied": applied,
                "remaining": [finding.to_dict() for finding in result.remaining],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return result
