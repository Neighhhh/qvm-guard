from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .host import Host
from .parser import Context, Directive, ParsedFile, parse_file
from .util import parse_address, parse_int, parse_int_list, parse_length, parse_range, resolve_arg


@dataclass(frozen=True)
class SporadicParams:
    low_priority: int
    max_replenishments: int
    replenishment_period_us: int
    initial_budget_us: int

    def to_dict(self) -> dict:
        return {
            "low_priority": self.low_priority,
            "max_replenishments": self.max_replenishments,
            "replenishment_period_us": self.replenishment_period_us,
            "initial_budget_us": self.initial_budget_us,
        }


@dataclass
class VCPU:
    index: int
    clusters: list[str] = field(default_factory=list)
    runmask: list[int] | None = None
    priority: int | None = None
    policy: str | None = None
    sched_raw: str | None = None
    partition: str | None = None
    sporadic: SporadicParams | None = None
    source: Path | None = None
    line: int | None = None
    directive: Directive | None = None
    directives: list[Directive] = field(default_factory=list)

    def pcpus(self, host: Host) -> set[int]:
        if self.runmask is not None:
            return set(self.runmask)
        if self.clusters:
            result: set[int] = set()
            for cluster in self.clusters:
                pcpus = host.cluster_pcpus(cluster)
                if pcpus:
                    result.update(pcpus)
            return result
        return set(range(host.pcpus))

    def pinned(self) -> bool:
        return bool(self.runmask is not None or self.clusters)

    def label(self) -> str:
        return f"vCPU{self.index}"


@dataclass
class MemoryRegion:
    kind: str  # ram, rom, reserve
    start: int | None
    length: int
    source: Path
    line: int
    resolved_start: int | None = None

    @property
    def end(self) -> int:
        base = self.resolved_start if self.resolved_start is not None else 0
        return base + self.length

    def range_label(self) -> str:
        base = self.resolved_start if self.resolved_start is not None else self.start
        if base is None:
            return f"{self.length:#x} bytes"
        return f"{base:#x}-{self.end - 1:#x}"


@dataclass
class ShmemCreate:
    name: str
    size: int | None
    mode: str | None
    gid: str | None
    raw: str
    source: Path
    line: int


@dataclass
class VDev:
    type: str
    name: str | None
    name_count: int
    loc: tuple[int, int] | None
    loc_raw: str | None
    intr: str | None
    hostdev: str | None
    peer: str | None
    source: Path
    line: int
    directives: list[Directive] = field(default_factory=list)
    shmem_creates: list[ShmemCreate] = field(default_factory=list)
    shmem_allow: list[str] = field(default_factory=list)
    shmem_deny: list[str] = field(default_factory=list)

    @property
    def display_name(self) -> str:
        return self.name or self.type

    @property
    def intr_controller(self) -> str | None:
        if not self.intr:
            return None
        if ":" in self.intr:
            return self.intr.split(":", 1)[0]
        return self.intr


@dataclass
class PassLoc:
    kind: str  # mem, io, pci, devid, unknown
    raw: str
    guest_start: int | None = None
    length: int | None = None
    host_start: int | None = None
    guest_bdf: str | None = None
    host_bdf: str | None = None


@dataclass
class Passthrough:
    blob_type: str | None
    spec: str | None
    loc: PassLoc | None
    intr: str | None
    host_vector: int | None
    devid: str | None
    sched: int | None
    name: str | None
    source: Path
    line: int
    directives: list[Directive] = field(default_factory=list)
    locations: list[PassLoc] = field(default_factory=list)
    intrs: list[tuple[str | None, int | None]] = field(default_factory=list)


@dataclass
class VM:
    name: str
    source: Path
    directives: list[Directive]
    vcpus: list[VCPU] = field(default_factory=list)
    memory: list[MemoryRegion] = field(default_factory=list)
    vdevs: list[VDev] = field(default_factory=list)
    passthrough: list[Passthrough] = field(default_factory=list)
    loads: list[tuple[str, Path, int]] = field(default_factory=list)
    cmdline: str | None = None
    has_system: bool = False
    system_first: bool = True
    implicit_system: bool = False
    default_cpu: bool = False
    issues: list[tuple[str, Path, int]] = field(default_factory=list)

    @property
    def ram_bytes(self) -> int:
        return sum(region.length for region in self.memory if region.kind == "ram")

    @property
    def rom_bytes(self) -> int:
        return sum(region.length for region in self.memory if region.kind == "rom")


