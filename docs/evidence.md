# QVM Guard — QNX evidence

QVM Guard is a host-side tool that reads and validates QNX Hypervisor 8.0 `.qvmconf` files. It does not need a running QNX target to lint a configuration; that is the point of a pre-flight tool. The QNX-specific evidence is the configuration syntax and the rules, taken from the QNX Hypervisor 8.0 User's Guide.

## QNX configuration features parsed

| Feature | QVM Guard handling | QNX documentation |
|---|---|---|
| `system <name>` must be first | QVM001 | [VM configuration syntax](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_syntax.html) |
| `ram` / `rom` before components that use memory | QVM002 | [Exceptions](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_syntax.html) |
| `cpu` creates a vCPU; `cluster` / `runmask` pins it | model + QVM004, QVM005 | [`cpu` option](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/cpu.html) |
| `sched priority [r\|f\|o]` and sporadic form | QVM006 + simulator policy (default RR, configurable quantum; `f` FIFO, `o` RR) | [`cpu` option](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/cpu.html) |
| `partition <name>` (APS) | parsed on vCPUs + QVM030 | [`cpu` option](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/cpu.html) |
| vCPUs sharing one pCPU | QVM004, QVM030 | [vCPUs and hypervisor performance](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/perform/vcpu.html) |
| `ram [start,]length`, `rom`, `reserve loc` | QVM007, QVM008 | [`ram` option](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/ram.html) |
| `load` copies an image into guest memory | QVM002, QVM013 | [VM configuration file example](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_file.html) |
| `vdev <type>` with `loc`, `intr`, `name`, `hostdev`, `peer` | model + QVM011, QVM012, QVM014 + QVM031 peer topology | [Virtual devices](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/virt/vdevs.html) |
| `vdev shmem` `create` / `allow` / `deny` | parsed + QVM031 (rejects ambiguous allow+deny mix); reported in HTML/JSON | [`vdev shmem`](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vdev_ref/vdev_shmem.html) |
| `vdev virtio-net` `peer` | parsed + QVM031 (dangling, one-sided, >2 endpoints, safety↔best-effort warning) | [`vdev virtio-net`](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vdev_ref/vdev_virtio-net.html), [guest-to-guest](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/network/guest2guest.html) |
| `@file` config fragments | expanded relative to the including file, recursive with cycle detection | QNX configuration file conventions |
| `[blob_type] pass [loc …] [intr …]` | model + QVM009, QVM010 | [Pass-through devices](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/pass.html) |
| `pass loc mem:region,length,attrs[=host]` | host-range overlap model | [Pass-through devices](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/pass.html) |
| `pass loc pci:…` | host PCI function ownership | [Pass-through devices](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/pass.html) |
| `pass intr guest_intr[,u][=host_vector]` | host-vector conflict model | [Pass-through devices](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/pass.html) |
| `pass devid:guest_base,length[=host_base]` | Device ID range conflict model | [Pass-through devices](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/pass.html) |
| `qvm-check` host support | helper script | [`qvm-check`](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/utils/qvm-check.html) |

## Rules and why they matter

### QVM004 — vCPUs sharing a pCPU

QNX documents the hazard for vCPUs **inside one VM**: multiple vCPUs pinned to a single pCPU can behave unexpectedly — timeouts, delays, spin loops — and different priorities can make the problem worse, to the point where a vCPU is never allowed to run.

QVM Guard models `cluster`/`runmask` assignments and intersects the resulting pCPU sets. The extension across VMs is deliberate: the host scheduler does not know which guest a vCPU belongs to.

Severity is criticality-aware:

- **critical** when a best-effort vCPU is at or above a safety vCPU's priority on the same pCPU;
- **warning** when safety and best-effort share a pCPU but safety is above them — the priority order is correct, but sharing can still add interference;
- **warning** when a safety or best-effort vCPU has no explicit `sched` priority, because the default cannot be compared safely;
- **warning** when only best-effort vCPUs share a pCPU;
- **critical** for multiple safety vCPUs with different priorities, **warning** if their priorities match;
- with no `criticality` map, different priorities or multiple VMs are critical.

The demo makes the consequence explicit: a best-effort VM at priorities 12/11 preempts the safety VM at priority 10 on a pCPU that is only 90% utilised. The safety job completes at 900 µs against a 500 µs deadline. The fixer isolates the best-effort vCPUs; the checked-in reference also uses isolation.


