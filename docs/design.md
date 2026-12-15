# QVM Guard — Design

## Problem

A QNX Hypervisor system is assembled from multiple hand-written `.qvmconf` files. The configuration is effectively a description of virtual hardware: vCPUs, RAM/ROM regions, vdevs, interrupts, PCI/host pass-through, and host backing paths. A mistake can be valid syntax but still produce a system that boots and then misbehaves:

- Two vCPUs pinned to the same pCPU, especially with different priorities.
- More vCPUs than pCPUs, causing guest exits and unpredictable latency.
- Total guest RAM above host memory.
- The same host physical range, PCI function, or interrupt vector passed through to two VMs.
- The same host file used as the backing store for emulated vdevs in two VMs.
- Overlapping MMIO regions inside a VM.
- A vdev interrupt referring to a missing IOAPIC/vGIC.
- `load` before `ram`, or `system` not first.

`qvm` catches some invalid configurations at process start. It does not give a pre-flight, cross-VM resource view, and it does not flag configurations that are legal but risky.

## Goals

1. Parse QNX Hypervisor 8.0 `.qvmconf` files, including contexts and repeated options.
2. Build a host + VM resource model (pCPUs, clusters/runmasks, memory, PCI/host devices, MMIO, interrupts).
3. Run deterministic lint rules with clear severities and fixes.
4. Generate a static HTML topology report and a machine-readable JSON result.
5. Support CI (`--format json`, exit codes) and a `fix` mode for safe, deterministic repairs.
6. Simulate fixed-priority preemptive vCPU scheduling against periodic workloads and show deadline misses as a Gantt timeline.
7. Ship a realistic mixed-criticality demo and a short codelab.

## Non-goals (MVP)

- Running `qvm` or booting a guest (optional evidence, not required).
- A certified QNX timing guarantee. The scheduler is a design-time model, not a replacement for measurement.
- Full coverage of every QNX Hypervisor option. Unknown options are preserved as tokens, never silently dropped; unknown vdev types are reported as QVM015 info.
- A general-purpose YAML/INI linter. The value is the QNX resource model and rules.

## Architecture

```
.qvmconf files ──► parser ──► directive AST
                                  │
host.json ────────────────────────┤
                                  ▼
                           resource model
                        (host + VMs + devices)
                                  │
              ┌───────────────────┼───────────────────┐
              ▼                   ▼                   ▼
          rule engine       scheduler simulator    fix engine
              │                   │                   │
              └───────────┬───────┴───────────────────┘
                          ▼
              CLI / JSON · HTML topology · Gantt · diff
```

`workloads.json` supplies the period, execution time, and deadline per vCPU. The
scheduler is a separate pure function over the resource model, so the rule engine
and the timeline can be tested independently.

### Parser

- Line-oriented, supports `#` comments and blank lines.
- Tokens are whitespace-separated; quoted strings are preserved as one argument.
- Options can establish contexts (`system`, `cpu`, `vdev`, `pass`).
- A directive stores its context path, option name, arguments, source file, and line number.
- Repeated options in a context are preserved in order; the model assumes the last scalar value wins and QVM022 makes that assumption visible.
- Unknown vdev types are preserved and reported as `QVM015` info; unknown options are preserved as tokens.
- `@file` include fragments are expanded relative to the including file (recursively, with cycle detection and parse errors for missing/cyclic includes).
- Inline `# qvm-guard: ignore QVM004 -- reason` comments (same line or line above a directive) are scanned separately from parsing; `--ignore` supplies CI-level suppressions. Suppressed findings remain available for audit in text, JSON, HTML, and SARIF output.
- `vdev shmem` stores `create` objects and `allow`/`deny` patterns; `vdev virtio-net` stores its `name` and `peer` path.

### Resource model

Host manifest (`host.json`):

- `pcpus`: number of physical CPUs.
- `clusters`: map of cluster name to pCPU list.
- `memory_bytes`: host RAM.
- `reserve_bytes`: RAM reserved for the host; the guest budget is `memory_bytes - reserve_bytes`.
- `devices`: host paths available to vdevs (`/dev/hd1t178`, `/dev/vdevpeers/vp0`, etc.).
- `arch`: `x86_64` or `aarch64`, used for architecture-vdev checks.
- `asinfo`: optional `$asinfo_start{name}` / `$asinfo_length{name}` values.
- `criticality`: optional VM-name to `safety` / `best-effort` map; the fixer keeps safety vCPUs when resolving a shared-pCPU conflict.

