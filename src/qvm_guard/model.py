from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from .host import Host
from .parser import Context, Directive, ParsedFile, parse_file
from .util import parse_address, parse_int, parse_int_list, parse_length, parse_range, resolve_arg

PCI_BDF = tuple[int, int, int, int]


def parse_pci_bdf(value: str) -> PCI_BDF | None:
    """Parse a QNX PCI BDF (``[pci:][domain:]bus:device.function``).

    Returns a normalized ``(domain, bus, device, function)`` integer tuple, or
    ``None`` if the value is malformed. Trailing attributes after a comma are
    ignored so ``pci:0:1f.0,rw`` has the same identity as ``pci:00:1F.0``.
    """
    if not isinstance(value, str):
        return None
    text = value.split(",", 1)[0].strip()
    if text.lower().startswith("pci:"):
        text = text[4:].strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) == 2:
        domain_part = "0"
        bus_part, devfn = parts
    elif len(parts) == 3:
        domain_part, bus_part, devfn = parts
    else:
        return None
    if "." not in devfn:
        return None
    dev_part, fn_part = devfn.split(".", 1)
    pieces = (domain_part, bus_part, dev_part, fn_part)
    if any(not piece or re.fullmatch(r"[0-9a-fA-F]+", piece) is None for piece in pieces):
        return None
    domain = int(domain_part, 16)
    bus = int(bus_part, 16)
    dev = int(dev_part, 16)
    fn = int(fn_part, 16)
    if not (0 <= domain <= 0xFFFF and 0 <= bus <= 0xFF and 0 <= dev <= 0x1F and 0 <= fn <= 0x7):
        return None
    return domain, bus, dev, fn


def format_pci_bdf(bdf: PCI_BDF) -> str:
    domain, bus, dev, fn = bdf
    return f"{domain:04x}:{bus:02x}:{dev:02x}.{fn:x}"


normalize_pci_bdf = parse_pci_bdf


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
        base = self.resolved_start if self.resolved_start is not None else self.start
        if base is None:
            base = 0
        return base + self.length

    def range_label(self) -> str:
        base = self.resolved_start if self.resolved_start is not None else self.start
        if base is None:
            return f"{self.length:#x} bytes"
        if self.length <= 0:
            return f"{base:#x}"
        return f"{base:#x}-{base + self.length - 1:#x}"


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
    loc_kind: str | None = None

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
    guest_bdf_key: PCI_BDF | None = None
    host_bdf_key: PCI_BDF | None = None

    @property
    def pci_bdf_key(self) -> PCI_BDF | None:
        if self.host_bdf_key is not None:
            return self.host_bdf_key
        return self.guest_bdf_key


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
    hostdev: str | None = None
    name_count: int = 0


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


_POLICY_LETTERS = {"r", "f", "o", "s"}


def _parse_sched(
    args: list[str],
) -> tuple[int | None, str | None, str | None, SporadicParams | None]:
    if not args:
        # Bare `sched` is still an explicit scheduling declaration; keep a
        # non-None sched_raw so QVM006 reports the missing priority.
        return None, None, "", None
    raw = " ".join(args)
    flat_tokens = [
        tok.strip()
        for part in args
        for tok in part.split(",")
        if tok.strip()
    ]
    numeric_tokens: list[int] = []
    policy: str | None = None
    valid = True

    for token in flat_tokens:
        lower = token.lower()
        if lower in _POLICY_LETTERS:
            policy = lower
            continue
        try:
            numeric_tokens.append(parse_int(token))
            continue
        except ValueError:
            pass
        if len(token) >= 2 and token[-1].lower() in _POLICY_LETTERS:
            try:
                numeric_tokens.append(parse_int(token[:-1]))
            except ValueError:
                valid = False
                break
            policy = token[-1].lower()
            continue
        valid = False
        break

    if not valid:
        return None, None, raw, None

    if len(numeric_tokens) >= 5:
        policy = "s"
        sporadic = SporadicParams(
            low_priority=numeric_tokens[1],
            max_replenishments=numeric_tokens[2],
            replenishment_period_us=numeric_tokens[3],
            initial_budget_us=numeric_tokens[4],
        )
        return numeric_tokens[0], policy, raw, sporadic

    if len(numeric_tokens) != 1:
        return None, policy, raw, None

    return numeric_tokens[0], policy, raw, None


