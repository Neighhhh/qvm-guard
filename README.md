# QVM Guard

**Pre-flight validation and visualization for QNX Hypervisor configurations.**

QVM Guard catches the resource conflicts and risky vCPU layouts that turn a mixed-criticality QNX Hypervisor system into a boot loop, a missed deadline, or a priority-inversion bug — before it reaches the target.

![QVM Guard HTML report](docs/report.png)

## Why this exists

QNX Hypervisor configurations are hand-written `.qvmconf` files. QNX's own documentation warns:

> "A poorly considered configuration, especially the vCPU configuration, can have significant undesired consequences. For example, if you configure two vCPUs in a VM to share the same physical CPU ... your guest may see unexpected behavior: timeouts, delays, spin loops never returning... the lower priority vCPU may never get a chance to run."

`qvm` validates a config when it starts — on the target, after deployment. QVM Guard validates it statically on the host, models the host/VM resource allocation, and visualizes the result.

QNX's 2026 SDV developer survey found 35% of automotive developer time goes to foundational integration. QVM Guard is an integration tool: it shortens the configure → boot → debug loop for mixed-criticality systems.

## Demo

```bash
python3 -m pip install -e .
qvm-guard demo
```

Expected summary:

```
2 critical, 1 error, 3 warning, 0 info
```

The demo then writes:

- `demo-out/report.html` — CPU topology, memory budget, device ownership, findings.
- `demo-out/fixed/` — repaired `.qvmconf` files.
- `demo-out/fixed/diff.patch` — exactly what changed.
- `demo-out/fixed/fixes.json` — applied fixes and remaining findings.

The sample is a three-VM automotive system:

| VM | Role | Intended config | Planted bug |
|---|---|---|---|
| `safety-vm` | QNX OS for Safety | 2 vCPUs on pCPU 0/1, 2 GB | — |
| `infotainment-vm` | Linux/Android guest | 2 vCPUs, 14 GB | both vCPUs pinned to pCPU 0; RAM overcommit |
| `cluster-vm` | QNX instrument cluster | 2 vCPUs on pCPU 6/7 | shares `/dev/qvmdisk0` with infotainment |

### Before and after

The clean reference is in [`examples/mixed-criticality-fixed/`](examples/mixed-criticality-fixed/). After the fixes, the same system reports `0 critical, 0 error, 0 warning, 0 info`:

![QVM Guard clean report](docs/report-fixed.png)

## Why not just `qvm`?

`qvm` validates a configuration when the VM starts. That is necessary, but it is late: the failure happens on the target, after deployment, and some dangerous configurations are perfectly legal.

QVM Guard catches the design-time cases `qvm` cannot reason about:

- **risky-but-legal pinning** — two vCPUs on one pCPU with different priorities; `qvm` accepts the config, the guest may later miss deadlines.
- **cross-VM budget conflicts** — total guest RAM above host memory, or one host device claimed by two VMs.
- **ordering mistakes** — `load` before `ram`, or `system` not first.
- **regressions in CI** — compare a config change against the host manifest before it ships.

QVM Guard is not a runtime validator and does not replace `qvm`. It is the pre-flight check that makes the `qvm` boot more likely to succeed and the resulting system more likely to meet its deadlines.

## Commands

```bash
# Generate a starter host manifest from the local machine
qvm-guard host --out host.json

# Validate one file or a directory of .qvmconf files
qvm-guard lint examples/mixed-criticality \
  --host examples/mixed-criticality/host.json \
  --root examples/mixed-criticality

# Machine-readable output for CI
qvm-guard lint ... --format json

# Static HTML topology report
qvm-guard report ... --html report.html

# Normalize and repair deterministic issues, write a diff
qvm-guard fix ... --out fixed/
```

Exit codes: `0` clean/info, `1` warnings, `2` errors/critical. `--host` is optional; without it QVM Guard synthesizes a host from the local CPU count and `/proc/meminfo`, and skips device-specific checks. `--root` enables guest-image existence checks.

## Rules

| ID | Severity | Rule |
|---|---|---|
| QVM001 | error | `system` must be present and the first entry |
| QVM002 | error | `ram`/`rom` must appear before `load` |
| QVM003 | warning | vCPU count exceeds host pCPU count |
| QVM004 | critical/warning | multiple vCPUs share a pCPU (critical if priorities differ) |
| QVM005 | error | undefined cluster or out-of-range runmask |
| QVM006 | error | scheduling priority outside 1–255 |
| QVM007 | error | guest RAM/ROM/reserve overlap inside one VM |
| QVM008 | error | total guest RAM exceeds host memory |
| QVM009 | critical | a host device is passed through to multiple VMs |
| QVM010 | warning | a host device is used twice inside one VM |
| QVM011 | error | overlapping vdev MMIO regions inside one VM |
| QVM012 | error | `intr` references an undefined controller |
| QVM013 | warning | guest image path does not exist |
| QVM014 | warning | duplicate vdev name |
| QVM015 | info | unknown vdev type (checks skipped) |
| QVM016 | info | no `cpu` entries; qvm creates one vCPU |
| QVM017 | warning | floating vCPUs exceed host pCPUs |
| QVM018 | warning | hostdev not present in the host manifest |
| QVM019 | error | duplicate VM name across files |
| QVM020 | error | duplicate `name` option in one vdev |
| QVM021 | error | parser error |

The full rationale and doc mapping are in [`docs/evidence.md`](docs/evidence.md) and [`docs/design.md`](docs/design.md). Common questions are answered in [`docs/faq.md`](docs/faq.md).

## How it works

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

- The parser is context-aware: `system`, `cpu`, `vdev`, and `pass` establish contexts; repeated options follow QNX's last-wins rules; unknown options are preserved.
- The host manifest models pCPUs, clusters, memory, and devices. The sample manifest is synthetic; in a real system these come from the BSP/startup and hardware design.
- Rules are pure functions over the model, so they are easy to test and extend.

## QNX evidence

QVM Guard is a host-side tool that reads QNX Hypervisor 8.0 configuration syntax. It encodes the semantics documented in:

- [VM configuration syntax](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_syntax.html)
- [vCPUs and hypervisor performance](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/perform/vcpu.html)
- [`cpu` option](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/cpu.html)
- [`ram` option](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/vm/ram.html)
- [VM configuration file example](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_file.html)
- [`qvm-check`](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/utils/qvm-check.html)

QNX's own documented VM configuration example is included as a compatibility fixture in [`examples/qnx-docs/`](examples/qnx-docs/). QVM Guard parses it and produces no critical, error, or warning findings.

If you have a QNX Hypervisor host, `qnx/validate-with-qvm.sh` appends `dryrun` to a config and runs `qvm` to validate it. See [`qnx/README.md`](qnx/README.md).

## Codelab

[`codelab/README.md`](codelab/README.md) walks through catching the mixed-criticality bug in about 10 minutes.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Status

Working MVP for the QNX Global Hackathon 2026.

- Category: **Developer Tooling & Host Tools**
- Bonus target: **Best Codelab / Tutorial**

## License

MIT