@dataclass
class HypervisorSystem:
    host: Host
    vms: list[VM]
    parsed_files: list[ParsedFile]
    root: Path | None = None


def _context_index(directive: Directive, kind: str) -> str | None:
    for context in directive.context:
        if context.kind == kind:
            return context.name
    return None


def _parse_sched(
    args: list[str],
) -> tuple[int | None, str | None, str | None, SporadicParams | None]:
    if not args:
        return None, None, None, None
    raw = " ".join(args)
    first = args[0]
    policy: str | None = None
    sporadic: SporadicParams | None = None

    # QNX sporadic form:
    #   sched normal_prio, low_prio, max_repl, repl_period_us, init_budget_us [s]
    # or space-separated numbers.
    flat_tokens = [
        tok.strip()
        for part in args
        for tok in part.split(",")
        if tok.strip()
    ]
    numeric_tokens: list[int] = []
    for tok in flat_tokens:
        if re.fullmatch(r"\d+", tok):
            numeric_tokens.append(int(tok, 10))
        elif re.fullmatch(r"\d+[sS]", tok):
            numeric_tokens.append(int(tok[:-1], 10))
            policy = "s"
        elif tok.lower() in {"r", "f", "o", "s"}:
            policy = tok.lower()

    if len(numeric_tokens) >= 5:
        policy = "s"
        sporadic = SporadicParams(
            low_priority=numeric_tokens[1],
            max_replenishments=max(1, numeric_tokens[2]),
            replenishment_period_us=max(1, numeric_tokens[3]),
            initial_budget_us=max(1, numeric_tokens[4]),
        )
        return numeric_tokens[0], policy, raw, sporadic

    match = re.match(r"^(\d+)([a-zA-Z])?$", first)
    if match:
        priority_text = match.group(1)
        suffix = match.group(2)
        if suffix:
            policy = suffix.lower()
    else:
        priority_text = re.match(r"^(\d+)", first).group(1) if re.match(r"^(\d+)", first) else ""

    if len(args) >= 2 and args[1].lower() in {"r", "f", "o", "s"}:
        policy = args[1].lower()

    try:
        priority = int(priority_text, 10) if priority_text else None
    except ValueError:
        priority = None

    return priority, policy, raw, sporadic


def _parse_memory(kind: str, directive: Directive) -> MemoryRegion | None:
    args = directive.args
    if not args:
        return None
    if kind == "reserve":
        if args[0] == "loc" and len(args) >= 2:
            token = args[1]
        else:
            token = args[0]
        try:
            start, length = parse_range(token)
        except ValueError:
            return None
        return MemoryRegion("reserve", start, length, directive.file, directive.line)
    try:
        start, length = parse_range(args[0])
    except ValueError:
        return None
    return MemoryRegion(kind, start, length, directive.file, directive.line)


def _parse_loc(raw: str | None) -> tuple[tuple[int, int] | None, str | None]:
    if not raw:
        return None, None
    if raw.startswith("pci:") or raw in {"apic", "gic"}:
        return None, raw
    try:
        if "," in raw:
            start, length = parse_range(raw)
            if start is None:
                return None, raw
            return (start, length), raw
        address = parse_address(raw)
        # A bare loc is a point address; the device-specific window is unknown.
        return (address, 0), raw
    except ValueError:
        return None, raw


