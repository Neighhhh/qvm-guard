from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from .model import HypervisorSystem, PassLoc, VCPU, VDev, VM
from .parser import Suppression
from .util import format_bytes, sort_key, unique_preserve_order

X86_ONLY_VDEVS = {
    "8259",
    "ioapic",
    "hpet",
    "mc146818",
    "pckeyboard",
}

ARM_ONLY_VDEVS = {
    "gic",
    "pl011",
}

KNOWN_VDEV_TYPES = {
    "8259",
    "gic",
    "hpet",
    "ioapic",
    "mc146818",
    "pckeyboard",
    "pl011",
    "ser8250",
    "shmem",
    "timer8254",
    "virtio-blk",
    "virtio-console",
    "virtio-gpu",
    "virtio-input",
    "virtio-net",
    "virtio-rng",
    "virtio-scsi",
    "virtio-serial",
    "virtio-sound",
}


@dataclass
class Finding:
    rule_id: str
    severity: str
    message: str
    file: str | None = None
    line: int | None = None
    vm: str | None = None
    fix: str | None = None

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "message": self.message,
            "file": self.file,
            "line": self.line,
            "vm": self.vm,
            "fix": self.fix,
        }


def _finding(
    rule_id: str,
    severity: str,
    message: str,
    vm: VM | None = None,
    directive: object | None = None,
    file: Path | None = None,
    line: int | None = None,
    fix: str | None = None,
) -> Finding:
    return Finding(
        rule_id=rule_id,
        severity=severity,
        message=message,
        file=str(file) if file else (str(vm.source) if vm else None),
        line=line if line is not None else getattr(directive, "line", None),
        vm=vm.name if vm else None,
        fix=fix,
    )


def _vcpu_description(vm: VM, vcpu: VCPU) -> str:
    priority = vcpu.priority if vcpu.priority is not None else "default"
    return f"{vm.name}/{vcpu.label()} (prio {priority})"


