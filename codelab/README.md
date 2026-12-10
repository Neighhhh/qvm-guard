# QVM Guard codelab

## Catch a mixed-criticality QNX Hypervisor bug in 10 minutes

This codelab takes a three-VM automotive hypervisor configuration with two subtle bugs and shows how to catch and fix them before boot.

**You need:** Python 3.10+ and this repository. No QNX installation is required for the static lab; a QNX Hypervisor host is optional for the `qvm` dry-run step.

**Prefer Google Colab?** Open [`QVM_Guard_Colab.ipynb`](QVM_Guard_Colab.ipynb) and replace `<repo-url>` with the public repository URL.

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
CRITICAL  QVM004  pCPU 0 is shared by safety-vm/vCPU0 (prio 10), ...
CRITICAL  QVM009  Host device /dev/qvmdisk0 is claimed by multiple VMs: ...
ERROR     QVM008  Guest RAM totals 17.0 GiB, but the host has only 16.0 GiB ...
WARNING   QVM013  ... guest image ... does not exist ...
```

The demo writes `demo-out/report.html`. Open it in a browser.

### 3. Read the CPU topology

Look at pCPU 0. It has three vCPUs:

- `safety-vm/vCPU0`, priority 10
- `infotainment-vm/vCPU1`, priority 6
- `infotainment-vm/vCPU0`, priority 5

QNX's Hypervisor guide explains why this is dangerous: two vCPUs on one pCPU can cause timeouts, delays, and spin loops; different priorities can starve the lower-priority vCPU. `qvm` will accept the syntax. The system may boot. The failure appears later as an unpredictable real-time bug.

### 4. Read the memory and device panels

- Guest RAM is 17.0 GiB on a 16.0 GiB host. qvm cannot allocate the guests.
- `/dev/qvmdisk0` is claimed by both `infotainment-vm` and `cluster-vm`. A host device can only be owned by one VM.

### 5. Generate a fix

```bash
qvm-guard fix examples/mixed-criticality \
  --host examples/mixed-criticality/host.json \
  --root examples/mixed-criticality \
  --out fixed
```

Open `fixed/diff.patch`. QVM Guard:

- moves the infotainment vCPUs to free pCPUs 2 and 3,
- reassigns the duplicate disk to `/dev/qvmdisk1`,
- reduces the largest RAM region to fit the host budget.

### 6. Verify the fixed config

```bash
qvm-guard lint fixed \
  --host examples/mixed-criticality/host.json \
  --root examples/mixed-criticality
```

The critical and error findings are gone. The remaining warnings are the intentionally missing guest images.

### 7. Optional: validate with qvm on QNX

On a QNX Hypervisor host:

```bash
qnx/validate-with-qvm.sh examples/mixed-criticality/safety.qvmconf
```

The helper appends `dryrun`, runs `qvm`, and prints the result. This is the runtime counterpart to the static lint.

### 8. Use it on your own config

```bash
qvm-guard lint my-vm.qvmconf --host my-host.json --root /vm/images
```

`host.json` describes the physical host: pCPU count, clusters, memory, and devices. See `examples/mixed-criticality/host.json` for the format.

### What you learned

- QNX Hypervisor configs can be syntactically valid but operationally unsafe.
- `qvm` validates at boot; QVM Guard validates before deployment and in CI.
- The dangerous cases are resource conflicts across VMs: pCPU pinning, host memory, and device ownership.
- A static model can catch these early and produce a reviewable diff.

### QNX references

- [vCPUs and hypervisor performance](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/perform/vcpu.html)
- [VM configuration syntax](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_syntax.html)
- [`cpu` option](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/cpu.html)
- [VM configuration file example](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_file.html)