def _parse_memory(kind: str, directive: Directive) -> MemoryRegion | None:
    args = directive.args
    if not args:
        return None
    if kind == "reserve":
        if args[0] == "loc":
            token = " ".join(args[1:])
        else:
            token = " ".join(args)
    else:
        token = " ".join(args)
    token = token.strip()
    if not token:
        return None
    try:
        start, length = parse_range(token)
    except ValueError:
        return None
    if length <= 0:
        return None
    return MemoryRegion(kind, start, length, directive.file, directive.line)


def _parse_loc_kind(raw: str | None) -> str | None:
    if not raw:
        return None
    lower = raw.strip().lower()
    if lower.startswith("io:"):
        return "io"
    if lower.startswith("mem:"):
        return "mem"
    if lower.startswith("pci:"):
        return "pci"
    if lower in {"apic", "gic"}:
        return lower
    return "mem"


def _parse_loc(raw: str | None) -> tuple[tuple[int, int] | None, str | None]:
    if not raw:
        return None, None
    text = raw.strip()
    if not text:
        return None, raw
    lower = text.lower()
    if lower.startswith("pci:") or lower in {"apic", "gic"}:
        return None, raw
    body = text
    if lower.startswith("mem:"):
        body = text[4:].strip()
    elif lower.startswith("io:"):
        body = text[3:].strip()
    if not body:
        return None, raw
    try:
        if "," in body:
            start, length = parse_range(body)
            if start is None:
                return None, raw
            return (start, length), raw
        address = parse_address(body)
        # A bare loc is a point address; the device-specific window is unknown.
        return (address, 0), raw
    except ValueError:
        return None, raw


def _flag(errors: list[str] | None, message: str) -> None:
    if errors is not None:
        errors.append(message)


def _parse_pass_devid(
    raw: str,
    body: str,
    host: str | None,
    has_host: bool,
    errors: list[str] | None = None,
) -> PassLoc:
    parts = [part.strip() for part in body.split(",")] if body else []
    guest_start = None
    if not parts or not parts[0]:
        _flag(errors, f"invalid pass devid {body!r}")
    else:
        try:
            guest_start = parse_address(parts[0])
        except ValueError:
            _flag(errors, f"invalid pass devid start {parts[0]!r}")

    length = None
    if len(parts) >= 2:
        try:
            parsed_length = parse_length(parts[1])
            if parsed_length <= 0:
                _flag(errors, f"invalid pass devid length {parts[1]!r}")
            else:
                length = parsed_length
        except ValueError:
            _flag(errors, f"invalid pass devid length {parts[1]!r}")
    elif guest_start is not None:
        # A single devid identifies one device ID.
        length = 1

    host_start = None
    if has_host:
        host_clean = host.split(",", 1)[0].strip() if host else ""
        if host_clean.lower().startswith("devid:"):
            host_clean = host_clean[6:].strip()
        if not host_clean:
            _flag(errors, f"invalid pass devid host {host!r}")
        else:
            try:
                host_start = parse_address(host_clean)
            except ValueError:
                _flag(errors, f"invalid pass devid host {host_clean!r}")

    return PassLoc(
        "devid",
        raw,
        guest_start=guest_start,
        length=length,
        host_start=host_start,
    )


def _parse_pass_devid_value(
    raw: str,
    errors: list[str] | None = None,
) -> PassLoc:
    guest_part, separator, host_part = raw.partition("=")
    body = guest_part.strip()
    if body.lower().startswith("devid:"):
        body = body[6:].strip()
    host_value = host_part.strip() if separator else None
    return _parse_pass_devid(raw, body, host_value, bool(separator), errors)


