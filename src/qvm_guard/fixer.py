from __future__ import annotations

import copy
import difflib
import json
import os
import re
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .model import HypervisorSystem, VCPU, VDev, VM, build_system
from .parser import KNOWN_OPTIONS
from .rules import Finding, apply_suppressions, lint
from .util import format_bytes


@dataclass
class FixResult:
    output_dir: Path | None
    files: list[Path] = field(default_factory=list)
    diff_path: Path | None = None
    diff_text: str = ""
    patched_files: dict[str, str] = field(default_factory=dict)
    applied: list[str] = field(default_factory=list)
    diagnostics: list[str] = field(default_factory=list)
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


def _active_findings(system: HypervisorSystem) -> list[Finding]:
    findings = lint(system)
    active, _ = apply_suppressions(system, findings)
    return active


def _pcpus_from_findings(findings: list[Finding]) -> set[int] | None:
    pcpus: set[int] = set()
    for finding in findings:
        match = re.search(r"\bpCPU\s+(\d+)\b", finding.message)
        if match:
            pcpus.add(int(match.group(1)))
    if findings and not pcpus:
        return None  # active finding exists but we could not map it: fix all
    return pcpus


def _finding_active_for_vm(active_findings: list[Finding], rule_id: str, vm_name: str) -> bool:
    for finding in active_findings:
        if finding.rule_id != rule_id:
            continue
        if finding.vm == vm_name:
            return True
        if finding.vm:
            names = {part.strip() for part in finding.vm.split(",")}
            if vm_name in names:
                return True
    return False


def _sort_vcpu_preference(system: HypervisorSystem, item: tuple[VM, VCPU]) -> tuple:
    vm, vcpu = item
    is_safety = 1 if system.host.criticality.get(vm.name) == "safety" else 0
    priority = vcpu.priority if vcpu.priority is not None else 0
    return (is_safety, priority)


