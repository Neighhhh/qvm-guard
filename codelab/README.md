# QVM Guard codelab

[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/Neighhhh/qvm-guard/blob/main/codelab/QVM_Guard_Colab.ipynb)

## Catch a mixed-criticality QNX Hypervisor bug in ~15 minutes

This codelab takes a three-VM automotive hypervisor configuration with four planted problems (priority inversion, memory overcommit, a shared emulated-vdev backing file, and no APS isolation) and shows how to catch the config problem, see the deadline miss it causes, and repair it before boot.

**You need:** Python 3.10+ and this repository. No QNX installation is required for the static lab or the scheduling what-if; a QNX Hypervisor host is optional for the `qvm` dry-run step.

**Prefer Google Colab?** Open [`QVM_Guard_Colab.ipynb`](QVM_Guard_Colab.ipynb) — the notebook is saved with pre-rendered outputs (findings, text Gantt, diff, Try It Yourself checkpoints, and SARIF summary), so you can read it on GitHub without running anything. It clones the public repository automatically when run in Colab.

### Why this matters: vCPU threads compete in the host microkernel

```text
 guest VM A                     guest VM B
 ┌──────────────────┐           ┌──────────────────┐
 │ vCPU0      vCPU1 │           │ vCPU0      vCPU1 │
 └────────┬─────────┘           └────────┬─────────┘
          │  vCPU threads in the qvm host process
          └───────────────┬──────────────┘
                          ▼
             QNX microkernel scheduler ──► pCPU 0, pCPU 1, ...
             • affinity: cluster / runmask
             • sched priority + policy (r default, f FIFO, o RR, s sporadic)
             • APS budgets: cpu ... partition <name>
             • pass-through vs vdev host resources (MMIO, IRQ, disk)
```

- Every `cpu` entry becomes a **host thread** in the qvm process. Guest-internal priorities do not determine host scheduling.
- **Clusters and runmasks** restrict which pCPUs a vCPU thread may use; a multi-pCPU affinity set permits migration.
- **Policy and priority**: `sched <prio>[r|f|o|s]`. QNX Hypervisor 8.0 defaults to round-robin (`r`); explicit `f` is FIFO. The simulator's `--rr-quantum-us` defaults to 4000 µs.
- **APS partitions**: `partition <name>` maps a vCPU thread into a host APS partition; shared pCPUs without separate partitions (or colliding names) get QVM030.
- **Pass-through vs emulated vdev**: `pass` claims host physical resources (MMIO range, PCI function, host IRQ), while `vdev hostdev`/`peer`/`shmem` use host files, peers, and shared-memory restrictions. `qvm dryrun` checks one VM process in isolation; cross-VM collisions are a system-level problem.

### 1. Install

```bash
cd qvm-guard
python3 -m venv .venv
source .venv/bin/activate  # Windows: .venv\Scripts\activate
python -m pip install -e .
```

If system `pip` is blocked by PEP 668 (`externally-managed-environment`), the virtual environment above keeps the install local to the repository. If you do not want to install at all, prefix the commands with `PYTHONPATH=src` and use `python3 -m qvm_guard` instead of `qvm-guard`.

### 2. Run the demo

```bash
qvm-guard demo
```

You should see:

```
1 critical, 1 error, 2 warning, 0 info

CRITICAL  QVM004  pCPU 0 is shared by infotainment-vm/vCPU0 (prio 12), infotainment-vm/vCPU1 (prio 11), safety-vm/vCPU0 (prio 10), ...
ERROR     QVM008  Guest RAM totals 17.0 GiB, but the host budget is 15.0 GiB after reserving 1.0 GiB ...
WARNING   QVM028  Emulated vdevs in multiple VMs use the same host backing file '/dev/hd1t178': ...
WARNING   QVM030  pCPU 0 shares safety and best-effort vCPUs without explicit APS partitions for: ...
```

And the scheduling what-if:

```
Scheduling what-if (10.0 ms, global fixed-priority vCPU model)
  pCPU 0: 90.0% utilized; 10 missed job(s)
  ...
  safety-vm/vCPU0 [safety]  prio 10  pCPU 0  200/1000us  10/10 job(s) missed (10 late, 0 unfinished)
```

