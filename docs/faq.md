# QVM Guard FAQ

## Is QVM Guard a replacement for `qvm`?

No. `qvm` is the runtime that creates and runs the VM. QVM Guard is a static pre-flight analyzer. It catches design-time resource conflicts and risky-but-legal configurations before deployment. The ideal workflow is `qvm-guard lint` in CI, then `qvm` on the target.

## Does it need a QNX installation?

No. QVM Guard is a host-side Python tool. It parses the QNX Hypervisor 8.0 `.qvmconf` syntax and encodes the rules from the QNX documentation. A QNX installation is only needed for the optional `qvm` dry-run evidence, which is documented in `qnx/README.md`.

## Is this just a config syntax linter?

No. Syntax is the easy part. QVM Guard builds a host + VM resource model: pCPUs and clusters, vCPU pinning and priorities, guest memory, vdev MMIO/IRQ assignment, and host-device ownership. The valuable rules are the cross-resource ones, such as multiple vCPUs on one pCPU and one host device claimed by two VMs.

It also includes a scheduling what-if: given a period, execution time, and deadline per vCPU, it simulates fixed-priority preemptive vCPU scheduling on each pCPU and shows the deadline misses as a Gantt timeline.

## Is the scheduling simulation a QNX timing guarantee?

No. It is an approximate, event-stepped global fixed-priority preemptive vCPU model with 1 µs granularity. Unspecified policy defaults to QNX round-robin with a configurable timeslice (default 4000 µs); explicit `f` is FIFO and `o` is treated as round-robin. It models multi-pCPU affinity and migration, so it can show a safety vCPU blocked on its pinned core while another pCPU is idle. It supports an optional `--switch-overhead-us` context-switch cost, QNX Sporadic Server and APS sliding-window budgets, and analytical WCRT/slack, while intentionally excluding hardware interrupts, host service threads, cache/bus effects, and the guest scheduler. It is useful for comparing placements and demonstrating why a pinning/affinity conflict matters; it is not a substitute for measurement on the target. The report says this explicitly.

## Does the simulation require a QNX runtime?

No. It runs on the host from the parsed configuration and the `workloads.json` file. The optional `qvm` dry-run is separate runtime evidence.

## How is it different from the other QNX tools?

- `qvm` validates at boot, on the target.
- `qvm dryrun` validates **one VM configuration** and exits before launching the guest.
- QNX System Profiler and `tracelogger` analyze runtime traces.
- QNX Software Center manifests handle installation/file inventory.
- QVM Guard models the whole hypervisor system before boot and catches cross-VM resource conflicts.

It is complementary: use it before `qvm` and alongside trace analysis after boot.

## Why not just `qvm dryrun`?

`qvm dryrun` is per-VM. Three `.qvmconf` files can each be individually valid while together they pin two vCPUs to the same pCPU with different priorities, pass the same host range/vector to two VMs, share a writable vdev backing path, or omit APS isolation. `examples/dryrun-contrast/` is a minimal proof: each file lints clean on its own; the combined system reports QVM004, QVM009 (the same host physical range and host interrupt vector passed to two VMs), QVM028 (a shared emulated-vdev backing path), and QVM030. The runtime-adapted copies in `examples/dryrun-contrast-qnx/` each passed real per-VM `qvm dryrun` (3/3), yet the combined system fails lint; `qvm-guard verify --qvm-dryrun-log ...` shows the two verdicts side by side. QVM Guard validates the system, not one file at a time.

## How is the parser QNX-faithful?

- Bare memory addresses default to hexadecimal; bare lengths default to decimal (`0x`/`0d` override).
- `ram`/`rom` must appear before `load`.
- An `intr` controller should be declared before the device that references it; QVM023 reports forward references.
- Repeated scalar options in one context are treated as last-value-wins **as an explicit assumption**; QVM022 warns so the assumption is visible.
- `$env{}`, `$asinfo_start{}`, and `$asinfo_length{}` are resolved or reported as QVM026; `qvm-guard host --from-qnx` can extract real asinfo ranges and clusters from QNX `pidin` output.
- `@file` fragments are expanded relative to the including file with cycle detection.
- Inline `# qvm-guard: ignore QVM004 -- reason` suppressions and `--ignore` are supported; suppressed findings remain visible in reports.
- Architecture checks reject x86-only vdevs on ARM and ARM-only vdevs on x86.

## How is it tested?

- 310 unit tests, including a 1-to-1 failing/passing fixture matrix for all 31 rules, APS/Sporadic/WCRT engine tests, all 4 `init` board scaffolds, local `studio` API, PR Markdown diff, CLI auto-discovery/`explain`, and affinity/migration scenarios.
- QNX's own documented `.qvmconf` example is a compatibility fixture.
- `scripts/fuzz.py` exercises parser, model, lint, and simulation invariants with fixed-seed fuzzing.
- `qvm-guard lint --format sarif` emits SARIF 2.1.0 for GitHub Code Scanning and other SARIF consumers.

## Does it cover every QNX option and vdev?

No, and it says so. Unknown vdev types are reported as `QVM015` info; the parser preserves unknown tokens instead of dropping them. The current rules cover the high-risk core: CPU pinning, memory, PCI/host devices, MMIO, interrupts, and ordering. The rule set is extensible.

## Does it work with QNX Hypervisor for Safety?

The `.qvmconf` syntax is shared. The design-time rules apply to both. Safety certification still requires the vendor's safety process and runtime evidence; QVM Guard does not certify anything.

## Is the demo a real bootable system?

No. `examples/mixed-criticality/` is a synthetic but realistic configuration, and `host.json` is a synthetic 8-pCPU/16 GiB host. The `vm/images/*` files in the demo and fixed examples are empty placeholders used to exercise the `load` path check. The configuration syntax and rules are real and tied to QNX documentation.

## Can I use it in CI?

Yes:

```bash
qvm-guard lint configs/ --host host.json --format sarif > qvm-guard.sarif
qvm-guard diff main/ feature-branch/ --format json
```

Exit codes: `0` clean/info, `1` warnings, `2` errors/critical; `diff` returns 2 for new critical/error findings or a safety-miss regression; `simulate` returns 2 only for safety-critical misses when a `criticality` map is configured. The repository includes a GitHub Actions workflow that runs the tests, the demo, and a lint of QNX's documented example.

## Why Python?

Zero runtime dependencies, runs on Linux/macOS/Windows, and is easy for judges to run. The tool is not on the target; it is a host-side developer tool. The QNX-specific value is in the model and rules, not the implementation language.

## Does it use AI?

The implementation was accelerated with coding agents, but the tool itself is deterministic and offline. The QNX-specific rules were checked against the QNX Hypervisor 8.0 documentation and covered by tests, including QNX's own documented configuration example.
