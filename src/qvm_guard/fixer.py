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
    output_dir: Path | None
    files: list[Path] = field(default_factory=list)
    diff_path: Path | None = None
    diff_text: str = ""
    patched_files: dict[str, str] = field(default_factory=dict)
    applied: list[str] = field(default_factory=list)
    remaining: list[Finding] = field(default_factory=list)
    strategy: str = "isolate"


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


def _apply_reprioritize_fixes(system: HypervisorSystem, applied: list[str]) -> None:
    """Raise safety vCPUs strictly above best-effort vCPUs on shared pCPUs and assign APS partitions."""
    pcpu_map: dict[int, list[tuple[VM, VCPU]]] = defaultdict(list)
    for vm in system.vms:
        for vcpu in vm.vcpus:
            if not vcpu.pinned():
                continue
            for pcpu in vcpu.pcpus(system.host):
                if 0 <= pcpu < system.host.pcpus:
                    pcpu_map[pcpu].append((vm, vcpu))

    criticality = system.host.criticality
    for pcpu in sorted(pcpu_map):
        entries = pcpu_map[pcpu]
        if len(entries) < 2:
            continue
        safety = [(vm, v) for vm, v in entries if criticality.get(vm.name) == "safety"]
        best = [(vm, v) for vm, v in entries if criticality.get(vm.name) != "safety"]
        if not (safety and best):
            continue
        max_best = max((v.priority or 10) for _, v in best)
        target_safety = min(63, max(20, max_best + 5))
        for vm, vcpu in safety:
            if vcpu.priority is None or vcpu.priority <= max_best:
                old = vcpu.priority
                vcpu.priority = target_safety
                applied.append(
                    f"Raised {vm.name}/{vcpu.label()} priority on pCPU {pcpu}: {old} -> {target_safety}."
                )
        for vm, vcpu in best:
            if vcpu.priority is not None and vcpu.priority >= target_safety:
                new_best = max(1, target_safety - 5)
                old = vcpu.priority
                vcpu.priority = new_best
                applied.append(
                    f"Lowered {vm.name}/{vcpu.label()} priority on pCPU {pcpu}: {old} -> {new_best}."
                )
    _apply_aps_fixes(system, applied)


def _apply_aps_fixes(system: HypervisorSystem, applied: list[str]) -> None:
    """Assign distinct APS partition names on shared safety/best-effort pCPUs."""
    pcpu_map: dict[int, list[tuple[VM, VCPU]]] = defaultdict(list)
    for vm in system.vms:
        for vcpu in vm.vcpus:
            if not vcpu.pinned():
                continue
            for pcpu in vcpu.pcpus(system.host):
                if 0 <= pcpu < system.host.pcpus:
                    pcpu_map[pcpu].append((vm, vcpu))

    criticality = system.host.criticality
    for pcpu in sorted(pcpu_map):
        entries = pcpu_map[pcpu]
        if len(entries) < 2:
            continue
        safety = [(vm, v) for vm, v in entries if criticality.get(vm.name) == "safety"]
        best = [(vm, v) for vm, v in entries if criticality.get(vm.name) != "safety"]
        if not (safety and best):
            continue
        for vm, vcpu in safety:
            if not vcpu.partition or vcpu.partition in {b.partition for _, b in best}:
                vcpu.partition = "safety_aps"
                applied.append(
                    f"Assigned {vm.name}/{vcpu.label()} on pCPU {pcpu} to APS partition 'safety_aps'."
                )
        for vm, vcpu in best:
            if not vcpu.partition or vcpu.partition == "safety_aps":
                vcpu.partition = "ivi_aps"
                applied.append(
                    f"Assigned {vm.name}/{vcpu.label()} on pCPU {pcpu} to APS partition 'ivi_aps'."
                )


def apply_fixes(system: HypervisorSystem, strategy: str = "isolate") -> list[str]:
    if strategy not in {"isolate", "reprioritize", "aps"}:
        raise ValueError(f"unknown fix strategy {strategy!r}; expected isolate, reprioritize, or aps")
    applied: list[str] = []
    findings = lint(system)
    if strategy == "isolate":
        if any(finding.rule_id == "QVM004" for finding in findings):
            _apply_vcpu_fixes(system, applied)
    elif strategy == "reprioritize":
        if any(finding.rule_id in {"QVM004", "QVM030"} for finding in findings):
            _apply_reprioritize_fixes(system, applied)
    elif strategy == "aps":
        if any(finding.rule_id in {"QVM004", "QVM030"} for finding in findings):
            _apply_aps_fixes(system, applied)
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
    partition: str | None = None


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
                vcpu.partition,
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


def _replace_sched_priority(line: str, new_priority: int) -> str:
    code, marker, comment = line.partition("#")
    suffix = marker + comment if marker else ""
    if re.search(r"\bsched\s+\d+", code):
        return re.sub(r"(\bsched\s+)\d+", rf"\g<1>{new_priority}", code, count=1) + suffix
    return code.rstrip() + f" sched {new_priority}" + suffix