def _parse_pass_loc(raw: str) -> PassLoc:
    guest, separator, host = raw.partition("=")
    guest = guest.strip()
    host = host.strip() if separator else None

    if guest.startswith("pci:"):
        guest_bdf = guest[4:].strip()
        if host and host.startswith("pci:"):
            host_bdf = host[4:].strip()
        elif host:
            host_bdf = host
        else:
            host_bdf = guest_bdf
        return PassLoc("pci", raw, guest_bdf=guest_bdf, host_bdf=host_bdf)

    if guest.startswith("devid:"):
        body = guest[6:]
        parts = [part.strip() for part in body.split(",")]
        devid_start = None
        devid_length = None
        if parts:
            try:
                devid_start = parse_address(parts[0])
            except ValueError:
                pass
        if len(parts) >= 2:
            try:
                devid_length = parse_length(parts[1])
            except ValueError:
                pass
        devid_host = None
        if host:
            try:
                devid_host = parse_address(host)
            except ValueError:
                pass
        return PassLoc(
            "devid",
            raw,
            guest_start=devid_start,
            length=devid_length,
            host_start=devid_host,
        )

    if guest.startswith("mem:"):
        kind = "mem"
        body = guest[4:]
    elif guest.startswith("io:"):
        kind = "io"
        body = guest[3:]
    else:
        kind = "mem"
        body = guest

    parts = [part.strip() for part in body.split(",")]
    guest_start = None
    length = None
    if parts:
        try:
            guest_start = parse_address(parts[0])
        except ValueError:
            pass
    if len(parts) >= 2:
        try:
            length = parse_length(parts[1])
        except ValueError:
            pass
    if kind == "io" and length is None and guest_start is not None:
        # `pass loc io:4` is a single port unless a length follows.
        length = 1

    host_start = None
    if host:
        host_value = host
        for prefix in ("mem:", "io:"):
            if host_value.startswith(prefix):
                host_value = host_value[len(prefix) :]
                break
        try:
            host_start = parse_address(host_value)
        except ValueError:
            pass

    return PassLoc(
        kind,
        raw,
        guest_start=guest_start,
        length=length,
        host_start=host_start,
    )


def _parse_pass_intr(raw: str) -> tuple[str | None, int | None]:
    guest, separator, host = raw.partition("=")
    guest = guest.strip()
    if "," in guest:
        guest = guest.split(",", 1)[0].strip()

    host_vector = None
    if separator:
        try:
            host_vector = parse_int(host.strip())
        except ValueError:
            host_vector = None
    return guest or None, host_vector


def _build_vcpu(vm: VM, index: str, cpu_directive: Directive | None, subdirectives: list[Directive], host: Host) -> VCPU:
    vcpu = VCPU(
        index=int(index),
        source=cpu_directive.file if cpu_directive else None,
        line=cpu_directive.line if cpu_directive else None,
        directive=cpu_directive,
        directives=subdirectives,
    )

    if cpu_directive and cpu_directive.args:
        # QNX 8.0 shorthand: `cpu _cpu-3 sched 8r`
        for token in cpu_directive.args:
            for part in token.split(","):
                part = part.strip()
                if part:
                    vcpu.clusters.append(part)

    for directive in subdirectives:
        if directive.option == "cluster":
            for token in directive.args:
                for part in token.split(","):
                    part = part.strip()
                    if part:
                        vcpu.clusters.append(part)
        elif directive.option == "runmask":
            raw = " ".join(directive.args)
            try:
                vcpu.runmask = parse_int_list(raw)
            except ValueError:
                vcpu.runmask = []
                vm.issues.append(
                    (f"invalid runmask value {raw!r}", directive.file, directive.line)
                )
        elif directive.option == "sched":
            (
                vcpu.priority,
                vcpu.policy,
                vcpu.sched_raw,
                vcpu.sporadic,
            ) = _parse_sched(directive.args)
        elif directive.option == "partition":
            vcpu.partition = directive.args[0] if directive.args else None

    # Remove duplicates while preserving order.
    vcpu.clusters = list(dict.fromkeys(vcpu.clusters))
    return vcpu