`qvm-guard host --from-qnx <dump>` builds a manifest from real QNX output instead of a hand-written file: it parses `pidin info` (`ProcessorN:`, `FreeMem`), `pidin syspage=cluster` cluster names/cpumasks, `pidin syspage=asinfo` address ranges (RAM total and asinfo substitution values), and the architecture string. `qnx/runtime/qnx-tier1-console.log` is a tested input.

VM model:

- `system` name.
- vCPUs: cluster/runmask, pCPU set, scheduling priority/policy, and APS `partition`.
- Memory: RAM/ROM/reserve ranges in guest-physical address space.
- vdevs: type, name, `loc`, `intr`, `hostdev`, `peer`, `reg`; `shmem` objects and allow/deny lists.
- Pass-through: real `pass loc mem:/pci:`, `pass intr`, and `devid` claims.
- Host backends: `vdev hostdev` paths used by emulated devices.

### Scheduling simulator

`workloads.json`:

```json
{
  "horizon_us": 10000,
  "vms": {
    "infotainment-vm": {
      "vcpus": {
        "0": {"period_us": 1000, "exec_us": 350, "deadline_us": 1000}
      }
    }
  }
}
```

Each vCPU has an affinity set derived from its `cluster`/`runmask`:

- A single-pCPU cluster is a fixed affinity `{n}`.
- A multi-pCPU cluster is an affinity set, e.g. `{0,1}`; the vCPU may migrate.
- A floating vCPU has affinity over all host pCPUs.

The simulator models a periodic job per vCPU: release at `period` multiples,
`exec_us` budget, deadline `release + deadline_us`. At each microsecond it assigns
ready vCPUs to free pCPUs globally:

- highest priority first; equal priority uses QNX round-robin with a configurable timeslice (`--rr-quantum-us`, default 4000 µs); explicit `f` is FIFO and `o` is treated as round-robin;
- at most one vCPU per pCPU per tick;
- a vCPU stays on its previous pCPU when that pCPU is free and in its affinity,
  otherwise it may migrate to another allowed pCPU;
- if no pCPU in its affinity is free, the job waits.

It emits merged timeline segments and per-task statistics (jobs, on-time, late,
unfinished, deadline misses, runtime, max response). A job that completes after
its deadline is late; one that never completes in the horizon is unfinished. This is what makes the affinity-starvation case visible:
the safety vCPU can be blocked on pCPU 0 while pCPU 3 is idle.

The simulator is tick-based at 1 µs resolution, not discrete-event. Interrupts,
host threads, cache effects, context-switch cost, and the guest scheduler are out
of scope; the report states this explicitly.

### Rule catalog

| ID | Severity | Rule |
|---|---|---|
| QVM001 | error | `system` must be the first entry and present |
| QVM002 | error | `ram`/`rom` must appear before `load` |
| QVM003 | warning | vCPU count exceeds host pCPU count |
| QVM004 | critical/warning | multiple vCPUs pinned to one pCPU; critical for unsafe priority order, warning for other safety sharing or unspecified priority |
| QVM005 | error | `cluster`/`runmask` references an undefined pCPU or cluster |
| QVM006 | error | scheduling priority outside 1–255 |
| QVM007 | error | guest RAM/ROM/reserve ranges overlap inside one VM |
| QVM008 | error | total guest RAM exceeds the host budget after `reserve_bytes` |
| QVM009 | critical | a host range, PCI function, interrupt vector, or device ID is passed through to multiple VMs |
| QVM010 | warning | a pass-through resource is used twice inside one VM |
| QVM011 | error | two vdev `loc` regions overlap inside one VM |
| QVM012 | error | `intr` references an undefined vdev name |
| QVM013 | warning | `load`/`initrd` path does not exist (when a root is provided) |
| QVM014 | warning | duplicate vdev name inside one VM |
| QVM015 | info | unknown vdev type (type-specific checks skipped) |
| QVM016 | info | no `cpu` entries: qvm defaults to one vCPU |
| QVM017 | warning | floating vCPUs exceed available pCPUs |
| QVM018 | warning | vdev `hostdev` is not present in the host manifest |
| QVM019 | error | duplicate `system` name across config files |
| QVM020 | error | duplicate `name` option inside one context |
| QVM021 | error | parser error (unexpected token) |
| QVM022 | warning | repeated scalar option is shadowed in the same context |
| QVM023 | error | `intr` references a controller declared later |
| QVM024 | error | x86-only vdev used on an ARM host |
| QVM025 | error | ARM-only vdev used on an x86 host |
| QVM026 | warning | unresolved textual substitution |
| QVM027 | error | malformed numeric value |
| QVM028 | warning | two VMs use the same host file as an emulated vdev backend |
| QVM029 | error | guest RAM/ROM overlaps a vdev or pass mapping, or the x86 LAPIC |
| QVM030 | warning/error | safety + best-effort share a pCPU without explicit APS partitions (warning), or collision on a shared partition name (error/warning) |
| QVM031 | error/warning | unresolved/one-sided/multi-VM virtio-net peer topology, cross-criticality peer warning, or shmem allow+deny ambiguity |