def _replace_partition(line: str, new_partition: str) -> str:
    code, marker, comment = line.partition("#")
    suffix = marker + comment if marker else ""
    if re.search(r"\bpartition\s+\S+", code):
        return re.sub(r"(\bpartition\s+)\S+", rf"\g<1>{new_partition}", code, count=1) + suffix
    return code.rstrip() + f" partition {new_partition}" + suffix


def _compute_line_edits(vm: VM, state: _VMState, text: str) -> _LineEdits:
    edits = _LineEdits()
    lines = text.splitlines()
    if not lines:
        return edits

    def get_line(number: int) -> str:
        if number in edits.replace:
            return edits.replace[number]
        return lines[number - 1] if 1 <= number <= len(lines) else ""

    for vcpu in vm.vcpus:
        old = state.vcpus.get(id(vcpu))
        if old is None:
            continue
        current = _VcpuState(
            tuple(vcpu.clusters),
            tuple(vcpu.runmask) if vcpu.runmask is not None else None,
            vcpu.priority,
            vcpu.policy,
            vcpu.partition,
        )
        if current == old:
            continue

        # 1. Affinity edits (cluster / runmask)
        if (current.clusters, current.runmask) != (old.clusters, old.runmask):
            desired = _affinity_line(vcpu)
            if desired:
                affinity_directives = [
                    directive
                    for directive in vcpu.directives
                    if directive.option in {"cluster", "runmask"}
                ]
                if affinity_directives:
                    directive = affinity_directives[-1]
                    edits.replace[directive.line] = _replace_affinity(get_line(directive.line), desired)
                else:
                    base = vcpu.directive
                    if base is None:
                        system_line = next(
                            (directive.line for directive in vm.directives if directive.option == "system"),
                            1,
                        )
                        edits.insert_after.setdefault(system_line, []).append("    " + desired)
                    else:
                        base_line = get_line(base.line)
                        if base.args:
                            edits.replace[base.line] = _replace_affinity(base_line, desired)
                        else:
                            indent = "    "
                            for directive in vcpu.directives:
                                if directive.line <= len(lines):
                                    indent = _line_indent(lines[directive.line - 1])
                                    break
                            edits.insert_after.setdefault(base.line, []).append(indent + desired)

        # 2. Priority edits (reprioritize strategy)
        if current.priority != old.priority and current.priority is not None:
            sched_directives = [d for d in vcpu.directives if d.option == "sched"]
            if sched_directives:
                d = sched_directives[-1]
                edits.replace[d.line] = _replace_sched_priority(get_line(d.line), current.priority)
            elif vcpu.directive is not None:
                edits.replace[vcpu.directive.line] = _replace_sched_priority(
                    get_line(vcpu.directive.line), current.priority
                )

        # 3. APS partition edits (aps / reprioritize strategy)
        if current.partition != old.partition and current.partition:
            part_directives = [d for d in vcpu.directives if d.option == "partition"]
            if part_directives:
                d = part_directives[-1]
                edits.replace[d.line] = _replace_partition(get_line(d.line), current.partition)
            elif vcpu.directive is not None:
                edits.replace[vcpu.directive.line] = _replace_partition(
                    get_line(vcpu.directive.line), current.partition
                )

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


