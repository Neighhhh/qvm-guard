from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator

from .model import HypervisorSystem, PassLoc, VCPU, VDev, VM
from .parser import Suppression
from .util import format_bytes, parse_address, parse_int, parse_length, sort_key, unique_preserve_order

X86_ONLY_VDEVS = {
    "8259",
    "ioapic",
    "hpet",
    "mc146818",
    "pckeyboard",
    "timer8254",
}

ARM_ONLY_VDEVS = {
    "gic",
    "pl011",
}

CONTROLLER_VDEV_TYPES = {
    "8259",
    "gic",
    "ioapic",
}

X86_IO_PORT_VDEVS = {
    "8259",
    "mc146818",
    "pckeyboard",
    "ser8250",
    "timer8254",
}

KNOWN_RULE_IDS = frozenset(f"QVM{index:03d}" for index in range(1, 32))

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
    related_locations: tuple[tuple[str | None, int | None], ...] = field(
        default_factory=tuple, repr=False, compare=False
    )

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


def _make_finding(
    rule_id: str,
    severity: str,
    message: str,
    *,
    file: object | None = None,
    line: int | None = None,
    vm: str | None = None,
    fix: str | None = None,
    related: Iterable[tuple[object | None, int | None]] = (),
) -> Finding:
    related_out: list[tuple[str | None, int | None]] = []
    seen: set[tuple[str, int]] = set()
    for ref_file, ref_line in related:
        if not ref_file or ref_line is None:
            continue
        try:
            ref_line_int = int(ref_line)
        except (TypeError, ValueError):
            continue
        key = (str(ref_file), ref_line_int)
        if key in seen:
            continue
        if file is not None and line is not None and key == (str(file), int(line)):
            continue
        seen.add(key)
        related_out.append(key)
    return Finding(
        rule_id=rule_id,
        severity=severity,
        message=message,
        file=str(file) if file else None,
        line=line,
        vm=vm,
        fix=fix,
        related_locations=tuple(related_out),
    )


def _finding(
    rule_id: str,
    severity: str,
    message: str,
    vm: VM | None = None,
    directive: object | None = None,
    file: Path | None = None,
    line: int | None = None,
    fix: str | None = None,
    related: Iterable[tuple[object | None, int | None]] = (),
) -> Finding:
    resolved_file: object | None = file
    resolved_line = line
    if resolved_file is None and directive is not None:
        resolved_file = getattr(directive, "file", None)
    if resolved_file is None and vm is not None:
        resolved_file = vm.source
    if resolved_line is None and directive is not None:
        resolved_line = getattr(directive, "line", None)
    return _make_finding(
        rule_id,
        severity,
        message,
        file=resolved_file,
        line=resolved_line,
        vm=vm.name if vm else None,
        fix=fix,
        related=related,
    )


def _directive_ref(directive: object | None) -> tuple[object | None, int | None] | None:
    if directive is None:
        return None
    file = getattr(directive, "file", None)
    line = getattr(directive, "line", None)
    if file and line is not None:
        return (file, line)
    return None


def _directive_refs(directives: Iterable[object]) -> list[tuple[object | None, int | None]]:
    refs: list[tuple[object | None, int | None]] = []
    for directive in directives:
        ref = _directive_ref(directive)
        if ref is not None:
            refs.append(ref)
    return refs


def _vcpu_file(vm: VM, vcpu: VCPU) -> object | None:
    return getattr(vcpu, "source", None) or getattr(vm, "source", None)


def _vcpu_line(vm: VM, vcpu: VCPU) -> int | None:
    line = getattr(vcpu, "line", None)
    if line is not None:
        return line
    directive = getattr(vcpu, "directive", None)
    if directive is not None:
        return getattr(directive, "line", None)
    return None


def _vcpu_refs(vm: VM, vcpu: VCPU) -> list[tuple[object | None, int | None]]:
    refs: list[tuple[object | None, int | None]] = []
    file = _vcpu_file(vm, vcpu)
    line = _vcpu_line(vm, vcpu)
    if file and line is not None:
        refs.append((file, line))
    refs.extend(_directive_refs([getattr(vcpu, "directive", None)]))
    refs.extend(_directive_refs(getattr(vcpu, "directives", []) or []))
    return refs


def _vdev_refs(vdev: VDev) -> list[tuple[object | None, int | None]]:
    refs: list[tuple[object | None, int | None]] = []
    if getattr(vdev, "source", None) and getattr(vdev, "line", None) is not None:
        refs.append((vdev.source, vdev.line))
    refs.extend(_directive_refs(getattr(vdev, "directives", []) or []))
    return refs


def _pass_refs(passthrough: object) -> list[tuple[object | None, int | None]]:
    refs: list[tuple[object | None, int | None]] = []
    source = getattr(passthrough, "source", None)
    line = getattr(passthrough, "line", None)
    if source and line is not None:
        refs.append((source, line))
    refs.extend(_directive_refs(getattr(passthrough, "directives", []) or []))
    return refs


def _pass_parent_directive(vm: VM | None, passthrough: object) -> object | None:
    if vm is None:
        return None
    source = getattr(passthrough, "source", None)
    line = getattr(passthrough, "line", None)
    for directive in vm.directives:
        if getattr(directive, "option", None) != "pass":
            continue
        if getattr(directive, "file", None) == source and getattr(directive, "line", None) == line:
            return directive
    return None


def _parent_pass_options(parent: object | None) -> Iterator[tuple[str, str | None]]:
    """Yield inline options from a pass parent directive (best effort/backcompat)."""
    if parent is None:
        return
    args = list(getattr(parent, "args", []) or [])
    index = 0
    value_options = {"loc", "intr", "devid", "sched", "name"}
    blob_types = {"acpi", "fdt", "guest", "initrd", "data", "raw"}
    while index < len(args):
        token = args[index]
        if token in value_options:
            if index + 1 < len(args):
                yield token, args[index + 1]
                index += 2
            else:
                yield token, None
                index += 1
        elif token in blob_types:
            index += 1
        else:
            yield "spec", token
            index += 1


def _vcpu_description(vm: VM, vcpu: VCPU) -> str:
    priority = vcpu.priority if vcpu.priority is not None else "default"
    return f"{vm.name}/{vcpu.label()} (prio {priority})"