Severities are stable and documented; there are 31 rules. Rules are pure functions over the model, so they are easy to test and extend.

### CLI

```
qvm-guard lint <config-dir-or-files> --host host.json [--root image-root] [--ignore QVM004]
qvm-guard lint ... --format json|sarif
qvm-guard report ... [--workloads workloads.json] [--qvm-dryrun-log dryrun.log] --html report.html
qvm-guard simulate ... --workloads workloads.json [--rr-quantum-us 4000] [--format json]
qvm-guard diff <before> <after> [--host host.json] [--format json]
qvm-guard verify ... --qvm-dryrun-log dryrun.log [--html report.html]
qvm-guard fix ... --out fixed/
qvm-guard host --out host.json
qvm-guard host --from-qnx pidin-dump.txt --out host.json
qvm-guard demo
qvm-guard demo --scenario affinity
```

Exit codes: `0` clean/info, `1` warnings, `2` errors/critical. `diff` returns 2 when newly introduced findings include critical/error or safety deadline misses regress, 1 for new warnings, 0 otherwise. `verify` returns 2 when the dryrun log has a failure or static findings are critical/error. Suppressed findings do not affect exit codes but are reported for auditability.

### Visual report

A self-contained static HTML file:

- Host CPU columns with vCPU assignments, colored by VM and priority.
- Conflict badges on shared pCPUs.
- A memory budget bar (guest total vs. host budget after `reserve_bytes`).
- Host-path table with used-by-VM status; shared writable vdev backends are warnings, not pass-through conflicts.
- Findings list with file/line references and fix hints, plus suppressed findings for audit.
- Runtime vs system verification panel when `--qvm-dryrun-log` is supplied: per-VM `qvm dryrun` verdict side-by-side with the system-level QVM Guard verdict and per-VM log entries.
- Shared-memory vdev summary when `vdev shmem` entries are present.
- No external network dependencies.

### Fix engine

Deterministic fixes only:

- Reassign a conflicting vCPU cluster to a free pCPU cluster only when QVM004 is present; a clean config is not rewritten.
- Prefer keeping a `safety` VM on its pCPU (from the host `criticality` map) and move the best-effort vCPUs.
- Move a duplicate writable vdev `hostdev` to a free device of the same type.
- Trim RAM in MiB-aligned steps to fit the host budget.
- Apply edits to the original lines, preserving comments and formatting.

Pass-through conflicts are reported but not rewritten: choosing which VM loses a physical device is a design decision. Everything else gets a suggestion, not an automatic edit. `fix` always writes a diff and never modifies the input in place.

## Demo scenario

`examples/mixed-criticality/` models a typical automotive system:

- `safety.qvmconf`: QNX OS for Safety, 2 vCPUs pinned to pCPU 0 and 1, priority 10, 2 GiB.
- `infotainment.qvmconf`: Linux/Android guest, both vCPUs mistakenly pinned to pCPU 0 with priorities 12 and 11, above the safety VM's priority 10, 14 GiB.
- `cluster.qvmconf`: QNX instrument cluster, 2 vCPUs on pCPU 6 and 7, 1 GiB, shares `/dev/hd1t178` with infotainment.