The demo writes `demo-out/report.html`. Open it in a browser.

### 3. Read the CPU topology

Look at pCPU 0. It has three vCPUs:

- `safety-vm/vCPU0`, priority 10
- `infotainment-vm/vCPU1`, priority 11
- `infotainment-vm/vCPU0`, priority 12

The best-effort infotainment VM was accidentally given higher vCPU priorities than the safety VM, and all three share pCPU 0. QNX's Hypervisor guide describes the same host-scheduling hazard for vCPUs **within one VM**: two vCPUs on one pCPU can cause timeouts, delays, and spin loops, and different priorities can starve the lower-priority vCPU. QVM Guard extends that hazard across VMs. `qvm` will accept the syntax. The system may boot. The failure appears later as an unpredictable real-time bug.

### 4. Run the scheduling what-if

```bash
qvm-guard simulate examples/mixed-criticality \
  --host examples/mixed-criticality/host.json \
  --workloads examples/mixed-criticality/workloads.json
```

The workload file gives every vCPU a period, execution time, and deadline. On pCPU 0, the three vCPUs demand 200 + 350 + 350 = 900 µs per 1 ms period — only **90%** utilisation. Safety has a 500 µs deadline, though, and the simulation shows the consequence:

```
pCPU 0: 90.0% utilized; 10 missed job(s)
  safety-vm/vCPU0 [safety]  prio 10  pCPU 0  200/1000us  10/10 job(s) missed (10 late, 0 unfinished)
```

Open `demo-out/report.html` and scroll to **Scheduling what-if**. The Gantt row for pCPU 0 shows the higher-priority infotainment vCPUs running from 0 to 700 µs; the safety vCPU runs from 700 to 900 µs and misses its 500 µs deadline. It completes late, it does not hang.

The model is intentionally honest: it covers global multi-pCPU vCPU scheduling with host affinity, QNX round-robin defaults, QNX Sporadic Server budget depletion/replenishment, QNX APS sliding-window `partition` budgets (when declared in `host.json`), and exact analytical WCRT/slack for pinned single-core tasks. It intentionally excludes hardware interrupts, host service threads, cache/bus effects, and the guest-internal scheduler. In the notebook, a compact text Gantt (`III...S`) makes the same timeline visible without opening the HTML file.

### 5. Generate a fix

```bash
qvm-guard fix examples/mixed-criticality \
  --host examples/mixed-criticality/host.json \
  --root examples/mixed-criticality \
  --out fixed
```

Open `fixed/diff.patch`. QVM Guard:

- moves the infotainment vCPUs to free pCPUs 2 and 3,
- reassigns the duplicate backing path to `/dev/hd1t179`,
- reduces the largest RAM region by 2 GiB to fit the host budget (MiB-aligned).

### 6. Verify the fixed config

```bash
qvm-guard lint fixed \
  --host examples/mixed-criticality/host.json \
  --root examples/mixed-criticality

qvm-guard simulate fixed \
  --host examples/mixed-criticality/host.json \
  --workloads examples/mixed-criticality/workloads.json
```

The critical, error, and warning findings are gone, and the simulation reports no deadline misses. The empty guest-image placeholders satisfy the `load` path check.

### 7. Compare with the clean reference

```bash
qvm-guard lint examples/mixed-criticality-fixed \
  --host examples/mixed-criticality-fixed/host.json \
  --root examples/mixed-criticality-fixed

qvm-guard simulate examples/mixed-criticality-fixed \
  --host examples/mixed-criticality-fixed/host.json \
  --workloads examples/mixed-criticality-fixed/workloads.json

qvm-guard diff examples/mixed-criticality examples/mixed-criticality-fixed
```

Expected: `0 critical, 0 error, 0 warning, 0 info`, no deadline misses, and `diff` reports `0 new, 4 resolved` findings, a `-3.0 GiB` guest RAM delta, infotainment moving from pCPU 0 to 2/3, and safety misses dropping `10 -> 0`.

### Try It Yourself #1 — fix affinity starvation manually

The `examples/affinity-starvation/` scenario is a 4-pCPU host where two infotainment vCPUs have affinity `{0,1}` and safety is pinned to pCPU 0. Infotainment occupies pCPU 0/1, safety is delayed past its 500 µs deadline, and pCPU 3 sits idle.

