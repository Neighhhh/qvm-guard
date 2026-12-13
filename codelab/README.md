# QVM Guard codelab

## Catch a mixed-criticality QNX Hypervisor bug in 10 minutes

This codelab takes a three-VM automotive hypervisor configuration with three planted bugs (priority inversion, memory overcommit, and a shared emulated-vdev backing file) and shows how to catch the config problem, see the deadline miss it causes, and repair it before boot.

**You need:** Python 3.10+ and this repository. No QNX installation is required for the static lab or the scheduling what-if; a QNX Hypervisor host is optional for the `qvm` dry-run step.

**Prefer Google Colab?** Open [`QVM_Guard_Colab.ipynb`](QVM_Guard_Colab.ipynb) and replace `https://github.com/Neighhhh/qvm-guard` with the public repository URL.

### 1. Install

```bash
cd qvm-guard
python3 -m pip install -e .
```

If you do not want to install, prefix the commands with `PYTHONPATH=src` and use `python3 -m qvm_guard` instead of `qvm-guard`.

### 2. Run the demo

```bash
qvm-guard demo
```

You should see:

```
1 critical, 1 error, 1 warning, 0 info

CRITICAL  QVM004  pCPU 0 is shared by infotainment-vm/vCPU0 (prio 12), infotainment-vm/vCPU1 (prio 11), safety-vm/vCPU0 (prio 10), ...
ERROR     QVM008  Guest RAM totals 17.0 GiB, but the host budget is 15.0 GiB after reserving 1.0 GiB ...
WARNING   QVM028  Emulated vdevs in multiple VMs use the same host backing file '/dev/hd1t178': ...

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

The model is intentionally honest: it covers vCPU scheduling only. It does not model interrupts, host threads, cache effects, or the guest scheduler.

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
```

Expected: `0 critical, 0 error, 0 warning, 0 info` and no deadline misses.

### 8. Optional: validate with qvm on QNX

On a QNX Hypervisor host:

```bash
qnx/validate-with-qvm.sh examples/mixed-criticality/safety.qvmconf
```

The helper appends `dryrun`, runs `qvm`, and prints the result. This is the runtime counterpart to the static lint.

### 9. Use it on your own config

```bash
qvm-guard lint my-vm.qvmconf --host my-host.json --root /vm/images
qvm-guard simulate my-vm.qvmconf --host my-host.json --workloads my-workloads.json
```

`host.json` describes the physical host: pCPU count, clusters, memory, `reserve_bytes`, and host paths. See `examples/mixed-criticality/host.json` for the format.

### What you learned

- QNX Hypervisor configs can be syntactically valid but operationally unsafe.
- `qvm` validates at boot; QVM Guard validates before deployment and in CI.
- The dangerous cases are cross-resource: pCPU pinning, host memory, real pass-through resources, and shared vdev backing files.
- Under 100% utilisation is not enough; priority order and deadlines matter.
- A periodic workload model turns a rule into a deadline miss you can see.
- A static model can produce a reviewable, conflict-free diff before boot.

### QNX references

- [vCPUs and hypervisor performance](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/perform/vcpu.html)
- [VM configuration syntax](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_syntax.html)
- [`cpu` option](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/cpu.html)
- [VM configuration file example](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_file.html)