def rule_system_present(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        if not vm.has_system:
            findings.append(
                _finding(
                    "QVM001",
                    "error",
                    f"{vm.name}: no 'system' entry; qvm requires the VM name as the first entry.",
                    vm=vm,
                    fix="Add 'system <name>' as the first line.",
                )
            )
        elif not vm.system_first:
            findings.append(
                _finding(
                    "QVM001",
                    "error",
                    f"{vm.name}: 'system' is not the first entry. qvm requires it first.",
                    vm=vm,
                    fix="Move the 'system' entry to the top of the file.",
                )
            )
    return findings


def rule_memory_before_load(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        memory_index = None
        load_index = None
        for index, directive in enumerate(vm.directives):
            if directive.option in {"ram", "rom", "reserve"} and memory_index is None:
                memory_index = index
            if directive.option in {"load", "initrd"} and load_index is None:
                load_index = index
        if memory_index is not None and load_index is not None and load_index < memory_index:
            findings.append(
                _finding(
                    "QVM002",
                    "error",
                    f"{vm.name}: 'load' appears before any RAM/ROM allocation; qvm has nowhere to load the image.",
                    vm=vm,
                    fix="Move the ram/rom entries above the load entry.",
                )
            )
    return findings


def rule_vcpu_overcommit(system: HypervisorSystem) -> list[Finding]:
    total = sum(len(vm.vcpus) for vm in system.vms)
    if total > system.host.pcpus:
        return [
            Finding(
                "QVM003",
                "warning",
                f"{total} vCPUs are configured for {system.host.pcpus} host pCPUs; "
                "the host scheduler will have to preempt vCPU threads.",
                fix="Reduce vCPU counts or add host CPUs.",
            )
        ]
    return []


def rule_vcpu_pinning(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    pcpu_map: dict[int, list[tuple[VM, VCPU]]] = defaultdict(list)

    for vm in system.vms:
        for vcpu in vm.vcpus:
            if not vcpu.pinned():
                continue
            for pcpu in vcpu.pcpus(system.host):
                if 0 <= pcpu < system.host.pcpus:
                    pcpu_map[pcpu].append((vm, vcpu))

    for pcpu in sorted(pcpu_map):
        entries = sorted(
            pcpu_map[pcpu], key=lambda item: (item[1].priority or 0), reverse=True
        )
        if len(entries) < 2:
            continue

        criticality = system.host.criticality
        safety = [
            (vm, vcpu)
            for vm, vcpu in entries
            if criticality.get(vm.name) == "safety"
        ]
        best_effort = [
            (vm, vcpu)
            for vm, vcpu in entries
            if criticality.get(vm.name) != "safety"
        ]

        if safety and best_effort:
            safety_priorities = {vcpu.priority for _, vcpu in safety}
            best_all = {vcpu.priority for _, vcpu in best_effort}
            best_priorities = {priority for priority in best_all if priority is not None}
            if None in safety_priorities:
                severity = "warning"
                reason = (
                    "A safety vCPU has no explicit 'sched' priority; verify qvm's default "
                    "against the best-effort priorities."
                )
            elif None in best_all:
                severity = "warning"
                reason = (
                    "A best-effort vCPU has no explicit 'sched' priority; verify qvm's "
                    "default against the safety vCPU."
                )
            else:
                best_at_or_above = any(
                    best >= safe
                    for best in best_priorities
                    for safe in safety_priorities
                )
                if best_at_or_above:
                    severity = "critical"
                    reason = (
                        "Best-effort vCPUs are at or above the safety vCPU's priority "
                        "and can starve it."
                    )
                else:
                    severity = "warning"
                    reason = (
                        "Safety is above the best-effort vCPUs, but sharing a pCPU can "
                        "still add interference; isolation is safer."
                    )
        elif safety and not best_effort:
            priorities = {vcpu.priority for _, vcpu in safety}
            if None in priorities:
                severity = "warning"
                reason = (
                    "A safety vCPU has no explicit 'sched' priority; verify its deadline."
                )
            else:
                severity = "critical" if len(priorities) > 1 else "warning"
                reason = "Multiple safety vCPUs share one pCPU; verify their deadlines."
        elif criticality:
            # All best-effort: priority contention is a warning, not a safety bug.
            severity = "warning"
            reason = "Best-effort vCPUs share a pCPU; their deadlines may collide."
        else:
            priorities = {vcpu.priority for _, vcpu in entries}
            vm_names = {vm.name for vm, _ in entries}
            severity = "critical" if len(priorities) > 1 or len(vm_names) > 1 else "warning"
            reason = (
                "Multiple vCPUs on one pCPU can cause timeouts, spin loops, or a vCPU "
                "that never runs; different priorities make it worse."
            )

        description = ", ".join(_vcpu_description(vm, vcpu) for vm, vcpu in entries)
        vm_names = {vm.name for vm, _ in entries}
        findings.append(
            Finding(
                "QVM004",
                severity,
                f"pCPU {pcpu} is shared by {description}. {reason}",
                file=str(entries[0][0].source),
                line=entries[0][1].line,
                vm=", ".join(sorted(vm_names)),
                fix=f"Pin one or more of these vCPUs to a free pCPU (pCPU {pcpu} is oversubscribed).",
            )
        )
    return findings


def rule_cluster_validity(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        for vcpu in vm.vcpus:
            for cluster in vcpu.clusters:
                if system.host.cluster_pcpus(cluster) is None:
                    findings.append(
                        _finding(
                            "QVM005",
                            "error",
                            f"{vm.name}/{vcpu.label()}: cluster {cluster!r} is not defined in the host manifest.",
                            vm=vm,
                            line=vcpu.line,
                            fix="Use a cluster defined in host.json or add the cluster to the manifest.",
                        )
                    )
            if vcpu.runmask is not None:
                for pcpu in vcpu.runmask:
                    if pcpu < 0 or pcpu >= system.host.pcpus:
                        findings.append(
                            _finding(
                                "QVM005",
                                "error",
                                f"{vm.name}/{vcpu.label()}: runmask pCPU {pcpu} is outside 0..{system.host.pcpus - 1}.",
                                vm=vm,
                                line=vcpu.line,
                                fix="Use a pCPU number that exists on the host.",
                            )
                        )
    return findings


def rule_sched_priority(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        for vcpu in vm.vcpus:
            if vcpu.sched_raw is None:
                continue
            if vcpu.priority is None or not 1 <= vcpu.priority <= 255:
                findings.append(
                    _finding(
                        "QVM006",
                        "error",
                        f"{vm.name}/{vcpu.label()}: invalid scheduling priority {vcpu.sched_raw!r}; expected 1..255.",
                        vm=vm,
                        line=vcpu.line,
                        fix="Use a QNX thread priority between 1 and 255.",
                    )
                )
    return findings


def rule_memory_overlap(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        regions = sorted(
            [region for region in vm.memory if region.kind in {"ram", "rom", "reserve"}],
            key=lambda region: (region.resolved_start or 0, region.length),
        )
        for previous, current in zip(regions, regions[1:]):
            if previous.resolved_start is None or current.resolved_start is None:
                continue
            if current.resolved_start < previous.end:
                findings.append(
                    Finding(
                        "QVM007",
                        "error",
                        f"{vm.name}: {current.kind} {current.range_label()} overlaps "
                        f"{previous.kind} {previous.range_label()}.",
                        file=str(current.source),
                        line=current.line,
                        vm=vm.name,
                        fix="Move one of the regions so the guest-physical ranges do not overlap.",
                    )
                )
    return findings


def rule_memory_budget(system: HypervisorSystem) -> list[Finding]:
    total = sum(vm.ram_bytes for vm in system.vms)
    reserve = system.host.reserve_bytes
    budget = system.host.memory_bytes - reserve
    if total > budget:
        reserve_note = (
            f" after reserving {format_bytes(reserve)} for the host" if reserve else ""
        )
        return [
            Finding(
                "QVM008",
                "error",
                f"Guest RAM totals {format_bytes(total)}, but the host budget is "
                f"{format_bytes(budget)}{reserve_note}. qvm cannot allocate the guests.",
                fix="Reduce guest RAM or increase host memory.",
            )
        ]
    return []


def _pass_locations(passthrough) -> list[PassLoc]:
    if passthrough.locations:
        return list(passthrough.locations)
    return [passthrough.loc] if passthrough.loc is not None else []


def _location_host_range(loc: PassLoc) -> tuple[int, int] | None:
    if loc is None or loc.kind not in {"mem", "io"}:
        return None
    start = loc.host_start if loc.host_start is not None else loc.guest_start
    if start is None or loc.length is None:
        return None
    return start, start + loc.length


def _pass_label(passthrough, kind: str = "loc") -> str:
    if kind == "intr" and passthrough.intrs:
        parts = []
        for guest, host_vector in passthrough.intrs:
            if guest is None:
                continue
            parts.append(
                f"intr {guest}" + (f"={host_vector}" if host_vector is not None else "")
            )
        if parts:
            return "pass " + ", ".join(parts)
    if kind == "intr" and passthrough.intr:
        suffix = f"={passthrough.host_vector}" if passthrough.host_vector is not None else ""
        return f"pass intr {passthrough.intr}{suffix}"
    if passthrough.loc is not None:
        return f"pass loc {passthrough.loc.raw}"
    if passthrough.intr:
        return f"pass intr {passthrough.intr}"
    return "pass"


def _duplicate_resource_findings(
    resource: str,
    owners: list[tuple[VM, object]],
    findings: list[Finding],
    kind: str = "loc",
) -> None:
    by_vm: dict[str, list[object]] = defaultdict(list)
    for vm, passthrough in owners:
        by_vm[vm.name].append(passthrough)

    if len(by_vm) > 1:
        description = ", ".join(
            f"{vm_name} ({', '.join(_pass_label(item, kind) for item in items)})"
            for vm_name, items in sorted(by_vm.items())
        )
        first = owners[0][1]
        findings.append(
            Finding(
                "QVM009",
                "critical",
                f"{resource} is passed through to multiple VMs: {description}. "
                "A physical resource must not be controlled by two guests at once.",
                file=str(getattr(first, "source", "")),
                line=getattr(first, "line", None),
                vm=", ".join(sorted(by_vm)),
                fix="Give the resource to one VM, or resolve the ownership conflict in the host design.",
            )
        )
    elif len(owners) > 1:
        first = owners[0][1]
        findings.append(
            Finding(
                "QVM010",
                "warning",
                f"{resource} is passed through more than once inside {owners[0][0].name}.",
                file=str(getattr(first, "source", "")),
                line=getattr(first, "line", None),
                vm=owners[0][0].name,
                fix="Use a separate resource for each pass-through device.",
            )
        )


def rule_pass_through_conflicts(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    ranges: dict[str, list[tuple[VM, object, int, int]]] = defaultdict(list)
    pci: dict[str, list[tuple[VM, object]]] = defaultdict(list)
    interrupts: dict[int, list[tuple[VM, object]]] = defaultdict(list)
    devid_ranges: list[tuple[VM, object, int, int]] = []

    for vm in system.vms:
        for passthrough in vm.passthrough:
            for loc in _pass_locations(passthrough):
                host_range = _location_host_range(loc)
                if host_range is not None:
                    ranges[loc.kind].append(
                        (vm, passthrough, host_range[0], host_range[1])
                    )

                if loc.kind == "pci":
                    bdf = loc.host_bdf or loc.guest_bdf
                    if bdf:
                        pci[bdf].append((vm, passthrough))

                if loc.kind == "devid":
                    start = loc.host_start if loc.host_start is not None else loc.guest_start
                    if start is not None and loc.length is not None:
                        devid_ranges.append((vm, passthrough, start, start + loc.length))

            intrs = passthrough.intrs or [(passthrough.intr, passthrough.host_vector)]
            for _, host_vector in intrs:
                if host_vector is not None:
                    # Guest interrupt numbers are per-VM namespaces. Only an
                    # explicitly pinned host vector can collide across guests.
                    interrupts[host_vector].append((vm, passthrough))

    for kind, items in sorted(ranges.items()):
        range_label = "Host physical range" if kind == "mem" else "Host I/O port range"
        resource = "host physical memory" if kind == "mem" else "host I/O ports"
        for index, (vm_a, pass_a, start_a, end_a) in enumerate(items):
            for vm_b, pass_b, start_b, end_b in items[index + 1 :]:
                if not (start_a < end_b and start_b < end_a):
                    continue
                if vm_a is vm_b:
                    findings.append(
                        Finding(
                            "QVM010",
                            "warning",
                            f"{range_label} {start_a:#x}-{end_a - 1:#x} is passed through "
                            f"more than once inside {vm_a.name}.",
                            file=str(pass_b.source),
                            line=pass_b.line,
                            vm=vm_a.name,
                            fix="Remove the duplicate pass-through region or split it intentionally.",
                        )
                    )
                    continue
                findings.append(
                    Finding(
                        "QVM009",
                        "critical",
                        f"{range_label} {start_a:#x}-{end_a - 1:#x} is passed through to "
                        f"{vm_a.name} and {vm_b.name}. Two guests must not control the same "
                        f"{resource}.",
                        file=str(pass_b.source),
                        line=pass_b.line,
                        vm=f"{vm_a.name}, {vm_b.name}",
                        fix=f"Give each VM a distinct {resource} range, or pass it to only one VM.",
                    )
                )

    for bdf, owners in sorted(pci.items()):
        _duplicate_resource_findings(f"Host PCI function {bdf}", owners, findings)

    for vector, owners in sorted(interrupts.items()):
        _duplicate_resource_findings(
            f"Host interrupt vector {vector}", owners, findings, kind="intr"
        )

    for index, (vm_a, pass_a, start_a, end_a) in enumerate(devid_ranges):
        for vm_b, pass_b, start_b, end_b in devid_ranges[index + 1 :]:
            if not (start_a < end_b and start_b < end_a):
                continue
            resource = f"Host Device ID range {start_a:#x}-{end_a - 1:#x}"
            if vm_a is vm_b:
                findings.append(
                    Finding(
                        "QVM010",
                        "warning",
                        f"{resource} is passed through more than once inside {vm_a.name}.",
                        file=str(pass_b.source),
                        line=pass_b.line,
                        vm=vm_a.name,
                        fix="Remove the duplicate Device ID range.",
                    )
                )
            else:
                findings.append(
                    Finding(
                        "QVM009",
                        "critical",
                        f"{resource} is passed through to {vm_a.name} and {vm_b.name}. "
                        "Two guests must not control the same host Device ID range.",
                        file=str(pass_b.source),
                        line=pass_b.line,
                        vm=f"{vm_a.name}, {vm_b.name}",
                        fix="Give each VM a distinct host Device ID range.",
                    )
                )

    return findings


def rule_shared_backing_file(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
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

    for path, owners in sorted(claims.items()):
        by_vm: dict[str, list[str]] = defaultdict(list)
        for vm, vdev, _ in owners:
            by_vm[vm.name].append(vdev.display_name)

        if len(by_vm) > 1:
            if all(read_only for _, _, read_only in owners):
                continue
            description = ", ".join(
                f"{vm_name} ({', '.join(labels)})" for vm_name, labels in sorted(by_vm.items())
            )
            first_vm, first_vdev, _ = owners[0]
            findings.append(
                Finding(
                    "QVM028",
                    "warning",
                    f"Emulated vdevs in multiple VMs use the same host backing file {path!r}: "
                    f"{description}. Concurrent writes can corrupt the file unless it is read-only.",
                    file=str(first_vdev.source),
                    line=first_vdev.line,
                    vm=", ".join(sorted(by_vm)),
                    fix=f"Give each VM a separate backing file, or use '<{path}' for read-only.",
                )
            )
        elif len(owners) > 1:
            first_vm, first_vdev, _ = owners[0]
            findings.append(
                Finding(
                    "QVM010",
                    "warning",
                    f"Host backing file {path!r} is used more than once inside {next(iter(by_vm))}.",
                    file=str(first_vdev.source),
                    line=first_vdev.line,
                    vm=next(iter(by_vm)),
                    fix="Use a separate backing file for each vdev.",
                )
            )
    return findings


def _loc_label(loc: tuple[int, int]) -> str:
    start, length = loc
    if length == 0:
        return f"{start:#x}"
    return f"{start:#x}-{start + length - 1:#x}"



X86_LAPIC_START = 0xFEE00000
X86_LAPIC_END = 0xFEE01000


def _ranges_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    return a_start < b_end and b_start < a_end


def rule_guest_memory_conflicts(system: HypervisorSystem) -> list[Finding]:
    """QVM029: guest RAM/ROM must not overlap MMIO devices or the x86 LAPIC."""
    findings: list[Finding] = []
    for vm in system.vms:
        memory = [
            region
            for region in vm.memory
            if region.kind in {"ram", "rom"} and region.resolved_start is not None
        ]

        for vdev in vm.vdevs:
            if vdev.loc is None:
                continue
            start, length = vdev.loc
            # QNX's documented x86 example places legacy 8259 vdevs at I/O
            # ports 0x20/0xa0, not in the guest physical memory map.
            if vdev.type == "8259" and start < 0x1000:
                continue
            end = start + max(length, 1)
            for region in memory:
                if _ranges_overlap(start, end, region.resolved_start, region.end):
                    findings.append(
                        Finding(
                            "QVM029",
                            "error",
                            f"{vm.name}: vdev {vdev.display_name} loc {_loc_label(vdev.loc)} overlaps "
                            f"guest {region.kind} {region.range_label()}.",
                            file=str(vdev.source),
                            line=vdev.line,
                            vm=vm.name,
                            fix="Move the vdev loc outside guest RAM/ROM, or move the RAM region.",
                        )
                    )

        for passthrough in vm.passthrough:
            for loc in _pass_locations(passthrough):
                if loc.kind != "mem" or loc.guest_start is None or loc.length is None:
                    continue
                start = loc.guest_start
                end = start + loc.length
                for region in memory:
                    if _ranges_overlap(start, end, region.resolved_start, region.end):
                        findings.append(
                            Finding(
                                "QVM029",
                                "error",
                                f"{vm.name}: pass loc mem:{loc.raw} maps into guest {region.kind} "
                                f"{region.range_label()}.",
                                file=str(passthrough.source),
                                line=passthrough.line,
                                vm=vm.name,
                                fix="Pass a host range that does not overlap guest RAM/ROM.",
                            )
                        )

        if system.host.arch == "x86_64":
            for region in memory:
                if _ranges_overlap(
                    region.resolved_start, region.end, X86_LAPIC_START, X86_LAPIC_END
                ):
                    findings.append(
                        Finding(
                            "QVM029",
                            "error",
                            f"{vm.name}: guest {region.kind} {region.range_label()} overlaps the "
                            "x86 LAPIC page 0xfee00000-0xfee00fff.",
                            file=str(region.source),
                            line=region.line,
                            vm=vm.name,
                            fix="Use a split x86_64 memory map that leaves the LAPIC page free.",
                        )
                    )
    return findings


def rule_mmio_overlap(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        regions = sorted(
            [(vdev, vdev.loc) for vdev in vm.vdevs if vdev.loc is not None],
            key=lambda item: item[1][0],
        )
        for (prev_vdev, prev_loc), (curr_vdev, curr_loc) in zip(regions, regions[1:]):
            prev_start, prev_length = prev_loc
            curr_start, curr_length = curr_loc
            if prev_length == 0:
                overlap = prev_start == curr_start
            elif curr_length == 0:
                overlap = curr_start < prev_start + prev_length
            else:
                overlap = curr_start < prev_start + prev_length
            if overlap:
                findings.append(
                    Finding(
                        "QVM011",
                        "error",
                        f"{vm.name}: vdev {curr_vdev.display_name} loc {_loc_label(curr_loc)} overlaps "
                        f"{prev_vdev.display_name} loc {_loc_label(prev_loc)}.",
                        file=str(curr_vdev.source),
                        line=curr_vdev.line,
                        vm=vm.name,
                        fix="Move one vdev to a free MMIO address.",
                    )
                )
    return findings


def rule_interrupt_reference(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        known_controllers = {vdev.type for vdev in vm.vdevs}
        known_controllers.update(vdev.name for vdev in vm.vdevs if vdev.name)

        for vdev in vm.vdevs:
            controller = vdev.intr_controller
            if not controller or controller in {"apic", "gic"}:
                continue
            if controller not in known_controllers:
                findings.append(
                    Finding(
                        "QVM012",
                        "error",
                        f"{vm.name}: vdev {vdev.display_name} interrupt {vdev.intr!r} references "
                        f"unknown controller {controller!r}.",
                        file=str(vdev.source),
                        line=vdev.line,
                        vm=vm.name,
                        fix="Define the interrupt controller vdev or use apic/gic.",
                    )
                )
    return findings


def rule_missing_images(system: HypervisorSystem) -> list[Finding]:
    if system.root is None:
        return []
    findings: list[Finding] = []
    root = system.root
    for vm in system.vms:
        for path_text, source, line in vm.loads:
            if path_text.startswith("/"):
                candidate = root / path_text.lstrip("/")
            else:
                candidate = root / path_text
            if not candidate.exists():
                findings.append(
                    Finding(
                        "QVM013",
                        "warning",
                        f"{vm.name}: guest image {path_text!r} does not exist under {root}.",
                        file=str(source),
                        line=line,
                        vm=vm.name,
                        fix="Point load at an existing image or stage the image before boot.",
                    )
                )
    return findings


def rule_duplicate_vdev_names(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        counts: dict[str, int] = defaultdict(int)
        for vdev in vm.vdevs:
            if vdev.name:
                counts[vdev.name] += 1
        for name, count in sorted(counts.items()):
            if count > 1:
                findings.append(
                    Finding(
                        "QVM014",
                        "warning",
                        f"{vm.name}: vdev name {name!r} is used {count} times.",
                        file=str(vm.source),
                        vm=vm.name,
                        fix="Give each vdev a unique name.",
                    )
                )
    return findings


def rule_unknown_vdev_type(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        for vdev in vm.vdevs:
            if vdev.type not in KNOWN_VDEV_TYPES:
                findings.append(
                    Finding(
                        "QVM015",
                        "info",
                        f"{vm.name}: vdev type {vdev.type!r} is not in the built-in type list; "
                        "syntax is preserved but type-specific checks are skipped.",
                        file=str(vdev.source),
                        line=vdev.line,
                        vm=vm.name,
                    )
                )
    return findings


def rule_default_cpu(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        if vm.default_cpu:
            findings.append(
                Finding(
                    "QVM016",
                    "info",
                    f"{vm.name}: no 'cpu' entries; qvm creates one default vCPU.",
                    file=str(vm.source),
                    vm=vm.name,
                )
            )
    return findings


def rule_floating_vcpus(system: HypervisorSystem) -> list[Finding]:
    floating = sum(1 for vm in system.vms for vcpu in vm.vcpus if not vcpu.pinned())
    if floating > system.host.pcpus:
        return [
            Finding(
                "QVM017",
                "warning",
                f"{floating} floating vCPUs can run on any of {system.host.pcpus} pCPUs; "
                "the host scheduler will preempt and migrate them.",
                fix="Pin latency-sensitive vCPUs to clusters or runmasks.",
            )
        ]
    return []


def rule_unknown_hostdev(system: HypervisorSystem) -> list[Finding]:
    if not system.host.devices:
        return []
    findings: list[Finding] = []
    for vm in system.vms:
        for vdev in vm.vdevs:
            hostdev = vdev.hostdev
            if not hostdev:
                continue
            if hostdev.startswith("<"):
                hostdev = hostdev[1:]
            if system.host.device(hostdev) is None:
                findings.append(
                    Finding(
                        "QVM018",
                        "warning",
                        f"{vm.name}: hostdev {hostdev!r} is not listed in the host manifest.",
                        file=str(vdev.source),
                        line=vdev.line,
                        vm=vm.name,
                        fix="Add the device to host.json or correct the path.",
                    )
                )
    return findings


def rule_duplicate_vm_names(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    by_name: dict[str, list[VM]] = defaultdict(list)
    for vm in system.vms:
        by_name[vm.name].append(vm)
    for name, vms in sorted(by_name.items()):
        if len(vms) > 1:
            files = unique_preserve_order(str(vm.source) for vm in vms)
            findings.append(
                Finding(
                    "QVM019",
                    "error",
                    f"VM name {name!r} is defined in multiple files: {', '.join(files)}.",
                    file=files[0],
                    vm=name,
                    fix="Give each qvm configuration a unique system name.",
                )
            )
    return findings


def rule_duplicate_name_options(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        for vdev in vm.vdevs:
            if vdev.name_count > 1:
                findings.append(
                    Finding(
                        "QVM020",
                        "error",
                        f"{vm.name}: vdev {vdev.type} has {vdev.name_count} 'name' options; qvm uses the last one.",
                        file=str(vdev.source),
                        line=vdev.line,
                        vm=vm.name,
                        fix="Keep a single name option per vdev.",
                    )
                )
    return findings


SHADOWABLE_OPTIONS = {
    "sched",
    "loc",
    "intr",
    "hostdev",
    "peer",
    "cluster",
    "runmask",
    "partition",
    "cmdline",
}


def rule_shadowed_options(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        seen: dict[tuple[tuple[str, str], ...], dict[str, int]] = {}
        for directive in vm.directives:
            if directive.option not in SHADOWABLE_OPTIONS:
                continue
            if (
                directive.context
                and directive.context[-1].kind == "pass"
                and directive.option in {"loc", "intr"}
            ):
                # A pass block may legitimately contain several locations or
                # interrupts. They accumulate; they do not shadow each other.
                continue
            context_key = tuple((context.kind, context.name) for context in directive.context)
            per_context = seen.setdefault(context_key, {})
            previous_line = per_context.get(directive.option)
            if previous_line is not None:
                findings.append(
                    Finding(
                        "QVM022",
                        "warning",
                        f"{vm.name}: option {directive.option!r} is repeated in the same context; "
                        f"QVM Guard assumes the last value at line {directive.line} wins, shadowing "
                        f"line {previous_line}. Confirm this is the intended value.",
                        file=str(directive.file),
                        line=directive.line,
                        vm=vm.name,
                        fix="Remove the shadowed option or put it in a different context.",
                    )
                )
            per_context[directive.option] = directive.line
    return findings


def rule_forward_interrupt_reference(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        declarations: dict[str, list[int]] = defaultdict(list)
        for vdev in vm.vdevs:
            declarations[vdev.type].append(vdev.line)
            if vdev.name:
                declarations[vdev.name].append(vdev.line)

        for vdev in vm.vdevs:
            controller = vdev.intr_controller
            if not controller or controller in {"apic", "gic"}:
                continue
            lines = declarations.get(controller)
            if not lines:
                continue
            if all(line > vdev.line for line in lines):
                findings.append(
                    Finding(
                        "QVM023",
                        "error",
                        f"{vm.name}: vdev {vdev.display_name} references controller {controller!r} "
                        "before it is declared. Declare the controller first to avoid a forward "
                        "reference that may not resolve the way the config implies.",
                        file=str(vdev.source),
                        line=vdev.line,
                        vm=vm.name,
                        fix=f"Move the {controller!r} vdev above {vdev.display_name!r}.",
                    )
                )
    return findings


def rule_unresolved_substitution(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    markers = ("$env{", "$asinfo_start{", "$asinfo_length{")
    for vm in system.vms:
        for directive in vm.directives:
            for arg in directive.args:
                if any(marker in arg for marker in markers):
                    findings.append(
                        Finding(
                            "QVM026",
                            "warning",
                            f"{vm.name}: unresolved substitution {arg!r} in option {directive.option!r}.",
                            file=str(directive.file),
                            line=directive.line,
                            vm=vm.name,
                            fix="Set the environment variable or add the value to host.json's asinfo map.",
                        )
                    )
    return findings


def rule_arch_vdev_mismatch(system: HypervisorSystem) -> list[Finding]:
    arch = system.host.arch
    if arch not in {"x86_64", "aarch64"}:
        return []

    findings: list[Finding] = []
    for vm in system.vms:
        for vdev in vm.vdevs:
            if arch == "aarch64" and vdev.type in X86_ONLY_VDEVS:
                findings.append(
                    Finding(
                        "QVM024",
                        "error",
                        f"{vm.name}: vdev {vdev.type!r} is x86-only, but the host architecture is aarch64.",
                        file=str(vdev.source),
                        line=vdev.line,
                        vm=vm.name,
                        fix="Use an ARM vdev (for example gic or pl011) or target an x86_64 host.",
                    )
                )
            elif arch == "x86_64" and vdev.type in ARM_ONLY_VDEVS:
                findings.append(
                    Finding(
                        "QVM025",
                        "error",
                        f"{vm.name}: vdev {vdev.type!r} is ARM-only, but the host architecture is x86_64.",
                        file=str(vdev.source),
                        line=vdev.line,
                        vm=vm.name,
                        fix="Use an x86 vdev (for example ioapic or hpet) or target an aarch64 host.",
                    )
                )
    return findings


def rule_malformed_values(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        for message, file, line in vm.issues:
            findings.append(
                Finding(
                    "QVM027",
                    "error",
                    f"{vm.name}: {message}.",
                    file=str(file),
                    line=line,
                    vm=vm.name,
                    fix="Use a valid QNX number: 0x hex, 0d decimal, or a K/M/G suffix.",
                )
            )
    return findings


def rule_parse_errors(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for parsed in system.parsed_files:
        for error in parsed.parse_errors:
            findings.append(
                Finding(
                    "QVM021",
                    "error",
                    f"Parse error: {error}",
                    file=str(parsed.path),
                )
            )
    return findings




def rule_aps_isolation(system: HypervisorSystem) -> list[Finding]:
    """QVM030: shared pCPUs should not collapse safety and best-effort APS budgets."""
    findings: list[Finding] = []
    pinned: dict[int, list[tuple[VM, VCPU]]] = defaultdict(list)
    for vm in system.vms:
        for vcpu in vm.vcpus:
            if not vcpu.pinned():
                continue
            for pcpu in vcpu.pcpus(system.host):
                if 0 <= pcpu < system.host.pcpus:
                    pinned[pcpu].append((vm, vcpu))

    criticality = system.host.criticality
    for pcpu in sorted(pinned):
        entries = pinned[pcpu]
        if len(entries) < 2:
            continue
        safety = [
            (vm, vcpu)
            for vm, vcpu in entries
            if criticality.get(vm.name) == "safety"
        ]
        best_effort = [
            (vm, vcpu)
            for vm, vcpu in entries
            if criticality.get(vm.name) != "safety"
        ]
        vm_names = ", ".join(sorted({vm.name for vm, _ in entries}))

        if safety and best_effort:
            missing = [
                (vm, vcpu)
                for vm, vcpu in entries
                if not vcpu.partition
            ]
            if missing:
                description = ", ".join(_vcpu_description(vm, vcpu) for vm, vcpu in missing)
                first_vm, first_vcpu = missing[0]
                findings.append(
                    Finding(
                        "QVM030",
                        "warning",
                        f"pCPU {pcpu} shares safety and best-effort vCPUs without explicit APS "
                        f"partitions for: {description}. A vCPU without 'partition' inherits "
                        "the qvm process startup partition, so APS cannot isolate the budgets.",
                        file=str(first_vm.source),
                        line=first_vcpu.line,
                        vm=vm_names,
                        fix="Assign distinct 'partition' names to the shared safety and best-effort "
                        "vCPUs on a host that implements APS, or isolate them on separate pCPUs.",
                    )
                )

            safety_parts: dict[str, list[tuple[VM, VCPU]]] = defaultdict(list)
            best_parts: dict[str, list[tuple[VM, VCPU]]] = defaultdict(list)
            for vm, vcpu in safety:
                if vcpu.partition:
                    safety_parts[vcpu.partition].append((vm, vcpu))
            for vm, vcpu in best_effort:
                if vcpu.partition:
                    best_parts[vcpu.partition].append((vm, vcpu))
            for partition in sorted(set(safety_parts) & set(best_parts)):
                owners = safety_parts[partition] + best_parts[partition]
                description = ", ".join(_vcpu_description(vm, vcpu) for vm, vcpu in owners)
                first_vm, first_vcpu = owners[0]
                findings.append(
                    Finding(
                        "QVM030",
                        "error",
                        f"pCPU {pcpu}: safety and best-effort vCPUs share APS partition "
                        f"{partition!r} ({description}). They compete for the same APS budget.",
                        file=str(first_vm.source),
                        line=first_vcpu.line,
                        vm=vm_names,
                        fix="Give the safety and best-effort vCPUs distinct APS partition names.",
                    )
                )
            continue

        # Without a safety classification, still surface a same-name partition
        # collision between multiple VMs sharing one pCPU.
        partitions: dict[str, list[tuple[VM, VCPU]]] = defaultdict(list)
        for vm, vcpu in entries:
            if vcpu.partition:
                partitions[vcpu.partition].append((vm, vcpu))
        for partition, owners in sorted(partitions.items()):
            owner_vms = {vm.name for vm, _ in owners}
            if len(owners) > 1 and len(owner_vms) > 1:
                description = ", ".join(_vcpu_description(vm, vcpu) for vm, vcpu in owners)
                first_vm, first_vcpu = owners[0]
                findings.append(
                    Finding(
                        "QVM030",
                        "warning",
                        f"pCPU {pcpu}: APS partition name {partition!r} is used by vCPUs from "
                        f"multiple VMs ({description}); they share one APS budget.",
                        file=str(first_vm.source),
                        line=first_vcpu.line,
                        vm=vm_names,
                        fix="Use distinct APS partition names per workload class sharing a pCPU.",
                    )
                )
    return findings


def rule_peer_topology(system: HypervisorSystem) -> list[Finding]:
    """QVM031: validate virtio-net peer endpoints and shmem restriction lists."""
    findings: list[Finding] = []
    endpoints: dict[str, tuple[VM, VDev]] = {}
    for vm in system.vms:
        for vdev in vm.vdevs:
            if vdev.type == "virtio-net" and vdev.name:
                endpoints[f"/dev/qvm/{vm.name}/{vdev.name}"] = (vm, vdev)

    # Group host-side /dev/vdevpeers peers; they are point-to-point.
    host_peer_users: dict[str, list[tuple[VM, VDev]]] = defaultdict(list)
    inbound: dict[str, list[tuple[VM, VDev]]] = defaultdict(list)
    criticality = system.host.criticality

    for vm in system.vms:
        for vdev in vm.vdevs:
            if vdev.type == "shmem":
                if vdev.shmem_allow and vdev.shmem_deny:
                    findings.append(
                        Finding(
                            "QVM031",
                            "error",
                            f"{vm.name}: vdev {vdev.display_name} mixes shmem 'allow' and 'deny' "
                            "restrictions. QNX adds an implicit deny * with allow and allow * with "
                            "deny, making the resulting policy ambiguous.",
                            file=str(vdev.source),
                            line=vdev.line,
                            vm=vm.name,
                            fix="Use either allow patterns or deny patterns in one vdev shmem block.",
                        )
                    )
            if vdev.type != "virtio-net" or not vdev.peer:
                continue
            peer = vdev.peer.strip()
            if not peer.startswith("/dev/qvm/"):
                host_peer_users[peer].append((vm, vdev))
                continue

            inbound[peer].append((vm, vdev))
            target = endpoints.get(peer)
            if target is None:
                findings.append(
                    Finding(
                        "QVM031",
                        "error",
                        f"{vm.name}: virtio-net vdev {vdev.display_name} has peer {peer!r}, "
                        "which does not resolve to a virtio-net vdev with a matching system name "
                        "and name option.",
                        file=str(vdev.source),
                        line=vdev.line,
                        vm=vm.name,
                        fix="Set 'name' on both virtio-net vdevs and point peer at "
                        "/dev/qvm/<system-name>/<vdev-name>.",
                    )
                )
                continue

            target_vm, target_vdev = target
            if target_vm is vm and target_vdev is vdev:
                findings.append(
                    Finding(
                        "QVM031",
                        "error",
                        f"{vm.name}: virtio-net vdev {vdev.display_name} peers to itself ({peer}).",
                        file=str(vdev.source),
                        line=vdev.line,
                        vm=vm.name,
                        fix="Peer the vdev to a virtio-net vdev in the other VM.",
                    )
                )
                continue

            if not vdev.name:
                findings.append(
                    Finding(
                        "QVM031",
                        "error",
                        f"{vm.name}: virtio-net vdev {vdev.display_name} uses a guest-to-guest "
                        "peer but has no 'name' option, so its own peer endpoint cannot exist.",
                        file=str(vdev.source),
                        line=vdev.line,
                        vm=vm.name,
                        fix="Add a unique 'name' to this virtio-net vdev.",
                    )
                )
            else:
                source_path = f"/dev/qvm/{vm.name}/{vdev.name}"
                expected = source_path
                if target_vdev.peer != expected:
                    actual = target_vdev.peer or "no peer"
                    findings.append(
                        Finding(
                            "QVM031",
                            "warning",
                            f"{vm.name}: virtio-net peer {peer!r} is one-sided; {target_vm.name}/"
                            f"{target_vdev.display_name} has {actual!r} instead of {expected!r}. "
                            "The point-to-point link has only one configured VM endpoint.",
                            file=str(vdev.source),
                            line=vdev.line,
                            vm=f"{vm.name}, {target_vm.name}",
                            fix=f"Set 'peer {source_path}' on {target_vm.name}/"
                            f"{target_vdev.display_name}, or point this side at a host vdevpeer.",
                        )
                    )

            source_crit = criticality.get(vm.name)
            target_crit = criticality.get(target_vm.name)
            if {source_crit, target_crit} == {"safety", "best-effort"}:
                findings.append(
                    Finding(
                        "QVM031",
                        "warning",
                        f"Cross-criticality virtio-net peer between safety VM {vm.name} and "
                        f"best-effort VM {target_vm.name} ({vdev.display_name} -> "
                        f"{target_vdev.display_name}). A compromised best-effort guest can reach "
                        "the safety VM's network stack.",
                        file=str(vdev.source),
                        line=vdev.line,
                        vm=f"{vm.name}, {target_vm.name}",
                        fix="Terminate the best-effort link at the host, or document the safety "
                        "case for the guest-to-guest peer.",
                    )
                )

    for peer, users in sorted(host_peer_users.items()):
        user_vms = sorted({vm.name for vm, _ in users})
        if len(user_vms) > 1:
            first_vm, first_vdev = users[0]
            description = ", ".join(f"{vm.name}/{vdev.display_name}" for vm, vdev in users)
            findings.append(
                Finding(
                    "QVM031",
                    "error",
                    f"Host peer {peer!r} is referenced by {len(user_vms)} VMs ({description}). "
                    "A vdevpeer is a point-to-point link and cannot connect more than two endpoints.",
                    file=str(first_vdev.source),
                    line=first_vdev.line,
                    vm=", ".join(user_vms),
                    fix="Give each VM its own /dev/vdevpeers/<name> peer path.",
                )
            )

    for peer, users in sorted(inbound.items()):
        if len(users) > 1:
            first_vm, first_vdev = users[0]
            description = ", ".join(f"{vm.name}/{vdev.display_name}" for vm, vdev in users)
            findings.append(
                Finding(
                    "QVM031",
                    "error",
                    f"Peer endpoint {peer!r} has {len(users)} inbound links ({description}); a "
                    "virtio-net peer is point-to-point.",
                    file=str(first_vdev.source),
                    line=first_vdev.line,
                    vm=", ".join(sorted({vm.name for vm, _ in users})),
                    fix="Create one peer vdev pair per independent network link.",
                )
            )
    return findings


RULES = (
    rule_system_present,
    rule_memory_before_load,
    rule_vcpu_overcommit,
    rule_vcpu_pinning,
    rule_cluster_validity,
    rule_sched_priority,
    rule_memory_overlap,
    rule_memory_budget,
    rule_pass_through_conflicts,
    rule_shared_backing_file,
    rule_mmio_overlap,
    rule_guest_memory_conflicts,
    rule_interrupt_reference,
    rule_missing_images,
    rule_duplicate_vdev_names,
    rule_unknown_vdev_type,
    rule_default_cpu,
    rule_floating_vcpus,
    rule_unknown_hostdev,
    rule_duplicate_vm_names,
    rule_duplicate_name_options,
    rule_shadowed_options,
    rule_forward_interrupt_reference,
    rule_unresolved_substitution,
    rule_arch_vdev_mismatch,
    rule_malformed_values,
    rule_parse_errors,
    rule_aps_isolation,
    rule_peer_topology,
)


def lint(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for rule in RULES:
        findings.extend(rule(system))
    findings.sort(key=sort_key)
    return findings


def summarize(findings: list[Finding]) -> dict[str, int]:
    summary = {"critical": 0, "error": 0, "warning": 0, "info": 0}
    for finding in findings:
        summary[finding.severity] = summary.get(finding.severity, 0) + 1
    return summary


def exit_code(findings: list[Finding]) -> int:
    summary = summarize(findings)
    if summary["critical"] or summary["error"]:
        return 2
    if summary["warning"]:
        return 1
    return 0

@dataclass
class SuppressedFinding:
    finding: Finding
    reason: str
    source: str

    def to_dict(self) -> dict:
        payload = self.finding.to_dict()
        payload["suppressed"] = True
        payload["suppression_reason"] = self.reason
        payload["suppression_source"] = self.source
        return payload


def parse_ignore_rules(values: list[str] | tuple[str, ...] | None) -> set[str]:
    rules: set[str] = set()
    for value in values or []:
        for part in re.split(r"[,\s]+", value.strip()):
            if not part:
                continue
            upper = part.upper()
            if upper == "ALL" or re.fullmatch(r"QVM\d{3}", upper):
                rules.add(upper)
                continue
            raise ValueError(
                f"invalid --ignore rule {part!r}; expected QVMnnn, comma-separated rules, or all"
            )
    return rules


def apply_suppressions(
    system: HypervisorSystem,
    findings: list[Finding],
    ignore_rules: set[str] | tuple[str, ...] | list[str] | None = None,
) -> tuple[list[Finding], list[SuppressedFinding]]:
    """Filter findings using inline comments and CLI-level ignores."""
    ignore = (
        parse_ignore_rules(list(ignore_rules))
        if ignore_rules and not isinstance(ignore_rules, set)
        else set(ignore_rules or ())
    )
    inline: dict[Path, dict[int, list[Suppression]]] = defaultdict(lambda: defaultdict(list))
    for parsed in system.parsed_files:
        for suppression in parsed.suppressions:
            try:
                key = suppression.path.resolve()
            except OSError:
                key = suppression.path
            inline[key][suppression.target_line].append(suppression)

    active: list[Finding] = []
    suppressed: list[SuppressedFinding] = []
    for finding in findings:
        rule_id = finding.rule_id.upper()
        matched: Suppression | None = None
        if finding.file and finding.line:
            try:
                file_key = Path(finding.file).resolve()
            except OSError:
                file_key = Path(finding.file)
            for suppression in inline.get(file_key, {}).get(finding.line, []):
                if rule_id in suppression.rules or "ALL" in suppression.rules:
                    matched = suppression
                    break
        if matched is not None:
            suppressed.append(
                SuppressedFinding(
                    finding=finding,
                    reason=matched.reason,
                    source=f"inline {matched.path}:{matched.line}",
                )
            )
        elif rule_id in ignore or "ALL" in ignore:
            suppressed.append(
                SuppressedFinding(
                    finding=finding,
                    reason="ignored by --ignore",
                    source="--ignore",
                )
            )
        else:
            active.append(finding)
    return active, suppressed