**Task:** copy the example to `affinity-fixed/`, edit `affinity-fixed/infotainment.qvmconf` so the infotainment vCPUs are pinned to **pCPU 1 and pCPU 3**, then verify `qvm-guard lint` exits `0` and `qvm-guard simulate` exits `0` with zero misses.

<details>
<summary><b>Hint</b></summary>

Change the two lines below to use single-pCPU clusters `_cpu-1` and `_cpu-3` (leaving safety on `_cpu-0` and cluster on `_cpu-2`):

```text
cpu cluster _cpu-0-1 sched 12
cpu cluster _cpu-0-1 sched 11
```

</details>

<details>
<summary><b>Solution</b></summary>

```bash
rm -rf affinity-fixed
cp -r examples/affinity-starvation affinity-fixed
sed -i 's/cpu cluster _cpu-0-1 sched 12/cpu cluster _cpu-1 sched 12/; s/cpu cluster _cpu-0-1 sched 11/cpu cluster _cpu-3 sched 11/' affinity-fixed/infotainment.qvmconf

qvm-guard lint affinity-fixed --host affinity-fixed/host.json --root affinity-fixed
qvm-guard simulate affinity-fixed --host affinity-fixed/host.json --workloads affinity-fixed/workloads.json
```

Expected: `0 critical, 0 error, 0 warning, 0 info`, `No deadline misses in the modeled horizon`, exit code `0`.

</details>

### Try It Yourself #2 — per-VM vs combined lint + SARIF export

`examples/dryrun-contrast-qnx/` contains three **QNX-runtime-adapted** configs that each passed real per-VM `qvm dryrun` (3/3). Each lints clean on its own, but together they collide on pCPU 0, host range `0xfe200000`, host interrupt vector 57, `/dev/qvmdisk0`, and APS isolation.

**Task:** lint each `.qvmconf` individually (each exits `0`), then lint the combined directory (exits `2`), export SARIF, and run `qvm-guard verify` with the captured `qvm dryrun` log to see the two verdicts side by side.

<details>
<summary><b>Hint</b></summary>

Use `--host examples/dryrun-contrast-qnx/host.json --root examples/dryrun-contrast-qnx` for both. For SARIF add `--format sarif > dryrun-contrast.sarif`; for the side-by-side verdict add `--qvm-dryrun-log qnx/runtime/qnx-hypervisor-dryrun-3-vms.log` to `qvm-guard verify`.

</details>

<details>
<summary><b>Solution</b></summary>

```bash
dir=examples/dryrun-contrast-qnx
for cfg in "$dir"/*.qvmconf; do
  qvm-guard lint "$cfg" --host "$dir/host.json" --root "$dir" >/dev/null
  echo "$(basename "$cfg"): exit $?"
done

qvm-guard lint "$dir" --host "$dir/host.json" --root "$dir" --format sarif > dryrun-contrast.sarif
echo "combined exit: $?"

qvm-guard verify "$dir" --host "$dir/host.json" --root "$dir" \
  --qvm-dryrun-log qnx/runtime/qnx-hypervisor-dryrun-3-vms.log
```

Expected:

```
Per-VM qvm dryrun: PASS (3/3) | System-level QVM Guard: FAIL (3 critical, 3 warning)
```

SARIF contains QVM003, QVM004, QVM009 (twice), QVM028, and QVM030. To upload it to GitHub Code Scanning:

```yaml
- name: Generate QVM Guard SARIF
  run: |
    qvm-guard lint examples/dryrun-contrast-qnx \
      --host examples/dryrun-contrast-qnx/host.json \
      --root examples/dryrun-contrast-qnx \
      --format sarif > qvm-guard.sarif
  continue-on-error: true
- uses: github/codeql-action/upload-sarif@v3
  with:
    sarif_file: qvm-guard.sarif
```

</details>

### Try It Yourself #3 — QNX APS 70/30 protection & ARM64 board scaffold

What if your ECU doesn't have spare cores to isolate every guest? QNX **Adaptive Partitioning (APS)** guarantees minimum sliding-window CPU budgets while allowing free-time borrowing when the core is idle.