### QVM008 — guest RAM above the host budget

Each VM's `ram`/`rom` is guest-physical memory. Cross-VM guest-physical overlap is normal: each qvm process maps its guest RAM into host memory. What is not normal is the **sum** of guest RAM exceeding the host budget.

QVM Guard subtracts `host.reserve_bytes` first. The demo host is 16 GiB with a 1 GiB reserve, so the guest budget is 15 GiB and 17 GiB of guest RAM is an error. The fixer trims in MiB-aligned steps and reports the reduction. The checked-in fixed reference leaves 1 GiB of the budget unused rather than landing exactly at 100%.

### QVM009 — real pass-through conflicts

`pass` assigns a host resource to a guest. QVM Guard parses:

- `pass loc mem:region,length,attrs[=host_location]`;
- `pass loc pci:[domain:]bus:device.function[=host_bdf]`;
- `pass intr guest_intr[,u][=host_vector]`;
- `pass devid …` and the optional `[blob_type]` prefix (`acpi`, `fdt`, `guest`, `data`, `raw`, `initrd`), plus inline and indented option forms.

QVM009 is critical when:

- two VMs' host physical ranges overlap;
- the same host PCI function is passed to two VMs;
- the same explicit host interrupt vector is passed to two VMs;
- the same device ID range is passed to two VMs.

Memory-mapped `mem:` ranges and x86 `io:` port ranges are tracked separately; overlapping numbers in those two address spaces are not a conflict. Guest interrupt numbers are per-VM. Two guests may both use guest IRQ 57 safely; only an explicitly pinned **host** vector is a cross-VM conflict. An early version got this wrong and flagged guest IRQ numbers; the rule now keys only on `host_vector`, and tests cover both cases.

### QVM028 — shared emulated-vdev backing file

`vdev virtio-blk hostdev /dev/hd1t178` is an **emulated** block device whose backend is a host file or block device. It is not hardware pass-through. Two VMs can point at the same path, but concurrent writes can corrupt it. QVM028 is a warning, not a false “passthrough” critical. If every owner uses the read-only form `<path`, the warning is suppressed. QVM010 covers the same resource being used twice inside one VM.

### QVM029 — guest memory vs vdev/pass mappings and x86 LAPIC

`qvm dryrun` caught the original synthetic memory maps: placing guest RAM at `0x80000000,2G` covers `0xfee00000`, the x86 LAPIC page, and covered an IOAPIC `loc 0xf8000000`. QVM007 only compared memory regions against each other and QVM011 only compared vdev locations against each other, so QVM Guard missed the cross-category collision. QVM029 now flags any vdev `loc` or `pass` guest mapping that overlaps guest RAM/ROM, and on x86_64 flags RAM/ROM overlapping the LAPIC page `0xfee00000-0xfee00fff`. The example scenarios use split x86_64 maps (low RAM below `0xc0000000` plus high RAM at `0x100000000`) so the LAPIC/IOAPIC pages stay free. Legacy `8259` vdevs at low I/O-port addresses (`0x20`, `0xa0`) are exempt.

### QVM030 — APS partition isolation on shared pCPUs

QNX Hypervisor's `cpu ... partition <name>` places the vCPU thread in a host APS partition; without it the thread inherits the qvm process's startup partition. QVM030 is warning when safety and best-effort vCPUs share a pCPU and at least one lacks an explicit partition (APS cannot isolate budgets), error when safety and best-effort share the same partition name on a shared pCPU, and warning when multiple VMs on one pCPU reuse the same explicit partition name without a safety classification. Distinct explicit partitions clear the rule. (QNX 8.0 targets may not implement APS; the rule is about configuration isolation and is worded accordingly.)

### QVM031 — virtual network peers, shmem restrictions, and host/guest endpoints

QNX guest-to-guest networking exposes each named `virtio-net` vdev at `/dev/qvm/<system>/<name>`; each side points `peer` at the other full path. Host `vdevpeer` links (`/dev/vdevpeers/...`) are point-to-point between one guest and the host stack. QVM031 reports:

