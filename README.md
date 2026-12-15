# QVM Guard

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Neighhhh/qvm-guard/blob/main/codelab/QVM_Guard_Colab.ipynb)

**Catch the QNX Hypervisor configuration bug — and the cross-VM deadline miss it causes — before the target boots.**

In a mixed-criticality QNX Hypervisor 8.0 automotive cockpit, separate teams own separate `.qvmconf` files — Safety, Cluster, and Android IVI. Every individual VM can pass `qvm dryrun` with exit code `0` on real QNX Hypervisor 8.0 and still miss **10/10 safety deadlines at 90% CPU utilization**, overcommit host RAM, or collide on physical pass-through hardware when deployed together on one SoC.

**QVM Guard** validates the *entire* hypervisor system on the host in milliseconds, simulates global multi-pCPU scheduling consequences, generates minimal comment-preserving diffs, and emits SARIF 2.1.0 for CI — with zero runtime dependencies.

**Try it live (zero install, runs offline in browser):** [Interactive Scheduling & Lint Sandbox](https://neighhhh.github.io/qvm-guard/) — drag priorities/affinity, watch live lint findings and the Gantt timeline recompute, explore the 3-VM `qvm dryrun` contrast, or paste/edit `.qvmconf` files and download a unified patch.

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

### Two Valid Fixes (and Auditable CI Sign-Off)

1. **Isolate (default `qvm-guard fix`):** Keeps `safety-vm` on pCPU 0/1, moves `infotainment-vm` to free pCPUs 2/3, reassigns the duplicate disk to `/dev/hd1t179`, and trims RAM in MiB-aligned steps (`examples/mixed-criticality-fixed/`). Result: **0 findings, 0 misses**.
2. **Re-prioritise:** Places safety above infotainment on pCPU 0. Deadlines drop to **0 misses**, while `QVM004` stays a warning (sharing still adds interference) and `QVM030` prompts for distinct APS partitions. If sharing is part of your safety case, document it inline so CI stays green while remaining fully auditable:

```text
# qvm-guard: ignore QVM004 -- safety-case-SC-142
cpu cluster _cpu-0 sched 20 partition safety_aps
```

`qvm-guard fix` is deliberately conservative: it preserves comments/formatting via line-level diffs, never moves a `safety` VM when free cores exist, and **refuses to auto-fix `QVM009` pass-through collisions** because physical hardware ownership is a system architecture decision.

---

## Real-World Developer Workflow

`qvm-guard` auto-discovers `host.json` and `workloads.json` in a config directory (override anytime with `--host`, `--workloads`, or `--no-auto`) and prints source-excerpt diagnostics with line numbers and carets:

```bash
# 1. Capture a real QNX 8.0 target manifest from pidin info / syspage=cluster / syspage=asinfo
qvm-guard host --from-qnx qnx/runtime/qnx-tier1-console.log --out host.json

# 2. Lint with source snippets (auto-discovers host.json)
qvm-guard lint examples/mixed-criticality

# 3. Inspect any rule's QNX 8.0 context, bad/good examples, and docs link
qvm-guard explain QVM004
qvm-guard explain --list

# 4. Run global multi-pCPU scheduling what-if (auto-discovers host.json + workloads.json)
qvm-guard simulate examples/mixed-criticality

# 5. Generate self-contained HTML report (optionally paired with a qvm dryrun log)
qvm-guard report examples/mixed-criticality --html report.html
qvm-guard verify examples/dryrun-contrast-qnx \
  --qvm-dryrun-log qnx/runtime/qnx-hypervisor-dryrun-3-vms.log --html verify.html

# 6. Gate PRs / vehicle variants in CI (findings, RAM, placement, and safety-miss deltas)
qvm-guard diff examples/mixed-criticality examples/mixed-criticality-fixed
qvm-guard lint examples/mixed-criticality --format sarif > qvm-guard.sarif

# 7. Generate minimal, comment-preserving repairs
qvm-guard fix examples/mixed-criticality --out fixed/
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
- **Automated Verification:** **100 unit tests** (including a 1:1 failing/passing fixture matrix for all 31 rules) and fixed-seed fuzzing over **1,000,000 parser inputs + 10,000 model inputs with 0 crashes**. Full log in [`docs/verification.md`](docs/verification.md).

```bash
python3 -m unittest discover -s tests -v
make fuzz
```

---

## Scope & Validation Boundaries

> QVM Guard is a deterministic, host-side pre-flight analyzer and placement-comparison simulator.
> - **Scheduling model:** 1 µs tick-based global fixed-priority preemptive vCPU model with affinity and QNX round-robin defaults. It intentionally excludes hardware interrupts, host service threads, cache/bus contention, context-switch overhead, APS budget enforcement, and guest-internal schedulers — use it to catch placement flaws before boot, alongside on-target `tracelogger` / QNX System Profiler measurement.
> - **Cross-VM QVM004 extension:** QNX documents the same-pCPU starvation hazard for vCPUs within one VM; extending that check across co-hosted VMs is QVM Guard's system-level design choice.
> - **Examples & licensing:** Demo guest image placeholders exist to verify `load` paths; the runtime-tested `dryrun-contrast-qnx/` copies adapt guest memory and host paths for the QEMU QNX host while preserving the cross-VM collisions. No proprietary QNX binaries are redistributed in this repository or its releases.

---

## Codelab (15-Minute Hands-On Tutorial)

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Neighhhh/qvm-guard/blob/main/codelab/QVM_Guard_Colab.ipynb)

[`codelab/README.md`](codelab/README.md) teaches how QNX Hypervisor maps vCPUs to host threads, walks through the 90%-utilization deadline miss and both fixes, and includes two hands-on **"Try It Yourself"** challenges (`affinity-starvation` and `dryrun-contrast-qnx` + SARIF CI export). The [Colab notebook](codelab/QVM_Guard_Colab.ipynb) ships with pre-rendered outputs so you can inspect every result right on GitHub or run it live in one click.

- **Category:** Developer Tooling & Host Tools
- **Bonus Track:** Best Codelab / Tutorial
- **License:** MIT