def rule_system_present(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        system_directives = [d for d in vm.directives if d.option == "system"]
        if not vm.has_system:
            first = vm.directives[0] if vm.directives else None
            file = getattr(first, "file", None) if first is not None else vm.source
            line = getattr(first, "line", None) if first is not None else 1
            findings.append(
                _make_finding(
                    "QVM001",
                    "error",
                    f"{vm.name}: no 'system' entry; qvm requires the VM name as the first entry.",
                    file=file,
                    line=line if line is not None else 1,
                    vm=vm.name,
                    fix="Add 'system <name>' as the first line.",
                    related=_directive_refs(vm.directives[:1]),
                )
            )
        elif not vm.system_first:
            directive = system_directives[0] if system_directives else (vm.directives[0] if vm.directives else None)
            findings.append(
                _make_finding(
                    "QVM001",
                    "error",
                    f"{vm.name}: 'system' is not the first entry. qvm requires it first.",
                    file=getattr(directive, "file", None) if directive is not None else vm.source,
                    line=getattr(directive, "line", None) if directive is not None else 1,
                    vm=vm.name,
                    fix="Move the 'system' entry to the top of the file.",
                    related=_directive_refs(system_directives),
                )
            )
    return findings


def rule_memory_before_load(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        memory_directive = None
        memory_index = None
        load_directive = None
        load_index = None
        for index, directive in enumerate(vm.directives):
            if directive.option in {"ram", "rom"} and memory_index is None:
                memory_index = index
                memory_directive = directive
            if directive.option in {"load", "initrd"} and load_index is None:
                load_index = index
                load_directive = directive
        if load_index is None:
            continue
        if memory_index is None:
            findings.append(
                _finding(
                    "QVM002",
                    "error",
                    f"{vm.name}: 'load' appears with no RAM/ROM allocation; qvm has nowhere to load the image.",
                    vm=vm,
                    directive=load_directive,
                    fix="Add a ram/rom entry above the load entry.",
                    related=_directive_refs([load_directive]),
                )
            )
        elif load_index < memory_index:
            findings.append(
                _finding(
                    "QVM002",
                    "error",
                    f"{vm.name}: 'load' appears before any RAM/ROM allocation; qvm has nowhere to load the image.",
                    vm=vm,
                    directive=load_directive,
                    fix="Move the ram/rom entries above the load entry.",
                    related=_directive_refs([load_directive, memory_directive]),
                )
            )
    return findings


def rule_vcpu_overcommit(system: HypervisorSystem) -> list[Finding]:
    total = sum(len(vm.vcpus) for vm in system.vms)
    if total > system.host.pcpus:
        related = [
            ref
            for vm in system.vms
            for vcpu in vm.vcpus
            for ref in _vcpu_refs(vm, vcpu)
        ]
        return [
            Finding(
                "QVM003",
                "warning",
                f"{total} vCPUs are configured for {system.host.pcpus} host pCPUs; "
                "the host scheduler will have to preempt vCPU threads.",
                fix="Reduce vCPU counts or add host CPUs.",
                related_locations=tuple((str(f), int(l)) for f, l in related if f and l is not None),
            )
        ]
    return []


def rule_vcpu_pinning(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    pcpu_map: dict[int, list[tuple[VM, VCPU]]] = defaultdict(list)
    criticality = system.host.criticality

    floating_best: list[tuple[VM, VCPU]] = []
    for vm in system.vms:
        for vcpu in vm.vcpus:
            if vcpu.pinned():
                for pcpu in vcpu.pcpus(system.host):
                    if 0 <= pcpu < system.host.pcpus:
                        pcpu_map[pcpu].append((vm, vcpu))
            else:
                if criticality and criticality.get(vm.name) != "safety" and vcpu.priority is not None:
                    floating_best.append((vm, vcpu))

    # A floating best-effort vCPU can be scheduled onto any pCPU, including
    # one where safety vCPUs are pinned. Surface the high-priority ones.
    if criticality and floating_best:
        for pcpu in list(pcpu_map):
            safety_entries = [
                (vm, vcpu)
                for vm, vcpu in pcpu_map[pcpu]
                if criticality.get(vm.name) == "safety"
            ]
            safety_known = {
                vcpu.priority
                for _, vcpu in safety_entries
                if vcpu.priority is not None
            }
            if not safety_entries or not safety_known:
                continue
            existing = {id(vcpu) for _, vcpu in pcpu_map[pcpu]}
            for vm, vcpu in floating_best:
                if vcpu.priority is None or id(vcpu) in existing:
                    continue
                if any(vcpu.priority >= safe for safe in safety_known):
                    pcpu_map[pcpu].append((vm, vcpu))
                    existing.add(id(vcpu))

    for pcpu in sorted(pcpu_map):
        entries = sorted(
            pcpu_map[pcpu], key=lambda item: (item[1].priority or 0), reverse=True
        )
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

        if safety and best_effort:
            safety_priorities = {vcpu.priority for _, vcpu in safety}
            best_all = {vcpu.priority for _, vcpu in best_effort}
            safety_known = {priority for priority in safety_priorities if priority is not None}
            best_priorities = {priority for priority in best_all if priority is not None}
            if any(
                best >= safe
                for best in best_priorities
                for safe in safety_known
            ):
                severity = "critical"
                reason = (
                    "Best-effort vCPUs are at or above the safety vCPU's priority "
                    "and can starve it."
                )
            elif None in safety_priorities:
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
                severity = "warning"
                reason = (
                    "Safety is above the best-effort vCPUs, but sharing a pCPU can "
                    "still add interference; isolation is safer."
                )
        elif safety and not best_effort:
            priorities = {vcpu.priority for _, vcpu in safety}
            known_priorities = {priority for priority in priorities if priority is not None}
            if len(known_priorities) > 1:
                severity = "critical"
                reason = "Multiple safety vCPUs share one pCPU; verify their deadlines."
            elif None in priorities:
                severity = "warning"
                reason = (
                    "A safety vCPU has no explicit 'sched' priority; verify its deadline."
                )
            else:
                severity = "warning"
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
        primary_vm, primary_vcpu = entries[0]
        related = [
            ref
            for vm, vcpu in entries
            for ref in _vcpu_refs(vm, vcpu)
        ]
        findings.append(
            _make_finding(
                "QVM004",
                severity,
                f"pCPU {pcpu} is shared by {description}. {reason}",
                file=_vcpu_file(primary_vm, primary_vcpu),
                line=_vcpu_line(primary_vm, primary_vcpu),
                vm=", ".join(sorted(vm_names)),
                fix=f"Pin one or more of these vCPUs to a free pCPU (pCPU {pcpu} is oversubscribed).",
                related=related,
            )
        )
    return findings


def rule_cluster_validity(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    host = system.host
    for vm in system.vms:
        for vcpu in vm.vcpus:
            file = _vcpu_file(vm, vcpu)
            line = _vcpu_line(vm, vcpu)
            related = _vcpu_refs(vm, vcpu)
            for cluster in vcpu.clusters:
                cluster_pcpus = host.cluster_pcpus(cluster)
                if cluster_pcpus is None:
                    findings.append(
                        _make_finding(
                            "QVM005",
                            "error",
                            f"{vm.name}/{vcpu.label()}: cluster {cluster!r} is not defined in the host manifest.",
                            file=file,
                            line=line,
                            vm=vm.name,
                            fix="Use a cluster defined in host.json or add the cluster to the manifest.",
                            related=related,
                        )
                    )
                    continue
                for pcpu in cluster_pcpus:
                    if pcpu < 0 or pcpu >= host.pcpus:
                        findings.append(
                            _make_finding(
                                "QVM005",
                                "error",
                                f"{vm.name}/{vcpu.label()}: cluster {cluster!r} includes pCPU {pcpu} "
                                f"outside 0..{host.pcpus - 1}.",
                                file=file,
                                line=line,
                                vm=vm.name,
                                fix="Update the host manifest cluster pCPU list or use a valid cluster.",
                                related=related,
                            )
                        )
            if vcpu.runmask is not None:
                raw_runmask = None
                for directive in getattr(vcpu, "directives", []) or []:
                    if getattr(directive, "option", None) == "runmask":
                        raw_runmask = " ".join(getattr(directive, "args", []) or []).strip()
                if not vcpu.runmask:
                    tokens = [
                        part.strip()
                        for part in (raw_runmask or "").split(",")
                        if part.strip()
                    ]
                    if raw_runmask is not None and not tokens:
                        findings.append(
                            _make_finding(
                                "QVM005",
                                "error",
                                f"{vm.name}/{vcpu.label()}: runmask is empty; the vCPU is pinned to no pCPUs.",
                                file=file,
                                line=line,
                                vm=vm.name,
                                fix="List one or more pCPU numbers in runmask or remove the option to float.",
                                related=related,
                            )
                        )
                    continue
                for pcpu in vcpu.runmask:
                    if pcpu < 0 or pcpu >= host.pcpus:
                        findings.append(
                            _make_finding(
                                "QVM005",
                                "error",
                                f"{vm.name}/{vcpu.label()}: runmask pCPU {pcpu} is outside 0..{host.pcpus - 1}.",
                                file=file,
                                line=line,
                                vm=vm.name,
                                fix="Use a pCPU number that exists on the host.",
                                related=related,
                            )
                        )
    return findings


_SCHED_POLICIES = {"r", "f", "o", "s"}


def _sched_validate_args(args: list[str] | tuple[str, ...]) -> tuple[bool, int | None, str | None]:
    """Validate a QNX sched option payload.

    Returns ``(valid, priority, error)``. The parser in model.py is tolerant;
    this validation is deliberately strict about suffixes and bounds.
    """
    raw = " ".join(arg for arg in args if arg is not None).strip()
    if not raw:
        return False, None, "missing scheduling priority; expected 1..255"

    tokens = [
        token.strip()
        for arg in args
        for token in str(arg).split(",")
        if token.strip()
    ]
    if not tokens:
        return False, None, "missing scheduling priority; expected 1..255"

    numbers: list[int] = []
    policies: list[str] = []
    for token in tokens:
        if re.fullmatch(r"[A-Za-z]+", token):
            if len(token) == 1 and token.lower() in _SCHED_POLICIES:
                policies.append(token.lower())
                continue
            return (
                False,
                None,
                f"invalid scheduling policy suffix {token!r}; expected r, f, o, or s",
            )
        match = re.fullmatch(
            r"(0[xX][0-9a-fA-F]+|0[dD][0-9]+|[0-9]+)([A-Za-z]*)", token
        )
        if not match:
            return False, None, f"invalid scheduling value {token!r} in {raw!r}"
        number_text, suffix = match.groups()
        try:
            if number_text.lower().startswith("0x"):
                value = int(number_text, 16)
            elif number_text.lower().startswith("0d"):
                value = int(number_text[2:], 10)
            else:
                value = int(number_text, 10)
        except ValueError:
            return False, None, f"invalid scheduling value {token!r} in {raw!r}"
        if suffix:
            if len(suffix) != 1 or suffix.lower() not in _SCHED_POLICIES:
                return (
                    False,
                    None,
                    f"invalid scheduling policy suffix {suffix!r} in {raw!r}; "
                    "expected r, f, o, or s",
                )
            policies.append(suffix.lower())
        numbers.append(value)

    if len(policies) > 1:
        return False, None, f"duplicate or conflicting scheduling policy in {raw!r}"
    policy = policies[0] if policies else None

    if len(numbers) == 1:
        priority = numbers[0]
        if not 1 <= priority <= 255:
            return (
                False,
                priority,
                f"invalid scheduling priority {raw!r}; expected 1..255",
            )
        return True, priority, None

    if len(numbers) == 5:
        priority, low_priority, max_repl, period, budget = numbers
        if policy not in (None, "s"):
            return (
                False,
                priority,
                f"sporadic scheduling parameters in {raw!r} require the 's' policy",
            )
        if not 1 <= priority <= 255:
            return (
                False,
                priority,
                f"invalid sporadic scheduling priority {raw!r}; expected 1..255",
            )
        if not 1 <= low_priority <= 255:
            return (
                False,
                priority,
                f"invalid sporadic low priority in {raw!r}; expected 1..255",
            )
        if max_repl < 1 or period < 1 or budget < 1:
            return (
                False,
                priority,
                f"invalid sporadic scheduling parameters {raw!r}; "
                "max_replenishments, replenishment period, and initial budget must be >= 1",
            )
        return True, priority, None

    if len(numbers) == 0:
        return False, None, f"invalid scheduling specification {raw!r}: missing priority"
    if len(numbers) < 5:
        return (
            False,
            None,
            f"invalid scheduling specification {raw!r}; expected '<priority>[r|f|o]' "
            "or sporadic '<priority>,<low>,<max_repl>,<period>,<budget> [s]'",
        )
    return (
        False,
        None,
        f"invalid scheduling specification {raw!r}: too many numeric fields",
    )


def _pass_sched_entries(vm: VM, passthrough: object) -> list[tuple[list[str], object | None, int | None]]:
    entries: list[tuple[list[str], object | None, int | None]] = []
    seen: set[tuple[str, str, int | None]] = set()

    def add(args: list[str], file: object | None, line: int | None) -> None:
        key = (" ".join(args).strip(), str(file), line)
        if key in seen:
            return
        seen.add(key)
        entries.append((args, file, line))

    for directive in getattr(passthrough, "directives", []) or []:
        if getattr(directive, "option", None) == "sched":
            add(list(getattr(directive, "args", []) or []), getattr(directive, "file", None), getattr(directive, "line", None))

    parent = _pass_parent_directive(vm, passthrough)
    if parent is not None:
        for option, value in _parent_pass_options(parent):
            if option == "sched":
                add([value] if value is not None else [], getattr(parent, "file", None), getattr(parent, "line", None))

    return entries


def rule_sched_priority(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        for vcpu in vm.vcpus:
            sched_directives = [
                d
                for d in (getattr(vcpu, "directives", []) or [])
                if getattr(d, "option", None) == "sched"
            ]
            checked = False
            for directive in sched_directives:
                checked = True
                args = list(getattr(directive, "args", []) or [])
                valid, _, error = _sched_validate_args(args)
                if valid:
                    continue
                findings.append(
                    _make_finding(
                        "QVM006",
                        "error",
                        f"{vm.name}/{vcpu.label()}: {error}.",
                        file=getattr(directive, "file", None) or _vcpu_file(vm, vcpu),
                        line=getattr(directive, "line", None) if getattr(directive, "line", None) is not None else _vcpu_line(vm, vcpu),
                        vm=vm.name,
                        fix="Use a QNX thread priority between 1 and 255 with an optional r/f/o/s policy.",
                        related=_vcpu_refs(vm, vcpu),
                    )
                )
            if not checked:
                sched_raw = getattr(vcpu, "sched_raw", None)
                if sched_raw is not None:
                    args = str(sched_raw).split() if str(sched_raw).strip() else []
                    valid, _, error = _sched_validate_args(args)
                    if not valid:
                        findings.append(
                            _make_finding(
                                "QVM006",
                                "error",
                                f"{vm.name}/{vcpu.label()}: {error}.",
                                file=_vcpu_file(vm, vcpu),
                                line=_vcpu_line(vm, vcpu),
                                vm=vm.name,
                                fix="Use a QNX thread priority between 1 and 255 with an optional r/f/o/s policy.",
                                related=_vcpu_refs(vm, vcpu),
                            )
                        )
            # Fallback for a model that exposes sched_error/parse fields instead
            # of preserving raw sched directives.
            sched_error = getattr(vcpu, "sched_error", None)
            if sched_error and not any(
                finding.vm == vm.name and "scheduling" in finding.message
                for finding in findings
            ):
                findings.append(
                    _make_finding(
                        "QVM006",
                        "error",
                        f"{vm.name}/{vcpu.label()}: {sched_error}.",
                        file=_vcpu_file(vm, vcpu),
                        line=_vcpu_line(vm, vcpu),
                        vm=vm.name,
                        fix="Use a QNX thread priority between 1 and 255 with an optional r/f/o/s policy.",
                        related=_vcpu_refs(vm, vcpu),
                    )
                )

        for passthrough in vm.passthrough:
            for args, file, line in _pass_sched_entries(vm, passthrough):
                valid, _, error = _sched_validate_args(args)
                if valid:
                    continue
                findings.append(
                    _make_finding(
                        "QVM006",
                        "error",
                        f"{vm.name}: pass-through {error}.",
                        file=file or getattr(passthrough, "source", None),
                        line=line if line is not None else getattr(passthrough, "line", None),
                        vm=vm.name,
                        fix="Set the pass-through sched priority to an integer between 1 and 255.",
                        related=_pass_refs(passthrough),
                    )
                )
    return findings


def rule_memory_overlap(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        regions = [
            region
            for region in vm.memory
            if region.kind in {"ram", "rom", "reserve"} and region.resolved_start is not None
        ]
        regions.sort(key=lambda region: (region.resolved_start or 0, region.length))
        for index, current in enumerate(regions):
            if current.resolved_start is None:
                continue
            current_start = current.resolved_start
            current_end = current_start + max(current.length, 1)
            for previous in regions[:index]:
                if previous.resolved_start is None:
                    continue
                previous_start = previous.resolved_start
                previous_end = previous_start + max(previous.length, 1)
                if _ranges_overlap(previous_start, previous_end, current_start, current_end):
                    findings.append(
                        _make_finding(
                            "QVM007",
                            "error",
                            f"{vm.name}: {current.kind} {current.range_label()} overlaps "
                            f"{previous.kind} {previous.range_label()}.",
                            file=current.source,
                            line=current.line,
                            vm=vm.name,
                            fix="Move one of the regions so the guest-physical ranges do not overlap.",
                            related=[
                                (current.source, current.line),
                                (previous.source, previous.line),
                            ],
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
        related: list[tuple[object | None, int | None]] = []
        for vm in system.vms:
            for directive in vm.directives:
                if directive.option == "ram":
                    related.append((directive.file, directive.line))
        return [
            Finding(
                "QVM008",
                "error",
                f"Guest RAM totals {format_bytes(total)}, but the host budget is "
                f"{format_bytes(budget)}{reserve_note}. qvm cannot allocate the guests.",
                fix="Reduce guest RAM or increase host memory.",
                related_locations=tuple((str(f), int(l)) for f, l in related if f and l is not None),
            )
        ]
    return []


# ---------------------------------------------------------------------------
# Pass-through normalization and QVM009/QVM010
# ---------------------------------------------------------------------------


@dataclass
class _NormPassLoc:
    kind: str
    raw: str
    guest_start: int | None = None
    length: int | None = None
    host_start: int | None = None
    guest_bdf: tuple[int, int, int, int] | None = None
    host_bdf: tuple[int, int, int, int] | None = None
    source: object | None = None
    line: int | None = None
    parse_error: str | None = None
    original: object | None = None


@dataclass
class _NormPassIntr:
    raw: str
    guest: str | None = None
    controller: str | None = None
    host_vector: int | None = None
    source: object | None = None
    line: int | None = None
    parse_error: str | None = None
    original: object | None = None


def _coerce_bdf(value: object | None) -> tuple[int, int, int, int] | None:
    if value is None:
        return None
    if isinstance(value, (tuple, list)) and len(value) == 4:
        try:
            domain, bus, dev, fn = (int(part) for part in value)
        except (TypeError, ValueError):
            return None
        if 0 <= domain <= 0xFFFF and 0 <= bus <= 0xFF and 0 <= dev <= 0x1F and 0 <= fn <= 0x7:
            return (domain, bus, dev, fn)
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.lower().startswith("pci:"):
        text = text[4:].strip()
    text = text.split(",", 1)[0].strip()
    if not text:
        return None
    parts = text.split(":")
    try:
        if len(parts) == 3:
            domain_text, bus_text, devfn_text = parts
        elif len(parts) == 2:
            domain_text, bus_text, devfn_text = "0", parts[0], parts[1]
        elif len(parts) == 1:
            domain_text, bus_text, devfn_text = "0", "0", parts[0]
        else:
            return None
        if "." not in devfn_text:
            return None
        dev_text, fn_text = devfn_text.split(".", 1)
        domain = int(domain_text, 16)
        bus = int(bus_text, 16)
        dev = int(dev_text, 16)
        fn = int(fn_text, 16)
    except ValueError:
        return None
    if not (0 <= domain <= 0xFFFF and 0 <= bus <= 0xFF and 0 <= dev <= 0x1F and 0 <= fn <= 0x7):
        return None
    return (domain, bus, dev, fn)


def _bdf_label(bdf: tuple[int, int, int, int]) -> str:
    domain, bus, dev, fn = bdf
    return f"{domain:04x}:{bus:02x}:{dev:02x}.{fn:x}"


def _raw_pass_loc_entries(
    passthrough: object, vm: VM | None = None
) -> list[tuple[str, object | None, int | None, str | None, object | None]]:
    entries: list[tuple[str, object | None, int | None, str | None, object | None]] = []
    seen: set[tuple[str, str, int | None, str]] = set()
    raw_strings: set[str] = set()

    def add(
        raw: object | None,
        source: object | None,
        line: int | None,
        forced_kind: str | None = None,
        fallback: object | None = None,
    ) -> None:
        raw_text = str(raw).strip() if raw is not None else ""
        key = (raw_text, str(source), line, forced_kind or "")
        if key in seen:
            return
        seen.add(key)
        raw_strings.add(raw_text)
        entries.append((raw_text, source, line, forced_kind, fallback))

    for directive in getattr(passthrough, "directives", []) or []:
        option = getattr(directive, "option", None)
        if option == "loc":
            add(
                " ".join(getattr(directive, "args", []) or []),
                getattr(directive, "file", None),
                getattr(directive, "line", None),
            )
        elif option == "devid":
            add(
                " ".join(getattr(directive, "args", []) or []),
                getattr(directive, "file", None),
                getattr(directive, "line", None),
                forced_kind="devid",
            )

    parent = _pass_parent_directive(vm, passthrough)
    if parent is not None:
        for option, value in _parent_pass_options(parent):
            if option == "loc":
                add(
                    value if value is not None else "",
                    getattr(parent, "file", None),
                    getattr(parent, "line", None),
                )
            elif option == "devid":
                add(
                    value if value is not None else "",
                    getattr(parent, "file", None),
                    getattr(parent, "line", None),
                    forced_kind="devid",
                )
            elif option == "spec":
                if value and value.startswith(("mem:", "io:", "pci:", "devid:")):
                    add(
                        value,
                        getattr(parent, "file", None),
                        getattr(parent, "line", None),
                    )

    model_locs: list[object] = []
    for loc in getattr(passthrough, "locations", []) or []:
        if loc is not None:
            model_locs.append(loc)
    loc_attr = getattr(passthrough, "loc", None)
    if loc_attr is not None and all(loc_attr is not existing for existing in model_locs):
        model_locs.append(loc_attr)

    model_by_raw: dict[str, object] = {}
    for loc in model_locs:
        raw = getattr(loc, "raw", None)
        if raw is None:
            continue
        raw_text = str(raw).strip()
        if not raw_text:
            continue
        model_by_raw.setdefault(raw_text, loc)
        if raw_text not in raw_strings:
            source = getattr(loc, "source", None) or getattr(passthrough, "source", None)
            line = getattr(loc, "line", None)
            if line is None:
                line = getattr(passthrough, "line", None)
            add(raw_text, source, line, fallback=loc)

    spec = getattr(passthrough, "spec", None)
    if spec and not entries and str(spec).startswith(("mem:", "io:", "pci:", "devid:")):
        add(
            spec,
            getattr(passthrough, "source", None),
            getattr(passthrough, "line", None),
        )

    devid_value = getattr(passthrough, "devid", None)
    if devid_value:
        devid_text = str(devid_value).strip()
        has_model_devid = any(getattr(loc, "kind", None) == "devid" for loc in model_locs)
        if devid_text and devid_text not in raw_strings and not has_model_devid:
            add(
                devid_text,
                getattr(passthrough, "source", None),
                getattr(passthrough, "line", None),
                forced_kind="devid",
            )

    # Attach normalized model PassLoc objects as fallbacks when we have the
    # same raw token from a directive.
    result: list[tuple[str, object | None, int | None, str | None, object | None]] = []
    for raw_text, source, line, forced_kind, fallback in entries:
        if fallback is None and raw_text in model_by_raw:
            fallback = model_by_raw[raw_text]
        result.append((raw_text, source, line, forced_kind, fallback))
    return result


def _parse_pass_loc_spec(
    raw: object | None,
    source: object | None,
    line: int | None,
    fallback: object | None = None,
    forced_kind: str | None = None,
) -> _NormPassLoc:
    raw_text = str(raw).strip() if raw is not None else ""
    if not raw_text:
        return _NormPassLoc(
            "unknown",
            raw_text,
            source=source,
            line=line,
            parse_error=f"invalid pass loc value {raw_text!r}: missing value",
            original=fallback,
        )

    guest_part, sep, host_part = raw_text.partition("=")
    guest_part = guest_part.strip()
    host_text = host_part.strip() if sep else ""
    guest_lower = guest_part.lower()
    hint = forced_kind or (getattr(fallback, "kind", None) if fallback is not None else None)

    if hint == "devid" or guest_lower.startswith("devid:"):
        kind = "devid"
    elif guest_lower.startswith("pci:"):
        kind = "pci"
    elif guest_lower.startswith("io:"):
        kind = "io"
    elif guest_lower.startswith("mem:"):
        kind = "mem"
    elif hint in {"io", "pci", "devid", "mem"}:
        kind = hint
    else:
        kind = "mem"

    error: str | None = None

    if kind == "pci":
        guest_token = guest_part.split(",", 1)[0].strip()
        guest_bdf = _coerce_bdf(guest_token)
        if guest_bdf is None:
            error = f"invalid pass loc value {raw_text!r}: invalid guest PCI BDF {guest_token!r}"
        host_bdf: tuple[int, int, int, int] | None = None
        if host_text:
            host_token = host_text.split(",", 1)[0].strip()
            host_bdf = _coerce_bdf(host_token)
            if host_bdf is None and error is None:
                error = f"invalid pass loc value {raw_text!r}: invalid host PCI BDF {host_token!r}"
        if host_bdf is None:
            host_bdf = guest_bdf
        if fallback is not None:
            if guest_bdf is None:
                guest_bdf = (
                    _coerce_bdf(getattr(fallback, "guest_bdf_key", None))
                    or _coerce_bdf(getattr(fallback, "guest_bdf", None))
                )
            if host_bdf is None:
                host_bdf = (
                    _coerce_bdf(getattr(fallback, "host_bdf_key", None))
                    or _coerce_bdf(getattr(fallback, "pci_bdf_key", None))
                    or _coerce_bdf(getattr(fallback, "host_bdf", None))
                    or guest_bdf
                )
        return _NormPassLoc(
            "pci",
            raw_text,
            guest_bdf=guest_bdf,
            host_bdf=host_bdf or guest_bdf,
            source=source,
            line=line,
            parse_error=error,
            original=fallback,
        )

    if kind == "devid":
        body = guest_part
        if body.lower().startswith("devid:"):
            body = body[6:].strip()
        parts = [part.strip() for part in body.split(",")] if body else []
        guest_start: int | None = None
        length: int | None = None
        if not body:
            error = f"invalid pass loc value {raw_text!r}: missing Device ID range"
        else:
            try:
                guest_start = parse_address(parts[0])
            except (ValueError, TypeError):
                error = f"invalid pass loc value {raw_text!r}: invalid guest Device ID {parts[0]!r}"
            if len(parts) >= 2 and parts[1]:
                try:
                    length = parse_length(parts[1])
                except (ValueError, TypeError):
                    error = error or (
                        f"invalid pass loc value {raw_text!r}: invalid Device ID length {parts[1]!r}"
                    )
            else:
                # A single Device ID with no length identifies one device.
                length = 1
            if length is not None and length < 0:
                error = error or f"invalid pass loc value {raw_text!r}: negative length"
        host_start: int | None = None
        if host_text:
            host_token = host_text.strip().split(",", 1)[0].strip()
            if host_token.lower().startswith("devid:"):
                host_token = host_token[6:].strip()
            if host_token:
                try:
                    host_start = parse_address(host_token)
                except (ValueError, TypeError):
                    error = error or (
                        f"invalid pass loc value {raw_text!r}: invalid host Device ID {host_token!r}"
                    )
            else:
                error = error or f"invalid pass loc value {raw_text!r}: missing host Device ID"
        if fallback is not None:
            if guest_start is None:
                guest_start = getattr(fallback, "guest_start", None)
            if length is None:
                length = getattr(fallback, "length", None)
            if host_start is None:
                host_start = getattr(fallback, "host_start", None)
            if length is None:
                length = 1
        return _NormPassLoc(
            "devid",
            raw_text,
            guest_start=guest_start,
            length=length,
            host_start=host_start,
            source=source,
            line=line,
            parse_error=error,
            original=fallback,
        )

    body = guest_part
    if kind == "io" and body.lower().startswith("io:"):
        body = body[3:].strip()
    elif kind == "mem" and body.lower().startswith("mem:"):
        body = body[4:].strip()
    elif body.lower().startswith("mem:"):
        kind = "mem"
        body = body[4:].strip()
    elif body.lower().startswith("io:"):
        kind = "io"
        body = body[3:].strip()

    parts = [part.strip() for part in body.split(",")] if body else []
    guest_start = None
    length = None
    if not body:
        error = f"invalid pass loc value {raw_text!r}: missing guest address"
    else:
        try:
            guest_start = parse_address(parts[0])
        except (ValueError, TypeError):
            error = f"invalid pass loc value {raw_text!r}: invalid guest address {parts[0]!r}"
        if len(parts) >= 2 and parts[1]:
            try:
                length = parse_length(parts[1])
            except (ValueError, TypeError):
                error = error or (
                    f"invalid pass loc value {raw_text!r}: invalid length {parts[1]!r}"
                )
        elif kind == "io":
            length = 1
        elif kind == "mem":
            error = error or f"invalid pass loc value {raw_text!r}: missing length"
        if length is not None and length < 0:
            error = error or f"invalid pass loc value {raw_text!r}: negative length"

    host_start = None
    if host_text:
        host_token = host_text.strip()
        if host_token.lower().startswith("mem:"):
            host_token = host_token[4:].strip()
        elif host_token.lower().startswith("io:"):
            host_token = host_token[3:].strip()
        host_token = host_token.split(",", 1)[0].strip()
        if host_token:
            try:
                host_start = parse_address(host_token)
            except (ValueError, TypeError):
                error = error or (
                    f"invalid pass loc value {raw_text!r}: invalid host address {host_token!r}"
                )
        else:
            error = error or f"invalid pass loc value {raw_text!r}: missing host address"
    if fallback is not None:
        if guest_start is None:
            guest_start = getattr(fallback, "guest_start", None)
        if length is None:
            length = getattr(fallback, "length", None)
        if host_start is None:
            host_start = getattr(fallback, "host_start", None)
    return _NormPassLoc(
        kind,
        raw_text,
        guest_start=guest_start,
        length=length,
        host_start=host_start,
        source=source,
        line=line,
        parse_error=error,
        original=fallback,
    )


def _normalized_pass_locations(passthrough: object, vm: VM | None = None) -> list[_NormPassLoc]:
    locations: list[_NormPassLoc] = []
    for raw, source, line, forced_kind, fallback in _raw_pass_loc_entries(passthrough, vm):
        locations.append(
            _parse_pass_loc_spec(
                raw, source, line, fallback=fallback, forced_kind=forced_kind
            )
        )
    return locations


def _parse_pass_intr_spec(
    raw: object | None, source: object | None, line: int | None
) -> _NormPassIntr:
    raw_text = str(raw).strip() if raw is not None else ""
    if not raw_text:
        return _NormPassIntr(
            raw_text,
            source=source,
            line=line,
            parse_error=f"invalid pass intr value {raw_text!r}: missing value",
        )
    guest_part, sep, host_part = raw_text.partition("=")
    guest_clean = guest_part.strip().split(",", 1)[0].strip()
    error: str | None = None
    if not guest_clean:
        error = f"invalid pass intr value {raw_text!r}: missing guest interrupt"
    controller = None
    if guest_clean and ":" in guest_clean:
        prefix = guest_clean.split(":", 1)[0].strip()
        if prefix:
            controller = prefix
    host_vector: int | None = None
    if sep:
        host_text = host_part.strip()
        if not host_text:
            error = error or f"invalid pass intr value {raw_text!r}: missing host vector after '='"
        else:
            host_token = host_text.split(",", 1)[0].strip()
            try:
                host_vector = parse_int(host_token)
            except (ValueError, TypeError):
                error = error or (
                    f"invalid pass intr value {raw_text!r}: invalid host vector {host_token!r}"
                )
    return _NormPassIntr(
        raw_text,
        guest=guest_clean or None,
        controller=controller,
        host_vector=host_vector,
        source=source,
        line=line,
        parse_error=error,
    )


def _raw_pass_intr_entries(
    passthrough: object, vm: VM | None = None
) -> list[tuple[str, object | None, int | None]]:
    entries: list[tuple[str, object | None, int | None]] = []
    seen: set[tuple[str, str, int | None]] = set()

    def add(raw: object | None, source: object | None, line: int | None) -> None:
        raw_text = str(raw).strip() if raw is not None else ""
        key = (raw_text, str(source), line)
        if key in seen:
            return
        seen.add(key)
        entries.append((raw_text, source, line))

    for directive in getattr(passthrough, "directives", []) or []:
        if getattr(directive, "option", None) == "intr":
            add(
                " ".join(getattr(directive, "args", []) or []),
                getattr(directive, "file", None),
                getattr(directive, "line", None),
            )

    parent = _pass_parent_directive(vm, passthrough)
    if parent is not None:
        for option, value in _parent_pass_options(parent):
            if option == "intr":
                add(
                    value if value is not None else "",
                    getattr(parent, "file", None),
                    getattr(parent, "line", None),
                )
    return entries


def _normalized_pass_intrs(passthrough: object, vm: VM | None = None) -> list[_NormPassIntr]:
    entries = _raw_pass_intr_entries(passthrough, vm)
    result: list[_NormPassIntr] = []
    if entries:
        for raw, source, line in entries:
            intr = _parse_pass_intr_spec(raw, source, line)
            # Backfill from the model's parsed list only when the raw form did
            # not contain an explicit "=host" token, and only for the matching
            # guest interrupt. Never clear a parse error on malformed host text.
            if intr.parse_error and "=" not in intr.raw:
                for guest, host_vector in getattr(passthrough, "intrs", []) or []:
                    if (
                        host_vector is not None
                        and intr.host_vector is None
                        and guest == intr.guest
                    ):
                        intr.host_vector = host_vector
                        break
            result.append(intr)
        return result

    fallback_entries: list[tuple[str | None, int | None, object | None]] = []
    for guest, host_vector in getattr(passthrough, "intrs", []) or []:
        fallback_entries.append((guest, host_vector, None))
    if not fallback_entries:
        intr_attr = getattr(passthrough, "intr", None)
        host_vector_attr = getattr(passthrough, "host_vector", None)
        if intr_attr is not None or host_vector_attr is not None:
            fallback_entries.append((intr_attr, host_vector_attr, None))
    for guest, host_vector, _ in fallback_entries:
        guest_clean = str(guest).strip() if guest is not None else ""
        raw_text = guest_clean + (f"={host_vector}" if host_vector is not None else "")
        controller = None
        if guest_clean and ":" in guest_clean:
            prefix = guest_clean.split(":", 1)[0].strip()
            controller = prefix or None
        result.append(
            _NormPassIntr(
                raw_text,
                guest=guest_clean or None,
                controller=controller,
                host_vector=host_vector,
                source=getattr(passthrough, "source", None),
                line=getattr(passthrough, "line", None),
            )
        )
    return result


def _norm_loc_host_range(loc: _NormPassLoc) -> tuple[int, int] | None:
    if loc.kind not in {"mem", "io"}:
        return None
    if loc.parse_error is not None:
        return None
    start = loc.host_start if loc.host_start is not None else loc.guest_start
    if start is None or loc.length is None:
        return None
    return start, start + max(loc.length, 1)


def _pass_label(passthrough: object, kind: str = "loc", item: object | None = None) -> str:
    if kind == "intr":
        if isinstance(item, _NormPassIntr):
            if item.guest:
                suffix = f"={item.host_vector}" if item.host_vector is not None else ""
                return f"pass intr {item.guest}{suffix}"
        if item is not None and getattr(item, "raw", None):
            return f"pass intr {getattr(item, 'raw')}"
        if getattr(passthrough, "intrs", None):
            parts = []
            for guest, host_vector in passthrough.intrs:
                if guest is None:
                    continue
                parts.append(
                    f"intr {guest}" + (f"={host_vector}" if host_vector is not None else "")
                )
            if parts:
                return "pass " + ", ".join(parts)
        if getattr(passthrough, "intr", None):
            suffix = f"={passthrough.host_vector}" if passthrough.host_vector is not None else ""
            return f"pass intr {passthrough.intr}{suffix}"
        return "pass"

    if isinstance(item, _NormPassLoc):
        return f"pass loc {item.raw}"
    if item is not None and getattr(item, "raw", None):
        return f"pass loc {getattr(item, 'raw')}"
    locations = getattr(passthrough, "locations", None) or []
    if locations:
        raw = getattr(locations[-1], "raw", None)
        if raw is not None:
            return f"pass loc {raw}"
    if getattr(passthrough, "loc", None) is not None:
        return f"pass loc {passthrough.loc.raw}"
    if getattr(passthrough, "intr", None):
        return f"pass intr {passthrough.intr}"
    return "pass"


def _duplicate_resource_findings(
    resource: str,
    owners: list[tuple[VM, object, object | None]],
    findings: list[Finding],
    kind: str = "loc",
) -> None:
    by_vm: dict[str, list[tuple[object, object | None]]] = defaultdict(list)
    for vm, passthrough, item in owners:
        by_vm[vm.name].append((passthrough, item))

    related = [
        ref
        for vm, passthrough, item in owners
        for ref in _pass_refs(passthrough)
    ]
    for vm, passthrough, item in owners:
        if isinstance(item, _NormPassLoc) and item.source and item.line is not None:
            related.append((item.source, item.line))
        if isinstance(item, _NormPassIntr) and item.source and item.line is not None:
            related.append((item.source, item.line))

    if len(by_vm) > 1:
        description = ", ".join(
            f"{vm_name} ({', '.join(_pass_label(item_pass, kind, item) for item_pass, item in items)})"
            for vm_name, items in sorted(by_vm.items())
        )
        first_vm, first, _ = owners[0]
        findings.append(
            _make_finding(
                "QVM009",
                "critical",
                f"{resource} is passed through to multiple VMs: {description}. "
                "A physical resource must not be controlled by two guests at once.",
                file=getattr(first, "source", None),
                line=getattr(first, "line", None),
                vm=", ".join(sorted(by_vm)),
                fix="Give the resource to one VM, or resolve the ownership conflict in the host design.",
                related=related,
            )
        )
    elif len(owners) > 1:
        first_vm, first, _ = owners[0]
        findings.append(
            _make_finding(
                "QVM010",
                "warning",
                f"{resource} is passed through more than once inside {owners[0][0].name}.",
                file=getattr(first, "source", None),
                line=getattr(first, "line", None),
                vm=owners[0][0].name,
                fix="Use a separate resource for each pass-through device.",
                related=related,
            )
        )


def rule_pass_through_conflicts(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    ranges: dict[str, list[tuple[VM, object, _NormPassLoc, int, int]]] = defaultdict(list)
    pci: dict[tuple[int, int, int, int], list[tuple[VM, object, _NormPassLoc]]] = defaultdict(list)
    interrupts: dict[int, list[tuple[VM, object, _NormPassIntr]]] = defaultdict(list)
    devid_ranges: list[tuple[VM, object, _NormPassLoc, int, int]] = []

    for vm in system.vms:
        for passthrough in vm.passthrough:
            for loc in _normalized_pass_locations(passthrough, vm):
                if loc.parse_error is not None:
                    continue
                if loc.kind in {"mem", "io"}:
                    host_range = _norm_loc_host_range(loc)
                    if host_range is not None:
                        ranges[loc.kind].append(
                            (vm, passthrough, loc, host_range[0], host_range[1])
                        )
                elif loc.kind == "pci":
                    bdf = loc.host_bdf or loc.guest_bdf
                    if bdf is not None:
                        pci[bdf].append((vm, passthrough, loc))
                elif loc.kind == "devid":
                    start = loc.host_start if loc.host_start is not None else loc.guest_start
                    if start is not None and loc.length is not None:
                        devid_ranges.append(
                            (vm, passthrough, loc, start, start + max(loc.length, 1))
                        )
            for intr in _normalized_pass_intrs(passthrough, vm):
                if intr.parse_error is not None:
                    continue
                if intr.host_vector is not None:
                    # Guest interrupt numbers are per-VM namespaces. Only an
                    # explicitly pinned host vector can collide across guests.
                    interrupts[intr.host_vector].append((vm, passthrough, intr))

    for kind, items in sorted(ranges.items()):
        range_label = "Host physical range" if kind == "mem" else "Host I/O port range"
        resource = "host physical memory" if kind == "mem" else "host I/O ports"
        for index, (vm_a, pass_a, loc_a, start_a, end_a) in enumerate(items):
            for vm_b, pass_b, loc_b, start_b, end_b in items[index + 1 :]:
                if not (start_a < end_b and start_b < end_a):
                    continue
                related = (
                    _pass_refs(pass_a)
                    + _pass_refs(pass_b)
                    + [(loc_a.source, loc_a.line), (loc_b.source, loc_b.line)]
                )
                if vm_a is vm_b:
                    findings.append(
                        _make_finding(
                            "QVM010",
                            "warning",
                            f"{range_label} {start_a:#x}-{end_a - 1:#x} is passed through "
                            f"more than once inside {vm_a.name}.",
                            file=getattr(pass_b, "source", None),
                            line=getattr(pass_b, "line", None),
                            vm=vm_a.name,
                            fix="Remove the duplicate pass-through region or split it intentionally.",
                            related=related,
                        )
                    )
                    continue
                findings.append(
                    _make_finding(
                        "QVM009",
                        "critical",
                        f"{range_label} {start_a:#x}-{end_a - 1:#x} is passed through to "
                        f"{vm_a.name} and {vm_b.name}. Two guests must not control the same "
                        f"{resource}.",
                        file=getattr(pass_b, "source", None),
                        line=getattr(pass_b, "line", None),
                        vm=f"{vm_a.name}, {vm_b.name}",
                        fix=f"Give each VM a distinct {resource} range, or pass it to only one VM.",
                        related=related,
                    )
                )

    for bdf, owners in sorted(pci.items()):
        _duplicate_resource_findings(
            f"Host PCI function {_bdf_label(bdf)}", owners, findings
        )

    for vector, owners in sorted(interrupts.items()):
        _duplicate_resource_findings(
            f"Host interrupt vector {vector}", owners, findings, kind="intr"
        )

    for index, (vm_a, pass_a, loc_a, start_a, end_a) in enumerate(devid_ranges):
        for vm_b, pass_b, loc_b, start_b, end_b in devid_ranges[index + 1 :]:
            if not (start_a < end_b and start_b < end_a):
                continue
            resource = f"Host Device ID range {start_a:#x}-{end_a - 1:#x}"
            related = (
                _pass_refs(pass_a)
                + _pass_refs(pass_b)
                + [(loc_a.source, loc_a.line), (loc_b.source, loc_b.line)]
            )
            if vm_a is vm_b:
                findings.append(
                    _make_finding(
                        "QVM010",
                        "warning",
                        f"{resource} is passed through more than once inside {vm_a.name}.",
                        file=getattr(pass_b, "source", None),
                        line=getattr(pass_b, "line", None),
                        vm=vm_a.name,
                        fix="Remove the duplicate Device ID range.",
                        related=related,
                    )
                )
            else:
                findings.append(
                    _make_finding(
                        "QVM009",
                        "critical",
                        f"{resource} is passed through to {vm_a.name} and {vm_b.name}. "
                        "Two guests must not control the same host Device ID range.",
                        file=getattr(pass_b, "source", None),
                        line=getattr(pass_b, "line", None),
                        vm=f"{vm_a.name}, {vm_b.name}",
                        fix="Give each VM a distinct host Device ID range.",
                        related=related,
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

        related = [ref for _, vdev, _ in owners for ref in _vdev_refs(vdev)]
        if len(by_vm) > 1:
            if all(read_only for _, _, read_only in owners):
                continue
            description = ", ".join(
                f"{vm_name} ({', '.join(labels)})" for vm_name, labels in sorted(by_vm.items())
            )
            writable = [owner for owner in owners if not owner[2]]
            first_vm, first_vdev, _ = writable[0] if writable else owners[0]
            findings.append(
                _make_finding(
                    "QVM028",
                    "warning",
                    f"Emulated vdevs in multiple VMs use the same host backing file {path!r}: "
                    f"{description}. Concurrent writes can corrupt the file unless it is read-only.",
                    file=first_vdev.source,
                    line=first_vdev.line,
                    vm=", ".join(sorted(by_vm)),
                    fix=f"Give each VM a separate backing file, or use '<{path}' for read-only.",
                    related=related,
                )
            )
        elif len(owners) > 1:
            first_vm, first_vdev, _ = owners[0]
            findings.append(
                _make_finding(
                    "QVM010",
                    "warning",
                    f"Host backing file {path!r} is used more than once inside {next(iter(by_vm))}.",
                    file=first_vdev.source,
                    line=first_vdev.line,
                    vm=next(iter(by_vm)),
                    fix="Use a separate backing file for each vdev.",
                    related=related,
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


def _is_x86_io_port_vdev(system: HypervisorSystem, vdev: VDev, start: int) -> bool:
    if system.host.arch not in {"x86_64", None}:
        return False
    raw = str(getattr(vdev, "loc_raw", "") or "").strip().lower()
    if raw.startswith("mem:"):
        return False
    if getattr(vdev, "loc_kind", None) == "io" or raw.startswith("io:"):
        return True
    return vdev.type in X86_IO_PORT_VDEVS and 0 <= start < 0x10000


def rule_guest_memory_conflicts(system: HypervisorSystem) -> list[Finding]:
    """QVM029: guest RAM/ROM must not overlap MMIO devices or the x86 LAPIC."""
    findings: list[Finding] = []
    for vm in system.vms:
        memory = [
            region
            for region in vm.memory
            if region.kind in {"ram", "rom"} and region.resolved_start is not None
        ]

        vdev_entries: list[tuple[VDev, int, int]] = []
        for vdev in vm.vdevs:
            if vdev.loc is None:
                continue
            start, length = vdev.loc
            if _is_x86_io_port_vdev(system, vdev, start):
                continue
            end = start + max(length, 1)
            vdev_entries.append((vdev, start, end))
            for region in memory:
                if region.resolved_start is None:
                    continue
                if _ranges_overlap(start, end, region.resolved_start, region.end):
                    findings.append(
                        _make_finding(
                            "QVM029",
                            "error",
                            f"{vm.name}: vdev {vdev.display_name} loc {_loc_label(vdev.loc)} overlaps "
                            f"guest {region.kind} {region.range_label()}.",
                            file=vdev.source,
                            line=vdev.line,
                            vm=vm.name,
                            fix="Move the vdev loc outside guest RAM/ROM, or move the RAM region.",
                            related=_vdev_refs(vdev)
                            + [(region.source, region.line)],
                        )
                    )

        pass_entries: list[tuple[object, _NormPassLoc, int, int]] = []
        for passthrough in vm.passthrough:
            for loc in _normalized_pass_locations(passthrough, vm):
                if (
                    loc.parse_error is not None
                    or loc.kind != "mem"
                    or loc.guest_start is None
                    or loc.length is None
                ):
                    continue
                start = loc.guest_start
                end = start + max(loc.length, 1)
                pass_entries.append((passthrough, loc, start, end))
                for region in memory:
                    if region.resolved_start is None:
                        continue
                    if _ranges_overlap(start, end, region.resolved_start, region.end):
                        findings.append(
                            _make_finding(
                                "QVM029",
                                "error",
                                f"{vm.name}: pass loc {loc.raw} maps into guest {region.kind} "
                                f"{region.range_label()}.",
                                file=getattr(passthrough, "source", None),
                                line=getattr(passthrough, "line", None),
                                vm=vm.name,
                                fix="Pass a host range that does not overlap guest RAM/ROM.",
                                related=_pass_refs(passthrough)
                                + [(loc.source, loc.line), (region.source, region.line)],
                            )
                        )

        # vdev versus guest-mapped pass-through MMIO
        for vdev, v_start, v_end in vdev_entries:
            for passthrough, loc, p_start, p_end in pass_entries:
                if _ranges_overlap(v_start, v_end, p_start, p_end):
                    findings.append(
                        _make_finding(
                            "QVM029",
                            "error",
                            f"{vm.name}: vdev {vdev.display_name} loc "
                            f"{_loc_label(vdev.loc or (v_start, v_end - v_start))} overlaps "
                            f"pass loc {loc.raw} in guest MMIO space.",
                            file=vdev.source,
                            line=vdev.line,
                            vm=vm.name,
                            fix="Move the vdev or pass-through guest mapping so they do not overlap.",
                            related=_vdev_refs(vdev)
                            + _pass_refs(passthrough)
                            + [(loc.source, loc.line)],
                        )
                    )

        # pass-through versus pass-through guest-mapped MMIO
        for index, (pass_a, loc_a, a_start, a_end) in enumerate(pass_entries):
            for pass_b, loc_b, b_start, b_end in pass_entries[index + 1 :]:
                if _ranges_overlap(a_start, a_end, b_start, b_end):
                    findings.append(
                        _make_finding(
                            "QVM029",
                            "error",
                            f"{vm.name}: pass loc {loc_a.raw} overlaps pass loc {loc_b.raw} "
                            "in guest MMIO space.",
                            file=getattr(pass_b, "source", None),
                            line=getattr(pass_b, "line", None),
                            vm=vm.name,
                            fix="Give each pass-through guest mapping a distinct address range.",
                            related=_pass_refs(pass_a)
                            + _pass_refs(pass_b)
                            + [(loc_a.source, loc_a.line), (loc_b.source, loc_b.line)],
                        )
                    )

        if system.host.arch == "x86_64":
            for region in memory:
                if region.resolved_start is None:
                    continue
                if _ranges_overlap(
                    region.resolved_start, region.end, X86_LAPIC_START, X86_LAPIC_END
                ):
                    findings.append(
                        _make_finding(
                            "QVM029",
                            "error",
                            f"{vm.name}: guest {region.kind} {region.range_label()} overlaps the "
                            "x86 LAPIC page 0xfee00000-0xfee00fff.",
                            file=region.source,
                            line=region.line,
                            vm=vm.name,
                            fix="Use a split x86_64 memory map that leaves the LAPIC page free.",
                            related=[(region.source, region.line)],
                        )
                    )
    return findings


def rule_mmio_overlap(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        by_space: dict[str, list[tuple[VDev, int, int]]] = {"mem": [], "io": []}
        for vdev in vm.vdevs:
            if vdev.loc is None:
                continue
            space = "io" if getattr(vdev, "loc_kind", None) == "io" else "mem"
            by_space[space].append(
                (vdev, vdev.loc[0], vdev.loc[0] + max(vdev.loc[1], 1))
            )
        for space in ("mem", "io"):
            regions = sorted(by_space[space], key=lambda item: item[1])
            for index, (curr_vdev, curr_start, curr_end) in enumerate(regions):
                for prev_vdev, prev_start, prev_end in regions[:index]:
                    if not _ranges_overlap(prev_start, prev_end, curr_start, curr_end):
                        continue
                    findings.append(
                        _make_finding(
                            "QVM011",
                            "error",
                            f"{vm.name}: vdev {curr_vdev.display_name} loc {_loc_label(curr_vdev.loc)} overlaps "
                            f"{prev_vdev.display_name} loc {_loc_label(prev_vdev.loc)}.",
                            file=curr_vdev.source,
                            line=curr_vdev.line,
                            vm=vm.name,
                            fix="Move one vdev to a free MMIO address.",
                            related=_vdev_refs(curr_vdev) + _vdev_refs(prev_vdev),
                        )
                    )
    return findings


# ---------------------------------------------------------------------------
# Interrupt controller references (QVM012/QVM023)
# ---------------------------------------------------------------------------


def _controller_resolution(
    vm: VM, reference: str | None, self_vdev: VDev | None = None
) -> tuple[str, list[VDev]]:
    if not reference:
        return "none", []
    reference = reference.strip()
    if not reference:
        return "none", []
    if reference.lower() in {"apic", "gic"}:
        return "builtin", []

    controllers = [v for v in vm.vdevs if v.type in CONTROLLER_VDEV_TYPES]
    matches = [
        v for v in controllers if v.name == reference or v.type == reference
    ]
    if matches:
        if self_vdev is not None:
            if self_vdev.name == reference:
                return "self", [self_vdev]
            if self_vdev in matches and all(match is self_vdev for match in matches):
                return "self", [self_vdev]
        return "ok", matches

    non_controllers = [
        v for v in vm.vdevs if v.name == reference or v.type == reference
    ]
    if non_controllers:
        if self_vdev is not None and self_vdev in non_controllers and all(
            match is self_vdev for match in non_controllers
        ):
            return "self", [self_vdev]
        return "not_controller", non_controllers
    return "unknown", []


def rule_interrupt_reference(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        for vdev in vm.vdevs:
            controller = vdev.intr_controller
            if not controller or controller.lower() in {"apic", "gic"}:
                continue
            status, matches = _controller_resolution(vm, controller, self_vdev=vdev)
            if status == "self":
                findings.append(
                    _make_finding(
                        "QVM012",
                        "error",
                        f"{vm.name}: vdev {vdev.display_name} interrupt {vdev.intr!r} references "
                        "itself as an interrupt controller.",
                        file=vdev.source,
                        line=vdev.line,
                        vm=vm.name,
                        fix="Use apic/gic or a separate interrupt-controller vdev.",
                        related=_vdev_refs(vdev),
                    )
                )
            elif status == "not_controller":
                findings.append(
                    _make_finding(
                        "QVM012",
                        "error",
                        f"{vm.name}: vdev {vdev.display_name} interrupt {vdev.intr!r} references "
                        f"non-controller vdev {controller!r}.",
                        file=vdev.source,
                        line=vdev.line,
                        vm=vm.name,
                        fix="Point intr at an ioapic/gic/8259 controller vdev or use apic/gic.",
                        related=_vdev_refs(vdev)
                        + [ref for match in matches for ref in _vdev_refs(match)],
                    )
                )
            elif status == "unknown":
                findings.append(
                    _make_finding(
                        "QVM012",
                        "error",
                        f"{vm.name}: vdev {vdev.display_name} interrupt {vdev.intr!r} references "
                        f"unknown controller {controller!r}.",
                        file=vdev.source,
                        line=vdev.line,
                        vm=vm.name,
                        fix="Define the interrupt controller vdev or use apic/gic.",
                        related=_vdev_refs(vdev),
                    )
                )

        for passthrough in vm.passthrough:
            for intr in _normalized_pass_intrs(passthrough, vm):
                if intr.parse_error is not None or not intr.controller:
                    continue
                if intr.controller.lower() in {"apic", "gic"}:
                    continue
                status, matches = _controller_resolution(vm, intr.controller)
                if status in {"unknown", "not_controller"}:
                    reason = (
                        f"non-controller vdev {intr.controller!r}"
                        if status == "not_controller"
                        else f"unknown controller {intr.controller!r}"
                    )
                    findings.append(
                        _make_finding(
                            "QVM012",
                            "error",
                            f"{vm.name}: pass-through interrupt {intr.raw!r} references {reason}.",
                            file=intr.source or getattr(passthrough, "source", None),
                            line=intr.line if intr.line is not None else getattr(passthrough, "line", None),
                            vm=vm.name,
                            fix="Define the interrupt controller vdev or use apic/gic.",
                            related=_pass_refs(passthrough)
                            + [(intr.source, intr.line)]
                            + [ref for match in matches for ref in _vdev_refs(match)],
                        )
                    )
    return findings


def rule_missing_images(system: HypervisorSystem) -> list[Finding]:
    if system.root is None:
        return []
    findings: list[Finding] = []
    root = system.root
    try:
        root_resolved = root.resolve()
    except (OSError, ValueError):
        root_resolved = root
    for vm in system.vms:
        for path_text, source, line in vm.loads:
            finding: Finding | None = None
            if "\x00" in path_text:
                finding = _make_finding(
                    "QVM013",
                    "warning",
                    f"{vm.name}: guest image {path_text!r} contains a NUL byte and is not a valid path.",
                    file=source,
                    line=line,
                    vm=vm.name,
                    fix="Point load at an existing image or stage the image before boot.",
                    related=[(source, line)],
                )
            else:
                if path_text.startswith("/"):
                    candidate = root / path_text.lstrip("/")
                else:
                    candidate = root / path_text
                try:
                    resolved = candidate.resolve()
                    inside_root = resolved.is_relative_to(root_resolved)
                except (OSError, ValueError):
                    finding = _make_finding(
                        "QVM013",
                        "warning",
                        f"{vm.name}: guest image {path_text!r} is not a valid path under {root}.",
                        file=source,
                        line=line,
                        vm=vm.name,
                        fix="Point load at an existing image or stage the image before boot.",
                        related=[(source, line)],
                    )
                else:
                    if not inside_root:
                        finding = _make_finding(
                            "QVM013",
                            "warning",
                            f"{vm.name}: guest image {path_text!r} resolves outside --root {root}.",
                            file=source,
                            line=line,
                            vm=vm.name,
                            fix="Point load at an image inside the staging root.",
                            related=[(source, line)],
                        )
                    else:
                        try:
                            is_file = resolved.is_file()
                        except OSError:
                            is_file = False
                        if not is_file:
                            finding = _make_finding(
                                "QVM013",
                                "warning",
                                f"{vm.name}: guest image {path_text!r} does not exist as a file under {root}.",
                                file=source,
                                line=line,
                                vm=vm.name,
                                fix="Point load at an existing image or stage the image before boot.",
                                related=[(source, line)],
                            )
            if finding is not None:
                findings.append(finding)
    return findings


def rule_duplicate_vdev_names(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        by_name: dict[str, list[VDev]] = defaultdict(list)
        for vdev in vm.vdevs:
            if vdev.name:
                by_name[vdev.name].append(vdev)
        for name, matches in sorted(by_name.items()):
            if len(matches) > 1:
                duplicate = matches[-1]
                related = [ref for vdev in matches for ref in _vdev_refs(vdev)]
                findings.append(
                    _make_finding(
                        "QVM014",
                        "warning",
                        f"{vm.name}: vdev name {name!r} is used {len(matches)} times.",
                        file=duplicate.source,
                        line=duplicate.line,
                        vm=vm.name,
                        fix="Give each vdev a unique name.",
                        related=related,
                    )
                )
    return findings


def rule_unknown_vdev_type(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        for vdev in vm.vdevs:
            if vdev.type not in KNOWN_VDEV_TYPES:
                findings.append(
                    _make_finding(
                        "QVM015",
                        "info",
                        f"{vm.name}: vdev type {vdev.type!r} is not in the built-in type list; "
                        "syntax is preserved but type-specific checks are skipped.",
                        file=vdev.source,
                        line=vdev.line,
                        vm=vm.name,
                        related=_vdev_refs(vdev),
                    )
                )
    return findings


def rule_default_cpu(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        if vm.default_cpu:
            system_directive = next(
                (d for d in vm.directives if d.option == "system"), None
            )
            file = getattr(system_directive, "file", None) or vm.source
            line = getattr(system_directive, "line", None) or 1
            findings.append(
                _make_finding(
                    "QVM016",
                    "info",
                    f"{vm.name}: no 'cpu' entries; qvm creates one default vCPU.",
                    file=file,
                    line=line,
                    vm=vm.name,
                    related=_directive_refs([system_directive]),
                )
            )
    return findings


def rule_floating_vcpus(system: HypervisorSystem) -> list[Finding]:
    floating = [
        (vm, vcpu)
        for vm in system.vms
        for vcpu in vm.vcpus
        if not vcpu.pinned()
    ]
    if len(floating) > system.host.pcpus:
        related = [
            ref
            for vm, vcpu in floating
            for ref in _vcpu_refs(vm, vcpu)
        ]
        return [
            Finding(
                "QVM017",
                "warning",
                f"{len(floating)} floating vCPUs can run on any of {system.host.pcpus} pCPUs; "
                "the host scheduler will preempt and migrate them.",
                fix="Pin latency-sensitive vCPUs to clusters or runmasks.",
                related_locations=tuple((str(f), int(l)) for f, l in related if f and l is not None),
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
                    _make_finding(
                        "QVM018",
                        "warning",
                        f"{vm.name}: hostdev {hostdev!r} is not listed in the host manifest.",
                        file=vdev.source,
                        line=vdev.line,
                        vm=vm.name,
                        fix="Add the device to host.json or correct the path.",
                        related=_vdev_refs(vdev),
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
            refs_related: list[tuple[object | None, int | None]] = []
            primary_file = files[0]
            primary_line: int | None = None
            for vm in vms:
                system_directive = next(
                    (d for d in vm.directives if d.option == "system"), None
                )
                if system_directive is not None:
                    refs_related.append((system_directive.file, system_directive.line))
                    if primary_line is None and str(system_directive.file) == files[0]:
                        primary_line = system_directive.line
                refs_related.append((vm.source, 1))
            findings.append(
                _make_finding(
                    "QVM019",
                    "error",
                    f"VM name {name!r} is defined in multiple files: {', '.join(files)}.",
                    file=primary_file,
                    line=primary_line,
                    vm=name,
                    fix="Give each qvm configuration a unique system name.",
                    related=refs_related,
                )
            )
    return findings


def _pass_name_count(vm: VM, passthrough: object) -> tuple[int, list[tuple[object | None, int | None]]]:
    name_directives = [
        d
        for d in (getattr(passthrough, "directives", []) or [])
        if getattr(d, "option", None) == "name"
    ]
    inline_count = 0
    parent = _pass_parent_directive(vm, passthrough)
    if parent is not None:
        for option, _ in _parent_pass_options(parent):
            if option == "name":
                inline_count += 1
    model_count = getattr(passthrough, "name_count", None)
    count = max(len(name_directives) + inline_count, int(model_count or 0))
    related = [(getattr(d, "file", None), getattr(d, "line", None)) for d in name_directives]
    return count, related


def rule_duplicate_name_options(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        for vdev in vm.vdevs:
            if vdev.name_count > 1:
                name_directives = [
                    d for d in vdev.directives if d.option == "name"
                ]
                findings.append(
                    _make_finding(
                        "QVM020",
                        "error",
                        f"{vm.name}: vdev {vdev.type} has {vdev.name_count} 'name' options; qvm uses the last one.",
                        file=vdev.source,
                        line=vdev.line,
                        vm=vm.name,
                        fix="Keep a single name option per vdev.",
                        related=_vdev_refs(vdev) + _directive_refs(name_directives),
                    )
                )
        for passthrough in vm.passthrough:
            count, related = _pass_name_count(vm, passthrough)
            if count > 1:
                findings.append(
                    _make_finding(
                        "QVM020",
                        "error",
                        f"{vm.name}: pass-through device has {count} 'name' options; qvm uses the last one.",
                        file=getattr(passthrough, "source", None),
                        line=getattr(passthrough, "line", None),
                        vm=vm.name,
                        fix="Keep a single name option per pass-through block.",
                        related=related + _pass_refs(passthrough),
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
                if directive.option == "cluster":
                    message = (
                        f"{vm.name}: option 'cluster' is repeated in the same context; "
                        f"QVM Guard unions the clusters listed at lines {previous_line} and "
                        f"{directive.line}. Confirm this is the intended set."
                    )
                else:
                    message = (
                        f"{vm.name}: option {directive.option!r} is repeated in the same context; "
                        f"QVM Guard assumes the last value at line {directive.line} wins, shadowing "
                        f"line {previous_line}. Confirm this is the intended value."
                    )
                findings.append(
                    _make_finding(
                        "QVM022",
                        "warning",
                        message,
                        file=directive.file,
                        line=directive.line,
                        vm=vm.name,
                        fix="Remove the shadowed option or put it in a different context.",
                    )
                )
            per_context[directive.option] = directive.line
    return findings


def _declaration_ranks(vm: VM) -> tuple[dict[int, int], dict[int, int]]:
    vdev_positions: list[int] = []
    pass_positions: list[int] = []
    for position, directive in enumerate(vm.directives):
        if len(directive.context) < 2:
            continue
        kind = directive.context[1].kind
        if directive.option == "vdev" and kind == "vdev":
            vdev_positions.append(position)
        elif directive.option == "pass" and kind == "pass":
            pass_positions.append(position)
    vdev_ranks: dict[int, int] = {}
    pass_ranks: dict[int, int] = {}
    for vdev, position in zip(vm.vdevs, vdev_positions):
        vdev_ranks[id(vdev)] = position
    for passthrough, position in zip(vm.passthrough, pass_positions):
        pass_ranks[id(passthrough)] = position
    return vdev_ranks, pass_ranks


def rule_forward_interrupt_reference(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        controller_indices: dict[str, list[int]] = defaultdict(list)
        for index, vdev in enumerate(vm.vdevs):
            if vdev.type in CONTROLLER_VDEV_TYPES:
                controller_indices[vdev.type].append(index)
                if vdev.name:
                    controller_indices[vdev.name].append(index)

        vdev_id_to_index = {id(candidate): index for index, candidate in enumerate(vm.vdevs)}
        for index, vdev in enumerate(vm.vdevs):
            controller = vdev.intr_controller
            if not controller or controller.lower() in {"apic", "gic"}:
                continue
            status, matches = _controller_resolution(vm, controller, self_vdev=vdev)
            if status != "ok":
                continue
            target_indices = [
                target_index
                for match in matches
                if match is not vdev
                for target_index in [vdev_id_to_index.get(id(match))]
                if target_index is not None
            ]
            if target_indices and all(target_index > index for target_index in target_indices):
                findings.append(
                    _make_finding(
                        "QVM023",
                        "error",
                        f"{vm.name}: vdev {vdev.display_name} references controller {controller!r} "
                        "before it is declared. Declare the controller first to avoid a forward "
                        "reference that may not resolve the way the config implies.",
                        file=vdev.source,
                        line=vdev.line,
                        vm=vm.name,
                        fix=f"Move the {controller!r} vdev above {vdev.display_name!r}.",
                        related=_vdev_refs(vdev)
                        + [ref for match in matches for ref in _vdev_refs(match)],
                    )
                )

        vdev_ranks, pass_ranks = _declaration_ranks(vm)
        for passthrough in vm.passthrough:
            passthrough_rank = pass_ranks.get(id(passthrough))
            for intr in _normalized_pass_intrs(passthrough, vm):
                if intr.parse_error is not None or not intr.controller:
                    continue
                if intr.controller.lower() in {"apic", "gic"}:
                    continue
                status, matches = _controller_resolution(vm, intr.controller)
                if status != "ok":
                    continue
                target_ranks = [
                    rank
                    for match in matches
                    for rank in [vdev_ranks.get(id(match))]
                    if rank is not None
                ]
                if (
                    passthrough_rank is not None
                    and target_ranks
                    and all(rank > passthrough_rank for rank in target_ranks)
                ):
                    findings.append(
                        _make_finding(
                            "QVM023",
                            "error",
                            f"{vm.name}: pass-through interrupt {intr.raw!r} references controller "
                            f"{intr.controller!r} before it is declared. Declare the controller first.",
                            file=intr.source or getattr(passthrough, "source", None),
                            line=intr.line if intr.line is not None else getattr(passthrough, "line", None),
                            vm=vm.name,
                            fix=f"Move the {intr.controller!r} vdev above the pass-through block.",
                            related=_pass_refs(passthrough)
                            + [(intr.source, intr.line)]
                            + [ref for match in matches for ref in _vdev_refs(match)],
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
                        _make_finding(
                            "QVM026",
                            "warning",
                            f"{vm.name}: unresolved substitution {arg!r} in option {directive.option!r}.",
                            file=directive.file,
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
                    _make_finding(
                        "QVM024",
                        "error",
                        f"{vm.name}: vdev {vdev.type!r} is x86-only, but the host architecture is aarch64.",
                        file=vdev.source,
                        line=vdev.line,
                        vm=vm.name,
                        fix="Use an ARM vdev (for example gic or pl011) or target an x86_64 host.",
                        related=_vdev_refs(vdev),
                    )
                )
            elif arch == "x86_64" and vdev.type in ARM_ONLY_VDEVS:
                findings.append(
                    _make_finding(
                        "QVM025",
                        "error",
                        f"{vm.name}: vdev {vdev.type!r} is ARM-only, but the host architecture is x86_64.",
                        file=vdev.source,
                        line=vdev.line,
                        vm=vm.name,
                        fix="Use an x86 vdev (for example ioapic or hpet) or target an aarch64 host.",
                        related=_vdev_refs(vdev),
                    )
                )
    return findings


def _pass_spec_issues(vm: VM) -> list[tuple[str, object | None, int | None]]:
    issues: list[tuple[str, object | None, int | None]] = []
    for passthrough in vm.passthrough:
        for loc in _normalized_pass_locations(passthrough, vm):
            if loc.parse_error:
                issues.append(
                    (
                        loc.parse_error,
                        loc.source or getattr(passthrough, "source", None),
                        loc.line if loc.line is not None else getattr(passthrough, "line", None),
                    )
                )
        for intr in _normalized_pass_intrs(passthrough, vm):
            if intr.parse_error:
                issues.append(
                    (
                        intr.parse_error,
                        intr.source or getattr(passthrough, "source", None),
                        intr.line if intr.line is not None else getattr(passthrough, "line", None),
                    )
                )
    return issues


def rule_malformed_values(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for vm in system.vms:
        entries: list[tuple[str, object | None, int | None]] = list(vm.issues)
        for message, file, line in _pass_spec_issues(vm):
            duplicate = False
            for existing_message, existing_file, existing_line in entries:
                if str(existing_file) != str(file) or existing_line != line:
                    continue
                if (
                    message == existing_message
                    or "pass" in str(existing_message).lower()
                    or str(message) in str(existing_message)
                ):
                    duplicate = True
                    break
            if not duplicate:
                entries.append((message, file, line))
        for message, file, line in entries:
            findings.append(
                _make_finding(
                    "QVM027",
                    "error",
                    f"{vm.name}: {message}.",
                    file=file,
                    line=line,
                    vm=vm.name,
                    fix="Use a valid QNX number: 0x hex, 0d decimal, or a K/M/G suffix.",
                    related=[(file, line)],
                )
            )
    return findings


def rule_parse_errors(system: HypervisorSystem) -> list[Finding]:
    findings: list[Finding] = []
    for parsed in system.parsed_files:
        for error in parsed.parse_errors:
            file: object = parsed.path
            line: int | None = None
            match = re.match(r"^(.*):(\d+):\s*(.*)$", str(error))
            if match:
                file = match.group(1)
                try:
                    line = int(match.group(2))
                except ValueError:
                    line = None
            findings.append(
                _make_finding(
                    "QVM021",
                    "error",
                    f"Parse error: {error}",
                    file=file,
                    line=line,
                    related=[(file, line)],
                )
            )
    return findings


def rule_aps_isolation(system: HypervisorSystem) -> list[Finding]:
    """QVM030: shared pCPUs should not collapse safety and best-effort APS budgets."""
    findings: list[Finding] = []
    criticality = system.host.criticality
    host_partitions = getattr(system.host, "aps_partitions", None) or {}

    # Validate explicit partition names against the host APS table when the
    # manifest actually defines one (avoid false positives for hosts without APS).
    if host_partitions:
        for vm in system.vms:
            for vcpu in vm.vcpus:
                partition = vcpu.partition
                if not partition or "$" in partition:
                    continue
                if partition not in host_partitions:
                    findings.append(
                        _make_finding(
                            "QVM030",
                            "error",
                            f"{vm.name}/{vcpu.label()}: APS partition {partition!r} is not "
                            "defined in host.json's aps_partitions; APS cannot isolate this vCPU.",
                            file=_vcpu_file(vm, vcpu),
                            line=_vcpu_line(vm, vcpu),
                            vm=vm.name,
                            fix="Use a partition defined in host.json's aps_partitions or add it there.",
                            related=_vcpu_refs(vm, vcpu),
                        )
                    )

    pinned: dict[int, list[tuple[VM, VCPU]]] = defaultdict(list)
    floating_best: list[tuple[VM, VCPU]] = []
    for vm in system.vms:
        for vcpu in vm.vcpus:
            if vcpu.pinned():
                for pcpu in vcpu.pcpus(system.host):
                    if 0 <= pcpu < system.host.pcpus:
                        pinned[pcpu].append((vm, vcpu))
            elif criticality and criticality.get(vm.name) != "safety":
                floating_best.append((vm, vcpu))

    if criticality and floating_best:
        for pcpu in list(pinned):
            if not any(criticality.get(vm.name) == "safety" for vm, _ in pinned[pcpu]):
                continue
            existing = {id(vcpu) for _, vcpu in pinned[pcpu]}
            for vm, vcpu in floating_best:
                if id(vcpu) in existing:
                    continue
                pinned[pcpu].append((vm, vcpu))
                existing.add(id(vcpu))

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
        related = [
            ref
            for vm, vcpu in entries
            for ref in _vcpu_refs(vm, vcpu)
        ]
        shared_safety_best: set[str] = set()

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
                    _make_finding(
                        "QVM030",
                        "warning",
                        f"pCPU {pcpu} shares safety and best-effort vCPUs without explicit APS "
                        f"partitions for: {description}. A vCPU without 'partition' inherits "
                        "the qvm process startup partition, so APS cannot isolate the budgets.",
                        file=_vcpu_file(first_vm, first_vcpu),
                        line=_vcpu_line(first_vm, first_vcpu),
                        vm=vm_names,
                        fix="Assign distinct 'partition' names to the shared safety and best-effort "
                        "vCPUs on a host that implements APS, or isolate them on separate pCPUs.",
                        related=related,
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
                shared_safety_best.add(partition)
                owners = safety_parts[partition] + best_parts[partition]
                description = ", ".join(_vcpu_description(vm, vcpu) for vm, vcpu in owners)
                first_vm, first_vcpu = owners[0]
                findings.append(
                    _make_finding(
                        "QVM030",
                        "error",
                        f"pCPU {pcpu}: safety and best-effort vCPUs share APS partition "
                        f"{partition!r} ({description}). They compete for the same APS budget.",
                        file=_vcpu_file(first_vm, first_vcpu),
                        line=_vcpu_line(first_vm, first_vcpu),
                        vm=vm_names,
                        fix="Give the safety and best-effort vCPUs distinct APS partition names.",
                        related=[
                            ref
                            for vm, vcpu in owners
                            for ref in _vcpu_refs(vm, vcpu)
                        ],
                    )
                )

        # Also surface a same-name partition collision between multiple VMs sharing
        # one pCPU (including best-effort collisions on a safety core).
        partitions: dict[str, list[tuple[VM, VCPU]]] = defaultdict(list)
        for vm, vcpu in entries:
            if vcpu.partition:
                partitions[vcpu.partition].append((vm, vcpu))
        for partition, owners in sorted(partitions.items()):
            if partition in shared_safety_best:
                continue
            owner_vms = {vm.name for vm, _ in owners}
            if len(owners) > 1 and len(owner_vms) > 1:
                description = ", ".join(_vcpu_description(vm, vcpu) for vm, vcpu in owners)
                first_vm, first_vcpu = owners[0]
                findings.append(
                    _make_finding(
                        "QVM030",
                        "warning",
                        f"pCPU {pcpu}: APS partition name {partition!r} is used by vCPUs from "
                        f"multiple VMs ({description}); they share one APS budget.",
                        file=_vcpu_file(first_vm, first_vcpu),
                        line=_vcpu_line(first_vm, first_vcpu),
                        vm=vm_names,
                        fix="Use distinct APS partition names per workload class sharing a pCPU.",
                        related=[
                            ref
                            for vm, vcpu in owners
                            for ref in _vcpu_refs(vm, vcpu)
                        ],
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

    host_peer_users: dict[str, list[tuple[VM, VDev]]] = defaultdict(list)
    inbound: dict[str, list[tuple[VM, VDev]]] = defaultdict(list)
    criticality = system.host.criticality
    seen_cross_edges: set[tuple[object, ...]] = set()

    for vm in system.vms:
        for vdev in vm.vdevs:
            if vdev.type == "shmem":
                if vdev.shmem_allow and vdev.shmem_deny:
                    findings.append(
                        _make_finding(
                            "QVM031",
                            "error",
                            f"{vm.name}: vdev {vdev.display_name} mixes shmem 'allow' and 'deny' "
                            "restrictions. QNX adds an implicit deny * with allow and allow * with "
                            "deny, making the resulting policy ambiguous.",
                            file=vdev.source,
                            line=vdev.line,
                            vm=vm.name,
                            fix="Use either allow patterns or deny patterns in one vdev shmem block.",
                            related=_vdev_refs(vdev),
                        )
                    )
            if vdev.type != "virtio-net" or not vdev.peer:
                continue
            peer = vdev.peer.strip()
            if not peer:
                continue
            if not peer.startswith("/dev/qvm/"):
                host_peer_users[peer].append((vm, vdev))
                continue

            inbound[peer].append((vm, vdev))
            target = endpoints.get(peer)
            if target is None:
                findings.append(
                    _make_finding(
                        "QVM031",
                        "error",
                        f"{vm.name}: virtio-net vdev {vdev.display_name} has peer {peer!r}, "
                        "which does not resolve to a virtio-net vdev with a matching system name "
                        "and name option.",
                        file=vdev.source,
                        line=vdev.line,
                        vm=vm.name,
                        fix="Set 'name' on both virtio-net vdevs and point peer at "
                        "/dev/qvm/<system-name>/<vdev-name>.",
                        related=_vdev_refs(vdev),
                    )
                )
                continue

            target_vm, target_vdev = target
            if target_vm is vm and target_vdev is vdev:
                findings.append(
                    _make_finding(
                        "QVM031",
                        "error",
                        f"{vm.name}: virtio-net vdev {vdev.display_name} peers to itself ({peer}).",
                        file=vdev.source,
                        line=vdev.line,
                        vm=vm.name,
                        fix="Peer the vdev to a virtio-net vdev in the other VM.",
                        related=_vdev_refs(vdev),
                    )
                )
                continue

            if not vdev.name:
                findings.append(
                    _make_finding(
                        "QVM031",
                        "error",
                        f"{vm.name}: virtio-net vdev {vdev.display_name} uses a guest-to-guest "
                        "peer but has no 'name' option, so its own peer endpoint cannot exist.",
                        file=vdev.source,
                        line=vdev.line,
                        vm=vm.name,
                        fix="Add a unique 'name' to this virtio-net vdev.",
                        related=_vdev_refs(vdev),
                    )
                )
            else:
                source_path = f"/dev/qvm/{vm.name}/{vdev.name}"
                expected = source_path
                target_peer = (target_vdev.peer or "").strip()
                if target_peer != expected:
                    actual = target_peer or "no peer"
                    findings.append(
                        _make_finding(
                            "QVM031",
                            "warning",
                            f"{vm.name}: virtio-net peer {peer!r} is one-sided; {target_vm.name}/"
                            f"{target_vdev.display_name} has {actual!r} instead of {expected!r}. "
                            "The point-to-point link has only one configured VM endpoint.",
                            file=vdev.source,
                            line=vdev.line,
                            vm=f"{vm.name}, {target_vm.name}",
                            fix=f"Set 'peer {source_path}' on {target_vm.name}/"
                            f"{target_vdev.display_name}, or point this side at a host vdevpeer.",
                            related=_vdev_refs(vdev) + _vdev_refs(target_vdev),
                        )
                    )

            source_crit = criticality.get(vm.name) if criticality else None
            target_crit = criticality.get(target_vm.name) if criticality else None
            if criticality and ((source_crit == "safety") != (target_crit == "safety")):
                if source_crit == "safety":
                    safety_vm, best_vm = vm, target_vm
                    safety_vdev, best_vdev = vdev, target_vdev
                else:
                    safety_vm, best_vm = target_vm, vm
                    safety_vdev, best_vdev = target_vdev, vdev
                source_path = (
                    f"/dev/qvm/{vm.name}/{vdev.name}" if vdev.name else f"vdev:{id(vdev)}"
                )
                edge_key: tuple[object, ...] = tuple(sorted((source_path, peer)))
                if edge_key not in seen_cross_edges:
                    seen_cross_edges.add(edge_key)
                    findings.append(
                        _make_finding(
                            "QVM031",
                            "warning",
                            f"Cross-criticality virtio-net peer between safety VM {safety_vm.name} and "
                            f"best-effort VM {best_vm.name} ({safety_vdev.display_name} <-> "
                            f"{best_vdev.display_name}). A compromised best-effort guest can reach "
                            "the safety VM's network stack.",
                            file=vdev.source,
                            line=vdev.line,
                            vm=f"{safety_vm.name}, {best_vm.name}",
                            fix="Terminate the best-effort link at the host, or document the safety "
                            "case for the guest-to-guest peer.",
                            related=_vdev_refs(safety_vdev) + _vdev_refs(best_vdev),
                        )
                    )

    for peer, users in sorted(host_peer_users.items()):
        if len(users) > 1:
            first_vm, first_vdev = users[0]
            user_vms = sorted({vm.name for vm, _ in users})
            description = ", ".join(f"{vm.name}/{vdev.display_name}" for vm, vdev in users)
            findings.append(
                _make_finding(
                    "QVM031",
                    "error",
                    f"Host peer {peer!r} is referenced by {len(users)} endpoints "
                    f"({description}). A vdevpeer is a point-to-point link and cannot connect "
                    "more than two endpoints.",
                    file=first_vdev.source,
                    line=first_vdev.line,
                    vm=", ".join(user_vms),
                    fix="Give each VM its own /dev/vdevpeers/<name> peer path.",
                    related=[ref for _, vdev in users for ref in _vdev_refs(vdev)],
                )
            )

    for peer, users in sorted(inbound.items()):
        if len(users) > 1:
            first_vm, first_vdev = users[0]
            description = ", ".join(f"{vm.name}/{vdev.display_name}" for vm, vdev in users)
            findings.append(
                _make_finding(
                    "QVM031",
                    "error",
                    f"Peer endpoint {peer!r} has {len(users)} inbound links ({description}); a "
                    "virtio-net peer is point-to-point.",
                    file=first_vdev.source,
                    line=first_vdev.line,
                    vm=", ".join(sorted({vm.name for vm, _ in users})),
                    fix="Create one peer vdev pair per independent network link.",
                    related=[ref for _, vdev in users for ref in _vdev_refs(vdev)],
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


def parse_ignore_rules(
    values: Iterable[str] | str | None,
) -> set[str]:
    if values is None:
        return set()
    if isinstance(values, str):
        values = [values]
    rules: set[str] = set()
    for value in values:
        if value is None:
            continue
        for part in re.split(r"[,\s]+", str(value).strip()):
            if not part:
                continue
            upper = part.upper()
            if upper == "ALL" or (re.fullmatch(r"QVM\d{3}", upper) and upper in KNOWN_RULE_IDS):
                rules.add(upper)
                continue
            if re.fullmatch(r"QVM\d{3}", upper):
                raise ValueError(
                    f"unknown --ignore rule {part!r}; expected QVM001..QVM031 or all"
                )
            raise ValueError(
                f"invalid --ignore rule {part!r}; expected QVMnnn, comma-separated rules, or all"
            )
    return rules


def apply_suppressions(
    system: HypervisorSystem,
    findings: list[Finding],
    ignore_rules: set[str] | tuple[str, ...] | list[str] | str | None = None,
) -> tuple[list[Finding], list[SuppressedFinding]]:
    """Filter findings using inline comments and CLI-level ignores."""
    ignore = parse_ignore_rules(ignore_rules) if ignore_rules else set()
    inline: dict[Path, dict[int, list[Suppression]]] = defaultdict(lambda: defaultdict(list))
    for parsed in system.parsed_files:
        for suppression in parsed.suppressions:
            try:
                key = suppression.path.resolve()
            except OSError:
                key = suppression.path
            inline[key][suppression.target_line].append(suppression)

    def resolve_key(file_text: object) -> Path | None:
        if not file_text:
            return None
        try:
            return Path(str(file_text)).resolve()
        except (OSError, ValueError):
            return Path(str(file_text))

    active: list[Finding] = []
    suppressed: list[SuppressedFinding] = []
    for finding in findings:
        rule_id = finding.rule_id.upper()
        matched: Suppression | None = None
        candidate_locations: list[tuple[object | None, int | None]] = [
            (finding.file, finding.line)
        ]
        candidate_locations.extend(finding.related_locations)
        checked: set[tuple[str, int]] = set()
        for candidate_file, candidate_line in candidate_locations:
            if not candidate_file or candidate_line is None:
                continue
            try:
                line_int = int(candidate_line)
            except (TypeError, ValueError):
                continue
            file_key = resolve_key(candidate_file)
            if file_key is None:
                continue
            location_key = (str(file_key), line_int)
            if location_key in checked:
                continue
            checked.add(location_key)
            for suppression in inline.get(file_key, {}).get(line_int, []):
                if rule_id in suppression.rules or "ALL" in suppression.rules:
                    matched = suppression
                    break
            if matched is not None:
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
