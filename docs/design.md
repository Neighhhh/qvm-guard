# QVM Guard — Design

## Problem

A QNX Hypervisor system is assembled from multiple hand-written `.qvmconf` files. The configuration is effectively a description of virtual hardware: vCPUs, RAM/ROM regions, vdevs, interrupts, PCI passthrough, and host device assignments. A mistake can be valid syntax but still produce a system that boots and then misbehaves:

- Two vCPUs pinned to the same pCPU, especially with different priorities.
- More vCPUs than pCPUs, causing guest exits and unpredictable latency.
- Total guest RAM above host memory.
- The same host device passed through to two VMs.
- Overlapping MMIO regions inside a VM.
- A vdev interrupt referring to a missing IOAPIC/vGIC.
- `load` before `ram`, or `system` not first.

`qvm` catches some invalid configurations at process start. It does not give a pre-flight, cross-VM resource view, and it does not flag configurations that are legal but risky.

## Goals

1. Parse QNX Hypervisor 8.0 `.qvmconf` files, including contexts and repeated options.
2. Build a host + VM resource model (pCPUs, clusters/runmasks, memory, PCI/host devices, MMIO, interrupts).
3. Run deterministic lint rules with clear severities and fixes.
4. Generate a static HTML topology report and a machine-readable JSON result.
5. Support CI (`--format json`, exit codes) and a `fix` mode for safe, deterministic repairs.
6. Ship a realistic mixed-criticality demo and a short codelab.

## Non-goals (MVP)

- Running `qvm` or booting a guest (optional evidence, not required).
- Full coverage of every QNX Hypervisor option. Unknown options are preserved and warned, never silently dropped.
- A general-purpose YAML/INI linter. The value is the QNX resource model and rules.

## Architecture

```
.qvmconf files ──► parser ──► directive AST
                                  │
host.json ────────────────────────┤
                                  ▼
                           resource model
                        (host + VMs + devices)
                                  │
                                  ▼
                             rule engine
                                  │
              ┌───────────────────┼───────────────────┐
              ▼                   ▼                   ▼
          CLI report         HTML topology        fix engine
          (JSON/text)          (static)          (patched config)
```

### Parser

- Line-oriented, supports `#` comments and blank lines.
- Tokens are whitespace-separated; quoted strings are preserved as one argument.
- Options can establish contexts (`system`, `cpu`, `vdev`, `pass`).
- A directive stores its context path, option name, arguments, source file, and line number.
- Repeated options in a context are preserved in order; the model applies "last wins" where QNX does.
- Unknown options are preserved and reported as `QVM015` warnings.

### Resource model

Host manifest (`host.json`):

- `pcpus`: number of physical CPUs.
- `clusters`: map of cluster name to pCPU list.
- `memory_bytes`: host RAM budget.
- `devices`: host devices available for passthrough (`/dev/qvmdisk0`, `/dev/vdevpeers/vp0`, etc.).

VM model:

- `system` name.
- vCPUs: cluster/runmask, pCPU set, scheduling priority/policy.
- Memory: RAM/ROM/reserve ranges in guest-physical address space.
- vdevs: type, name, `loc`, `intr`, `hostdev`, `peer`, `reg`.
- Passthrough: host device claims.

### Rule catalog

| ID | Severity | Rule |
|---|---|---|
| QVM001 | error | `system` must be the first entry and present |
| QVM002 | error | `ram`/`rom` must appear before `load` |
| QVM003 | warning | vCPU count exceeds host pCPU count |
| QVM004 | critical/warning | multiple vCPUs pinned to the same pCPU (critical if priorities differ) |
| QVM005 | error | `cluster`/`runmask` references an undefined pCPU or cluster |
| QVM006 | error | scheduling priority outside 1–255 |
| QVM007 | error | guest RAM/ROM/reserve ranges overlap inside one VM |
| QVM008 | error | total guest RAM exceeds host memory budget |
| QVM009 | critical | the same `hostdev` is passed through to multiple VMs |
| QVM010 | warning | the same `hostdev` is used twice inside one VM |
| QVM011 | error | two vdev `loc` regions overlap inside one VM |
| QVM012 | error | `intr` references an undefined vdev name |
| QVM013 | warning | `load`/`initrd` path does not exist (when a root is provided) |
| QVM014 | warning | duplicate vdev name inside one VM |
| QVM015 | info | unknown vdev type (type-specific checks skipped) |
| QVM016 | info | no `cpu` entries: qvm defaults to one vCPU |
| QVM017 | warning | floating vCPUs exceed available pCPUs |
| QVM018 | warning | passthrough `hostdev` is not present in the host manifest |
| QVM019 | error | duplicate `system` name across config files |
| QVM020 | error | duplicate `name` option inside one context |
| QVM021 | error | parser error (unexpected token) |