- error when a `/dev/qvm/...` peer does not resolve to a named virtio-net in the matching VM, or points to itself;
- error when a guest-to-guest vdev has no `name` (its endpoint cannot exist);
- warning when a link is one-sided (the target does not point back to the source endpoint), which is a dangling peer with only one configured VM endpoint;
- error when more than one VM references the same host `/dev/vdevpeers/...` path or more than one link targets the same endpoint (point-to-point violation);
- warning for a peer crossing safety and best-effort criticality;
- error when one `vdev shmem` mixes `allow` and `deny`, because QNX implicitly adds `deny *` with `allow` and `allow *` with `deny`.

### QVM001/QVM002 — ordering rules

The QNX docs call out two ordering exceptions:

- `system` must be the first entry.
- `ram`/`rom` must be specified before components that use the memory, such as `load`.

QVM Guard checks both statically.

### QVM011/QVM012 — device address and interrupt conflicts

QNX's rule is: "Don't install two things that try to respond to the same physical address." QVM Guard checks numeric `loc` ranges inside one VM and verifies that `intr` names refer to a controller defined in the same VM (or the built-in `apic`/`gic` controller names).

## What requires QNX

The following are intentionally host-side and do not require QNX:

- Parsing `.qvmconf` syntax and contexts.
- Building the host/VM resource model.
- Linting ordering, pinning, memory, pass-through, device, and interrupt conflicts.
- Simulating fixed-priority vCPU scheduling against periodic workloads.
- Generating the HTML report, Gantt timelines, and minimal fixed diffs.

The following optional evidence requires a QNX Hypervisor host:

- `qvm-check` reports that the host supports QNX hypervisor operation.
- `qvm @ config.qvmconf` starts a VM and validates the full runtime configuration.
- A `dryrun` config initializes the VM and exits before launching the guest.

`qnx/validate-with-qvm.sh` is provided for that step. If no hypervisor-capable host is available, the tool remains a valid host-side analyzer; the static rules are the deliverable.

## Scheduling what-if model

The simulator is a design-time model, not a QNX timing claim. It uses the vCPU priority, policy, and affinity set from the configuration plus a periodic workload per vCPU (period, execution time, deadline), and models QNX Sporadic Server and APS sliding-window budgets. It assigns ready vCPUs to pCPUs globally:

- highest priority first, one vCPU per pCPU;
- a vCPU stays on its previous pCPU when possible and may migrate within its affinity;
- equal priority defaults to QNX round-robin with a configurable timeslice (default 4000 µs); explicit `f` is FIFO and `o` is treated as round-robin;
- jobs that complete after the deadline are counted as **late**; jobs with no completion in the horizon are **unfinished**; both are deadline misses;
- `simulate` exits 2 only for safety-critical misses when a `criticality` map is present.

The model optionally charges context-switch overhead with `--switch-overhead-us`, but deliberately excludes hardware interrupts, host service threads, cache/bus effects, and the guest scheduler. The report states those limits so the Gantt is read as a placement comparison, not a certificate.

Relevant QNX documentation:

- [vCPUs and hypervisor performance](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/perform/vcpu.html)
- [`cpu` scheduling options](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/cpu.html)
- [Scheduling in a QNX virtual environment](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/virt/sched.html)

## QNX 8.0 parser fidelity

| QNX rule | QVM Guard behavior |
|---|---|
| Bare addresses are hexadecimal; bare lengths are decimal | `parse_address` vs `parse_length`; `0x`/`0d` override; malformed values are QVM027 |
| `ram`/`rom` before `load` | QVM002 |
| An `intr` controller should be declared before use | QVM023; reported as declaration order, not as a claim about qvm's parser implementation |
| Repeated scalar options | QVM022 warning; QVM Guard **assumes** the last value wins and says so |
| `$env{var}`, `$asinfo_start{name}`, `$asinfo_length{name}` | Resolved from the environment / `host.json`; unresolved tokens reported as QVM026 |
| x86-only vs ARM-only vdevs | QVM024/QVM025 when `host.json` declares `arch` |
| `[blob_type] pass` with `loc`/`intr` | Parsed in block and inline forms; repeated `loc`/`intr` in one pass accumulate, and cross-VM host conflicts are QVM009 |
| `vdev hostdev` is an emulated backend | QVM028 warning for a shared writable path, not QVM009 |

## Why `qvm dryrun` is not enough

