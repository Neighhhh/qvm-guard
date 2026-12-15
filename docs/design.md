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

1. Parse QNX Hypervisor 8.0 `.qvmconf` files, including contexts, repeated options, `@include` fragments, `$env{}`/`$asinfo_*` substitutions, and inline auditable suppressions.
2. Build a unified host + multi-VM resource model (pCPUs, clusters/runmasks, guest-physical memory maps, PCI/host pass-through, MMIO, interrupts, peers, shmem, and QNX APS partitions) directly from `host.json` or live QNX target output (`host --from-qnx`).
3. Run 31 deterministic QNX-grounded lint rules (`QVM001`–`QVM031`) with clear severities, source-snippet diagnostics, built-in `qvm-guard explain` docs, and SARIF 2.1.0 output.
4. Generate self-contained HTML reports with an Executive Verdict Banner, 3-column SVG System Resource Topology graph, Gantt deadline cutoffs, per-VM Guest-Physical Address Maps, and `qvm dryrun` verification contrast.
5. Support CI gating (`--format json|sarif`, `diff --format text|json|markdown`, exit codes, composite `action.yml`), board scaffolding (`qvm-guard init`), file watching (`qvm-guard watch`), and a multi-strategy conservative fixer (`isolate|reprioritize|aps`, `--dry-run`).
6. Simulate global multi-pCPU preemptive vCPU scheduling — including QNX round-robin defaults, **QNX APS sliding-window budgets with work-conserving free-time borrowing**, **QNX Sporadic Server** depletion/replenishment, optional `--switch-overhead-us`, hyperperiod analysis, and exact analytical **WCRT (RTA) & Slack**.
7. Provide both a zero-dependency local web workbench (`qvm-guard studio`) backed by the Python engine and an offline GitHub Pages interactive sandbox, plus a 15-minute hands-on codelab.

## Non-goals

- Replacing on-target `qvm` execution or booting a guest (real QNX runtime logs are included for `verify` contrast, not required on the developer host).
- Providing a certified QNX timing guarantee. The scheduler is a deterministic design-time model for placement comparison, not a replacement for on-target `tracelogger` / QNX System Profiler measurement.
- Full coverage of every QNX Hypervisor option. Unknown options are preserved as tokens, never silently dropped; unknown vdev types are reported as `QVM015` info.
- A general-purpose YAML/INI linter. The value is the QNX Hypervisor resource model, cross-VM rules, and real-time scheduling layer.

## Architecture

![QVM Guard Architecture](architecture.png)