Expected findings:

- QVM004 critical: infotainment vCPUs share pCPU 0 with the safety vCPU, and their higher priorities let them preempt it.
- QVM008 error: 2 + 14 + 1 = 17 GiB > 15 GiB guest budget (16 GiB host minus 1 GiB reserve).
- QVM028 warning: `/dev/hd1t178` is the writable backing path for emulated vdevs in both infotainment and cluster.
- QVM030 warning: safety and best-effort share pCPU 0 without distinct APS partitions.

`workloads.json` adds a periodic workload per vCPU:

| VM | vCPU | Period | Exec | Deadline |
|---|---|---|---|---|
| safety-vm | 0, 1 | 1 ms | 200 µs | **500 µs** |
| infotainment-vm | 0, 1 | 1 ms | 350 µs | 1 ms |
| cluster-vm | 0, 1 | 1 ms | 200 µs | 1 ms |

On the broken placement, pCPU 0 must supply 200 + 350 + 350 = 900 µs per 1 ms period — 90% utilisation, not 110%. The best-effort infotainment vCPUs (priorities 12 and 11) run before `safety-vm/vCPU0` (priority 10); safety runs from 700 to 900 µs and misses its 500 µs deadline on all 10 jobs. The jobs are late, not unfinished. Re-prioritising or isolating produces zero misses.

`examples/mixed-criticality-fixed/` isolates the infotainment vCPUs on pCPU 2/3, reduces RAM to 11 GiB, keeps the cluster on `/dev/hd1t178`, and moves infotainment to `/dev/hd1t179`. This matches the isolation that `qvm-guard fix` produces from the broken config. Keeping both VMs on pCPU 0 with safety above infotainment also meets deadlines, but leaves a QVM004 warning about sharing.

A second scenario, `examples/affinity-starvation/`, models multi-pCPU affinity: the safety vCPU is pinned to pCPU 0, two best-effort vCPUs have affinity `{0,1}`, and pCPU 3 is idle. The global scheduler runs the best-effort vCPUs on pCPU 0/1, delaying safety past its 500 µs deadline while pCPU 3 stays idle; the fix gives each best-effort vCPU its own pCPU. This is the hypervisor placement layer above thread-level scheduling; a single-core thread analyzer cannot represent pCPU 0 vs pCPU 3 or the affinity set `{0,1}`.

## Plan

| Day | Work |
|---|---|
| Dec 9-10 | Parser, model, rules, CLI, report, fixer, tests |
| Dec 11 | QNX docs fixture, codelab, docs, before/after reports |
| Dec 12 | Global SMP/affinity simulator, Gantt report, affinity demo, tests, screenshots |
| Dec 13 | Studio/UI polish if time, final screenshots, video draft |
| Dec 14 | Public repo, video, Devpost submission |
| Dec 15 | Final review and buffer; deadline 00:30 IST Dec 16 |

## QNX evidence

- Real `.qvmconf` syntax from the QNX Hypervisor 8.0 User's Guide.
- Rule citations to QNX docs, especially the vCPU/pCPU warning and the `ram`/`load` ordering exception.
- If QNX Hypervisor can run on a KVM-capable host, include a `qnx/validate-with-qvm.sh` dry-run transcript. Otherwise, the tool remains a valid host-side tool and the docs mapping is the evidence.
- Codelab: "Catch a mixed-criticality QNX Hypervisor bug in 10 minutes."

## Risks

- **Static-only perception.** Mitigate with the scheduling Gantt, QNX's documented sample, doc citations, and a `qvm` dry-run transcript if possible.
- **Simulation overclaim.** The scheduler is a vCPU-only model; the report explicitly excludes interrupts, host threads, cache, and the guest scheduler. Do not call it a QNX timing guarantee.
- **Unknown options.** Preserve and warn; do not claim full coverage.
- **No hypervisor runtime in Colab.** Nested virtualization may be unavailable. The core product does not depend on it; runtime validation is a bonus.
- **Scope creep.** The CLI/report/simulator is v1. The Studio UI is a stretch layer; it must not destabilize the v1 path.