def _isolate_vcpus(
    system: HypervisorSystem,
    applied: list[str],
    diagnostics: list[str],
    active_pcpus: set[int] | None = None,
) -> None:
    host = system.host
    all_pinned: list[tuple[VM, VCPU, set[int]]] = []
    entries_by_pcpu: dict[int, list[tuple[VM, VCPU]]] = defaultdict(list)
    floating_best: list[tuple[VM, VCPU]] = []
    for vm in system.vms:
        is_safety = host.criticality.get(vm.name) == "safety"
        for vcpu in vm.vcpus:
            if not vcpu.pinned():
                if not is_safety and vcpu.priority is not None:
                    floating_best.append((vm, vcpu))
                continue
            valid = {pcpu for pcpu in vcpu.pcpus(host) if 0 <= pcpu < host.pcpus}
            if not valid:
                continue
            all_pinned.append((vm, vcpu, valid))
            for pcpu in valid:
                entries_by_pcpu[pcpu].append((vm, vcpu))

    allowed = set(range(host.pcpus)) if active_pcpus is None else set(active_pcpus)
    if floating_best:
        for pcpu in allowed:
            pinned_entries = entries_by_pcpu.get(pcpu, [])
            safety_entries = [
                item
                for item in pinned_entries
                if host.criticality.get(item[0].name) == "safety"
            ]
            safety_known = {
                vcpu.priority
                for _, vcpu in safety_entries
                if vcpu.priority is not None
            }
            if not safety_entries or not safety_known:
                continue
            present = {id(vcpu) for _, vcpu in pinned_entries}
            for vm, vcpu in floating_best:
                if id(vcpu) in present:
                    continue
                if vcpu.priority is not None and any(
                    vcpu.priority >= safe for safe in safety_known
                ):
                    entries_by_pcpu[pcpu].append((vm, vcpu))
                    present.add(id(vcpu))

    colliding_pcpus = {
        pcpu for pcpu in allowed if len(entries_by_pcpu.get(pcpu, [])) > 1
    }
    if not colliding_pcpus:
        return

    movers: set[int] = set()
    for pcpu in sorted(colliding_pcpus):
        ordered = sorted(
            entries_by_pcpu[pcpu],
            key=lambda item: _sort_vcpu_preference(system, item),
            reverse=True,
        )
        for _, vcpu in ordered[1:]:
            movers.add(id(vcpu))

    # Reserve every non-colliding pCPU (including best-effort vCPUs that do not
    # share a safety core) so a later move can never land on an occupied pCPU.
    used: set[int] = set()
    for _, vcpu, valid in all_pinned:
        if id(vcpu) not in movers:
            used.update(valid)
    free = [pcpu for pcpu in range(host.pcpus) if pcpu not in used]

    moved_ids: set[int] = set()
    for pcpu in sorted(colliding_pcpus):
        current_entries: list[tuple[VM, VCPU]] = []
        for vm, vcpu, _ in all_pinned:
            now = {p for p in vcpu.pcpus(host) if 0 <= p < host.pcpus}
            if pcpu in now:
                current_entries.append((vm, vcpu))
        if floating_best:
            safety_known = {
                vcpu.priority
                for vm, vcpu in current_entries
                if host.criticality.get(vm.name) == "safety"
                and vcpu.priority is not None
            }
            present = {id(vcpu) for _, vcpu in current_entries}
            for vm, vcpu in floating_best:
                if id(vcpu) in present or id(vcpu) in moved_ids:
                    continue
                if vcpu.priority is not None and any(
                    vcpu.priority >= safe for safe in safety_known
                ):
                    current_entries.append((vm, vcpu))
                    present.add(id(vcpu))
        if len(current_entries) < 2:
            continue
        ordered = sorted(
            current_entries,
            key=lambda item: _sort_vcpu_preference(system, item),
            reverse=True,
        )
        for vm, vcpu in ordered[1:]:
            if id(vcpu) in moved_ids:
                continue
            affinity = {p for p in vcpu.pcpus(host) if 0 <= p < host.pcpus}
            if not free:
                diagnostics.append(
                    f"Could not move {vm.name}/{vcpu.label()} off pCPU {pcpu}: no free pCPU."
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
            moved_ids.add(id(vcpu))


def _apply_vcpu_fixes_safety(
    system: HypervisorSystem,
    applied: list[str],
    diagnostics: list[str] | None = None,
    active_pcpus: set[int] | None = None,
) -> None:
    _isolate_vcpus(system, applied, diagnostics if diagnostics is not None else [], active_pcpus)


def _apply_vcpu_fixes_priority(
    system: HypervisorSystem,
    applied: list[str],
    diagnostics: list[str] | None = None,
    active_pcpus: set[int] | None = None,
) -> None:
    _isolate_vcpus(system, applied, diagnostics if diagnostics is not None else [], active_pcpus)


def _apply_vcpu_fixes(
    system: HypervisorSystem,
    applied: list[str],
    diagnostics: list[str] | None = None,
    active_pcpus: set[int] | None = None,
) -> None:
    _isolate_vcpus(system, applied, diagnostics if diagnostics is not None else [], active_pcpus)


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


def _apply_hostdev_fixes(
    system: HypervisorSystem,
    applied: list[str],
    diagnostics: list[str] | None = None,
    active_paths: set[str] | None = None,
) -> None:
    diag = diagnostics if diagnostics is not None else []
    claims = _device_claims(system)
    used_devices = set(claims)

    for hostdev, owners in sorted(claims.items()):
        if active_paths is not None and hostdev not in active_paths:
            continue
        by_vm: dict[str, list[tuple[VM, VDev, bool]]] = defaultdict(list)
        for vm, vdev, read_only in owners:
            by_vm[vm.name].append((vm, vdev, read_only))
        if len(by_vm) <= 1:
            continue
        if all(read_only for _, _, read_only in owners):
            continue

        # Prefer keeping the VM that actually writes to the backing device.
        keep_vm = next(
            (vm_name for vm_name, vm_owners in by_vm.items() if any(not ro for _, _, ro in vm_owners)),
            next(iter(by_vm)),
        )
        host_type = system.host.devices.get(hostdev, {}).get("type")
        for vm_name, vm_owners in by_vm.items():
            if vm_name == keep_vm:
                continue
            for vm, vdev, read_only in vm_owners:
                replacement = None
                for candidate, meta in system.host.devices.items():
                    if candidate in used_devices:
                        continue
                    if meta.get("type") == host_type:
                        replacement = candidate
                        break
                if replacement is None:
                    diag.append(
                        f"Could not move {vm.name}/{vdev.display_name} "
                        f"off {hostdev}: no free device of the same type."
                    )
                    continue
                vdev.hostdev = ("<" if read_only else "") + replacement
                used_devices.add(replacement)
                applied.append(
                    f"Reassigned {vm.name}/{vdev.display_name} from {hostdev} to {replacement}."
                )


def _apply_memory_fixes(
    system: HypervisorSystem,
    applied: list[str],
    diagnostics: list[str] | None = None,
) -> None:
    diag = diagnostics if diagnostics is not None else []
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

    safety_names = {
        vm.name for vm in system.vms if system.host.criticality.get(vm.name) == "safety"
    }
    # Trim best-effort / unclassified guests before touching safety guest RAM.
    tiers = (
        [vm for vm in system.vms if vm.name not in safety_names],
        [vm for vm in system.vms if vm.name in safety_names],
    )
    for tier in tiers:
        for _ in range(256):
            over = sum(vm.ram_bytes for vm in system.vms) - budget
            if over <= 0:
                break
            candidates = [
                (vm, region)
                for vm in tier
                for region in vm.memory
                if region.kind == "ram" and region.length > mib
            ]
            if not candidates:
                break
            vm, region = max(candidates, key=lambda item: item[1].length)
            reduction = min(over, region.length - mib)
            new_length = max(mib, ((region.length - reduction) // mib) * mib)
            if new_length >= region.length:
                new_length = max(mib, region.length - mib)
            actual = region.length - new_length
            region.length = new_length
            applied.append(
                f"Reduced {vm.name} RAM by {format_bytes(actual)} to fit the host budget."
            )
        if sum(vm.ram_bytes for vm in system.vms) <= budget:
            break
    if sum(vm.ram_bytes for vm in system.vms) > budget:
        diag.append("Could not reduce guest RAM enough to fit the host budget.")


def _apply_aps_fixes(
    system: HypervisorSystem,
    applied: list[str],
    diagnostics: list[str] | None = None,
    active_pcpus: set[int] | None = None,
) -> None:
    """Assign distinct APS partition names on shared safety/best-effort pCPUs."""
    pcpu_map: dict[int, list[tuple[VM, VCPU]]] = defaultdict(list)
    for vm in system.vms:
        for vcpu in vm.vcpus:
            if not vcpu.pinned():
                continue
            for pcpu in vcpu.pcpus(system.host):
                if 0 <= pcpu < system.host.pcpus:
                    pcpu_map[pcpu].append((vm, vcpu))

    allowed = set(range(system.host.pcpus)) if active_pcpus is None else set(active_pcpus)
    criticality = system.host.criticality
    for pcpu in sorted(pcpu_map):
        if pcpu not in allowed:
            continue
        entries = pcpu_map[pcpu]
        if len(entries) < 2:
            continue
        safety = [(vm, v) for vm, v in entries if criticality.get(vm.name) == "safety"]
        best = [(vm, v) for vm, v in entries if criticality.get(vm.name) != "safety"]
        if not (safety and best):
            continue

        best_parts = {v.partition for _, v in best if v.partition}

        def unique_name(preferred: str, forbidden: set[str]) -> str:
            if preferred not in forbidden:
                return preferred
            index = 2
            while f"{preferred}_{index}" in forbidden:
                index += 1
            return f"{preferred}_{index}"

        for vm, vcpu in safety:
            current = vcpu.partition
            if not current or current in best_parts or current == "ivi_aps":
                new_partition = unique_name("safety_aps", best_parts)
                if vcpu.partition != new_partition:
                    vcpu.partition = new_partition
                    applied.append(
                        f"Assigned {vm.name}/{vcpu.label()} on pCPU {pcpu} to APS partition '{new_partition}'."
                    )

        safety_parts = {v.partition for _, v in safety if v.partition}
        for vm, vcpu in best:
            current = vcpu.partition
            if not current or current in safety_parts or current == "safety_aps":
                new_partition = unique_name("ivi_aps", safety_parts)
                if vcpu.partition != new_partition:
                    vcpu.partition = new_partition
                    applied.append(
                        f"Assigned {vm.name}/{vcpu.label()} on pCPU {pcpu} to APS partition '{new_partition}'."
                    )


def _apply_reprioritize_fixes(
    system: HypervisorSystem,
    applied: list[str],
    diagnostics: list[str] | None = None,
    active_pcpus: set[int] | None = None,
) -> None:
    """Raise safety vCPUs strictly above best-effort vCPUs on shared pCPUs and assign APS partitions."""
    pcpu_map: dict[int, list[tuple[VM, VCPU]]] = defaultdict(list)
    for vm in system.vms:
        for vcpu in vm.vcpus:
            if not vcpu.pinned():
                continue
            for pcpu in vcpu.pcpus(system.host):
                if 0 <= pcpu < system.host.pcpus:
                    pcpu_map[pcpu].append((vm, vcpu))

    allowed = set(range(system.host.pcpus)) if active_pcpus is None else set(active_pcpus)
    criticality = system.host.criticality
    for pcpu in sorted(pcpu_map):
        if pcpu not in allowed:
            continue
        entries = pcpu_map[pcpu]
        if len(entries) < 2:
            continue
        safety = [(vm, v) for vm, v in entries if criticality.get(vm.name) == "safety"]
        best = [(vm, v) for vm, v in entries if criticality.get(vm.name) != "safety"]
        if not (safety and best):
            continue

        known_best = [v.priority for _, v in best if v.priority is not None]
        max_best = max(known_best, default=0)
        target_safety = min(255, max(20, max_best + 5))

        for vm, vcpu in safety:
            old = vcpu.priority
            if old is None or old <= max_best:
                if old == target_safety:
                    continue
                vcpu.priority = target_safety
                applied.append(
                    f"Raised {vm.name}/{vcpu.label()} priority on pCPU {pcpu}: {old} -> {target_safety}."
                )

        min_safety = min(
            (v.priority for _, v in safety if v.priority is not None), default=target_safety
        )
        if min_safety <= 1:
            for vm, vcpu in safety:
                if vcpu.priority is not None and vcpu.priority <= 1:
                    old = vcpu.priority
                    vcpu.priority = 2
                    applied.append(
                        f"Raised {vm.name}/{vcpu.label()} priority on pCPU {pcpu}: {old} -> 2."
                    )
            min_safety = 2

        lowered_best = max(1, min(target_safety - 5, min_safety - 1))
        for vm, vcpu in best:
            old = vcpu.priority
            if old is None:
                default_best = max(1, min(10, min_safety - 1))
                vcpu.priority = default_best
                applied.append(
                    f"Set {vm.name}/{vcpu.label()} priority on pCPU {pcpu}: default -> {default_best}."
                )
            elif old >= target_safety or old >= min_safety:
                if old != lowered_best:
                    vcpu.priority = lowered_best
                    applied.append(
                        f"Lowered {vm.name}/{vcpu.label()} priority on pCPU {pcpu}: {old} -> {lowered_best}."
                    )

    _apply_aps_fixes(system, applied, diagnostics, active_pcpus)


def _apply_fixes_impl(
    system: HypervisorSystem,
    strategy: str,
    active_findings: list[Finding],
    applied: list[str],
    diagnostics: list[str],
) -> None:
    if strategy == "isolate":
        qvm004 = [finding for finding in active_findings if finding.rule_id == "QVM004"]
        if qvm004:
            _apply_vcpu_fixes(
                system, applied, diagnostics, _pcpus_from_findings(qvm004)
            )
    elif strategy == "reprioritize":
        relevant = [
            finding
            for finding in active_findings
            if finding.rule_id in {"QVM004", "QVM030"}
        ]
        if relevant:
            _apply_reprioritize_fixes(
                system, applied, diagnostics, _pcpus_from_findings(relevant)
            )
    elif strategy == "aps":
        relevant = [
            finding
            for finding in active_findings
            if finding.rule_id in {"QVM004", "QVM030"}
        ]
        if relevant:
            _apply_aps_fixes(
                system, applied, diagnostics, _pcpus_from_findings(relevant)
            )

    qvm028 = [finding for finding in active_findings if finding.rule_id == "QVM028"]
    if qvm028:
        active_paths: set[str] | None = set()
        for finding in qvm028:
            match = re.search(r"backing file '([^']*)'", finding.message)
            if match:
                active_paths.add(match.group(1))
            else:
                active_paths = None
                break
        _apply_hostdev_fixes(system, applied, diagnostics, active_paths)

    if any(finding.rule_id == "QVM008" for finding in active_findings):
        _apply_memory_fixes(system, applied, diagnostics)


def apply_fixes(
    system: HypervisorSystem,
    strategy: str = "isolate",
    *,
    diagnostics: list[str] | None = None,
) -> list[str]:
    if strategy not in {"isolate", "reprioritize", "aps"}:
        raise ValueError(f"unknown fix strategy {strategy!r}; expected isolate, reprioritize, or aps")
    diag = diagnostics if diagnostics is not None else []
    applied: list[str] = []
    active_findings = _active_findings(system)
    _apply_fixes_impl(system, strategy, active_findings, applied, diag)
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


@dataclass
class _LineToken:
    value: str
    start: int
    end: int
    quoted: bool = False


@dataclass
class _OptionOccurrence:
    option: str
    start: int
    end: int
    args: list[_LineToken]


def _split_comment(line: str) -> tuple[str, str]:
    in_quote = False
    escaped = False
    for index, char in enumerate(line):
        if in_quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_quote = False
        else:
            if char == '"':
                in_quote = True
            elif char == "#":
                return line[:index], line[index:]
    return line, ""


def _scan_line_tokens(code: str) -> list[_LineToken]:
    tokens: list[_LineToken] = []
    index = 0
    length = len(code)
    while index < length:
        if code[index] in " \t\r":
            index += 1
            continue
        start = index
        if code[index] == '"':
            index += 1
            buffer: list[str] = []
            while index < length:
                char = code[index]
                if char == "\\" and index + 1 < length:
                    buffer.append(code[index + 1])
                    index += 2
                    continue
                if char == '"':
                    index += 1
                    break
                buffer.append(char)
                index += 1
            tokens.append(_LineToken("".join(buffer), start, index, True))
        else:
            while index < length and code[index] not in " \t\r":
                index += 1
            tokens.append(_LineToken(code[start:index], start, index, False))
    return tokens


def _option_occurrences(
    line: str, options: set[str]
) -> tuple[list[_OptionOccurrence], str, str]:
    code, suffix = _split_comment(line)
    tokens = _scan_line_tokens(code)
    occurrences: list[_OptionOccurrence] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if not token.quoted and token.value in options:
            end_index = index + 1
            while end_index < len(tokens) and (
                tokens[end_index].quoted or tokens[end_index].value not in KNOWN_OPTIONS
            ):
                end_index += 1
            end = tokens[end_index - 1].end if end_index > index + 1 else token.end
            occurrences.append(
                _OptionOccurrence(token.value, token.start, end, tokens[index + 1 : end_index])
            )
            index = end_index
        else:
            index += 1
    return occurrences, code, suffix


def _replace_occurrence_span(
    line: str, options: set[str], occurrence_index: int, replacement: str
) -> str | None:
    occurrences, code, suffix = _option_occurrences(line, options)
    if not occurrences:
        return None
    index = occurrence_index
    if index < 0:
        index += len(occurrences)
    if not 0 <= index < len(occurrences):
        return None
    occurrence = occurrences[index]
    return code[: occurrence.start] + replacement + code[occurrence.end :] + suffix


def _remove_occurrence(line: str, options: set[str], occurrence_index: int = 0) -> str:
    occurrences, code, suffix = _option_occurrences(line, options)
    if not occurrences:
        return line
    index = occurrence_index
    if index < 0:
        index += len(occurrences)
    if not 0 <= index < len(occurrences):
        return line
    occurrence = occurrences[index]
    before = code[: occurrence.start]
    after = code[occurrence.end :]
    before_stripped = before.rstrip(" \t")
    after_stripped = after.lstrip(" \t")
    if before_stripped:
        if after_stripped:
            new_code = before_stripped + " " + after_stripped
        else:
            new_code = before_stripped
    else:
        if after_stripped:
            new_code = before + after_stripped
        else:
            new_code = before
    if suffix and new_code.strip() and not new_code.endswith((" ", "\t")):
        new_code += " "
    return new_code + suffix


def _append_inline_option(line: str, addition: str) -> str:
    code, suffix = _split_comment(line)
    base = code.rstrip()
    if not base:
        return (addition + " " + suffix) if suffix else addition
    if suffix:
        return base + " " + addition + " " + suffix
    return base + " " + addition


def _set_affinity_on_line(line: str, desired: str, *, keep_desired: bool) -> str:
    occurrences, _, _ = _option_occurrences(line, {"cluster", "runmask"})
    if not occurrences:
        return line
    working = line
    if not keep_desired:
        while _option_occurrences(working, {"cluster", "runmask"})[0]:
            working = _remove_occurrence(working, {"cluster", "runmask"}, 0)
        return working
    while len(_option_occurrences(working, {"cluster", "runmask"})[0]) > 1:
        working = _remove_occurrence(working, {"cluster", "runmask"}, 0)
    replaced = _replace_occurrence_span(working, {"cluster", "runmask"}, 0, desired)
    return replaced if replaced is not None else working


def _affinity_line(vcpu: VCPU) -> str:
    if vcpu.clusters:
        return "cluster " + ",".join(vcpu.clusters)
    if vcpu.runmask is not None:
        return "runmask " + ",".join(str(pcpu) for pcpu in vcpu.runmask)
    return ""


def _replace_affinity(line: str, desired: str) -> str:
    """Replace affinity tokens on a line without touching sched or comments."""
    occurrences, code, suffix = _option_occurrences(line, {"cluster", "runmask"})
    if occurrences:
        return _set_affinity_on_line(line, desired, keep_desired=True)
    match = re.match(r"^(\s*cpu)\s+\S+(.*)$", code)
    if match:
        return f"{match.group(1)} {desired}{match.group(2)}{suffix}"
    return _line_indent(code) + desired + suffix


def _length_replacement(line: str, region) -> str:
    occurrences, code, suffix = _option_occurrences(line, {region.kind})
    if occurrences:
        occurrence = occurrences[0]
        if occurrence.args:
            raw = "".join(token.value for token in occurrence.args)
            if "," in raw:
                start_part = raw.split(",", 1)[0]
                new_token = f"{start_part},{_format_qnx_length(region.length)}"
            else:
                new_token = _format_qnx_length(region.length)
            first = occurrence.args[0]
            last = occurrence.args[-1]
            return code[: first.start] + new_token + code[last.end :] + suffix
    start = region.resolved_start if region.resolved_start is not None else region.start or 0
    return (
        f"{_line_indent(line)}{region.kind} 0x{start:x},"
        f"{_format_qnx_length(region.length)}"
    )


def _replace_sched_priority_occurrence(
    line: str, new_priority: int, occurrence_index: int | None = None
) -> str:
    occurrences, code, suffix = _option_occurrences(line, {"sched"})
    if occurrences:
        index = len(occurrences) - 1 if occurrence_index is None else occurrence_index
        if not 0 <= index < len(occurrences):
            index = len(occurrences) - 1
        occurrence = occurrences[index]
        if occurrence.args:
            first = occurrence.args[0]
            match = re.match(r"^(?:0d)?(\d+)(.*)$", first.value, re.IGNORECASE)
            suffix_part = match.group(2) if match else ""
            new_token = f"{new_priority}{suffix_part}"
            return code[: first.start] + new_token + code[first.end :] + suffix
        return (
            code[: occurrence.start]
            + f"sched {new_priority}"
            + code[occurrence.end :]
            + suffix
        )
    return _append_inline_option(line, f"sched {new_priority}")


def _replace_sched_priority(line: str, new_priority: int) -> str:
    return _replace_sched_priority_occurrence(line, new_priority)


def _replace_partition_occurrence(
    line: str, new_partition: str, occurrence_index: int | None = None
) -> str:
    occurrences, code, suffix = _option_occurrences(line, {"partition"})
    if occurrences:
        index = len(occurrences) - 1 if occurrence_index is None else occurrence_index
        if not 0 <= index < len(occurrences):
            index = len(occurrences) - 1
        occurrence = occurrences[index]
        return (
            code[: occurrence.start]
            + f"partition {new_partition}"
            + code[occurrence.end :]
            + suffix
        )
    return _append_inline_option(line, f"partition {new_partition}")


def _replace_partition(line: str, new_partition: str) -> str:
    return _replace_partition_occurrence(line, new_partition)


def _replace_hostdev_value(
    line: str, new_hostdev: str, occurrence_index: int | None = None
) -> str:
    occurrences, _, _ = _option_occurrences(line, {"hostdev"})
    if not occurrences:
        return line
    index = len(occurrences) - 1 if occurrence_index is None else occurrence_index
    if not 0 <= index < len(occurrences):
        index = len(occurrences) - 1
    replaced = _replace_occurrence_span(
        line, {"hostdev"}, index, f"hostdev {new_hostdev}"
    )
    return replaced if replaced is not None else line


def _occurrence_index_for(vm: VM, target, options: set[str]) -> int:
    candidates = [
        directive
        for directive in vm.directives
        if directive.option in options
        and directive.file == target.file
        and directive.line == target.line
    ]
    for index, directive in enumerate(candidates):
        if directive is target:
            return index
    for index, directive in enumerate(candidates):
        if directive == target:
            return index
    return max(0, len(candidates) - 1)


def _compute_vm_line_edits(
    vm: VM,
    state: _VMState,
    originals: dict[Path, str],
) -> dict[Path, _LineEdits]:
    file_edits: dict[Path, _LineEdits] = {}
    line_cache: dict[Path, list[str]] = {}

    def edits_for(path: Path) -> _LineEdits:
        return file_edits.setdefault(path, _LineEdits())

    def lines_of(path: Path) -> list[str]:
        if path not in line_cache:
            line_cache[path] = originals.get(path, "").splitlines()
        return line_cache[path]

    def get_line(path: Path, number: int) -> str:
        current = file_edits.get(path)
        if current is not None and number in current.replace:
            return current.replace[number]
        lines = lines_of(path)
        return lines[number - 1] if 1 <= number <= len(lines) else ""

    def set_replace(path: Path, number: int, content: str) -> None:
        edits_for(path).replace[number] = content

    def subdirective_indent(vcpu: VCPU, base, file: Path) -> str:
        for directive in vcpu.directives:
            if directive.file != file or directive.line == base.line:
                continue
            line = get_line(file, directive.line)
            if line.strip():
                return _line_indent(line)
        return "    "

    def cpu_occurrence_index(vm_obj: VM, base) -> int:
        return _occurrence_index_for(vm_obj, base, {"cpu"})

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

        changed_affinity = (current.clusters, current.runmask) != (old.clusters, old.runmask)
        changed_priority = current.priority != old.priority and current.priority is not None
        changed_partition = current.partition != old.partition and bool(current.partition)
        if not (changed_affinity or changed_priority or changed_partition):
            continue

        base = vcpu.directive
        if base is None:
            # Implicit default vCPU: emit a real `cpu` block instead of a bare
            # top-level `cluster` line.
            anchor = next(
                (directive for directive in vm.directives if directive.option == "system"),
                None,
            )
            if anchor is None:
                anchor = next(
                    (directive for directive in vm.directives if directive.file == vm.source),
                    None,
                )
            anchor_file, anchor_line = (anchor.file, anchor.line) if anchor else (vm.source, 1)
            block = ["cpu"]
            if changed_affinity:
                desired = _affinity_line(vcpu)
                if desired:
                    block.append("    " + desired)
            if changed_priority:
                sched_value = str(current.priority)
                if current.policy in {"r", "f", "o", "s"}:
                    sched_value += f" {current.policy}"
                block.append("    sched " + sched_value)
            if changed_partition and current.partition:
                block.append("    partition " + current.partition)
            edits_for(anchor_file).insert_after.setdefault(anchor_line, []).extend(block)
            continue

        if changed_affinity:
            desired = _affinity_line(vcpu)
            if desired:
                affinity_directives = [
                    directive
                    for directive in vcpu.directives
                    if directive.option in {"cluster", "runmask"}
                ]
                if base.args:
                    base_text = get_line(base.file, base.line)
                    idx = cpu_occurrence_index(vm, base)
                    replacement = "cpu" if affinity_directives else f"cpu {desired}"
                    replaced = _replace_occurrence_span(
                        base_text, {"cpu"}, idx, replacement
                    )
                    if replaced is not None:
                        set_replace(base.file, base.line, replaced)
                    elif not affinity_directives:
                        set_replace(base.file, base.line, _replace_affinity(base_text, desired))
                if affinity_directives:
                    effective = affinity_directives[-1]
                    grouped: dict[tuple[Path, int], list] = defaultdict(list)
                    for directive in affinity_directives:
                        grouped[(directive.file, directive.line)].append(directive)
                    for (file, line_number) in grouped:
                        line = get_line(file, line_number)
                        keep = file == effective.file and line_number == effective.line
                        set_replace(
                            file,
                            line_number,
                            _set_affinity_on_line(line, desired, keep_desired=keep),
                        )
                elif not base.args:
                    indent = subdirective_indent(vcpu, base, base.file)
                    edits_for(base.file).insert_after.setdefault(base.line, []).append(
                        indent + desired
                    )

        if changed_priority:
            sched_directives = [
                directive for directive in vcpu.directives if directive.option == "sched"
            ]
            if sched_directives:
                directive = sched_directives[-1]
                line = get_line(directive.file, directive.line)
                idx = _occurrence_index_for(vm, directive, {"sched"})
                set_replace(
                    directive.file,
                    directive.line,
                    _replace_sched_priority_occurrence(line, current.priority, idx),
                )
            else:
                line = get_line(base.file, base.line)
                set_replace(
                    base.file,
                    base.line,
                    _replace_sched_priority(line, current.priority),
                )

        if changed_partition and current.partition:
            partition_directives = [
                directive for directive in vcpu.directives if directive.option == "partition"
            ]
            if partition_directives:
                directive = partition_directives[-1]
                line = get_line(directive.file, directive.line)
                idx = _occurrence_index_for(vm, directive, {"partition"})
                set_replace(
                    directive.file,
                    directive.line,
                    _replace_partition_occurrence(line, current.partition, idx),
                )
            else:
                line = get_line(base.file, base.line)
                set_replace(
                    base.file,
                    base.line,
                    _replace_partition(line, current.partition),
                )

    for region in vm.memory:
        if state.regions.get(id(region)) == region.length:
            continue
        if region.kind != "ram":
            continue
        line = get_line(region.source, region.line)
        set_replace(region.source, region.line, _length_replacement(line, region))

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
            line = get_line(directive.file, directive.line)
            idx = _occurrence_index_for(vm, directive, {"hostdev"})
            set_replace(
                directive.file,
                directive.line,
                _replace_hostdev_value(line, vdev.hostdev, idx),
            )
        else:
            line = get_line(vdev.source, vdev.line)
            indent = _line_indent(line) if line else ""
            edits_for(vdev.source).insert_after.setdefault(vdev.line, []).append(
                indent + "    hostdev " + vdev.hostdev
            )

    return file_edits


def _merge_line_edits(target: _LineEdits, source: _LineEdits) -> None:
    target.replace.update(source.replace)
    for line, insertions in source.insert_after.items():
        target.insert_after.setdefault(line, []).extend(insertions)


@dataclass
class _LineChunk:
    orig_line: int
    lines: list[str]


def _build_chunks(text: str, edits: _LineEdits) -> list[_LineChunk]:
    raw_lines = text.splitlines(keepends=True)
    chunks: list[_LineChunk] = []
    for number, raw in enumerate(raw_lines, 1):
        if raw.endswith("\r\n"):
            ending, content = "\r\n", raw[:-2]
        elif raw.endswith("\n"):
            ending, content = "\n", raw[:-1]
        elif raw.endswith("\r"):
            ending, content = "\r", raw[:-1]
        else:
            ending, content = "", raw
        if number in edits.replace:
            lines = [edits.replace[number] + ending]
        else:
            lines = [raw]
        for insertion in edits.insert_after.get(number, []):
            if lines and not lines[-1].endswith(("\n", "\r")):
                lines[-1] += ending or "\n"
            lines.append(insertion + (ending or "\n"))
        chunks.append(_LineChunk(number, lines))
    return chunks


def _find_chunk(chunks: list[_LineChunk], orig_line: int) -> int:
    for index, chunk in enumerate(chunks):
        if chunk.orig_line == orig_line:
            return index
    return -1


def _same_path(left: Path, right: Path) -> bool:
    if left == right:
        return True
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def _line_ending(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\n"):
        return "\n"
    if line.endswith("\r"):
        return "\r"
    return ""


def _strip_ending(line: str) -> str:
    ending = _line_ending(line)
    return line[: -len(ending)] if ending else line


def _active_qvm029_for_region(
    active_findings: list[Finding], vm: VM, region
) -> bool:
    for finding in active_findings:
        if finding.rule_id != "QVM029" or finding.vm != vm.name:
            continue
        if finding.file and finding.line == region.line:
            try:
                if _same_path(Path(finding.file), region.source):
                    return True
            except OSError:
                if str(finding.file) == str(region.source):
                    return True
        if "lapic" in finding.message.lower():
            return True
    return False


def _repair_chunks_for_file(
    file_path: Path,
    chunks: list[_LineChunk],
    system: HypervisorSystem,
    work_vms: list[VM],
    active_findings: list[Finding],
    applied: list[str],
) -> None:
    # QVM001 / QVM002 ordering repairs, strictly scoped to this VM's lines.
    for vm in work_vms:
        if not chunks:
            break

        if _finding_active_for_vm(active_findings, "QVM001", vm.name):
            system_directives = [
                directive for directive in vm.directives if directive.option == "system"
            ]
            if system_directives:
                sys_directive = system_directives[0]
                if _same_path(sys_directive.file, file_path):
                    same_file = [
                        directive
                        for directive in vm.directives
                        if directive.line
                        and directive.line > 0
                        and _same_path(directive.file, file_path)
                    ]
                    if same_file:
                        earliest_line = min(directive.line for directive in same_file)
                        if earliest_line < sys_directive.line:
                            move_index = _find_chunk(chunks, sys_directive.line)
                            before_index = _find_chunk(chunks, earliest_line)
                            if move_index >= 0 and before_index >= 0 and move_index != before_index:
                                chunk = chunks.pop(move_index)
                                before_index = _find_chunk(chunks, earliest_line)
                                if before_index >= 0:
                                    chunks.insert(before_index, chunk)
                                    applied.append(
                                        f"Moved 'system {vm.name}' to the top of {vm.source.name} (QVM001)."
                                    )
                                else:
                                    chunks.insert(min(move_index, len(chunks)), chunk)

        if _finding_active_for_vm(active_findings, "QVM002", vm.name):
            memory_options = {"ram", "rom", "reserve"}
            first_load_index = next(
                (
                    index
                    for index, directive in enumerate(vm.directives)
                    if directive.option in {"load", "initrd"}
                ),
                None,
            )
            first_memory_index = next(
                (
                    index
                    for index, directive in enumerate(vm.directives)
                    if directive.option in memory_options
                ),
                None,
            )
            if (
                first_load_index is not None
                and first_memory_index is not None
                and first_load_index < first_memory_index
            ):
                load_directive = vm.directives[first_load_index]
                if _same_path(load_directive.file, file_path):
                    memory_lines = {
                        directive.line
                        for directive in vm.directives
                        if directive.option in memory_options
                        and _same_path(directive.file, file_path)
                        and directive.line > load_directive.line
                    }
                    chunks_to_move = [
                        chunk for chunk in chunks if chunk.orig_line in memory_lines
                    ]
                    if chunks_to_move:
                        original_chunks = list(chunks)
                        chunks[:] = [
                            chunk for chunk in chunks if chunk.orig_line not in memory_lines
                        ]
                        load_index = _find_chunk(chunks, load_directive.line)
                        if load_index < 0:
                            chunks[:] = original_chunks
                        else:
                            chunks[load_index:load_index] = chunks_to_move
                            applied.append(
                                f"Moved ram/rom declarations above load in {vm.source.name} (QVM002)."
                            )

    if system.host.arch == "x86_64" and chunks:
        high_ends: dict[int, list[int]] = defaultdict(list)
        for vm in work_vms:
            qvm029_active = any(
                finding.rule_id == "QVM029" and finding.vm == vm.name
                for finding in active_findings
            )
            if not qvm029_active:
                continue
            for region in vm.memory:
                if region.kind != "ram" or region.resolved_start is None:
                    continue
                if not _same_path(region.source, file_path):
                    continue
                if not _active_qvm029_for_region(active_findings, vm, region):
                    continue
                start = region.resolved_start
                length = region.length
                end = start + length
                if not (start < 0x100000000 and end > 0xF8000000):
                    continue
                chunk_index = _find_chunk(chunks, region.line)
                if chunk_index < 0:
                    continue
                chunk = chunks[chunk_index]
                line_index = next(
                    (
                        index
                        for index, line in enumerate(chunk.lines)
                        if _option_occurrences(_strip_ending(line), {"ram"})[0]
                    ),
                    None,
                )
                if line_index is None:
                    continue
                original_line = chunk.lines[line_index]
                ending = _line_ending(original_line)
                content = _strip_ending(original_line)

                other_ends = [
                    other.end
                    for other in vm.memory
                    if other is not region
                    and other.resolved_start is not None
                    and other.end > 0x100000000
                ]
                high_start = max([0x100000000] + other_ends + high_ends[id(vm)])

                if start < 0xC0000000:
                    low_len = 0xC0000000 - start
                    if low_len <= 0 or length <= low_len:
                        continue
                    high_len = length - low_len
                    low_content = _replace_occurrence_span(
                        content,
                        {"ram"},
                        0,
                        f"ram 0x{start:x},{_format_qnx_length(low_len)}",
                    )
                    if low_content is None:
                        continue
                    high_content = (
                        _line_indent(content)
                        + f"ram 0x{high_start:x},{_format_qnx_length(high_len)}"
                    )
                    if not ending:
                        low_ending = "\n"
                    else:
                        low_ending = ending
                    new_lines: list[str] = []
                    for index, line in enumerate(chunk.lines):
                        if index == line_index:
                            new_lines.append(low_content + low_ending)
                            new_lines.append(high_content + (ending or "\n"))
                        else:
                            new_lines.append(line)
                    chunk.lines = new_lines
                    high_ends[id(vm)].append(high_start + high_len)
                else:
                    replaced = _replace_occurrence_span(
                        content,
                        {"ram"},
                        0,
                        f"ram 0x{high_start:x},{_format_qnx_length(length)}",
                    )
                    if replaced is None:
                        continue
                    chunk.lines[line_index] = replaced + ending
                    high_ends[id(vm)].append(high_start + length)
                applied.append(
                    f"Relocated x86_64 RAM in {vm.name} clear of the IOAPIC/LAPIC hole (QVM029)."
                )


def _chunks_to_text(chunks: list[_LineChunk]) -> str:
    lines: list[str] = []
    for chunk in chunks:
        lines.extend(chunk.lines)
    if not lines:
        return ""
    default_ending = "\n"
    for line in lines:
        ending = _line_ending(line)
        if ending:
            default_ending = ending
            break
    for index in range(len(lines) - 1):
        if not _line_ending(lines[index]):
            lines[index] += default_ending
    return "".join(lines)


def _include_tokens(text: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in " \t\r\n":
            index += 1
            continue
        if char == "#":
            while index < length and text[index] != "\n":
                index += 1
            continue
        if char == '"':
            index += 1
            while index < length:
                if text[index] == "\\" and index + 1 < length:
                    index += 2
                    continue
                if text[index] == '"':
                    index += 1
                    break
                index += 1
            continue
        start = index
        while index < length and text[index] not in " \t\r\n#":
            index += 1
        spans.append((start, index, text[start:index]))
    return spans


def _rewrite_include_tokens(
    text: str,
    original_file: Path,
    output_file: Path,
    include_map: dict[Path, Path],
) -> str:
    replacements: list[tuple[int, int, str]] = []
    for start, end, token in _include_tokens(text):
        if len(token) <= 1 or not token.startswith("@"):
            continue
        raw = token[1:]
        target = Path(raw)
        if not target.is_absolute():
            target = original_file.parent / target
        try:
            resolved = target.resolve()
        except OSError:
            resolved = target
        output_target = include_map.get(resolved) or include_map.get(target)
        if output_target is None:
            continue
        try:
            desired = Path(os.path.relpath(str(output_target), str(output_file.parent))).as_posix()
        except ValueError:
            continue
        if Path(raw).as_posix() != desired:
            replacements.append((start, end, "@" + desired))
    for start, end, token in reversed(replacements):
        text = text[:start] + token + text[end:]
    return text


def write_fixed(
    system: HypervisorSystem,
    output_dir: Path | None,
    *,
    strategy: str = "isolate",
    dry_run: bool = False,
    in_place: bool = False,
) -> FixResult:
    if strategy not in {"isolate", "reprioritize", "aps"}:
        raise ValueError(f"unknown fix strategy {strategy!r}; expected isolate, reprioritize, or aps")

    root_sources = sorted(
        {vm.source for vm in system.vms}
        | {parsed.path for parsed in system.parsed_files},
        key=str,
    )
    if not dry_run and output_dir is not None and not in_place:
        output_resolved = output_dir.resolve()
        for source in root_sources:
            try:
                source_parent = source.resolve().parent
            except OSError:
                source_parent = source.parent
            if source_parent == output_resolved:
                raise ValueError(
                    f"refusing to write fixed configs into the source directory {source_parent}; "
                    "use a separate --out directory or pass in_place=True / --in-place."
                )

    files: set[Path] = set(root_sources)
    for vm in system.vms:
        files.add(vm.source)
        for directive in vm.directives:
            if directive.file:
                files.add(directive.file)
    for parsed in system.parsed_files:
        files.add(parsed.path)
        for included in parsed.included_files:
            files.add(included)

    originals: dict[Path, str] = {}
    for path in files:
        try:
            originals[path] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            originals[path] = ""

    if not dry_run and not in_place and output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)

    work = copy.deepcopy(system)
    states = {id(vm): _snapshot_vm(vm) for vm in work.vms}
    active_findings = _active_findings(system)
    applied: list[str] = []
    diagnostics: list[str] = []
    _apply_fixes_impl(work, strategy, active_findings, applied, diagnostics)

    file_edits: dict[Path, _LineEdits] = {}
    for vm in work.vms:
        vm_edits = _compute_vm_line_edits(vm, states[id(vm)], originals)
        for path, edits in vm_edits.items():
            existing = file_edits.setdefault(path, _LineEdits())
            _merge_line_edits(existing, edits)

    chunks_by_file: dict[Path, list[_LineChunk]] = {}
    for path in sorted(files, key=str):
        chunks_by_file[path] = _build_chunks(
            originals.get(path, ""), file_edits.get(path, _LineEdits())
        )

    for path in sorted(files, key=str):
        _repair_chunks_for_file(
            path,
            chunks_by_file[path],
            work,
            work.vms,
            active_findings,
            applied,
        )

    base_patched: dict[Path, str] = {
        path: _chunks_to_text(chunks) for path, chunks in chunks_by_file.items()
    }

    effective_in_place = in_place and not dry_run
    temp_ctx = (
        tempfile.TemporaryDirectory()
        if dry_run or (output_dir is None and not effective_in_place)
        else None
    )
    eval_root = Path(temp_ctx.name) if temp_ctx is not None else output_dir

    result = FixResult(
        output_dir=output_dir,
        applied=applied,
        diagnostics=diagnostics,
        strategy=strategy,
    )
    diff_chunks: list[str] = []
    try:
        root_out: dict[Path, Path] = {}
        out_to_orig: dict[Path, Path] = {}
        out_context: dict[Path, Path] = {}
        include_maps: dict[Path, dict[Path, Path]] = {}

        if effective_in_place:
            for source in root_sources:
                root_out[source] = source
                out_to_orig[source] = source
                out_context[source] = source
                include_map: dict[Path, Path] = {}
                parsed = next(
                    (
                        item
                        for item in system.parsed_files
                        if _same_path(item.path, source)
                    ),
                    None,
                )
                if parsed is not None:
                    for included in parsed.included_files:
                        include_map[included] = included
                        out_to_orig[included] = included
                        out_context[included] = source
                include_maps[source] = include_map
        else:
            assert eval_root is not None
            used_rel: set[str] = set()
            for source in root_sources:
                source_vms = [vm for vm in work.vms if _same_path(vm.source, source)]
                if len(source_vms) == 1:
                    base_name = f"{_safe_name(source_vms[0].name)}.qvmconf"
                else:
                    base_name = source.name
                name = base_name
                if name in used_rel:
                    alternate = source.name
                    if alternate not in used_rel:
                        name = alternate
                    else:
                        stem = Path(alternate).stem or Path(base_name).stem
                        suffix = Path(alternate).suffix or ".qvmconf"
                        index = 2
                        while f"{stem}-{index}{suffix}" in used_rel:
                            index += 1
                        name = f"{stem}-{index}{suffix}"
                out_path = eval_root / name
                used_rel.add(out_path.relative_to(eval_root).as_posix())
                root_out[source] = out_path
                out_to_orig[out_path] = source
                out_context[out_path] = source

                include_map: dict[Path, Path] = {}
                parsed = next(
                    (
                        item
                        for item in system.parsed_files
                        if _same_path(item.path, source)
                    ),
                    None,
                )
                includes = list(parsed.included_files) if parsed is not None else []
                source_parent = source.resolve().parent
                for included in includes:
                    try:
                        included_resolved = included.resolve()
                    except OSError:
                        included_resolved = included
                    rel: Path | None = None
                    try:
                        candidate_rel = included_resolved.relative_to(source_parent)
                        if (
                            candidate_rel.parts
                            and ".." not in candidate_rel.parts
                            and not candidate_rel.is_absolute()
                        ):
                            rel = candidate_rel
                    except ValueError:
                        rel = None
                    if rel is None:
                        rel = Path("_includes") / (
                            _safe_name(included.stem) + (included.suffix or ".qvmconf")
                        )
                    candidate_out = eval_root / rel
                    if (
                        rel.as_posix() in used_rel
                        and out_to_orig.get(candidate_out) != included
                    ):
                        parent_rel = Path(rel).parent
                        stem = Path(rel).stem
                        suffix = Path(rel).suffix or ".qvmconf"
                        index = 2
                        while True:
                            alt_rel = parent_rel / f"{stem}-{index}{suffix}"
                            alt_out = eval_root / alt_rel
                            if (
                                alt_rel.as_posix() not in used_rel
                                or out_to_orig.get(alt_out) == included
                            ):
                                rel = alt_rel
                                candidate_out = alt_out
                                break
                            index += 1
                    used_rel.add(rel.as_posix())
                    out_to_orig[candidate_out] = included
                    out_context[candidate_out] = source
                    include_map[included_resolved] = candidate_out
                    include_map[included] = candidate_out
                include_maps[source] = include_map

        final_texts: dict[Path, str] = {}
        for out_path, original_file in out_to_orig.items():
            base = base_patched.get(original_file, originals.get(original_file, ""))
            context_root = out_context.get(out_path)
            include_map = include_maps.get(context_root, {}) if context_root else {}
            final_texts[out_path] = _rewrite_include_tokens(
                base, original_file, out_path, include_map
            )

        # Write root configs and included files to the eval/output location.
        persistent = not dry_run and (output_dir is not None or in_place)
        for source in root_sources:
            out_path = root_out[source]
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(final_texts[out_path], encoding="utf-8")
            if persistent:
                result.files.append(out_path)

        written_includes: set[str] = set()
        include_out_paths = [
            out_path
            for out_path in out_to_orig
            if all(not _same_path(out_path, root) for root in root_out.values())
        ]
        for out_path in include_out_paths:
            key = out_path.as_posix()
            if key in written_includes:
                continue
            written_includes.add(key)
            final_text = final_texts[out_path]
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(final_text, encoding="utf-8")

        # Record patched root files for callers such as Studio preview.
        used_keys: set[str] = set()
        for source in root_sources:
            key = source.name
            if key in used_keys:
                out_path = root_out[source]
                key = out_path.name
                if key in used_keys:
                    key = str(source)
            used_keys.add(key)
            result.patched_files[key] = final_texts[root_out[source]]

        # Diffs for all changed files (root configs first, then includes).
        ordered_outputs: list[Path] = [root_out[source] for source in root_sources]
        ordered_outputs.extend(
            out_path for out_path in include_out_paths if out_path not in ordered_outputs
        )
        for out_path in ordered_outputs:
            original_file = out_to_orig[out_path]
            original_text = originals.get(original_file, "")
            final_text = final_texts[out_path]
            if effective_in_place:
                display_to = str(original_file)
            elif output_dir is not None:
                if eval_root is not None:
                    try:
                        rel = out_path.relative_to(eval_root)
                    except ValueError:
                        rel = Path(out_path.name)
                else:
                    rel = Path(out_path.name)
                display_to = str(output_dir / rel)
            else:
                rel = (
                    out_path.relative_to(eval_root)
                    if eval_root is not None
                    else Path(out_path.name)
                )
                display_to = str(Path("fixed") / rel)
            diff = difflib.unified_diff(
                original_text.splitlines(),
                final_text.splitlines(),
                fromfile=str(original_file),
                tofile=display_to,
                lineterm="",
            )
            chunk = "\n".join(diff)
            if chunk:
                diff_chunks.append(chunk)

        result.diff_text = "\n\n".join(diff_chunks) + ("\n" if diff_chunks else "")

        eval_files: list[Path] = []
        seen_eval: set[str] = set()
        for source in root_sources:
            out_path = root_out[source]
            key = out_path.as_posix()
            if key not in seen_eval:
                seen_eval.add(key)
                eval_files.append(out_path)
        env = None
        if system.parsed_files:
            env = getattr(system.parsed_files[0], "env", None)
        include_root = None if effective_in_place else eval_root
        rebuilt = build_system(
            eval_files,
            system.host,
            system.root,
            include_root=include_root,
            env=env,
        )
        result.remaining = _active_findings(rebuilt)

        if not dry_run and output_dir is not None:
            output_dir.mkdir(parents=True, exist_ok=True)
            diff_path = output_dir / "diff.patch"
            diff_path.write_text(result.diff_text, encoding="utf-8")
            result.diff_path = diff_path
            (output_dir / "fixes.json").write_text(
                json.dumps(
                    {
                        "strategy": strategy,
                        "applied": applied,
                        "diagnostics": diagnostics,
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
