# QVM Guard

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Neighhhh/qvm-guard/blob/main/codelab/QVM_Guard_Colab.ipynb)

**Design-time validation, QNX-aware lint, and multi-pCPU scheduling what-if for QNX Hypervisor configurations.**

QVM Guard catches the resource conflicts and vCPU placement bugs that turn a mixed-criticality QNX Hypervisor system into a missed deadline before it reaches the target.

**Try it live:** [Interactive scheduling & lint sandbox](https://neighhhh.github.io/qvm-guard/) — change priorities and affinity, watch live lint findings and the Gantt chart update, switch to the dryrun-contrast scenario, or paste/edit a `.qvmconf` and download the patch. Zero install, runs offline in the browser.

[![Interactive QVM Guard demo](docs/interactive.png)](https://neighhhh.github.io/qvm-guard/)

![QVM Guard HTML report](docs/report.png)

## Why this exists

QNX's Hypervisor guide describes what can happen when two vCPUs **in the same VM** share a physical CPU: timeouts, delays, spin loops, and a lower-priority vCPU that may never get to run. QVM Guard treats that host-scheduling hazard as a system-level design question. The cross-VM extension is ours: qvm places vCPU threads from every VM on the same host pCPUs, so a best-effort VM can starve a safety VM before either guest sees a problem.

`qvm` validates a config when a VM starts, on the target, after deployment. `qvm dryrun` validates **one VM** at a time. QVM Guard validates the set of `.qvmconf` files plus a host manifest on the host, and simulates the deadline consequences of the placement.

## Demo

```bash
python3 -m pip install -e .
qvm-guard demo
```

The demo examples are packaged with the wheel, so this works from an installed copy as well as from the repo. The sample is a three-VM automotive system. pCPU 0 runs safety at priority 10 and two infotainment vCPUs at priorities 12/11. Demand is only **90%** of the 1 ms period (200 + 350 + 350 µs), but safety has a **500 µs deadline** and cannot start until 700 µs:

```
1 critical, 1 error, 2 warning, 0 info
pCPU 0: 90.0% utilized; 10 missed job(s)
safety-vm/vCPU0 [safety] prio 10 pCPU 0 200/1000us 10/10 job(s) missed (10 late, 0 unfinished)
Safety-critical misses: 10
```

The report makes the timing visible: safety runs from 700 to 900 µs and misses the 500 µs deadline on every job. It finishes late; it does not hang. The other findings are a 17 GiB guest total against a 15 GiB budget (16 GiB host minus a 1 GiB reserve), two emulated vdevs sharing `/dev/hd1t178` as a backing file (QVM028), and safety + best-effort sharing pCPU 0 without distinct APS partitions (QVM030).

The demo then applies fixes and re-simulates. Outputs:

- `demo-out/report.html` — topology, Gantt, memory budget, host paths, findings.
- `demo-out/fixed/` — repaired configs and a minimal `diff.patch`.
- `demo-out/fixed/fixes.json` — applied fixes and remaining findings.

### Two valid fixes

**Isolate:** keep safety on pCPU 0/1 and move infotainment to pCPU 2/3. This is what `qvm-guard fix` produces automatically using the host `criticality` map, and it is the checked-in reference in [`examples/mixed-criticality-fixed/`](examples/mixed-criticality-fixed/). It also moves the duplicate disk to `/dev/hd1t179` and trims the largest RAM region to fit. The result is clean:

```bash
qvm-guard simulate examples/mixed-criticality-fixed \
  --host examples/mixed-criticality-fixed/host.json \
  --workloads examples/mixed-criticality-fixed/workloads.json
```

**Re-prioritise:** keep both VMs on pCPU 0, put safety above infotainment, and leave room in RAM. Deadlines are met, but QVM004 remains a warning because the safety vCPU still shares a pCPU (and QVM030 remains unless distinct APS partitions are assigned). Use this only if that sharing is explicitly part of the safety case.

The fixer is deliberately narrow. It copies the original file and edits only the lines it can justify — affinity, `hostdev`, and `ram` — preserving comments, ordering, and formatting. It only moves vCPUs when QVM004 is present, so a clean config is left untouched. It does not silently rewrite a config or invent pass-through options.

## Scheduling what-if

Each vCPU gets a periodic workload from `workloads.json` (period, execution time, deadline). The simulator is **tick-based** at 1 µs resolution and schedules globally across host pCPUs:

- highest priority first, preemptive;
- affinity sets are respected, so a vCPU may migrate only inside its cluster/runmask;
- equal priority defaults to QNX round-robin (configurable `--rr-quantum-us`, default 4000 µs); explicit `f` is FIFO; `o` is treated as round-robin;
- a job that completes after its deadline is reported as **late**; one that never completes in the horizon is **unfinished**;
- `simulate` exits 2 only when a **safety-critical** task misses (when `criticality` is configured).

It is a placement-comparison model, not a QNX timing guarantee. It does not model interrupts, host threads, cache effects, context-switch cost, or the guest scheduler. The report says so.

## SMP and affinity

`examples/affinity-starvation/` is a four-pCPU host where two infotainment vCPUs have affinity `{0,1}` and the safety vCPU is pinned to pCPU 0. Both infotainment vCPUs occupy pCPU 0 and 1, pCPU 3 sits idle, and safety starts 350 µs late and misses its 500 µs deadline on all 10 jobs. The fix moves infotainment to pCPU 1 and 3 and keeps safety on pCPU 0.

```bash
qvm-guard demo --scenario affinity
```

![Affinity starvation report](docs/report-affinity.png)

This is the hypervisor placement layer above a thread-level scheduler. It is complementary to a guest task-set analyzer, not a replacement.

## The `qvm dryrun` gap

`qvm dryrun` initializes one VM and exits. [`examples/dryrun-contrast/`](examples/dryrun-contrast/) contains three files that each lint clean on their own. Together they produce QVM004 (pCPU 0 shared with different priorities), QVM009 twice (the same host physical range and the same host interrupt vector are passed to two VMs), QVM028 (one backing file used by two emulated vdevs), QVM030 (safety/best-effort sharing without APS partitions), and QVM003 on the 2-pCPU host. The three **QNX-runtime copies** in [`examples/dryrun-contrast-qnx/`](examples/dryrun-contrast-qnx/) each passed real per-VM `qvm dryrun` (3/3, exit 0) yet fail the combined system lint — use `qvm-guard verify ... --qvm-dryrun-log qnx/runtime/qnx-hypervisor-dryrun-3-vms.log` or the third scenario in the live sandbox to see the side-by-side verdict.

## Commands

```bash
qvm-guard host --out host.json                  # starter host manifest
qvm-guard host --from-qnx qnx-dump.txt --out host.json   # real QNX pidin info/syspage dump
qvm-guard lint configs/ --host host.json        # text findings
qvm-guard lint configs/ --format json           # machine-readable
qvm-guard lint configs/ --format sarif > qvm-guard.sarif
qvm-guard report configs/ --host host.json --workloads workloads.json \
  --qvm-dryrun-log qnx-dryrun.log --html report.html
qvm-guard simulate configs/ --host host.json --workloads workloads.json
qvm-guard diff before/ after/ --format json     # PR/variant delta gate
qvm-guard verify configs/ --host host.json --qvm-dryrun-log qnx-dryrun.log
qvm-guard fix configs/ --host host.json --out fixed/
```

Exit codes: `0` clean/info, `1` warnings, `2` errors/critical; `simulate` returns 2 for safety-critical misses. `--host` is optional (a synthetic host is derived from the local machine); `--root` enables guest-image existence checks.

### QNX engineering features

- **Real QNX target introspection:** `qvm-guard host --from-qnx <dump>` parses `pidin info`, `pidin syspage=cluster`, and `pidin syspage=asinfo` output (including the captured `qnx/runtime/qnx-tier1-console.log`) into CPUs, clusters, RAM, arch, and `$asinfo_start{}`/`$asinfo_length{}` values.
- **APS partitions (QVM030):** parses `cpu ... partition <name>` and checks shared pCPUs for missing APS isolation or colliding partition names between safety and best-effort vCPUs.
- **Peer topology and shared memory (QVM031):** validates guest-to-guest `virtio-net` peers (`/dev/qvm/<vm>/<name>`), one-sided/dangling links, point-to-point host-peer reuse, cross-criticality peers, and `vdev shmem` `create`/`allow`/`deny` restrictions (including ambiguous allow+deny mixes).
- **`@include` fragments and inline suppressions:** `@common.qvmconf` is expanded relative to the including file with cycle detection. `# qvm-guard: ignore QVM004 -- safety-case-123` (same line or line above a directive) and `--ignore QVM004` suppress without hiding: suppressed findings are still printed in text/JSON/HTML/SARIF reports.
- **`qvm-guard diff before/ after/`:** reports newly introduced and resolved findings, guest-RAM delta, pCPU placement delta, priority changes, and safety deadline-miss delta (JSON supported). New errors/critical findings or a safety-miss regression return exit code 2.
- **Unified runtime + static verdict:** `qvm-guard verify` and `report --qvm-dryrun-log` show `Per-VM qvm dryrun: PASS (3/3) | System-level QVM Guard: FAIL (3 critical, ...)` with per-VM log details.
- **Configurable RR quantum:** `simulate` and `report` accept `--rr-quantum-us` (default 4000 µs); unspecified and `o` policies are round-robin, only explicit `f` is FIFO.

## Rules

| ID | Severity | Rule |
|---|---|---|
| QVM001 | error | `system` must be present and first |
| QVM002 | error | `ram`/`rom` before `load` |
| QVM003 | warning | vCPU count exceeds host pCPU count |
| QVM004 | critical/warning | vCPUs share a pCPU; critical for an unsafe priority order, warning for other sharing or unspecified safety priority |
| QVM005 | error | undefined cluster or out-of-range runmask |
| QVM006 | error | priority outside 1–255 |
| QVM007 | error | guest memory regions overlap inside one VM |
| QVM008 | error | guest RAM exceeds host budget (after `reserve_bytes`) |
| QVM009 | critical | host range, PCI function, interrupt vector, or device ID passed to multiple VMs |
| QVM010 | warning | pass-through resource duplicated inside one VM |
| QVM011 | error | vdev MMIO regions overlap inside one VM |
| QVM012 | error | `intr` references an undefined controller |
| QVM013 | warning | guest image path does not exist |
| QVM014 | warning | duplicate vdev name |
| QVM015 | info | unknown vdev type (checks skipped) |
| QVM016 | info | no `cpu` entries; qvm creates one vCPU |
| QVM017 | warning | floating vCPUs exceed host pCPUs |
| QVM018 | warning | hostdev missing from the host manifest |
| QVM019 | error | duplicate VM name across files |
| QVM020 | error | duplicate `name` option in one vdev |
| QVM021 | error | parser error |
| QVM022 | warning | repeated option in one context; QVM Guard assumes the last value wins |
| QVM023 | error | `intr` references a controller declared later |
| QVM024 | error | x86-only vdev on an ARM host |
| QVM025 | error | ARM-only vdev on an x86 host |
| QVM026 | warning | unresolved `$env{}` / `$asinfo_start{}` / `$asinfo_length{}` |
| QVM027 | error | malformed numeric value |
| QVM028 | warning | two VMs use the same host file as an emulated vdev backend |
| QVM029 | error | vdev/pass guest range overlaps guest RAM/ROM, or RAM overlaps the x86 LAPIC |
| QVM030 | warning/error | safety + best-effort share a pCPU without explicit APS partitions, or partition names collide on a shared pCPU |
| QVM031 | error/warning | unresolved/one-sided/multi-VM virtio-net peer topology, cross-criticality peer, or ambiguous shmem allow/deny policy |

The rule-by-rule QNX mapping is in [`docs/evidence.md`](docs/evidence.md); architecture notes are in [`docs/design.md`](docs/design.md).

## QNX 8.0 fidelity

- **Pass-through is real assignment, not a vdev.** `pass loc mem:region,length,flags[=host]`, `pass loc pci:…`, and `pass intr guest[,u][=host_vector]` are parsed and modeled. QVM009 flags overlapping host ranges and duplicate host vectors across VMs. A shared `vdev … hostdev` is an emulated backend file, so it produces QVM028 (warning), not a fake “passthrough” error. Read-only `<path` sharing is accepted.
- **Radix:** a bare address is hexadecimal, a bare length is decimal; `0x`/`0d` override either. Malformed numbers are QVM027.
- **Declaration order:** `ram`/`rom` must precede `load`, and an `intr` controller should be declared before the device that references it (QVM023). This is checked as ordering, not as a claim about qvm's parser implementation.
- **Repeated options:** QVM Guard assumes the last scalar value in a context wins and warns (QVM022), rather than silently choosing.
- **Substitutions:** `$env{var}`, `$asinfo_start{name}`, and `$asinfo_length{name}` are resolved from the environment or `host.json`; unresolved tokens are QVM026.
- **Architecture:** x86-only vdevs (`8259`, `ioapic`, `hpet`, `mc146818`, `pckeyboard`) on ARM and ARM-only vdevs (`gic`, `pl011`) on x86 are errors.
- **Host budget:** `reserve_bytes` in `host.json` is subtracted before QVM008 and the fixer trims RAM in MiB-aligned steps. The synthetic host reserves 1 GiB.

QNX's documented VM configuration example is a compatibility fixture in [`examples/qnx-docs/`](examples/qnx-docs/); it lints with no critical, error, or warning findings.

## Verification

```bash
python3 -m unittest discover -s tests -v
make fuzz
```

- **93 tests** cover the parser (including `@include` and suppressions), pass-through model, 31-rule matrix, APS/peer/shmem checks, scheduling, affinity/migration, fixer, CLI (`diff`, `verify`, `--ignore`), QNX host introspection, QNX's documented example, and the dryrun contrast.
- **Every rule** QVM001–QVM031 has a minimal failing and passing fixture in `tests/test_rule_matrix.py`.
- **Fuzzing:** fixed-seed runs over 1,000,000 parser inputs and 10,000 model inputs with 0 crashes.
- **SARIF 2.1.0** output works with GitHub Code Scanning and other SARIF consumers.

Observed commands and outputs are in [`docs/verification.md`](docs/verification.md).

## Runtime evidence and status

QVM Guard is a host-side analyzer. The static lint, report, fixer, and scheduler need no QNX runtime, and the demo does not boot a guest.

**Tier 1 QNX evidence is captured:** QNX SDP 8.0 built a QNX 8.0 target image, and that image booted under QEMU TCG on 2026-12-13. The target ran `uname`, `pidin info`, and `pidin ar`; the console transcript is [`qnx/runtime/qnx-tier1-console.log`](qnx/runtime/qnx-tier1-console.log).

The QNX Hypervisor host was also booted on a free GitHub Actions nested-KVM runner. **`qvm-check` passed**, and three **QNX-runtime copies** in [`examples/dryrun-contrast-qnx/`](examples/dryrun-contrast-qnx/) passed `qvm dryrun`:

```
qvm-check exit: 0
virtualization:enabled
== qvm dryrun: safety
Exiting: dryrun complete
qvm dryrun exit: 0
== qvm dryrun: infotainment
Exiting: dryrun complete
qvm dryrun exit: 0
== qvm dryrun: cluster
Exiting: dryrun complete
qvm dryrun exit: 0
```

Transcripts: [`qnx-hypervisor-check.log`](qnx/runtime/qnx-hypervisor-check.log), [`qnx-hypervisor-dryrun-sample.log`](qnx/runtime/qnx-hypervisor-dryrun-sample.log), and [`qnx-hypervisor-dryrun-3-vms.log`](qnx/runtime/qnx-hypervisor-dryrun-3-vms.log).

The runtime copies use the QNX host's low guest-memory layout and controller-qualified `pass intr` syntax; the static examples use the synthetic host layout. The GCP/board path remains documented in [`qnx/runtime/gcp-nested.md`](qnx/runtime/gcp-nested.md). QNX binaries are **not** redistributed in this repository or its releases; the manual QNX Hypervisor workflow accepts a private image URL via repository secrets.

- Category: **Developer Tooling & Host Tools**
- Bonus target: **Best Codelab / Tutorial**
- License: MIT

## Codelab

[`codelab/README.md`](codelab/README.md) walks through the priority-inversion failure and both fixes in about 15 minutes, with two hands-on "Try It Yourself" checkpoints. The [Google Colab notebook](codelab/QVM_Guard_Colab.ipynb) is saved with pre-rendered outputs (findings, text Gantt, diff, SARIF summary) so you can read it on GitHub without running anything; click the badge at the top to run it in Colab with no local install.