def _build_vdev(vm: VM, index: str, vdev_directive: Directive | None, subdirectives: list[Directive]) -> VDev:
    vdev_type = vdev_directive.args[0] if vdev_directive and vdev_directive.args else "unknown"
    source = vdev_directive.file if vdev_directive else (subdirectives[0].file if subdirectives else vm.source)
    line = vdev_directive.line if vdev_directive else (subdirectives[0].line if subdirectives else 0)

    name: str | None = None
    name_count = 0
    loc_raw: str | None = None
    intr: str | None = None
    hostdev: str | None = None
    peer: str | None = None
    shmem_creates: list[ShmemCreate] = []
    shmem_allow: list[str] = []
    shmem_deny: list[str] = []

    for directive in subdirectives:
        if directive.option == "name":
            name = directive.args[0] if directive.args else None
            name_count += 1
        elif directive.option == "loc":
            loc_raw = " ".join(directive.args)
        elif directive.option == "intr":
            intr = " ".join(directive.args)
        elif directive.option == "hostdev":
            hostdev = directive.args[0] if directive.args else None
        elif directive.option == "peer":
            peer = directive.args[0] if directive.args else None
        elif directive.option == "create" and directive.args:
            raw = " ".join(directive.args)
            parts = [part.strip() for part in raw.split(",")]
            size = None
            if len(parts) >= 2:
                try:
                    size = parse_length(parts[1])
                except ValueError:
                    size = None
            shmem_creates.append(
                ShmemCreate(
                    name=parts[0] if parts and parts[0] else raw,
                    size=size,
                    mode=parts[2] if len(parts) >= 3 and parts[2] else None,
                    gid=parts[3] if len(parts) >= 4 and parts[3] else None,
                    raw=raw,
                    source=directive.file,
                    line=directive.line,
                )
            )
        elif directive.option == "allow" and directive.args:
            shmem_allow.append(" ".join(directive.args))
        elif directive.option == "deny" and directive.args:
            shmem_deny.append(" ".join(directive.args))

    loc, normalized_loc_raw = _parse_loc(loc_raw)
    if (
        loc_raw
        and loc is None
        and not loc_raw.startswith("pci:")
        and loc_raw not in {"apic", "gic"}
    ):
        vm.issues.append((f"invalid loc value {loc_raw!r}", source, line))

    return VDev(
        type=vdev_type,
        name=name,
        name_count=name_count,
        loc=loc,
        loc_raw=normalized_loc_raw,
        intr=intr,
        hostdev=hostdev,
        peer=peer,
        source=source,
        line=line,
        directives=subdirectives,
        shmem_creates=shmem_creates,
        shmem_allow=shmem_allow,
        shmem_deny=shmem_deny,
    )