def _apply_ordering_and_apic_repairs(
    vm: VM, text: str, system: HypervisorSystem, applied: list[str]
) -> str:
    """Repair QVM001 (system not first), QVM002 (load before ram), and QVM029 (x86 APIC split)."""
    lines = text.splitlines(keepends=True)
    if not lines:
        return text

    # QVM001: move `system` directive to the first non-comment line if present but not first.
    if vm.has_system and not vm.system_first:
        sys_idx = next(
            (i for i, ln in enumerate(lines) if re.match(r"^\s*system\s+\S+", ln)),
            None,
        )
        if sys_idx is not None:
            sys_line = lines.pop(sys_idx)
            insert_at = 0
            while insert_at < len(lines) and (
                not lines[insert_at].strip() or lines[insert_at].lstrip().startswith("#")
            ):
                insert_at += 1
            lines.insert(insert_at, sys_line)
            applied.append(f"Moved 'system {vm.name}' to the top of {vm.source.name} (QVM001).")

    # QVM002: if load appears before any ram/rom line, move ram/rom lines above the first load.
    first_load = next(
        (i for i, ln in enumerate(lines) if re.match(r"^\s*(?:load|initrd)\b", ln)),
        None,
    )
    first_mem = next(
        (i for i, ln in enumerate(lines) if re.match(r"^\s*(?:ram|rom)\b", ln)),
        None,
    )
    if first_load is not None and first_mem is not None and first_load < first_mem:
        mem_indices = [i for i, ln in enumerate(lines) if re.match(r"^\s*(?:ram|rom)\b", ln)]
        mem_lines = [lines[i] for i in mem_indices]
        for i in reversed(mem_indices):
            lines.pop(i)
        new_load = next(
            (i for i, ln in enumerate(lines) if re.match(r"^\s*(?:load|initrd)\b", ln)),
            0,
        )
        for offset, mline in enumerate(mem_lines):
            lines.insert(new_load + offset, mline)
        applied.append(f"Moved ram/rom declarations above load in {vm.source.name} (QVM002).")

    # QVM029: on x86_64, split a RAM line that overlaps the x86 LAPIC/IOAPIC hole (0xf8000000..0xffffffff).
    if system.host.arch == "x86_64":
        new_lines: list[str] = []
        for ln in lines:
            match = re.match(r"^(\s*)ram\s+(\S+)\s*,\s*(\S+)(.*)$", ln.rstrip("\r\n"))
            ending = "\r\n" if ln.endswith("\r\n") else ("\n" if ln.endswith("\n") else "")
            if match:
                from .util import parse_address, parse_length

                try:
                    start = parse_address(match.group(2))
                    length = parse_length(match.group(3))
                except ValueError:
                    new_lines.append(ln)
                    continue
                end = start + length
                hole_start = 0xC0000000
                high_start = 0x100000000
                if start < high_start and end > 0xF8000000:
                    indent = match.group(1)
                    if start < hole_start:
                        low_len = hole_start - start
                        high_len = length - low_len
                        new_lines.append(
                            f"{indent}ram 0x{start:x},{_format_qnx_length(low_len)}{ending}"
                        )
                        if high_len > 0:
                            new_lines.append(
                                f"{indent}ram 0x{high_start:x},{_format_qnx_length(high_len)}{ending}"
                            )
                    else:
                        new_lines.append(
                            f"{indent}ram 0x{high_start:x},{_format_qnx_length(length)}{ending}"
                        )
                    applied.append(
                        f"Relocated x86_64 RAM in {vm.name} clear of the IOAPIC/LAPIC hole (QVM029)."
                    )
                    continue
            new_lines.append(ln)
        lines = new_lines

    return "".join(lines)


def write_fixed(
    system: HypervisorSystem,
    output_dir: Path | None,
    *,
    strategy: str = "isolate",
    dry_run: bool = False,
) -> FixResult:
    import tempfile

    if not dry_run and output_dir is not None:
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

    applied = apply_fixes(system, strategy=strategy)

    result = FixResult(output_dir=output_dir, applied=applied, strategy=strategy)
    diff_chunks: list[str] = []

    by_source: dict[Path, list[VM]] = defaultdict(list)
    for vm in system.vms:
        by_source[vm.source].append(vm)

    temp_ctx = tempfile.TemporaryDirectory() if dry_run or output_dir is None else None
    eval_dir = Path(temp_ctx.name) if temp_ctx is not None else output_dir
    assert eval_dir is not None

    try:
        for source, vms in sorted(by_source.items(), key=lambda item: str(item[0])):
            original = originals.get(source, "")
            edits = _LineEdits()
            for vm in vms:
                _merge_line_edits(edits, _compute_line_edits(vm, states[id(vm)], original))
            patched = _apply_line_edits(original, edits) if edits.replace or edits.insert_after else original
            for vm in vms:
                patched = _apply_ordering_and_apic_repairs(vm, patched, system, applied)

            if len(vms) == 1:
                filename = f"{_safe_name(vms[0].name)}.qvmconf"
            else:
                filename = source.name
            output_path = eval_dir / filename
            output_path.write_text(patched, encoding="utf-8")
            result.patched_files[source.name] = patched
            if not dry_run and output_dir is not None:
                result.files.append(output_path)

            diff = difflib.unified_diff(
                original.splitlines(),
                patched.splitlines(),
                fromfile=str(source),
                tofile=str((output_dir / filename) if output_dir else Path("fixed") / filename),
                lineterm="",
            )
            chunk = "\n".join(diff)
            if chunk:
                diff_chunks.append(chunk)

        result.diff_text = "\n\n".join(diff_chunks) + ("\n" if diff_chunks else "")
        eval_files = [eval_dir / (f"{_safe_name(vms[0].name)}.qvmconf" if len(vms) == 1 else source.name) for source, vms in sorted(by_source.items(), key=lambda item: str(item[0]))]
        result.remaining = lint(build_system(eval_files, system.host, system.root))

        if not dry_run and output_dir is not None:
            diff_path = output_dir / "diff.patch"
            diff_path.write_text(result.diff_text, encoding="utf-8")
            result.diff_path = diff_path
            (output_dir / "fixes.json").write_text(
                json.dumps(
                    {
                        "strategy": strategy,
                        "applied": applied,
                        "remaining": [finding.to_dict() for finding in result.remaining],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
    finally:
        if temp_ctx is not None:
            temp_ctx.cleanup()

    return result
