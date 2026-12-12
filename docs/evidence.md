# QVM Guard — QNX evidence

QVM Guard is a host-side tool that reads and validates QNX Hypervisor 8.0 `.qvmconf` files. It does not need a running QNX target to lint a configuration; that is the point of a pre-flight tool. The QNX-specific evidence is the configuration syntax and the rules, which are taken from the QNX Hypervisor 8.0 User's Guide.

## QNX configuration features parsed

| Feature | QVM Guard handling | QNX documentation |
|---|---|---|
| `system <name>` must be first | QVM001 | [VM configuration syntax](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_syntax.html) |
| `ram` / `rom` before components that use memory | QVM002 | [Exceptions](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_syntax.html) |
| `cpu` creates a vCPU; `cluster` / `runmask` pins it | model + QVM004, QVM005 | [`cpu` option](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/cpu.html) |
| `sched priority [r\|f\|o]` and sporadic form | QVM006 | [`cpu` option](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/cpu.html) |
| Two vCPUs on one pCPU can starve a guest | QVM004 | [vCPUs and hypervisor performance](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/perform/vcpu.html) |
| `ram [start,]length`, `rom`, `reserve loc` | QVM007, QVM008 | [`ram` option](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/ram.html) |
| `load` copies an image into guest memory | QVM002, QVM013 | [VM configuration file example](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_file.html) |
| `vdev <type>` context with `loc`, `intr`, `name`, `hostdev`, `peer` | model + QVM011, QVM012, QVM014 | [Virtual devices](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/virt/vdevs.html) |
| `pass` physical devices into a guest | model + QVM009, QVM018 | [VM Configuration Reference](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/vm.html) |
| `hostdev` ownership | QVM009, QVM010 | [Pass-through devices](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/pass.html) |
| `qvm-check` host support | helper script | [`qvm-check`](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/utils/qvm-check.html) |

## Rules and why they matter

### QVM004 — vCPUs sharing a pCPU

QNX documents this directly:

> "Multiple vCPUs pinned to a single pCPU may cause unexpected behavior in the guest: timeouts or delays might not behave as expected, or spin loops might never return, etc. Assigning different priorities to the vCPUs might exacerbate the problem; for example, the vCPU might never be allowed to run."

QVM Guard models `cluster`/`runmask` assignments, intersects the resulting pCPU sets, and raises a **critical** finding when vCPUs from different VMs or with different priorities share a pCPU. The fix engine moves the lower-priority vCPUs to free pCPUs.

### QVM008 — guest RAM above host memory

Each VM's `ram`/`rom` is guest-physical memory. Cross-VM guest-physical overlap is normal: each qvm process maps its guest RAM into host memory. What is not normal is the **sum** of guest RAM exceeding the host budget. QVM Guard checks the sum against `host.memory_bytes`.

### QVM009 — duplicate host device ownership

A physical device passed through with `hostdev` can only be owned by one VM at a time. QVM Guard builds the claim map from `vdev hostdev` and `pass hostdev`, and flags a **critical** conflict when two VMs claim the same path. The fix engine reassigns a free device of the same type from the host manifest.

### QVM001/QVM002 — ordering rules

The QNX docs call out two ordering exceptions:

- `system` must be the first entry.
- `ram`/`rom` must be specified before components that use the memory, such as `load`.

QVM Guard checks both statically.

### QVM011/QVM012 — device address and interrupt conflicts

QNX's rule is: "Don't install two things that try to respond to the same physical address." QVM Guard checks numeric `loc` ranges inside one VM and verifies that `intr` names refer to a controller defined in the same VM (or `apic`/`gic`).

## What requires QNX

The following are intentionally host-side and do not require QNX:

- Parsing `.qvmconf` syntax and contexts.
- Building the host/VM resource model.
- Linting ordering, pinning, memory, device, and interrupt conflicts.
- Simulating fixed-priority vCPU scheduling against periodic workloads.
- Generating the HTML report, Gantt timelines, and normalized fixed configs.

The following optional evidence requires a QNX Hypervisor host:

- `qvm-check` reports that the host supports QNX hypervisor operation.
- `qvm @ config.qvmconf` starts a VM and validates the full runtime configuration.
- A `dryrun` config initializes the VM and exits before launching the guest.

`qnx/validate-with-qvm.sh` is provided for that step. If no hypervisor-capable host is available, the tool remains a valid host-side analyzer; the static rules are the deliverable.

## Scheduling what-if model

The simulator is a design-time model, not a QNX timing claim. It uses the vCPU priority and pCPU placement from the configuration plus a periodic workload per vCPU (period, execution time, deadline). On each pCPU it runs a fixed-priority preemptive schedule: the highest-priority ready vCPU executes; jobs that pass their deadline are counted as misses.

This is the direct consequence of QNX's warning that multiple vCPUs on one pCPU can cause timeouts, delays, and spin loops, and that different priorities can starve a vCPU. The model uses fixed-priority preemption with FIFO within equal priority; it deliberately excludes interrupts, host threads, cache effects, and the guest scheduler. The report states those limits so the Gantt is read as a placement comparison, not a certificate.

Relevant QNX documentation:

- [vCPUs and hypervisor performance](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/perform/vcpu.html)
- [`cpu` scheduling options](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/cpu.html)
- [Scheduling in a QNX virtual environment](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/virt/sched.html)

The simulator is covered by tests: the broken demo placement misses 10/10 deadlines for `infotainment-vm/vCPU0`; the fixed placement misses none.

## Compatibility fixture

QNX's documented VM configuration example is copied verbatim into `examples/qnx-docs/qnx8-x86_64-guest.qvmconf`. The test suite asserts that QVM Guard parses it, sees two vCPUs and eight vdevs (including two `8259` instances), and produces no critical, error, or warning findings.

This is the guard against a linter that only understands its own synthetic config.

## Demo evidence

`examples/mixed-criticality/` contains three realistic `.qvmconf` files and a synthetic host manifest:

- `safety-vm`: 2 vCPUs on pCPU 0/1, priority 10, 2 GB.
- `infotainment-vm`: 2 vCPUs both on pCPU 0, priorities 5 and 6, 14 GB.
- `cluster-vm`: 2 vCPUs on pCPU 6/7, 1 GB, shares `/dev/qvmdisk0` with infotainment.

Expected findings:

| Rule | Severity | Why |
|---|---|---|
| QVM004 | critical | pCPU 0 is shared by three vCPUs with different priorities |
| QVM008 | error | 2 GB + 14 GB + ~1 GB > 16 GB host RAM |
| QVM009 | critical | `/dev/qvmdisk0` is claimed by two VMs |
| QVM013 | warning | guest image paths are not present in the example tree |

With `workloads.json`, pCPU 0 must supply 300 + 400 + 400 = 1100 µs per 1 ms period. The scheduler reports `infotainment-vm/vCPU0` missing all 10 deadlines in the 10 ms horizon. The fixed placement reports zero deadline misses.

The fix engine produces a clean configuration with no critical/error findings.