`qvm dryrun` initializes **one VM** and exits before launching the guest. It therefore cannot see a collision between two or three separately valid `.qvmconf` files.

`examples/dryrun-contrast/` contains three files that each lint clean on their own. Combined, they produce:

- QVM004 — safety and infotainment pin a vCPU to pCPU 0 with different priorities.
- QVM009 — the same host physical range is passed to two VMs.
- QVM009 — the same explicit host interrupt vector (57) is passed to two VMs.
- QVM028 — infotainment and cluster share a writable vdev backing path.
- QVM030 — safety and best-effort share pCPU 0 without APS partitions.
- QVM003 — three vCPUs on a two-pCPU host.

This is the system-level gap QVM Guard fills. The optional `qnx/validate-with-qvm.sh` can capture the per-VM `dryrun` half on a QNX host; QVM Guard provides the cross-VM half, and `qvm-guard verify --qvm-dryrun-log ...` renders both verdicts side by side.

## Verification

- 289 unit tests, including a 1-to-1 failing/passing fixture matrix for all 31 rules, APS/Sporadic/WCRT engine tests, all 4 `init` board scaffolds, local `studio` API, PR Markdown diff, CLI auto-discovery/`explain`, and affinity/migration scenarios.
- QNX's documented VM configuration example is parsed with zero critical/error/warning findings.
- Fuzzing: 1,000,000 parser inputs and 10,000 model inputs, 0 crashes (fixed seed).
- SARIF 2.1.0 output for GitHub Code Scanning.
- The scheduling what-if is covered by tests: broken placement 10/10 safety misses, fixed placement 0.

## Multi-pCPU affinity and migration

QNX vCPUs can be pinned to a cluster/runmask or allowed to float across a set of pCPUs. `examples/affinity-starvation/` models the dangerous case: the safety VM's vCPU is pinned to pCPU 0, while two best-effort infotainment vCPUs have affinity `{0,1}` and higher priorities. The global scheduler runs the infotainment vCPUs on pCPU 0 and 1; pCPU 3 sits idle; safety waits 350 µs, runs from 350 to 550 µs, and misses its 500 µs deadline on all 10 jobs. The fix pins the infotainment vCPUs to pCPU 1 and 3 and keeps the safety VM on pCPU 0.

This is the hypervisor placement layer above thread-level scheduling. Thread-level schedulability analysis addresses the guest; QVM Guard addresses the platform placement.

## Compatibility fixture

QNX's documented VM configuration example is copied into `examples/qnx-docs/qnx8-x86_64-guest.qvmconf`. The test suite asserts that QVM Guard parses it, sees two vCPUs and eight vdevs (including two `8259` instances), and produces no critical, error, or warning findings.

This is the guard against a linter that only understands its own synthetic config.

## Demo evidence

`examples/mixed-criticality/` contains three realistic `.qvmconf` files and a synthetic host manifest:

- `safety-vm`: 2 vCPUs on pCPU 0/1, priority 10, 2 GiB.
- `infotainment-vm`: 2 vCPUs both on pCPU 0, priorities 12 and 11 (above safety's 10), 14 GiB.
- `cluster-vm`: 2 vCPUs on pCPU 6/7, ~1 GiB, shares `/dev/hd1t178` as an emulated backend with infotainment.

Expected findings:

| Rule | Severity | Why |
|---|---|---|
| QVM004 | critical | pCPU 0 is shared by three vCPUs; best-effort vCPUs outrank safety |
| QVM008 | error | 2 GiB + 14 GiB + ~1 GiB > 15 GiB budget (16 GiB host − 1 GiB reserve) |
| QVM028 | warning | `/dev/hd1t178` backs emulated vdevs in two VMs |
| QVM030 | warning | safety and best-effort share pCPU 0 without distinct APS partitions |

With `workloads.json`, pCPU 0 must supply 200 + 350 + 350 = 900 µs per 1 ms period — 90%, not 110%. The best-effort infotainment vCPUs (priorities 12/11) run before `safety-vm/vCPU0` (priority 10); safety runs from 700 to 900 µs and misses its 500 µs deadline on all 10 jobs. The jobs are late, not unfinished. The fixed placement reports zero deadline misses.

The fix engine produces a clean configuration with no critical/error/warning findings.