**Task:** inspect `QVM030`, assign APS partitions with `--strategy aps` (leaving IVI at priority 12/11 above safety's 10!), configure a 70%/30% APS budget in `host.json`, verify safety misses drop to **0**, and scaffold a fresh ARM64 cockpit project with `qvm-guard init`.

<details>
<summary><b>Solution</b></summary>

```bash
qvm-guard explain QVM030
qvm-guard fix examples/mixed-criticality --strategy aps --out aps-demo
cp examples/mixed-criticality/host.json examples/mixed-criticality/workloads.json aps-demo/
qvm-guard simulate aps-demo

# Start a clean ARM64 automotive project from scratch (GIC + PL011 + APS + CI):
qvm-guard init my-arm64-cockpit --board automotive-arm64
qvm-guard lint my-arm64-cockpit --root my-arm64-cockpit
qvm-guard simulate my-arm64-cockpit
```

Expected: under 70/30 APS protection, `ivi_aps` hits its 300 µs window cap, `safety_aps` preempts it and finishes at 500 µs (**0 safety misses**), and `ivi_aps` borrows free cycles 500..900 µs (**0 total misses**). The scaffolded ARM64 project exits `0` on both `lint` and `simulate`.

</details>

### 8. Optional: validate with qvm on QNX

On a QNX Hypervisor host:

```bash
qnx/validate-with-qvm.sh examples/mixed-criticality/safety.qvmconf
```

The helper appends `dryrun`, runs `qvm`, and prints the result. The repository includes captured real runtime logs in [`qnx/runtime/`](../qnx/runtime/):

- `qnx-hypervisor-check.log` — `qvm-check` passed (`exit: 0`, `virtualization:enabled`) on a free GitHub Actions nested-KVM runner.
- `qnx-hypervisor-dryrun-sample.log` — QNX's built-in sample config completed dryrun (`Exiting: dryrun complete`, exit 0).
- `qnx-hypervisor-dryrun-3-vms.log` — three runtime-adapted copies in [`examples/dryrun-contrast-qnx/`](../examples/dryrun-contrast-qnx/) each completed dryrun (exit 0).

The runtime copies differ from the synthetic examples in guest-memory layout, controller-qualified `pass intr` syntax, and host image/disk paths; they are not claimed to be unchanged originals. QNX binaries are not redistributed in this repository.

### 9. Use QVM Guard on your own configs

```bash
qvm-guard host --out host.json                  # starter host manifest from this machine
qvm-guard host --from-qnx qnx-dump.txt --out host.json   # QNX pidin info/syspage dump
qvm-guard lint configs/                         # auto-discovers host.json + renders source snippets
qvm-guard explain QVM004                        # QNX 8.0 context, bad/good examples, docs link
qvm-guard simulate configs/                     # auto-discovers host.json + workloads.json
qvm-guard report configs/ --qvm-dryrun-log dryrun.log --html report.html
qvm-guard diff before/ after/ --format json
```

`@common.qvmconf` includes and inline suppressions are supported:

```text
# qvm-guard: ignore QVM004 -- safety-case-123
@common.qvmconf
```

Use `--ignore QVM004` for a CI-only suppression; suppressed findings remain visible in text/JSON/HTML/SARIF reports for auditability.

### What you learned

- QNX Hypervisor configs can be syntactically valid — and even pass per-VM `qvm dryrun` — yet fail as a system.
- vCPU threads from different VMs compete in the host microkernel scheduler: placement, priority, policy, and APS partitions matter.
- Under 100% utilisation is not enough; priority order and deadlines matter.
- A periodic workload model turns a placement rule into a deadline miss you can see.
- A static model can produce a reviewable, conflict-free diff before boot.
- The same model catches pass-through collisions, emulated-vdev backing conflicts, shared-memory restrictions, and peer topology errors.

### QNX references

- [vCPUs and hypervisor performance](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/perform/vcpu.html)
- [VM configuration syntax](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_syntax.html)
- [`cpu` option](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/cpu.html)
- [VM configuration file example](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_file.html)
- [`vdev shmem`](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vdev_ref/vdev_shmem.html)
- [`vdev virtio-net`](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vdev_ref/vdev_virtio-net.html)
- [Guest-to-guest networking](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/network/guest2guest.html)