def _parse_pass_loc(raw: str, errors: list[str] | None = None) -> PassLoc:
    guest_part, separator, host_part = raw.partition("=")
    guest = guest_part.strip()
    host = host_part.strip() if separator else None
    host_given = bool(separator)
    guest_lower = guest.lower()

    if guest_lower.startswith("pci:"):
        guest_bdf_text = guest[4:].strip()
        guest_key = parse_pci_bdf(guest_bdf_text)
        if guest_key is None:
            _flag(errors, f"invalid pass loc PCI BDF {guest_bdf_text!r}")
        host_key = None
        host_bdf = None
        if host_given:
            host_clean = host.split(",", 1)[0].strip() if host else ""
            if host_clean.lower().startswith("pci:"):
                host_clean = host_clean[4:].strip()
            host_key = parse_pci_bdf(host_clean) if host_clean else None
            if host_key is None:
                _flag(errors, f"invalid pass loc host PCI BDF {host_clean!r}")
            else:
                host_bdf = format_pci_bdf(host_key)
        else:
            host_key = guest_key
            host_bdf = format_pci_bdf(guest_key) if guest_key is not None else None
        return PassLoc(
            "pci",
            raw,
            guest_bdf=format_pci_bdf(guest_key) if guest_key is not None else None,
            host_bdf=host_bdf,
            guest_bdf_key=guest_key,
            host_bdf_key=host_key,
        )

    if guest_lower.startswith("devid:"):
        body = guest[6:].strip()
        return _parse_pass_devid(raw, body, host, host_given, errors)

    kind = "mem"
    body = guest
    if guest_lower.startswith("mem:"):
        kind = "mem"
        body = guest[4:].strip()
    elif guest_lower.startswith("io:"):
        kind = "io"
        body = guest[3:].strip()

    parts = [part.strip() for part in body.split(",")] if body else []
    guest_start = None
    length = None
    if not parts or not parts[0]:
        _flag(errors, f"invalid pass loc address {guest!r}")
    else:
        try:
            guest_start = parse_address(parts[0])
        except ValueError:
            _flag(errors, f"invalid pass loc address {parts[0]!r}")
    if len(parts) >= 2:
        try:
            parsed_length = parse_length(parts[1])
            if parsed_length <= 0:
                _flag(errors, f"invalid pass loc length {parts[1]!r}")
            else:
                length = parsed_length
        except ValueError:
            _flag(errors, f"invalid pass loc length {parts[1]!r}")
    elif kind == "io" and guest_start is not None:
        # `pass loc io:4` is a single port unless a length follows.
        length = 1

    host_start = None
    if host_given:
        host_clean = host.split(",", 1)[0].strip() if host else ""
        host_lower = host_clean.lower()
        if host_lower.startswith("mem:"):
            host_clean = host_clean[4:].strip()
        elif host_lower.startswith("io:"):
            host_clean = host_clean[3:].strip()
        if not host_clean:
            _flag(errors, f"invalid pass loc host {host!r}")
        else:
            try:
                host_start = parse_address(host_clean)
            except ValueError:
                _flag(errors, f"invalid pass loc host {host_clean!r}")

    return PassLoc(
        kind,
        raw,
        guest_start=guest_start,
        length=length,
        host_start=host_start,
    )


def _parse_pass_intr(
    raw: str,
    errors: list[str] | None = None,
) -> tuple[str | None, int | None]:
    guest_part, separator, host_part = raw.partition("=")
    guest = guest_part.strip()
    if "," in guest:
        guest = guest.split(",", 1)[0].strip()
    if not guest:
        _flag(errors, f"invalid pass intr {raw!r}")

    host_vector = None
    if separator:
        host_clean = host_part.split(",", 1)[0].strip()
        if not host_clean:
            _flag(errors, f"invalid pass host vector {raw!r}")
        else:
            try:
                host_vector = parse_int(host_clean)
            except ValueError:
                _flag(errors, f"invalid pass host vector {host_clean!r}")
    return guest or None, host_vector


