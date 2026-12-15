# Mixed-criticality demo

A synthetic but realistic three-VM automotive QNX Hypervisor system used by QVM Guard's demo and codelab.

## The scenario

| File | VM | Guest | vCPUs | RAM | Host path |
|---|---|---|---|---|---|
| `safety.qvmconf` | `safety-vm` | QNX OS for Safety | 2, pCPU 0/1, priority 10 | 2 GiB | — |
| `infotainment.qvmconf` | `infotainment-vm` | Linux/Android | 2, both pCPU 0, priorities 12/11 | 14 GiB | `/dev/hd1t178` |
| `cluster.qvmconf` | `cluster-vm` | QNX instrument cluster | 2, pCPU 6/7, priority 8 | ~1 GiB | `/dev/hd1t178` |

`host.json` describes a synthetic 8-pCPU, 16 GiB host with a 1 GiB host reserve, clusters `_cpu-0` … `_cpu-7`, and three host paths. Guest budget is therefore 15 GiB.

## Planted bugs

1. **Priority inversion on pCPU 0.** The two infotainment vCPUs run at priorities 12/11, above `safety-vm/vCPU0` at priority 10. pCPU 0 is only 90% utilised (200 + 350 + 350 µs per 1 ms), but the safety vCPU cannot start until 700 µs and finishes at 900 µs — after its 500 µs deadline. Under 100% utilisation is not enough; priority order still matters.
2. **Memory overcommit.** 2 GiB + 14 GiB + ~1 GiB = 17 GiB against a 15 GiB guest budget (16 GiB host minus 1 GiB reserve).
3. **Shared vdev backing file.** `/dev/hd1t178` backs emulated `virtio-blk` devices in infotainment and cluster. This is not physical pass-through; concurrent writes can still corrupt the file (QVM028 warning).
4. **No APS isolation on shared pCPU 0.** Safety and best-effort vCPUs share pCPU 0 without explicit, distinct `partition` names, so they inherit the qvm startup APS partition (QVM030 warning).

The guest-image paths are present as empty placeholders under `vm/images/`, so the `load` path check is exercised without missing-file warnings.

## Workloads

`workloads.json` gives each vCPU a period, execution time, and deadline:

| VM | vCPU | Period | Exec | Deadline |
|---|---|---|---|---|
| safety-vm | 0 | 1 ms | 200 µs | **500 µs** |
| safety-vm | 1 | 1 ms | 200 µs | 500 µs |
| infotainment-vm | 0, 1 | 1 ms | 350 µs | 1 ms |
| cluster-vm | 0, 1 | 1 ms | 200 µs | 1 ms |

On pCPU 0 the demand is 200 + 350 + 350 = 900 µs per 1 ms, or 90% utilisation. The infotainment vCPUs run first (priorities 12/11), so the safety vCPU runs from 700 to 900 µs and misses its 500 µs deadline on all 10 jobs. It completes late, it does not hang.

## Run it

```bash
qvm-guard demo
# or
PYTHONPATH=src python3 -m qvm_guard demo
```

Expected:

```
1 critical, 1 error, 2 warning, 0 info
pCPU 0: 90.0% utilized; 10 missed job(s)
safety-vm/vCPU0 [safety] prio 10 pCPU 0 200/1000us 10/10 job(s) missed (10 late, 0 unfinished)
Safety-critical misses: 10
```

The exit code for `qvm-guard simulate` is 2 because the safety-critical task misses.

## Two ways to fix it

**Isolate (checked in under `../mixed-criticality-fixed/`, and what `qvm-guard fix` does automatically).** Keep safety on pCPU 0/1 and move the infotainment vCPUs to pCPU 2/3. This is the conservative fix when sharing a pCPU with a safety VM is not acceptable.

**Re-prioritise (alternative).** Keep both VMs on pCPU 0, raise safety above infotainment, and leave RAM headroom. Deadlines are met, but QVM004 remains a warning because safety still shares a pCPU (assign distinct APS `partition` names to address QVM030). Use this only when that sharing is explicitly part of the safety case.

```bash
qvm-guard fix . --host host.json --root . --out fixed
```

The fixer also reassigns the duplicate disk to `/dev/hd1t179` and trims guest RAM to fit the budget. It edits only the affected lines, so comments and formatting survive; see `fixed/diff.patch`.

## Important nuance: guest-physical memory

Each VM's `ram`/`rom` addresses are guest-physical. Two VMs can use the same guest-physical address; that is normal virtualization. QVM Guard does **not** flag cross-VM RAM overlap. It flags overlap inside one VM, vdev/pass mappings overlapping guest RAM/ROM or the x86 LAPIC (QVM029), and the **sum** of guest RAM against the host budget. The example uses a split x86_64 map: low RAM at `0x100000` plus high RAM at `0x100000000`, leaving `0xf8000000` and the LAPIC page `0xfee00000` free.

## Adapting it

Replace `host.json` with your board's pCPU/cluster map, memory size, host paths, architecture, `reserve_bytes`, and `criticality` map. The `criticality` map is what lets the fixer keep `safety-vm` on pCPU 0 and move the best-effort infotainment vCPUs instead.
