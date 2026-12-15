from __future__ import annotations

from dataclasses import dataclass

from .sarif import RULE_TITLES

_DOCS = "https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic"


@dataclass(frozen=True)
class RuleDoc:
    rule_id: str
    severity: str
    category: str
    title: str
    why: str
    bad: str
    good: str
    remediation: str
    doc_url: str

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity,
            "category": self.category,
            "title": self.title,
            "why": self.why,
            "bad": self.bad,
            "good": self.good,
            "remediation": self.remediation,
            "doc_url": self.doc_url,
        }


RULE_DOCS: dict[str, RuleDoc] = {
    "QVM001": RuleDoc(
        rule_id="QVM001",
        severity="error",
        category="Structure & Ordering",
        title=RULE_TITLES["QVM001"],
        why=(
            "QNX Hypervisor requires `system <name>` as the first option in a VM "
            "configuration. It names the VM context (used under /dev/qvm/<name>) "
            "before subsequent memory, CPU, or vdev entries are processed."
        ),
        bad="ram 0,1G\nsystem safety-vm\ncpu",
        good="system safety-vm\nram 0,1G\ncpu",
        remediation="Place `system <unique-vm-name>` as the first directive in the file.",
        doc_url=f"{_DOCS}/config/qvm_syntax.html",
    ),
    "QVM002": RuleDoc(
        rule_id="QVM002",
        severity="error",
        category="Structure & Ordering",
        title=RULE_TITLES["QVM002"],
        why=(
            "QNX documents an ordering exception for memory: `ram`/`rom` regions must "
            "be configured before components that populate guest memory, such as `load` "
            "or `initrd`."
        ),
        bad="system safety-vm\nload /vm/images/qnx.ifs\nram 0,1G",
        good="system safety-vm\nram 0,1G\nload /vm/images/qnx.ifs",
        remediation="Declare all `ram`/`rom` regions above `load` and `initrd` directives.",
        doc_url=f"{_DOCS}/config/qvm_syntax.html",
    ),
    "QVM003": RuleDoc(
        rule_id="QVM003",
        severity="warning",
        category="CPU & Scheduling",
        title=RULE_TITLES["QVM003"],
        why=(
            "Every guest vCPU is a host thread in its `qvm` process. When total vCPUs "
            "across all VMs exceed host pCPUs, the QNX microkernel scheduler must "
            "time-slice vCPUs, introducing preemption latency and jitter."
        ),
        bad="# 2-pCPU host with 3 vCPUs across guests\ncpu cluster _cpu-0\ncpu cluster _cpu-1\n# + 1 vCPU in another VM",
        good="# Keep total vCPUs <= host pCPUs for deterministic guests\ncpu cluster _cpu-0\ncpu cluster _cpu-1",
        remediation=(
            "Reduce vCPU counts or provision more host pCPUs. If oversubscription is "
            "intentional for best-effort guests, verify deadlines with `qvm-guard simulate`."
        ),
        doc_url=f"{_DOCS}/perform/vcpu.html",
    ),
    "QVM004": RuleDoc(
        rule_id="QVM004",
        severity="critical / warning",
        category="CPU & Scheduling",
        title=RULE_TITLES["QVM004"],
        why=(
            "QNX warns that multiple vCPUs pinned to one pCPU can cause timeouts, delays, "
            "spin loops, and starvation when priorities differ. Across VMs, every vCPU "
            "thread competes in the same QNX host scheduler: a best-effort infotainment "
            "vCPU at priority 12 will preempt a safety vCPU at priority 10 even under 100% load."
        ),
        bad=(
            "# safety-vm (safety)\ncpu cluster _cpu-0 sched 10\n"
            "# infotainment-vm (best-effort)\ncpu cluster _cpu-0 sched 12"
        ),
        good=(
            "# Isolate safety and best-effort onto separate pCPUs\n"
            "# safety-vm:       cpu cluster _cpu-0 sched 10\n"
            "# infotainment-vm: cpu cluster _cpu-2 sched 12"
        ),
        remediation=(
            "Isolate safety vCPUs onto dedicated pCPUs (preferred; `qvm-guard fix` does this "
            "automatically). If sharing is an intentional safety-case choice, place safety "
            "strictly above best-effort, verify with `simulate`, add distinct APS partitions, "
            "and document `# qvm-guard: ignore QVM004 -- safety-case-id`."
        ),
        doc_url=f"{_DOCS}/perform/vcpu.html",
    ),
    "QVM005": RuleDoc(
        rule_id="QVM005",
        severity="error",
        category="CPU & Scheduling",
        title=RULE_TITLES["QVM005"],
        why=(
            "`cpu cluster <name>` must reference a startup-defined processor cluster from "
            "`pidin syspage=cluster`, and `cpu runmask` indices must fall within `0..pcpus-1`. "
            "Invalid affinity fails at `qvm` startup."
        ),
        bad="cpu cluster _cpu-99 sched 10",
        good="cpu cluster _cpu-0 sched 10",
        remediation=(
            "Use a cluster present on the target (`qvm-guard host --from-qnx` extracts real "
            "clusters from `pidin syspage=cluster`) or fix the `runmask` pCPU index."
        ),
        doc_url=f"{_DOCS}/vm/cpu.html",
    ),
    "QVM006": RuleDoc(
        rule_id="QVM006",
        severity="error",
        category="CPU & Scheduling",
        title=RULE_TITLES["QVM006"],
        why=(
            "QNX thread priorities range from 1 to 255 (0 is reserved for the kernel idle "
            "thread; priorities above 63 require elevated privilege). Out-of-range priorities "
            "are rejected by `qvm`."
        ),
        bad="cpu cluster _cpu-0 sched 300",
        good="cpu cluster _cpu-0 sched 10 r",
        remediation="Set `sched` priority to an integer between 1 and 255.",
        doc_url=f"{_DOCS}/vm/cpu.html",
    ),
    "QVM007": RuleDoc(
        rule_id="QVM007",
        severity="error",
        category="Memory & MMIO",
        title=RULE_TITLES["QVM007"],
        why=(
            "Within a single VM, guest-physical `ram`, `rom`, and `reserve` regions share "
            "one address space and must not overlap. Overlapping regions fail guest memory "
            "setup in `qvm`."
        ),
        bad="ram 0x0,2G\nrom 0x10000000,0x40000",
        good="ram 0x0,0xa0000\nrom 0xc0000,0x40000\nram 0x100000,2G",
        remediation="Adjust the base address or length so guest-physical memory regions are disjoint.",
        doc_url=f"{_DOCS}/vm/ram.html",
    ),
    "QVM008": RuleDoc(
        rule_id="QVM008",
        severity="error",
        category="Memory & MMIO",
        title=RULE_TITLES["QVM008"],
        why=(
            "Each VM's guest-physical addresses are private, so identical guest bases are fine, "
            "but the sum of guest RAM across all VMs must fit inside host physical memory "
            "minus `reserve_bytes` kept for the QNX host OS and hypervisor overhead."
        ),
        bad="# 16 GiB host (1 GiB reserve -> 15 GiB budget), guests sum to 17 GiB\nram 0x100000000,14G  # + 2G safety + 1G cluster",
        good="ram 0x100000000,11G  # + 2G safety + 1G cluster = 14 GiB <= 15 GiB",
        remediation="Reduce guest RAM (or run `qvm-guard fix` to trim in MiB-aligned steps) or increase host RAM.",
        doc_url=f"{_DOCS}/vm/ram.html",
    ),
    "QVM009": RuleDoc(
        rule_id="QVM009",
        severity="critical",
        category="Pass-Through Hardware",
        title=RULE_TITLES["QVM009"],
        why=(
            "`pass` assigns physical host hardware (MMIO range, I/O port range, PCI BDF, "
            "explicit host interrupt vector, or SMMU Device ID) directly to a guest. Passing "
            "the same host resource to two VMs breaks isolation and lets guests corrupt each "
            "other's hardware state. `qvm dryrun` cannot detect this because it inspects one VM."
        ),
        bad=(
            "# safety-vm:       pass loc mem:0xfe200000,0x200000,rn intr safety-ioapic:57=57\n"
            "# infotainment-vm: pass loc mem:0xfe200000,0x200000,rn intr infotainment-ioapic:58=57"
        ),
        good=(
            "# Assign each physical device and host IRQ vector to a single owner VM\n"
            "# safety-vm:       pass loc mem:0xfe200000,0x200000,rn intr safety-ioapic:57=57\n"
            "# infotainment-vm: pass loc mem:0xfe400000,0x200000,rn intr infotainment-ioapic:58=58"
        ),
        remediation=(
            "Give exclusive ownership of the physical resource to one VM (or mediate it via a "
            "host service/vdev). QVM Guard intentionally does not auto-fix QVM009."
        ),
        doc_url=f"{_DOCS}/vm/pass.html",
    ),
    "QVM010": RuleDoc(
        rule_id="QVM010",
        severity="warning",
        category="Pass-Through Hardware",
        title=RULE_TITLES["QVM010"],
        why=(
            "The same physical pass-through range, PCI function, host interrupt vector, or "
            "vdev backing file is declared more than once inside a single VM, which is almost "
            "always a copy-paste error."
        ),
        bad="pass loc mem:0xfe200000,0x1000,rn\npass loc mem:0xfe200000,0x1000,rn",
        good="pass loc mem:0xfe200000,0x1000,rn",
        remediation="Remove the duplicate pass-through or backing-file entry.",
        doc_url=f"{_DOCS}/vm/pass.html",
    ),
    "QVM011": RuleDoc(
        rule_id="QVM011",
        severity="error",
        category="Memory & MMIO",
        title=RULE_TITLES["QVM011"],
        why=(
            "QNX's vdev rule is: never install two virtual devices responding to the same "
            "guest-physical MMIO address. Overlapping `vdev ... loc` ranges cause device "
            "initialization errors or silent register collisions."
        ),
        bad="vdev ioapic\n    loc 0xf8000000\nvdev hpet\n    loc 0xf8000000",
        good="vdev ioapic\n    loc 0xf8000000\nvdev hpet\n    loc 0xf8008000",
        remediation="Move one vdev `loc` to a non-overlapping MMIO address.",
        doc_url=f"{_DOCS}/virt/vdevs.html",
    ),
    "QVM012": RuleDoc(
        rule_id="QVM012",
        severity="error",
        category="Emulated vdevs",
        title=RULE_TITLES["QVM012"],
        why=(
            "A vdev's `intr <controller>:<line>` option must target either a built-in "
            "controller (`apic`, `gic`) or a vdev defined in the same VM."
        ),
        bad="vdev ser8250\n    intr missing-ioapic:4",
        good="vdev ioapic\n    name myioapic\nvdev ser8250\n    intr myioapic:4",
        remediation="Define the interrupt controller vdev with a matching `name`, or target `apic`/`gic`.",
        doc_url=f"{_DOCS}/virt/vdevs.html",
    ),
    "QVM013": RuleDoc(
        rule_id="QVM013",
        severity="warning",
        category="Build & Packaging",
        title=RULE_TITLES["QVM013"],
        why=(
            "When `--root` is provided, QVM Guard verifies that guest kernel/IFS/initrd paths "
            "referenced by `load` or `initrd` actually exist in the staging tree before flashing."
        ),
        bad="load /vm/images/typo-guest.ifs",
        good="load /vm/images/qnx-safety.ifs",
        remediation="Fix the `load`/`initrd` path or stage the guest image under `--root`.",
        doc_url=f"{_DOCS}/config/qvm_file.html",
    ),
    "QVM014": RuleDoc(
        rule_id="QVM014",
        severity="warning",
        category="Emulated vdevs",
        title=RULE_TITLES["QVM014"],
        why=(
            "Two vdevs in the same VM share a `name`, making `intr` references and "
            "`/dev/qvm/<vm>/<vdev>` peer paths ambiguous."
        ),
        bad="vdev virtio-blk\n    name disk0\nvdev virtio-blk\n    name disk0",
        good="vdev virtio-blk\n    name disk0\nvdev virtio-blk\n    name disk1",
        remediation="Give every named vdev in a VM a unique `name`.",
        doc_url=f"{_DOCS}/virt/vdevs.html",
    ),
    "QVM015": RuleDoc(
        rule_id="QVM015",
        severity="info",
        category="Emulated vdevs",
        title=RULE_TITLES["QVM015"],
        why=(
            "The vdev type is not in QVM Guard's built-in QNX vdev catalog (for example a "
            "custom OEM vdev). Tokens are preserved safely, but type-specific checks are skipped."
        ),
        bad="vdev custom-can-bus\n    loc 0xf9000000",
        good="# Suppress if custom vdev is intentional:\n# qvm-guard: ignore QVM015 -- oem-can-vdev\nvdev custom-can-bus",
        remediation="Verify the vdev type spelling, or suppress QVM015 with a note for custom vdevs.",
        doc_url=f"{_DOCS}/virt/vdevs.html",
    ),
    "QVM016": RuleDoc(
        rule_id="QVM016",
        severity="info",
        category="CPU & Scheduling",
        title=RULE_TITLES["QVM016"],
        why=(
            "When a `.qvmconf` omits `cpu` entries, `qvm` creates one default floating vCPU. "
            "Making the `cpu` entry explicit documents its cluster/runmask and scheduling priority."
        ),
        bad="system minimal-vm\nram 0,512M",
        good="system minimal-vm\nram 0,512M\ncpu cluster _cpu-0 sched 10 r",
        remediation="Add an explicit `cpu` entry with pinning and priority for production guests.",
        doc_url=f"{_DOCS}/vm/cpu.html",
    ),
    "QVM017": RuleDoc(
        rule_id="QVM017",
        severity="warning",
        category="CPU & Scheduling",
        title=RULE_TITLES["QVM017"],
        why=(
            "Unpinned (floating) vCPUs can migrate across any host pCPU. Having more floating "
            "vCPUs than host pCPUs amplifies migration overhead and preemption jitter."
        ),
        bad="# 2-pCPU host with 3 floating vCPUs\ncpu\ncpu\ncpu",
        good="cpu cluster _cpu-0 sched 10\ncpu cluster _cpu-1 sched 10",
        remediation="Pin latency-sensitive vCPUs to dedicated single-pCPU clusters or runmasks.",
        doc_url=f"{_DOCS}/perform/vcpu.html",
    ),
    "QVM018": RuleDoc(
        rule_id="QVM018",
        severity="warning",
        category="Emulated vdevs",
        title=RULE_TITLES["QVM018"],
        why=(
            "When `host.json` enumerates known host backing devices, referencing an unlisted "
            "`hostdev` path often indicates a typo or an unprovisioned block/serial path on target."
        ),
        bad="vdev virtio-blk\n    hostdev /dev/hd9t999",
        good="vdev virtio-blk\n    hostdev /dev/hd1t179",
        remediation="Correct the `hostdev` path or register the device in `host.json`.",
        doc_url=f"{_DOCS}/virt/vdevs.html",
    ),
    "QVM019": RuleDoc(
        rule_id="QVM019",
        severity="error",
        category="Structure & Ordering",
        title=RULE_TITLES["QVM019"],
        why=(
            "Two `.qvmconf` files declare the same `system <name>`, colliding under "
            "`/dev/qvm/<name>` and breaking guest-to-guest peer paths and criticality maps."
        ),
        bad="# a.qvmconf: system cluster-vm\n# b.qvmconf: system cluster-vm",
        good="# a.qvmconf: system cluster-vm\n# b.qvmconf: system infotainment-vm",
        remediation="Give every VM configuration a unique `system` name.",
        doc_url=f"{_DOCS}/config/qvm_syntax.html",
    ),
    "QVM020": RuleDoc(
        rule_id="QVM020",
        severity="error",
        category="Emulated vdevs",
        title=RULE_TITLES["QVM020"],
        why=(
            "A single `vdev` block specifies `name` more than once; `qvm` uses the last one, "
            "silently invalidating references to the first name."
        ),
        bad="vdev ioapic\n    name first\n    name second",
        good="vdev ioapic\n    name safety-ioapic",
        remediation="Keep exactly one `name` option per vdev.",
        doc_url=f"{_DOCS}/virt/vdevs.html",
    ),
    "QVM021": RuleDoc(
        rule_id="QVM021",
        severity="error",
        category="Parser & Portability",
        title=RULE_TITLES["QVM021"],
        why=(
            "The parser encountered an unexpected top-level token, missing `@include` file, "
            "or cyclic `@include` chain."
        ),
        bad="@missing-common.qvmconf\nsystem safety-vm",
        good="system safety-vm\n@common-ioapic.qvmconf",
        remediation="Fix the syntax error or ensure every `@file` include exists without cycles.",
        doc_url=f"{_DOCS}/config/qvm_syntax.html",
    ),
    "QVM022": RuleDoc(
        rule_id="QVM022",
        severity="warning",
        category="Parser & Portability",
        title=RULE_TITLES["QVM022"],
        why=(
            "A scalar option (`sched`, `cluster`, `runmask`, `hostdev`, `peer`, etc.) is "
            "repeated inside the same context. QVM Guard assumes the last value wins and "
            "warns so a shadowed setting does not silently hide a bug."
        ),
        bad="cpu\n    sched 20\n    sched 8",
        good="cpu\n    sched 20",
        remediation="Remove the shadowed option or place it under a separate `cpu`/`vdev` context.",
        doc_url=f"{_DOCS}/config/qvm_syntax.html",
    ),
    "QVM023": RuleDoc(
        rule_id="QVM023",
        severity="error",
        category="Structure & Ordering",
        title=RULE_TITLES["QVM023"],
        why=(
            "A vdev's `intr` option references an interrupt controller vdev declared later "
            "in the file. Declare interrupt controllers before devices that wire to them."
        ),
        bad="vdev ser8250\n    intr myioapic:4\nvdev ioapic\n    name myioapic",
        good="vdev ioapic\n    name myioapic\nvdev ser8250\n    intr myioapic:4",
        remediation="Move the interrupt controller (`ioapic` / `gic`) vdev above referencing vdevs.",
        doc_url=f"{_DOCS}/virt/vdevs.html",
    ),
    "QVM024": RuleDoc(
        rule_id="QVM024",
        severity="error",
        category="Parser & Portability",
        title=RULE_TITLES["QVM024"],
        why=(
            "An x86-only virtual device (`8259`, `ioapic`, `hpet`, `mc146818`, `pckeyboard`, `timer8254`) "
            "is configured for an `aarch64` host. This commonly happens when copying an x86 "
            "reference config to an ARM64 automotive SoC."
        ),
        bad="# host.json: \"arch\": \"aarch64\"\nvdev ioapic\n    intr apic",
        good="# host.json: \"arch\": \"aarch64\"\nvdev gic\n    loc 0x08000000",
        remediation="Replace x86 vdevs with ARM equivalents (`gic`, `pl011`) or target an `x86_64` host.",
        doc_url=f"{_DOCS}/virt/vdevs.html",
    ),
    "QVM025": RuleDoc(
        rule_id="QVM025",
        severity="error",
        category="Parser & Portability",
        title=RULE_TITLES["QVM025"],
        why=(
            "An ARM-only virtual device (`gic`, `pl011`) is configured for an `x86_64` host."
        ),
        bad="# host.json: \"arch\": \"x86_64\"\nvdev pl011",
        good="# host.json: \"arch\": \"x86_64\"\nvdev ser8250\n    intr myioapic:4",
        remediation="Replace ARM vdevs with x86 equivalents (`ioapic`, `ser8250`) or target `aarch64`.",
        doc_url=f"{_DOCS}/virt/vdevs.html",
    ),
    "QVM026": RuleDoc(
        rule_id="QVM026",
        severity="warning",
        category="Parser & Portability",
        title=RULE_TITLES["QVM026"],
        why=(
            "QNX supports `$env{var}`, `$asinfo_start{name}`, and `$asinfo_length{name}` "
            "substitutions in `.qvmconf`. When unresolved, downstream address/range checks "
            "cannot verify the final numeric values."
        ),
        bad="pass loc mem:$asinfo_start{gpu},$asinfo_length{gpu},rn",
        good="# Capture asinfo from target via `qvm-guard host --from-qnx` or set env var",
        remediation=(
            "Set the environment variable or populate `host.json` `asinfo` (automatically "
            "extracted by `qvm-guard host --from-qnx` from `pidin syspage=asinfo`)."
        ),
        doc_url=f"{_DOCS}/config/qvm_syntax.html",
    ),
    "QVM027": RuleDoc(
        rule_id="QVM027",
        severity="error",
        category="Parser & Portability",
        title=RULE_TITLES["QVM027"],
        why=(
            "A numeric token in `ram`, `rom`, `reserve`, `loc`, or `runmask` is malformed. "
            "Remember QNX's radix rule: bare addresses default to hex, bare lengths default "
            "to decimal, and `0x`/`0d` override either."
        ),
        bad="ram 0x100000,not-a-size",
        good="ram 0x100000,512M",
        remediation="Use a valid QNX number: `0x` hex, `0d` decimal, or `K`/`M`/`G` size suffix.",
        doc_url=f"{_DOCS}/config/qvm_syntax.html",
    ),
    "QVM028": RuleDoc(
        rule_id="QVM028",
        severity="warning",
        category="Emulated vdevs",
        title=RULE_TITLES["QVM028"],
        why=(
            "`vdev virtio-blk hostdev /path` uses a host file or block device as an emulated "
            "backend (distinct from hardware `pass`). Sharing a writable backend across two "
            "VMs risks filesystem corruption unless every guest mounts it read-only (`<path`)."
        ),
        bad="# cluster-vm:      vdev virtio-blk hostdev /dev/hd1t178\n# infotainment-vm: vdev virtio-blk hostdev /dev/hd1t178",
        good="# cluster-vm:      vdev virtio-blk hostdev /dev/hd1t178\n# infotainment-vm: vdev virtio-blk hostdev /dev/hd1t179",
        remediation="Assign separate host backing paths per VM (automated by `qvm-guard fix`), or prefix `<` for read-only sharing.",
        doc_url=f"{_DOCS}/virt/vdevs.html",
    ),
    "QVM029": RuleDoc(
        rule_id="QVM029",
        severity="error",
        category="Memory & MMIO",
        title=RULE_TITLES["QVM029"],
        why=(
            "A vdev MMIO window or guest-side pass-through mapping lands inside guest RAM/ROM, "
            "or guest RAM covers the x86 LAPIC region (0xfee00000). On real x86_64 QNX hosts, "
            "`qvm` rejects configs whose RAM collides with APIC/MMIO holes."
        ),
        bad="# x86_64: 2G starting at 0x80000000 covers 0xf8000000 (IOAPIC) and 0xfee00000 (LAPIC)\nram 0x80000000,2G\nvdev ioapic\n    loc 0xf8000000",
        good="# Split x86_64 guest RAM below the PCI/APIC hole and above 4 GiB\nram 0x0,0x80000000\nram 0x100000000,2G\nvdev ioapic\n    loc 0xf8000000",
        remediation="Split guest RAM around MMIO/APIC holes or relocate the vdev/pass-through guest mapping.",
        doc_url=f"{_DOCS}/vm/ram.html",
    ),
    "QVM030": RuleDoc(
        rule_id="QVM030",
        severity="warning / error",
        category="Inter-VM & APS",
        title=RULE_TITLES["QVM030"],
        why=(
            "QNX Adaptive Partitioning (APS) guarantees minimum CPU budgets when threads share "
            "a core. If safety and best-effort vCPUs share a pCPU without explicit `partition` "
            "options, they inherit the startup partition; if they share the same partition name, "
            "they compete for one budget."
        ),
        bad=(
            "# safety-vm on pCPU 0:       cpu cluster _cpu-0 sched 10 partition shared\n"
            "# infotainment-vm on pCPU 0: cpu cluster _cpu-0 sched 8  partition shared"
        ),
        good=(
            "# Either isolate onto separate pCPUs, or assign distinct APS partitions:\n"
            "# safety-vm:       cpu cluster _cpu-0 sched 20 partition safety_aps\n"
            "# infotainment-vm: cpu cluster _cpu-0 sched 8  partition ivi_aps"
        ),
        remediation="Isolate safety and best-effort onto separate pCPUs, or assign distinct `partition` names configured in the host APS table.",
        doc_url=f"{_DOCS}/vm/cpu.html",
    ),
    "QVM031": RuleDoc(
        rule_id="QVM031",
        severity="error / warning",
        category="Inter-VM & APS",
        title=RULE_TITLES["QVM031"],
        why=(
            "Validates QNX inter-VM communication channels: guest-to-guest `virtio-net` peers "
            "(`/dev/qvm/<vm>/<vdev>`) must resolve cleanly on both ends, point-to-point host "
            "`vdevpeers` cannot be shared across >2 endpoints, safety↔best-effort peers are "
            "flagged for review, and `vdev shmem` blocks must not mix `allow` and `deny`."
        ),
        bad="vdev shmem\n    allow test*\n    deny secret*",
        good="vdev shmem\n    allow test*",
        remediation=(
            "Pair `virtio-net` peer endpoints symmetrically (1-to-1), keep safety links isolated "
            "or documented, and use either `allow` or `deny` (not both) in one `vdev shmem` block."
        ),
        doc_url=f"{_DOCS}/vdev_ref/vdev_shmem.html",
    ),
}


