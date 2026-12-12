from __future__ import annotations

import difflib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from .model import HypervisorSystem, Passthrough, VCPU, VDev, VM, build_system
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


def _device_claims(system: HypervisorSystem) -> dict[str, list[tuple[VM, object]]]:
    claims: dict[str, list[tuple[VM, object]]] = defaultdict(list)
    for vm in system.vms:
        for vdev in vm.vdevs:
            if vdev.hostdev:
                claims[vdev.hostdev].append((vm, vdev))
        for passthrough in vm.passthrough:
            if passthrough.hostdev:
                claims[passthrough.hostdev].append((vm, passthrough))
    return claims


def _apply_hostdev_fixes(system: HypervisorSystem, applied: list[str]) -> None:
    claims = _device_claims(system)
    used_devices = set(claims)

    for hostdev, owners in sorted(claims.items()):
        by_vm: dict[str, list[tuple[VM, object]]] = defaultdict(list)
        for vm, owner in owners:
            by_vm[vm.name].append((vm, owner))
        if len(by_vm) <= 1:
            continue

        keep_vm = next(iter(by_vm))
        for vm_name, vm_owners in by_vm.items():
            if vm_name == keep_vm:
                continue
            for vm, owner in vm_owners:
                replacement = None
                for candidate, meta in system.host.devices.items():
                    if candidate in used_devices:
                        continue
                    if meta.get("type") == system.host.devices.get(hostdev, {}).get("type"):
                        replacement = candidate
                        break
                if replacement is None:
                    applied.append(
                        f"Could not move {vm.name}/{getattr(owner, 'display_name', getattr(owner, 'name', 'device'))} "
                        f"off {hostdev}: no free device of the same type."
                    )
                    continue
                if isinstance(owner, VDev):
                    owner.hostdev = replacement
                elif isinstance(owner, Passthrough):
                    owner.hostdev = replacement
                used_devices.add(replacement)
                applied.append(
                    f"Reassigned {vm.name}/{getattr(owner, 'display_name', getattr(owner, 'name', 'device'))} "
                    f"from {hostdev} to {replacement}."
                )


def _apply_memory_fixes(system: HypervisorSystem, applied: list[str]) -> None:
    total = sum(vm.ram_bytes for vm in system.vms)
    if total <= system.host.memory_bytes:
        return

    over = total - system.host.memory_bytes
    applied.append(
        f"Guest RAM exceeds host memory by {format_bytes(over)}; reducing the largest guest RAM region."
    )

    for _ in range(32):
        if over <= 0:
            break
        candidates = [
            (vm, region)
            for vm in system.vms
            for region in vm.memory
            if region.kind == "ram" and region.length > 1024 * 1024
        ]
        if not candidates:
            break
        vm, region = max(candidates, key=lambda item: item[1].length)
        reduction = min(over, region.length - 1024 * 1024)
        region.length -= reduction
        over -= reduction
        applied.append(
            f"Reduced {vm.name} RAM by {format_bytes(reduction)} to fit the host budget."
        )


def apply_fixes(system: HypervisorSystem) -> list[str]:
    applied: list[str] = []
    _apply_vcpu_fixes(system, applied)
    _apply_hostdev_fixes(system, applied)
    _apply_memory_fixes(system, applied)
    return applied


def _format_region(region) -> str:
    start = region.resolved_start if region.resolved_start is not None else region.start or 0
    if region.kind == "reserve":
        return f"reserve loc 0x{start:x},0x{region.length:x}"
    return f"{region.kind} 0x{start:x},0x{region.length:x}"


def normalize_vm(vm: VM) -> str:
    lines: list[str] = [
        f"# Generated by qvm-guard fix from {vm.source}",
        f"system {vm.name}",
        "",
    ]

    for region in sorted(vm.memory, key=lambda item: (item.resolved_start or 0)):
        lines.append(_format_region(region))

    if vm.memory:
        lines.append("")

    for path, _, _ in vm.loads:
        lines.append(f"load {path}")
    if vm.cmdline:
        escaped = vm.cmdline.replace('"', '\\"')
        lines.append(f'cmdline "{escaped}"')
    if vm.loads or vm.cmdline:
        lines.append("")

    for vcpu in vm.vcpus:
        parts = ["cpu"]
        if vcpu.clusters:
            parts.append("cluster " + ",".join(vcpu.clusters))
        elif vcpu.runmask:
            parts.append("runmask " + ",".join(str(pcpu) for pcpu in vcpu.runmask))
        if vcpu.priority is not None:
            policy = vcpu.policy or ""
            parts.append(f"sched {vcpu.priority}{policy}")
        lines.append(" ".join(parts))

    if vm.vcpus:
        lines.append("")

    for vdev in vm.vdevs:
        lines.append(f"vdev {vdev.type}")
        if vdev.name:
            lines.append(f"    name {vdev.name}")
        if vdev.loc_raw:
            lines.append(f"    loc {vdev.loc_raw}")
        if vdev.intr:
            lines.append(f"    intr {vdev.intr}")
        if vdev.hostdev:
            lines.append(f"    hostdev {vdev.hostdev}")
        if vdev.peer:
            lines.append(f"    peer {vdev.peer}")

    for passthrough in vm.passthrough:
        lines.append(f"pass {passthrough.type}")
        if passthrough.name:
            lines.append(f"    name {passthrough.name}")
        if passthrough.hostdev:
            lines.append(f"    hostdev {passthrough.hostdev}")

    return "\n".join(lines).rstrip() + "\n"


def write_fixed(system: HypervisorSystem, output_dir: Path) -> FixResult:
    output_dir.mkdir(parents=True, exist_ok=True)
    applied = apply_fixes(system)

    result = FixResult(output_dir=output_dir, applied=applied)
    diff_chunks: list[str] = []

    for vm in system.vms:
        filename = f"{_safe_name(vm.name)}.qvmconf"
        output_path = output_dir / filename
        normalized = normalize_vm(vm)
        output_path.write_text(normalized, encoding="utf-8")
        result.files.append(output_path)

        try:
            original = vm.source.read_text(encoding="utf-8")
        except OSError:
            original = ""
        diff = difflib.unified_diff(
            original.splitlines(),
            normalized.splitlines(),
            fromfile=str(vm.source),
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
