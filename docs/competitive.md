# QVM Guard vs Scheduloscope

Scheduloscope is a strong project. It models QNX thread-level scheduling in depth: RTA, mutex protocols, message-driven inheritance, sporadic budgets, ISR terms, a deterministic simulator, and a generated C harness that it actually built and ran on QNX 8.0 in QEMU. We are not going to pretend otherwise.

The difference is the layer:

> **Scheduloscope proves a task set can meet deadlines on one guest core. QVM Guard proves the multi-VM hypervisor placement lets that guest's vCPUs run on a pCPU at all.**

Scheduloscope's own README lists its v1 limitation: **single core; SMP scheduling with thread affinity and adaptive partitioning are not modelled yet.** That is exactly the layer a QNX Hypervisor system lives at.

## Head-to-head

| Dimension | Scheduloscope | QVM Guard |
|---|---|---|
| Scope | One guest's task/thread set | Multi-VM QNX Hypervisor platform |
| Input | Custom YAML task model | Real `.qvmconf` + host manifest |
| pCPU affinity / migration | Single core in v1 | Global fixed-priority scheduler with affinity sets |
| Multiple VMs on one host | No | Yes |
| Cross-VM pCPU collision | No | QVM004 |
| Guest RAM budget | No | QVM008 |
| Host device ownership | No | QVM009 |
| Architecture/vdev checks | No | QVM024/QVM025 |
| `qvm dryrun` contrast | No; separate model | `examples/dryrun-contrast/` |
| Mutex protocols / PI / sporadic / ISR | Deep | Not modelled (vCPU layer) |
| Runtime measurement harness | Yes, built and run on QNX | Optional `qvm dryrun` helper; no harness |
| Actionable fix + diff | No | Yes, with safety criticality |
| SARIF / code scanning | Not advertised | Yes |
| Tests | 106 | 48 |

## The gap in practice

`examples/affinity-starvation/` is a four-pCPU host:

- `safety-vm` has one vCPU pinned to pCPU 0 at priority 10.
- `infotainment-vm` has two vCPUs whose affinity is `{0,1}` at priorities 12/11.
- `cluster-vm` is pinned to pCPU 2.

The global scheduler runs the infotainment vCPUs on pCPU 0 and 1. The safety vCPU cannot run on pCPU 0 because its affinity is only `{0}`, and the higher-priority infotainment vCPU owns it. pCPU 3 sits idle. The safety vCPU misses **10/10** deadlines.

![Affinity starvation](report-affinity.png)

That is not a task-level bug. It is a platform placement bug: the best-effort VM was allowed on the safety VM's pCPU, and the scheduler had no reason to move it to the idle core. Scheduloscope's single-core v1 model cannot represent pCPU 0 vs pCPU 3 or the affinity set `{0,1}`. QVM Guard simulates all four pCPUs, shows the migration, and reports the idle core.

The fix pins the two infotainment vCPUs to pCPU 1 and pCPU 3. The safety VM keeps pCPU 0; all deadlines are met. `qvm-guard fix` produces that diff automatically using the host `criticality` map.

## The `qvm dryrun` gap

Scheduloscope does not parse QNX Hypervisor `.qvmconf` files; it requires rewriting the system into its YAML model. QVM Guard works on the deployment files and on the multi-VM system:

- `examples/dryrun-contrast/` has three files that each lint clean on their own.
- Together they produce QVM004 (shared pCPU), QVM009 (shared host device), and QVM003 (vCPU overcommit).
- `qvm dryrun` validates one VM at a time, so the per-VM half can pass while the system is unsafe.

## Where Scheduloscope is stronger

Be clear about this in the submission:

- Deeper QNX thread semantics: mutex protocols, priority inheritance, message-driven inheritance, sporadic budgets, interrupt threads, response-time analysis.
- A generated C harness that was built with `qcc` and executed on QNX 8.0 in QEMU. That is the strongest runtime evidence in the field.
- More tests (106 vs 48) and a mature report.

## How to use both

1. **QVM Guard first:** partition the VMs, reserve pCPUs for safety, resolve host-device and memory conflicts, and export the fixed `.qvmconf` set.
2. **Scheduloscope second:** model the guest task set that runs on each allocated vCPU, with mutex/PI/sporadic detail.
3. **Future:** QVM Guard can emit a Scheduloscope YAML skeleton from the vCPU budget, so the two tools share one system model.

That is a stronger story than claiming to replace Scheduloscope. It also makes QVM Guard the only tool in the QNX hackathon that validates the **actual multi-VM hypervisor deployment** and the **cross-VM scheduling consequences** of its pCPU placement.