```
.qvmconf files (@include) ──► context-aware parser ──► directive AST
                                                             │
host.json / host --from-qnx ─────────────────────────────────┤
                                                             ▼
                                                   system resource model
                                              (host + VMs + pCPUs + devices)
                                                             │
                    ┌────────────────────────────┬───────────┴──────────────┐
                    ▼                            ▼                          ▼
           31-rule engine + explain     RT scheduler (SMP/APS/        multi-strategy fixer
                                        Sporadic/WCRT/Slack)          (isolate/reprio/aps)
                    │                            │                          │
                    └────────────────────────────┴────────────┬─────────────┘
                                                              ▼
            CLI snippets · JSON/SARIF · HTML/SVG reports · diff (text/JSON/MD) · studio · action.yml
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
- `aps_partitions` / `aps_window_us`: optional QNX Adaptive Partitioning budgets (`budget_percent`) and sliding-window length in microseconds.
- `criticality`: optional VM-name to `safety` / `best-effort` map; the fixer keeps safety vCPUs when resolving a shared-pCPU conflict.

`qvm-guard host --from-qnx <dump>` builds a manifest from real QNX output instead of a hand-written file: it parses `pidin info` (`ProcessorN:`, `FreeMem`), `pidin syspage=cluster` cluster names/cpumasks, `pidin syspage=asinfo` address ranges (RAM total and asinfo substitution values), `aps show` partition budgets and window sizes, `/dev/` block/serial/peer paths, and the architecture string. `qnx/runtime/qnx-tier1-console.log` is a tested input.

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

- highest effective priority first; equal priority uses QNX round-robin with a configurable timeslice (`--rr-quantum-us`, default 4000 µs); explicit `f` is FIFO, `o` is round-robin, and 5-parameter `s` models **QNX Sporadic Server** (`normal,low,max_repl,period,budget s`) budget depletion to `low_priority` and timed replenishment;
- **QNX APS sliding-window budgets + work-conserving free-time borrowing:** when partitions are declared in `host.json` (`aps_partitions`) and referenced via `cpu ... partition <name>`, in-budget partitions run ahead of out-of-budget partitions across the sliding window (`--aps-window-us`), and out-of-budget partitions still borrow free cycles whenever no in-budget ready job can run;
- optional `--switch-overhead-us` charges context-switch microseconds on vCPU preemptions/switches;
- at most one vCPU per pCPU per tick;
- a vCPU stays on its previous pCPU when that pCPU is free and in its affinity,
  otherwise it may migrate to another allowed pCPU;
- if no pCPU in its affinity is free, the job waits.

It emits merged timeline segments, per-job `deadline_events` (rendered as red dashed cutoff markers on the Gantt), exact **Hyperperiod (`math.lcm`)** detection, and per-task statistics (jobs, on-time, late, unfinished, deadline misses, runtime, max response, exact analytical **WCRT (RTA)** for pinned single-core tasks, and **Slack** = `deadline - worst_case_response`). A job that completes after its deadline is late; one that never completes in the horizon is unfinished. This is what makes both the 90%-load priority-inversion case and the affinity-starvation case visible: the safety vCPU can be blocked on pCPU 0 while pCPU 3 is idle.

The simulator is event-stepped with 1 µs granularity: it jumps between releases, completions, round-robin quanta, APS/sporadic budget events and switch boundaries while preserving the tick-level scheduling order. Hardware interrupts, host service threads, cache/bus effects, and the guest-internal scheduler are out of scope; the report states this explicitly.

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

All analysis commands auto-discover `host.json` and `workloads.json` inside a config directory (override with `--host`/`--workloads`, or opt out with `--no-auto`):

```
qvm-guard init <dir> --board automotive-x86|automotive-arm64|rpi5|qemu-x86 [--no-ci]
qvm-guard lint <dir-or-files> [--host host.json] [--root dir] [--ignore QVM004] [--format text|json|sarif]
qvm-guard explain [RULE] [--list] [--format text|json]
qvm-guard studio [dir] [--port 8765] [--no-open]
qvm-guard watch <dir-or-files> [--interval 0.5] [--once]
qvm-guard report <dir-or-files> [--workloads workloads.json] [--qvm-dryrun-log dryrun.log] --html report.html
qvm-guard simulate <dir-or-files> [--rr-quantum-us 4000] [--aps-window-us 1000] [--switch-overhead-us 0] [--format text|json]
qvm-guard diff <before> <after> [--host host.json] [--format text|json|markdown]
qvm-guard verify <dir-or-files> --qvm-dryrun-log dryrun.log [--html report.html]
qvm-guard fix <dir-or-files> [--strategy isolate|reprioritize|aps] [--dry-run] [--out fixed/]
qvm-guard host --out host.json
qvm-guard host --from-qnx pidin-dump.txt --out host.json
qvm-guard demo [--scenario mixed|affinity]
```

Exit codes: `0` clean/info, `1` warnings, `2` errors/critical (and `simulate` returns `2` on safety-critical deadline misses). `diff` returns `2` when newly introduced findings include critical/error or safety deadline misses regress, `1` for new warnings, `0` otherwise. `verify` returns `2` when the dryrun log has a failure or static findings are critical/error. Suppressed findings do not affect exit codes but are reported for auditability. A bundled composite GitHub Action (`action.yml`) runs lint, SARIF export, optional HTML report, and deadline simulation in CI.

### Visual report & Studio workbench

A self-contained static HTML report (and live local `qvm-guard studio` web workbench backed by the real Python 31-rule engine):

- **Executive Verdict Banner** (`BLOCKED` / `PASS WITH WARNINGS` / `PASS`) summarizing blocking findings, safety deadline misses, and suppressed audit items.
- **3-Column SVG System Resource Topology Graph** linking Guest VMs ↔ Host pCPUs ↔ Host Disks/Pass-Through/Peers/Shmem with red conflict edges.
- **Host CPU columns** with vCPU assignments colored by VM, priority, and conflict badges.
- **Gantt timeline** with vertical red dashed deadline cutoff markers, hyperperiod indicator, APS/Sporadic metadata pills, and per-task **WCRT (RTA)** & **Slack** columns.
- **Per-VM Guest-Physical Address Space Map SVGs** showing RAM/ROM/RESERVE, vdev MMIO, pass-through mappings, and x86 LAPIC (`0xfee00000`) with red overlap highlights.
- **Runtime vs. system verification panel** when `--qvm-dryrun-log` is supplied: per-VM `qvm dryrun` verdict side-by-side with the system-level QVM Guard verdict.
- **Findings table & inline `explain` drawers** with file/line references, fix hints, QNX 8.0 doc links, and suppressed findings for audit.
- **Zero external network dependencies** (runs completely offline).

### Fix engine

Deterministic, comment-preserving line-level repairs with `--dry-run` preview and three strategies (`--strategy isolate|reprioritize|aps`):

- `isolate` (default): keeps `safety` VMs on their pCPUs and moves best-effort vCPUs to free pCPU clusters when `QVM004` is present.
- `reprioritize`: raises safety vCPUs strictly above best-effort vCPUs on shared pCPUs and assigns distinct APS partitions (`safety_aps` / `ivi_aps`).
- `aps`: assigns distinct APS partitions on shared safety/best-effort pCPUs when hardware is core-constrained.
- Moves duplicate writable vdev `hostdev` paths to a free device of the same type (`QVM028`).
- Trims RAM in MiB-aligned steps to fit the host budget (`QVM008`).
- Repairs `system`-first ordering (`QVM001`), `ram`-before-`load` ordering (`QVM002`), and x86 guest RAM overlapping the `0xfee00000` APIC hole (`QVM029`, splitting RAM cleanly around the hole).

Pass-through conflicts (`QVM009`) are reported but never auto-rewritten: choosing which VM loses a physical hardware device is an architectural decision. `fix` always writes a unified diff and never modifies input files in place unless explicitly saved in `qvm-guard studio`.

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

- Real `.qvmconf` syntax and documented sample compatibility (`examples/qnx-docs/qnx8-x86_64-guest.qvmconf`) from the QNX Hypervisor 8.0 User's Guide (`docs/evidence.md`).
- Tier 1 real QNX SDP 8.0 x86_64 target boot under QEMU (`qnx/runtime/qnx-tier1-console.log`), directly ingestible via `qvm-guard host --from-qnx`.
- Tier 2 real QNX Hypervisor 8.0 `qvm-check` (`exit: 0`, `virtualization:enabled`) and 3-VM `qvm dryrun` transcripts (`qnx/runtime/qnx-hypervisor-dryrun-3-vms.log`) proving per-VM `qvm dryrun` passes (`3/3`) while `qvm-guard verify` catches 3 critical cross-VM failures.
- Codelab: "Catch a mixed-criticality QNX Hypervisor bug in 15 minutes" with pre-rendered 1-click Google Colab outputs and 3 interactive challenges.

## Risks & Mitigations

- **Static-only perception.** Mitigated with global SMP/APS/Sporadic/WCRT scheduling simulation, real QNX 8.0 `qvm-check` + 3-VM `qvm dryrun` transcripts, `host --from-qnx` target ingestion, and interactive local/browser studios.
- **Simulation overclaim.** The scheduler is a deterministic vCPU-level design-time model; reports explicitly exclude hardware interrupts, host service threads, cache/bus effects, and guest-internal schedulers. Never marketed as a certified QNX timing guarantee.
- **Unknown options.** Preserved as tokens and surfaced via `QVM015`; never silently dropped.
- **No hypervisor runtime in Colab.** Core analysis runs zero-dependency in Python stdlib; real QNX runtime transcripts are bundled under `qnx/runtime/` so `verify` and `host --from-qnx` work anywhere without redistributing proprietary QNX binaries.
- **UI/engine drift.** `qvm-guard studio` calls the real Python 31-rule engine directly, and both `studio` and `docs/interactive.html` are verified end-to-end in headless Chromium with 0 console errors alongside 310 unit tests and 1M fuzz inputs.