def get_rule_doc(rule_id: str) -> RuleDoc:
    key = str(rule_id).strip().upper()
    # ``str.isdigit()`` accepts Unicode digits such as "²" which ``int()``
    # rejects. Only normalize ASCII decimal rule numbers.
    if key and key.isascii() and key.isdigit():
        key = f"QVM{int(key):03d}"
    doc = RULE_DOCS.get(key)
    if doc is None:
        valid = ", ".join(sorted(RULE_DOCS))
        raise ValueError(f"unknown rule {rule_id!r}; expected one of {valid}")
    return doc


def render_explain_text(rule_id: str) -> str:
    doc = get_rule_doc(rule_id)
    lines = [
        f"{doc.rule_id} — {doc.title}",
        f"Severity: {doc.severity} | Category: {doc.category}",
        "",
        "Why QNX Hypervisor cares:",
        f"  {doc.why}",
        "",
        "Problematic config:",
        *(f"  {line}" for line in doc.bad.splitlines()),
        "",
        "Recommended config:",
        *(f"  {line}" for line in doc.good.splitlines()),
        "",
        "Remediation:",
        f"  {doc.remediation}",
        "",
        "Auditable inline suppression (when intentional):",
        f"  # qvm-guard: ignore {doc.rule_id} -- <safety-case-or-ticket-id>",
        "",
        f"QNX 8.0 docs: {doc.doc_url}",
    ]
    return "\n".join(lines)


def render_rules_list() -> str:
    lines = [f"QVM Guard rule catalog ({len(RULE_DOCS)} rules)", ""]
    by_category: dict[str, list[RuleDoc]] = {}
    for rule_id in sorted(RULE_DOCS):
        doc = RULE_DOCS[rule_id]
        by_category.setdefault(doc.category, []).append(doc)
    for category, docs in by_category.items():
        lines.append(f"{category}:")
        for doc in docs:
            lines.append(f"  {doc.rule_id}  [{doc.severity:18}]  {doc.title}")
        lines.append("")
    lines.append("Run 'qvm-guard explain <RULE>' (for example 'qvm-guard explain QVM004') for details.")
    return "\n".join(lines)