def _append_issues(
    target: list[tuple[str, Path, int]],
    errors: list[str],
    source: Path,
    line: int,
) -> None:
    for message in errors:
        target.append((message, source, line))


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
    loc_directive: Directive | None = None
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
            loc_directive = directive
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
                    parsed_size = parse_length(parts[1])
                    if parsed_size > 0:
                        size = parsed_size
                    else:
                        vm.issues.append(
                            (f"invalid shmem size {parts[1]!r}", directive.file, directive.line)
                        )
                except ValueError:
                    vm.issues.append(
                        (f"invalid shmem size {parts[1]!r}", directive.file, directive.line)
                    )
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
    if loc_directive is not None:
        issue_source = loc_directive.file
        issue_line = loc_directive.line
        if not loc_directive.args:
            vm.issues.append(("invalid loc value ''", issue_source, issue_line))
        elif (
            loc is None
            and loc_raw
            and not loc_raw.lower().startswith("pci:")
            and loc_raw.lower() not in {"apic", "gic"}
        ):
            vm.issues.append(
                (f"invalid loc value {loc_raw!r}", issue_source, issue_line)
            )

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
        loc_kind=_parse_loc_kind(loc_raw),
    )


def _build_vm(
    parsed: ParsedFile,
    name: str,
    directives: list[Directive],
    host: Host,
    env: Mapping[str, str] | None = None,
) -> VM:
    resolved_name = resolve_arg(name, env, host.asinfo) if name else name
    directives = [
        Directive(
            option=directive.option,
            args=[resolve_arg(arg, env, host.asinfo) for arg in directive.args],
            file=directive.file,
            line=directive.line,
            context=directive.context,
        )
        for directive in directives
    ]

    has_named_system = any(
        directive.option == "system" and bool(directive.args)
        for directive in directives
    )
    system_first = bool(directives) and directives[0].option == "system"
    vm = VM(
        name=resolved_name,
        source=parsed.path,
        directives=directives,
        has_system=has_named_system,
        system_first=system_first,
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
        hostdev = None
        name_count = 0

        args = list(directive.args)
        if args and args[0] in {"acpi", "fdt", "guest", "initrd", "data", "raw"}:
            blob_type = args.pop(0)

        # Support both indented options and the compact inline form:
        #   pass loc mem:...,... intr 57
        while args:
            option = args.pop(0)
            if option == "loc" and args:
                loc_errors: list[str] = []
                parsed_loc = _parse_pass_loc(args.pop(0), loc_errors)
                _append_issues(vm.issues, loc_errors, directive.file, directive.line)
                loc = parsed_loc
                locations.append(parsed_loc)
            elif option == "intr" and args:
                intr_errors: list[str] = []
                parsed_intr, parsed_vector = _parse_pass_intr(args.pop(0), intr_errors)
                _append_issues(vm.issues, intr_errors, directive.file, directive.line)
                intr, host_vector = parsed_intr, parsed_vector
                intrs.append((parsed_intr, parsed_vector))
            elif option == "devid" and args:
                value = args.pop(0)
                devid = value
                devid_errors: list[str] = []
                parsed_devid = _parse_pass_devid_value(value, devid_errors)
                _append_issues(vm.issues, devid_errors, directive.file, directive.line)
                if loc is None:
                    loc = parsed_devid
                locations.append(parsed_devid)
            elif option == "hostdev" and args:
                hostdev = args.pop(0)
            elif option == "sched" and args:
                raw_sched = args.pop(0)
                try:
                    sched = parse_int(raw_sched)
                except ValueError:
                    vm.issues.append(
                        (f"invalid pass sched value {raw_sched!r}", directive.file, directive.line)
                    )
            elif option == "name" and args:
                name = args.pop(0)
                name_count += 1
            elif spec is None:
                spec = option

        for sub in subdirectives:
            if sub.option == "loc":
                if sub.args:
                    loc_errors = []
                    parsed_loc = _parse_pass_loc(" ".join(sub.args), loc_errors)
                    _append_issues(vm.issues, loc_errors, sub.file, sub.line)
                    loc = parsed_loc
                    locations.append(parsed_loc)
                else:
                    vm.issues.append(("invalid pass loc value ''", sub.file, sub.line))
            elif sub.option == "intr":
                if sub.args:
                    intr_errors = []
                    parsed_intr, parsed_vector = _parse_pass_intr(" ".join(sub.args), intr_errors)
                    _append_issues(vm.issues, intr_errors, sub.file, sub.line)
                    intr, host_vector = parsed_intr, parsed_vector
                    intrs.append((parsed_intr, parsed_vector))
                else:
                    vm.issues.append(("invalid pass intr value ''", sub.file, sub.line))
            elif sub.option == "devid":
                if sub.args:
                    value = " ".join(sub.args)
                    devid = value
                    devid_errors = []
                    parsed_devid = _parse_pass_devid_value(value, devid_errors)
                    _append_issues(vm.issues, devid_errors, sub.file, sub.line)
                    if loc is None:
                        loc = parsed_devid
                    locations.append(parsed_devid)
                else:
                    vm.issues.append(("invalid pass devid value ''", sub.file, sub.line))
            elif sub.option == "hostdev" and sub.args:
                hostdev = sub.args[0]
            elif sub.option == "sched" and sub.args:
                raw_sched = sub.args[0]
                try:
                    sched = parse_int(raw_sched)
                except ValueError:
                    vm.issues.append(
                        (f"invalid pass sched value {raw_sched!r}", sub.file, sub.line)
                    )
            elif sub.option == "name" and sub.args:
                name = sub.args[0]
                name_count += 1

        if spec:
            if spec.lower().startswith(("mem:", "io:", "pci:", "devid:")):
                spec_errors: list[str] = []
                parsed_spec = _parse_pass_loc(spec, spec_errors)
                _append_issues(vm.issues, spec_errors, directive.file, directive.line)
                if loc is None:
                    loc = parsed_spec
                locations.append(parsed_spec)
            else:
                vm.issues.append(
                    (f"invalid pass value {spec!r}", directive.file, directive.line)
                )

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
                hostdev=hostdev,
                name_count=name_count,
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


def build_system(
    paths: list[Path],
    host: Host,
    root: Path | None = None,
    include_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> HypervisorSystem:
    parsed_files: list[ParsedFile] = []
    vms: list[VM] = []

    for path in paths:
        parsed = parse_file(path, include_root=include_root, env=env)
        parsed_files.append(parsed)

        groups: list[tuple[str, list[Directive]]] = []
        current_name: str | None = None
        current_directives: list[Directive] = []
        current_has_system = False
        for directive in parsed.directives:
            vm_name = (
                directive.context[0].name
                if directive.context
                else parsed.path.stem
            )
            starts_new_group = current_name is None
            if not starts_new_group:
                if vm_name != current_name:
                    starts_new_group = True
                elif directive.option == "system" and current_has_system:
                    starts_new_group = True
            if starts_new_group:
                if current_directives:
                    groups.append((current_name or parsed.path.stem, current_directives))
                current_name = vm_name
                current_directives = []
                current_has_system = False
            current_directives.append(directive)
            if directive.option == "system":
                current_has_system = True
        if current_directives:
            groups.append((current_name or parsed.path.stem, current_directives))

        if not groups:
            groups.append((parsed.vm_name or parsed.path.stem, []))

        for name, directives in groups:
            vms.append(_build_vm(parsed, name, directives, host, env))

    vms.sort(key=lambda vm: (str(vm.source), vm.name))
    return HypervisorSystem(host=host, vms=vms, parsed_files=parsed_files, root=root)
