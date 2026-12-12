# Mixed-criticality demo

This is a synthetic but realistic automotive QNX Hypervisor system used by QVM Guard's demo and codelab.

## The scenario

| File | VM | Guest | vCPUs | RAM | Host device |
|---|---|---|---|---|---|
| `safety.qvmconf` | `safety-vm` | QNX OS for Safety | 2, pCPU 0/1, priority 10 | 2 GB | — |
| `infotainment.qvmconf` | `infotainment-vm` | Linux/Android | 2, both pCPU 0, priorities 12/11 | 14 GB | `/dev/qvmdisk0` |
| `cluster.qvmconf` | `cluster-vm` | QNX instrument cluster | 2, pCPU 6/7, priority 8 | ~1 GB | `/dev/qvmdisk0` |

`host.json` describes a synthetic 8-pCPU, 16 GiB host with clusters `_cpu-0` … `_cpu-7`, a shared cluster `_cpu-2-3`, and three host devices.

## Planted bugs

1. **vCPU pinning conflict.** `infotainment-vm` puts both vCPUs on pCPU 0. `safety-vm` also uses pCPU 0 with a higher priority. QNX documents that multiple vCPUs on one pCPU can cause timeouts, delays, and spin loops, and that different priorities can starve a vCPU.
2. **Memory overcommit.** 2 GB + 14 GB + ~1 GB = 17 GB on a 16 GB host. QVM Guard sums guest RAM and compares it to the host budget.
3. **Host device conflict.** `/dev/qvmdisk0` is claimed by both infotainment and cluster. A host device can only be owned by one VM at a time.
4. **Missing images.** The `load` paths are placeholders; with `--root` QVM Guard reports them as warnings.

## Workloads

`workloads.json` gives each vCPU a period, execution time, and deadline:

| VM | vCPU | Period | Exec | Deadline |
|---|---|---|---|---|
| safety-vm | 0, 1 | 1 ms | 300 µs | 1 ms |
| infotainment-vm | 0, 1 | 1 ms | 400 µs | 1 ms |
| cluster-vm | 0, 1 | 1 ms | 200 µs | 1 ms |

On the broken placement, pCPU 0 must supply 300 + 400 + 400 = 1100 µs per 1 ms period. The best-effort infotainment vCPUs run at priorities 12/11, above `safety-vm/vCPU0` at priority 10; the safety vCPU gets only 200 µs and misses all 10 deadlines in the 10 ms horizon.

## Run it

```bash
qvm-guard demo
# or
PYTHONPATH=src python3 -m qvm_guard demo
```

Expected: `2 critical, 1 error, 3 warning, 0 info` plus `10/10 job(s) missed` for `safety-vm/vCPU0`.

To run only the scheduling what-if:

```bash
qvm-guard simulate . --host host.json --workloads workloads.json
```

## Fix it

```bash
qvm-guard fix . --host host.json --root . --out fixed
```

The fixer moves infotainment's vCPUs to pCPU 2/3, reassigns the duplicate disk to `/dev/qvmdisk1`, and trims guest RAM to fit the host. Re-lint `fixed/` to confirm no critical/error findings.

## Important nuance: guest-physical memory

Each VM's `ram`/`rom` addresses are guest-physical. Two VMs can use the same guest-physical address; that is normal virtualization. QVM Guard does **not** flag cross-VM RAM overlap. It flags overlap inside one VM and the **sum** of guest RAM against the host budget.

## Adapting it

Replace `host.json` with your board's pCPU/cluster map, memory size, device list, architecture, and criticality map. In a real system the cluster names and device paths come from the BSP/startup configuration and the hardware design.

The `criticality` map is what lets the fixer keep `safety-vm` on pCPU 0 and move the best-effort infotainment vCPUs instead.