Severities are stable and documented. Rules are pure functions over the model, so they are easy to test and extend.

### CLI

```
qvm-guard lint <config-dir-or-files> --host host.json [--root image-root]
qvm-guard lint ... --format json
qvm-guard report ... --html report.html
qvm-guard fix ... --out fixed/
qvm-guard host --out host.json
qvm-guard demo
```

Exit codes: `0` clean/info, `1` warnings, `2` errors/critical.

### Visual report

A self-contained static HTML file:

- Host CPU columns with vCPU assignments, colored by VM and priority.
- Conflict badges on shared pCPUs.
- A memory budget bar (host total vs. allocated vs. free).
- PCI/host device table with claimed-by-VM status.
- Findings list with file/line references and fix hints.
- No external network dependencies.

### Fix engine

Deterministic fixes only:

- Reassign a conflicting vCPU cluster to a free pCPU cluster.
- Move a duplicate `hostdev` to a free device from the host manifest.
- Reorder `ram` before `load`.
- Add a missing `system` name from the filename.

Everything else gets a suggestion, not an automatic edit. `fix` always writes a diff and never modifies the input in place.

## Demo scenario

`examples/mixed-criticality/` models a typical automotive system:

- `safety.qvmconf`: QNX OS for Safety, 2 vCPUs pinned to pCPU 0 and 1, priority 10, 2 GB.
- `infotainment.qvmconf`: Linux/Android guest, both vCPUs mistakenly pinned to pCPU 0 (priorities 5 and 6), 14 GB, missing guest image.
- `cluster.qvmconf`: QNX instrument cluster, 2 vCPUs on pCPU 6 and 7, 1 GB, shares `/dev/qvmdisk0` with infotainment.

Expected findings:

- QVM004 critical: infotainment vCPUs share pCPU 0 with each other and with the safety vCPU.
- QVM008 error: 2 + 14 + 1 = 17 GB > 16 GB host memory.
- QVM009 critical: `/dev/qvmdisk0` claimed by both infotainment and cluster.
- QVM013 warning: `/vm/images/android.img` not found.

`examples/mixed-criticality-fixed/` reassigns the infotainment vCPUs to pCPU 2/3, reduces RAM to 12 GB, and moves cluster to `/dev/qvmdisk1`.

## 5-day plan

| Day | Work |
|---|---|
| Dec 9 | Repo, parser, AST, host manifest, sample configs, parser tests |
| Dec 10 | Resource model, rule engine, CLI, JSON output, rule tests |
| Dec 11 | Static HTML topology report, fix engine, diff output |
| Dec 12 | QNX sample configs and evidence, codelab, report polish |
| Dec 13 | README, demo script, video recording |
| Dec 14 | Submit early on Devpost |
| Dec 15 | Buffer and final checks |

## QNX evidence

- Real `.qvmconf` syntax from the QNX Hypervisor 8.0 User's Guide.
- Rule citations to QNX docs, especially the vCPU/pCPU warning and the `ram`/`load` ordering exception.
- If QNX Hypervisor can run on a KVM-capable host, include a `qnx/validate-with-qvm.sh` dry-run transcript. Otherwise, the tool remains a valid host-side tool and the docs mapping is the evidence.
- Codelab: "Catch a mixed-criticality QNX Hypervisor bug in 10 minutes."

## Risks

- **Static-only perception.** Mitigate with real QNX sample configs, doc citations, and a `qvm` dry-run transcript if possible.
- **Unknown options.** Preserve and warn; do not claim full coverage.
- **No hypervisor runtime in Colab.** Nested virtualization may be unavailable. The core product does not depend on it; runtime validation is a bonus.
- **Scope creep.** Ship the rule engine and report first; add fixes only where deterministic.
