# QVM Guard

[![CI](https://github.com/Neighhhh/qvm-guard/actions/workflows/test.yml/badge.svg)](https://github.com/Neighhhh/qvm-guard/actions/workflows/test.yml)
[![Live Sandbox](https://img.shields.io/badge/Live%20Sandbox-GitHub%20Pages-2ea44f)](https://neighhhh.github.io/qvm-guard/)
[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Neighhhh/qvm-guard/blob/main/codelab/QVM_Guard_Colab.ipynb)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

**Catch the QNX Hypervisor configuration bug — and the cross-VM deadline miss it causes — before the target boots.**

In a mixed-criticality QNX Hypervisor 8.0 automotive cockpit, separate teams own separate `.qvmconf` files — Safety, Cluster, and Android IVI. Every individual VM can pass `qvm dryrun` with exit code `0` on real QNX Hypervisor 8.0 and still miss **10/10 safety deadlines at 90% CPU utilization**, overcommit host RAM, or collide on physical pass-through hardware when deployed together on one SoC.

**QVM Guard** validates the *entire* hypervisor system on the host in milliseconds, simulates global multi-pCPU scheduling (including **QNX APS sliding-window budgets**, **QNX Sporadic Server**, and **analytical WCRT/slack**), renders interactive **SVG topology graphs & guest-physical address maps**, runs a local web workbench (`qvm-guard studio`), scaffolds clean board configs (`qvm-guard init`), generates minimal comment-preserving diffs, and emits SARIF 2.1.0 for CI — with **zero runtime dependencies**.

**Try it live (zero install, runs offline in browser):** [Interactive Scheduling & Lint Sandbox](https://neighhhh.github.io/qvm-guard/) — drag priorities, affinity, or live **QNX APS 70/30** budgets, watch red deadline cutoffs, the Gantt chart, the **3-column System Resource Topology graph**, and **guest-physical memory maps** recompute live, click any `QVMxxx` badge for QNX 8.0 context, or paste/upload your own `.qvmconf` files and download a unified patch.

[![Interactive QVM Guard sandbox](docs/interactive.png)](https://neighhhh.github.io/qvm-guard/)

---

## Why `qvm dryrun` Alone Isn't Enough

`qvm` validates one VM process at a time when starting on the target; `qvm dryrun` initializes one `.qvmconf` in isolation and exits. It cannot see cross-VM collisions:

- **Cross-VM pCPU starvation (`QVM004`):** Every guest vCPU is a host thread in the QNX microkernel scheduler. QNX's Hypervisor guide warns that sharing a pCPU with mismatched priorities can starve a vCPU; across VMs, a best-effort infotainment vCPU at priority 12 preempts a safety vCPU at priority 10 even below 100% utilization.
- **Exclusive pass-through collisions (`QVM009`):** Two individually valid configs passing the same host MMIO range (`0xfe200000`), PCI BDF, SMMU Device ID, or host IRQ vector (`57`).
- **Host budget & backing corruption (`QVM008`, `QVM028`):** Guest RAM summing past `host.memory - reserve_bytes`, or two emulated `virtio-blk` devices writing to the same host block device.
- **QNX-specific hazards (`QVM029`–`QVM031`):** Guest RAM overlapping a vdev MMIO window or the x86 LAPIC (`0xfee00000`), missing/colliding APS partitions on shared cores, and broken `virtio-net` peer or `vdev shmem` restriction topologies.

On real QNX Hypervisor 8.0, all three runtime-adapted VMs in [`examples/dryrun-contrast-qnx/`](examples/dryrun-contrast-qnx/) pass `qvm dryrun` (`Exiting: dryrun complete`, exit `0`). Running `qvm-guard verify` side-by-side exposes the gap immediately:

```bash
qvm-guard verify examples/dryrun-contrast-qnx \
  --qvm-dryrun-log qnx/runtime/qnx-hypervisor-dryrun-3-vms.log
```

```text
Per-VM qvm dryrun: PASS (3/3) | System-level QVM Guard: FAIL (3 critical, 3 warning)
```

---

## Quickstart & 60-Second Demo

```bash
git clone https://github.com/Neighhhh/qvm-guard
cd qvm-guard
python3 -m pip install -e .
qvm-guard demo
```

The demo runs on a three-VM automotive cockpit (`safety-vm`, `infotainment-vm`, `cluster-vm`) packaged right inside the wheel:

- **pCPU 0 demand is only 90%** (`200 + 350 + 350 = 900 µs` per 1 ms period), yet `safety-vm/vCPU0` (priority 10, **500 µs deadline**) is delayed behind infotainment (priorities 12/11), finishes at **900 µs**, and misses **10/10 jobs (10 late, 0 unfinished)**.
- Guest RAM totals **17.0 GiB** against a **15.0 GiB** budget (16 GiB host minus 1 GiB reserve), two `virtio-blk` vdevs share `/dev/hd1t178`, and pCPU 0 lacks APS partition isolation.
- `qvm-guard demo` generates `demo-out/report.html` (with an executive verdict banner, CPU topology, Gantt timeline, and memory/device tables), writes minimal comment-preserving repairs to `demo-out/fixed/diff.patch`, and re-simulates to **0 findings, 0 deadline misses**.

![QVM Guard HTML report](docs/report.png)

### Three Valid Fixes (and Auditable CI Sign-Off)

1. **Isolate (`qvm-guard fix`, default `--strategy isolate`):** Keeps `safety-vm` on pCPU 0/1, moves `infotainment-vm` to free pCPUs 2/3, reassigns the duplicate disk to `/dev/hd1t179`, trims RAM in MiB-aligned steps, and also repairs ordering (`QVM001`/`QVM002`) and x86 RAM/APIC splits (`QVM029`). Result: **0 findings, 0 misses (+300 µs safety slack)**.
2. **QNX APS Budget Partitioning (`--strategy aps`):** Keeps shared cores when hardware is core-constrained, assigns `partition safety_aps` / `partition ivi_aps`, and enforces QNX sliding-window APS budgets (`70% / 30%`) + work-conserving free-time borrowing — capping infotainment at `300 µs` so safety meets its `500 µs` deadline **even when infotainment has higher priority (`12/11 > 10`)**, then letting infotainment borrow `500..900 µs` (**0 total misses**).
3. **Re-prioritise (`--strategy reprioritize`):** Raises safety strictly above infotainment on pCPU 0 and assigns distinct APS partitions. Deadlines drop to **0 misses**, leaving only the `QVM004` sharing advisory. If sharing is part of your safety case, document it inline so CI stays green while remaining fully auditable:

```text
# qvm-guard: ignore QVM004 -- safety-case-SC-142
cpu cluster _cpu-0 sched 20 partition safety_aps
```

`qvm-guard fix` supports `--dry-run` (unified diff preview without touching disk), preserves comments/formatting via line-level edits, never moves a `safety` VM when free cores exist, and **deliberately refuses to auto-fix `QVM009` pass-through collisions** because physical hardware ownership is an architectural decision.

---

## Real-World Developer Workflow

`qvm-guard` auto-discovers `host.json` and `workloads.json` in a config directory (override anytime with `--host`, `--workloads`, or `--no-auto`) and prints Rust/Ruff-style source-excerpt diagnostics with line numbers and carets:

```bash
# 1. Start clean: scaffold a 0-finding starter workspace for a real target board
qvm-guard init my-cockpit --board automotive-arm64    # automotive-x86 | automotive-arm64 | rpi5 | qemu-x86

# 2. Or capture a real QNX 8.0 target manifest from pidin info / syspage=cluster / syspage=asinfo / aps show
qvm-guard host --from-qnx qnx/runtime/qnx-tier1-console.log --out host.json

# 3. Launch the local Studio web workbench backed by the real Python 31-rule engine
qvm-guard studio examples/mixed-criticality

# 4. Lint with source snippets & live file watching while editing
qvm-guard lint examples/mixed-criticality
qvm-guard watch examples/mixed-criticality

# 5. Inspect any rule's QNX 8.0 context, bad/good examples, and docs link
qvm-guard explain QVM004
qvm-guard explain --list

# 6. Run global multi-pCPU scheduling what-if (APS, Sporadic, WCRT, Slack, optional --switch-overhead-us)
qvm-guard simulate examples/mixed-criticality

# 7. Generate self-contained HTML report (SVG topology graph, Gantt deadline cutoffs, guest memory maps)
qvm-guard report examples/mixed-criticality --html report.html
qvm-guard verify examples/dryrun-contrast-qnx \
  --qvm-dryrun-log qnx/runtime/qnx-hypervisor-dryrun-3-vms.log --html verify.html

# 8. Gate PRs / vehicle variants in CI (findings, RAM, placement, and safety-miss deltas)
qvm-guard diff examples/mixed-criticality examples/mixed-criticality-fixed
qvm-guard diff examples/mixed-criticality examples/mixed-criticality-fixed --format markdown
qvm-guard lint examples/mixed-criticality --format sarif > qvm-guard.sarif

# 9. Preview or write minimal, comment-preserving repairs
qvm-guard fix examples/mixed-criticality --strategy reprioritize --dry-run
qvm-guard fix examples/mixed-criticality --out fixed/
```

![QVM Guard Studio local workbench](docs/studio.png)

Drop into any GitHub repository in 4 lines using the bundled composite [`action.yml`](action.yml):

```yaml
- uses: Neighhhh/qvm-guard@main
  with:
    paths: configs/
    sarif-output: qvm-guard.sarif
```

Exit codes: `0` clean/info, `1` warnings, `2` errors/critical (and `simulate` returns `2` on safety-critical deadline misses; `diff` returns `2` on newly introduced errors/criticals or safety-miss regressions).

---

## Multi-pCPU Affinity Starvation

In [`examples/affinity-starvation/`](examples/affinity-starvation/), a 4-pCPU host pins `safety-vm/vCPU0` to pCPU 0 while two higher-priority infotainment vCPUs float across affinity `{0, 1}`. Both infotainment vCPUs occupy pCPU 0 and 1, **pCPU 3 sits idle**, and safety misses **10/10 deadlines**. `qvm-guard fix` isolates infotainment onto pCPUs 1 and 3 and clears every miss:

```bash
qvm-guard demo --scenario affinity
```

![Affinity starvation report](docs/report-affinity.png)

---

## QNX Hypervisor 8.0 Fidelity & Rule Catalog (31 Rules)

Built directly from the QNX Hypervisor 8.0 User's Guide (`docs/evidence.md`):

- **Real pass-through vs. emulated backends:** Models `pass loc mem:/io:/pci:/devid:` and `pass intr guest=host_vector` separately from `vdev hostdev` (and respects `<path` read-only sharing). Guest IRQs are treated as per-VM namespaces; only explicit host vectors collide across VMs.
- **QNX parser semantics:** Bare addresses default to hexadecimal and bare lengths to decimal (`0x`/`0d` override); `@include` fragments with cycle detection; `$env{}`, `$asinfo_start{}`, and `$asinfo_length{}` resolution; `ram`/`rom` before `load`; controller declaration order; last-value-wins shadowing warnings; and x86 vs. ARM vdev checks.
- **QNX scheduling & IPC:** Unspecified `sched` policy defaults to QNX round-robin (`--rr-quantum-us`, default `4000 µs`; explicit `f` is FIFO; `o` is RR); `cpu ... partition` APS checks (`QVM030`); `virtio-net peer` topology and `vdev shmem` `create`/`allow`/`deny` checks (`QVM031`).
- **QNX official example compatibility:** QNX's documented `.qvmconf` example ([`examples/qnx-docs/qnx8-x86_64-guest.qvmconf`](examples/qnx-docs/qnx8-x86_64-guest.qvmconf)) lints cleanly with `0` critical/error/warning findings.

| ID | Severity | Rule |
|---|---|---|
| QVM001 | error | `system` must be present and first |
| QVM002 | error | `ram`/`rom` before `load` |
| QVM003 | warning | vCPU count exceeds host pCPU count |
| QVM004 | critical/warning | vCPUs share a pCPU (critical on unsafe priority order, warning on other sharing) |
| QVM005 | error | undefined cluster or out-of-range runmask |
| QVM006 | error | scheduling priority outside 1–255 |
| QVM007 | error | guest memory regions overlap inside one VM |
| QVM008 | error | guest RAM exceeds host budget (after `reserve_bytes`) |
| QVM009 | critical | host range, PCI function, host IRQ vector, or Device ID passed to multiple VMs |
| QVM010 | warning | pass-through resource or backing file duplicated inside one VM |
| QVM011 | error | vdev MMIO regions overlap inside one VM |
| QVM012 | error | `intr` references an undefined controller |
| QVM013 | warning | guest image path does not exist (with `--root`) |
| QVM014 | warning | duplicate vdev name |
| QVM015 | info | unknown vdev type (preserved; type-specific checks skipped) |
| QVM016 | info | no `cpu` entries (`qvm` creates one default vCPU) |
| QVM017 | warning | floating vCPUs exceed host pCPUs |
| QVM018 | warning | `hostdev` missing from host manifest |
| QVM019 | error | duplicate VM name across files |
| QVM020 | error | duplicate `name` option in one vdev |
| QVM021 | error | parser error (unexpected token, missing or cyclic `@include`) |
| QVM022 | warning | repeated scalar option shadowed in the same context |
| QVM023 | error | `intr` references a controller declared later |
| QVM024 | error | x86-only vdev on an ARM (`aarch64`) host |
| QVM025 | error | ARM-only vdev on an x86 (`x86_64`) host |
| QVM026 | warning | unresolved `$env{}` / `$asinfo_start{}` / `$asinfo_length{}` |
| QVM027 | error | malformed numeric value |
| QVM028 | warning | two VMs share a writable host backing file for emulated vdevs |
| QVM029 | error | vdev/pass guest mapping overlaps guest RAM/ROM, or RAM overlaps x86 LAPIC (`0xfee00000`) |
| QVM030 | warning/error | safety + best-effort share a pCPU without distinct APS partitions |
| QVM031 | error/warning | broken/one-sided/multi-VM `virtio-net peer`, cross-criticality peer, or mixed `shmem` allow/deny |

Run `qvm-guard explain <RULE>` for detailed QNX context and examples for any rule, or see [`docs/evidence.md`](docs/evidence.md) and [`docs/design.md`](docs/design.md).

---

## QNX 8.0 Runtime Proof & Verification

- **Tier 1 — Real QNX 8.0 Target Boot:** Built a QNX 8.0 x86_64 target image with QNX SDP 8.0, booted under QEMU, and captured `uname`, `pidin info`, and `pidin ar` ([`qnx/runtime/qnx-tier1-console.log`](qnx/runtime/qnx-tier1-console.log) — also directly ingestible via `qvm-guard host --from-qnx`).
- **Tier 2 — Real QNX Hypervisor 8.0 (`qvm-check` + 3-VM `qvm dryrun`):** Booted QNX Hypervisor 8.0 on a nested-KVM runner; `qvm-check` exited `0` (`virtualization:enabled`), QNX's built-in sample config passed `qvm dryrun`, and all three runtime-adapted VMs in [`examples/dryrun-contrast-qnx/`](examples/dryrun-contrast-qnx/) passed `qvm dryrun` (`Exiting: dryrun complete`, exit `0`): [`qnx-hypervisor-check.log`](qnx/runtime/qnx-hypervisor-check.log), [`qnx-hypervisor-dryrun-sample.log`](qnx/runtime/qnx-hypervisor-dryrun-sample.log), [`qnx-hypervisor-dryrun-3-vms.log`](qnx/runtime/qnx-hypervisor-dryrun-3-vms.log).
- **Automated Verification:** **109 unit tests** (including a 1:1 failing/passing fixture matrix for all 31 rules, APS/Sporadic/WCRT engine tests, all 4 board scaffolds, local Studio API, PR Markdown diff, and Colab notebook checks) and fixed-seed fuzzing over **1,000,000 parser inputs + 10,000 model inputs with 0 crashes**. Full log in [`docs/verification.md`](docs/verification.md).

```bash
python3 -m unittest discover -s tests -v
make fuzz
```

---

## Scope & Validation Boundaries

> QVM Guard is a deterministic, host-side pre-flight analyzer and placement-comparison simulator.
> - **Scheduling model:** 1 µs tick-based global fixed-priority preemptive vCPU model with affinity, QNX round-robin defaults, **QNX Sporadic Server** budget depletion/replenishment, **QNX APS** sliding-window budget protection + free-time borrowing, optional `--switch-overhead-us`, and exact analytical WCRT (RTA) for pinned single-core tasks. It intentionally excludes hardware interrupts, host service threads, cache/bus contention, and guest-internal schedulers — use it to catch placement flaws before boot, alongside on-target `tracelogger` / QNX System Profiler measurement.
> - **Cross-VM QVM004 extension:** QNX documents the same-pCPU starvation hazard for vCPUs within one VM; extending that check across co-hosted VMs is QVM Guard's system-level design choice.
> - **Examples & licensing:** Demo guest image placeholders exist to verify `load` paths; the runtime-tested `dryrun-contrast-qnx/` copies adapt guest memory and host paths for the QEMU QNX host while preserving the cross-VM collisions. No proprietary QNX binaries are redistributed in this repository or its releases.

---

## Codelab (15-Minute Hands-On Tutorial)

[![CI](https://github.com/Neighhhh/qvm-guard/actions/workflows/test.yml/badge.svg)](https://github.com/Neighhhh/qvm-guard/actions/workflows/test.yml)
[![Live Sandbox](https://img.shields.io/badge/Live%20Sandbox-GitHub%20Pages-2ea44f)](https://neighhhh.github.io/qvm-guard/)
[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Neighhhh/qvm-guard/blob/main/codelab/QVM_Guard_Colab.ipynb)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[`codelab/README.md`](codelab/README.md) teaches how QNX Hypervisor maps vCPUs to host threads, walks through the 90%-utilization deadline miss and all three fixes, and includes three hands-on **"Try It Yourself"** challenges (`affinity-starvation`, `dryrun-contrast-qnx` + SARIF CI export, and **QNX APS 70/30 protection + ARM64 board scaffolding**). The [Colab notebook](codelab/QVM_Guard_Colab.ipynb) ships with pre-rendered outputs so you can inspect every result right on GitHub or run it live in one click.

- **Category:** Developer Tooling & Host Tools
- **Bonus Track:** Best Codelab / Tutorial
- **License:** MIT