def _build_vm(parsed: ParsedFile, name: str, directives: list[Directive], host: Host) -> VM:
    directives = [
        Directive(
            option=directive.option,
            args=[resolve_arg(arg, None, host.asinfo) for arg in directive.args],
            file=directive.file,
            line=directive.line,
            context=directive.context,
        )
        for directive in directives
    ]

    vm = VM(
        name=name,
        source=parsed.path,
        directives=directives,
        has_system=any(directive.option == "system" for directive in directives),
        system_first=parsed.system_first,
        implicit_system=not any(directive.option == "system" for directive in directives),
    )

    cpu_directives: dict[str, Directive] = {}
    cpu_sub: dict[str, list[Directive]] = {}
    vdev_directives: dict[str, Directive] = {}
    vdev_sub: dict[str, list[Directive]] = {}
    pass_directives: dict[str, Directive] = {}
    pass_sub: dict[str, list[Directive]] = {}

    for directive in directives:
        if len(directive.context) == 1:
            if directive.option == "ram" or directive.option == "rom" or directive.option == "reserve":
                region = _parse_memory(directive.option, directive)
                if region:
                    vm.memory.append(region)
                else:
                    vm.issues.append(
                        (
                            f"invalid {directive.option} value {' '.join(directive.args)!r}",
                            directive.file,
                            directive.line,
                        )
                    )
            elif directive.option == "load":
                if directive.args:
                    vm.loads.append((directive.args[0], directive.file, directive.line))
            elif directive.option == "initrd":
                args = list(directive.args)
                if args and args[0] == "load":
                    args = args[1:]
                if args:
                    vm.loads.append((args[0], directive.file, directive.line))
            elif directive.option == "cmdline":
                vm.cmdline = " ".join(directive.args)
            continue

        kind = directive.context[1].kind
        index = directive.context[1].name
        if kind == "cpu":
            if directive.option == "cpu":
                cpu_directives[index] = directive
            else:
                cpu_sub.setdefault(index, []).append(directive)
        elif kind == "vdev":
            if directive.option == "vdev":
                vdev_directives[index] = directive
            else:
                vdev_sub.setdefault(index, []).append(directive)
        elif kind == "pass":
            if directive.option == "pass":
                pass_directives[index] = directive
            else:
                pass_sub.setdefault(index, []).append(directive)

    for index in sorted(cpu_directives, key=lambda item: int(item)):
        vm.vcpus.append(_build_vcpu(vm, index, cpu_directives[index], cpu_sub.get(index, []), host))

    if not vm.vcpus:
        vm.default_cpu = True
        vm.vcpus.append(VCPU(index=0, source=parsed.path, line=1))

    for index in sorted(vdev_directives, key=lambda item: int(item)):
        vm.vdevs.append(_build_vdev(vm, index, vdev_directives[index], vdev_sub.get(index, [])))

    for index in sorted(pass_directives, key=lambda item: int(item)):
        directive = pass_directives[index]
        subdirectives = pass_sub.get(index, [])

        blob_type = None
        spec = None
        loc = None
        locations: list[PassLoc] = []
        intr = None
        host_vector = None
        intrs: list[tuple[str | None, int | None]] = []
        devid = None
        sched = None
        name = None

        args = list(directive.args)
        if args and args[0] in {"acpi", "fdt", "guest", "initrd", "data", "raw"}:
            blob_type = args.pop(0)

        # Support both indented options and the compact inline form:
        #   pass loc mem:...,... intr 57
        while args:
            option = args.pop(0)
            if option == "loc" and args:
                loc = _parse_pass_loc(args.pop(0))
                locations.append(loc)
            elif option == "intr" and args:
                intr, host_vector = _parse_pass_intr(args.pop(0))
                intrs.append((intr, host_vector))
            elif option == "devid" and args:
                devid = args.pop(0)
            elif option == "sched" and args:
                try:
                    sched = parse_int(args.pop(0))
                except ValueError:
                    sched = None
            elif option == "name" and args:
                name = args.pop(0)
            elif spec is None:
                spec = option

        for sub in subdirectives:
            if sub.option == "loc" and sub.args:
                loc = _parse_pass_loc(" ".join(sub.args))
                locations.append(loc)
            elif sub.option == "intr" and sub.args:
                intr, host_vector = _parse_pass_intr(" ".join(sub.args))
                intrs.append((intr, host_vector))
            elif sub.option == "devid" and sub.args:
                devid = " ".join(sub.args)
            elif sub.option == "sched" and sub.args:
                try:
                    sched = parse_int(sub.args[0])
                except ValueError:
                    sched = None
            elif sub.option == "name" and sub.args:
                name = sub.args[0]

        if spec and loc is None and spec.startswith(("mem:", "io:", "pci:", "devid:")):
            loc = _parse_pass_loc(spec)
            locations.append(loc)

        vm.passthrough.append(
            Passthrough(
                blob_type=blob_type,
                spec=spec,
                loc=loc,
                intr=intr,
                host_vector=host_vector,
                devid=devid,
                sched=sched,
                name=name,
                source=directive.file,
                line=directive.line,
                directives=subdirectives,
                locations=locations,
                intrs=intrs,
            )
        )

    # Resolve auto-allocated RAM/ROM starts in source order.
    cursor = 0
    for region in vm.memory:
        if region.start is None:
            region.resolved_start = cursor
        else:
            region.resolved_start = region.start
        cursor = max(cursor, region.resolved_start + region.length)

    return vm


def build_system(paths: list[Path], host: Host, root: Path | None = None) -> HypervisorSystem:
    parsed_files: list[ParsedFile] = []
    vms: list[VM] = []

    for path in paths:
        parsed = parse_file(path)
        parsed_files.append(parsed)

        groups: dict[str, list[Directive]] = {}
        for directive in parsed.directives:
            vm_name = directive.context[0].name if directive.context else parsed.path.stem
            groups.setdefault(vm_name, []).append(directive)

        if not groups:
            groups[parsed.vm_name or parsed.path.stem] = []

        for name, directives in groups.items():
            vms.append(_build_vm(parsed, name, directives, host))

    vms.sort(key=lambda vm: (str(vm.source), vm.name))
    return HypervisorSystem(host=host, vms=vms, parsed_files=parsed_files, root=root)
