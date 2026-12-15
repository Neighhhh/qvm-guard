# Verification log

Reproducible evidence for the QVM Guard submission. Run from the repo root. This log also includes the captured QNX 8.0 Tier 1 boot, the QNX Hypervisor `qvm-check`, the sample `qvm dryrun`, and three runtime-adapted per-VM dryruns. The unchanged synthetic files are not claimed as direct qvm runs.

## Clean install and demo

```bash
python3 -m venv /tmp/qvm-venv
/tmp/qvm-venv/bin/pip install -e .
/tmp/qvm-venv/bin/qvm-guard demo --out /tmp/qvm-demo
```

Observed (abbreviated):

```
Summary: 1 critical, 1 error, 2 warning, 0 info

Scheduling what-if (10.0 ms, global fixed-priority vCPU model)
  pCPU 0: 90.0% utilized; 10 missed job(s)
    safety-vm/vCPU0 [safety]  prio 10  pCPU 0  200/1000us  10/10 job(s) missed (10 late, 0 unfinished)
  Safety-critical misses: 10

After fix:
0 critical, 0 error, 0 warning, 0 info
After fix — scheduling what-if:
  No deadline misses in the modeled horizon.
```

The fixer moves infotainment to pCPU 2/3, reassigns `/dev/hd1t178` to `/dev/hd1t179`, and reduces infotainment RAM by 2 GiB. `demo-out/fixed/diff.patch` contains only the changed lines; comments and formatting are retained.

## Installed wheel

The demo examples are packaged as data files, so the demo works outside the repo:

```bash
python3 -m pip wheel . -w /tmp/qvmwheel --no-deps
python3 -m venv /tmp/qvm-venv
/tmp/qvm-venv/bin/pip install /tmp/qvmwheel/qvm_guard-*.whl
cd /tmp
/tmp/qvm-venv/bin/qvm-guard demo --out /tmp/qvm-wheel-demo
```

Observed: the same `1 critical, 1 error, 2 warning` result, a clean fixed
placement, and no deadline misses, with examples read from
`/tmp/qvm-venv/share/qvm-guard/examples/`.

## Unit tests and 1-to-1 rule matrix

```bash
python3 -m unittest discover -s tests -q
```

Observed:

```
Ran 310 tests
OK
```

`tests/test_rule_matrix.py` has one minimal failing fixture and one minimal passing fixture for every rule, QVM001 through QVM031. `tests/test_pass_through.py` separately covers block and inline `pass` parsing, overlapping host ranges, duplicate host vectors, per-VM guest IRQ numbers, and the QVM028-vs-QVM009 distinction. `tests/test_ux.py` covers `qvm-guard explain` across all 31 rules, `host.json`/`workloads.json` auto-discovery, source-snippet diagnostics, and the HTML verdict banner. `tests/test_flagship.py` covers QNX APS sliding-window budgets + free-time borrowing, QNX Sporadic Server budget depletion/replenishment, analytical WCRT/slack/hyperperiod, SVG topology & guest-physical memory maps, multi-strategy `--strategy isolate|reprioritize|aps` + `--dry-run`, all 4 `qvm-guard init` board scaffolds, `studio` API (including live APS strategy preview), `diff --format markdown`, `watch --once`, and `action.yml`. The audit regression suites (`test_scheduler_audit.py`, `test_parser_audit.py`, `test_rules_audit.py`, `test_fixer_audit.py`, `test_scaffold_audit.py`, `test_dryrun_audit.py`, `test_studio_audit.py`, `test_sarif_audit.py`, `test_diff_audit.py`, `test_explain_audit.py`, `test_interactive_action_audit.py`, `test_report_cli_audit.py`, `test_docs_audit.py`, `test_pre_freeze_audit.py`) cover APS multi-pCPU budgets, overloaded WCRT, FIFO/RR, 0% APS partitions, event-driven performance, parser fuzz/build validation, pass forms, overlap sweeps, `@include` confinement, Studio CSRF/Host/Origin/symlink/include/env security, SARIF schema validity, fixer idempotency/data preservation, dryrun parsing, action shell execution, headless browser smoke, report exit codes, and docs/notebook consistency.

## Parser and model fuzzing

```bash
PYTHONPATH=src python3 scripts/fuzz.py --iterations 1000000 --model-iterations 10000 --seed 42
```

Observed:

```
parser: 1,000,000 inputs, 0 crashes
model:  10,000 inputs, 0 crashes
elapsed: 188.0s
```

The parser fuzz corpus includes comments, inline suppressions, includes, quoted/unterminated strings, braces, invalid/negative numbers, substitutions, sporadic specs, and `cpu`/`vdev`/`pass` contexts. The model fuzz corpus exercises `build_system`, `lint()`, and `simulate()` against a deterministic synthetic host, asserting job-accounting and timeline-segment invariants on every input.

## Lint the demo and the clean reference

```bash
qvm-guard lint examples/mixed-criticality \
  --host examples/mixed-criticality/host.json \
  --root examples/mixed-criticality

qvm-guard lint examples/mixed-criticality-fixed \
  --host examples/mixed-criticality-fixed/host.json \
  --root examples/mixed-criticality-fixed
```

Observed:

```
1 critical, 1 error, 2 warning, 0 info
CRITICAL QVM004  pCPU 0 ... best-effort vCPUs are at or above the safety vCPU's priority
ERROR    QVM008  Guest RAM totals 17.0 GiB, but the host budget is 15.0 GiB after reserving 1.0 GiB
WARNING  QVM028  Emulated vdevs ... same host backing file '/dev/hd1t178'
WARNING  QVM030  pCPU 0 shares safety and best-effort vCPUs without explicit APS partitions ...

0 critical, 0 error, 0 warning, 0 info
```

## SARIF 2.1.0

```bash
PYTHONPATH=src python3 -m qvm_guard lint examples/mixed-criticality \
  --host examples/mixed-criticality/host.json \
  --root examples/mixed-criticality \
  --format sarif > /tmp/qvm.sarif.json
```

Observed: valid JSON, SARIF `version: 2.1.0`, **4 results** (QVM004, QVM008, QVM028, QVM030), each with a `physicalLocation`. Exit code 2 because the demo intentionally has critical/error findings. The format is consumed by GitHub Code Scanning and other SARIF consumers.

## `qvm dryrun` contrast

```bash
for f in examples/dryrun-contrast/*.qvmconf; do
  qvm-guard lint "$f" --host examples/dryrun-contrast/host.json --root examples/dryrun-contrast
done

qvm-guard lint examples/dryrun-contrast \
  --host examples/dryrun-contrast/host.json \
  --root examples/dryrun-contrast
```

Observed:

```
cluster.qvmconf:       0 critical, 0 error, 0 warning
infotainment.qvmconf:  0 critical, 0 error, 0 warning
safety.qvmconf:        0 critical, 0 error, 0 warning
combined:              3 critical, 0 error, 3 warning
```

The combined run reports:

- QVM004 — pCPU 0 shared by infotainment (priority 12) and safety (priority 10);
- QVM009 — host interrupt vector 57 passed to both VMs;
- QVM009 — host physical range `0xfe200000–0xfe3fffff` passed to both VMs;
- QVM028 — one writable vdev backing path used by two VMs;
- QVM030 — safety and best-effort share pCPU 0 without APS partitions;
- QVM003 — three vCPUs on a two-pCPU host.

No single file has a per-VM error. This is the system-level gap `qvm dryrun` cannot see.

## QNX documentation compatibility

```bash
PYTHONPATH=src python3 -m qvm_guard lint examples/qnx-docs/qnx8-x86_64-guest.qvmconf
```

Observed:

```
No issues found.
Summary: 0 critical, 0 error, 0 warning, 0 info
```

The fixture is QNX's documented VM configuration example, parsed as-is.

## Scheduling what-if

```bash
qvm-guard simulate examples/mixed-criticality \
  --host examples/mixed-criticality/host.json \
  --workloads examples/mixed-criticality/workloads.json
```

Observed: pCPU 0 is **90%** utilized (200 + 350 + 350 µs per 1 ms), not over-subscribed. `safety-vm/vCPU0` has a 500 µs deadline, runs from 700 to 900 µs, and misses 10/10 jobs — all 10 late, 0 unfinished. Exit code 2.

```bash
qvm-guard simulate examples/mixed-criticality-fixed \
  --host examples/mixed-criticality-fixed/host.json \
  --workloads examples/mixed-criticality-fixed/workloads.json
```

Observed: no deadline misses; exit code 0.

## SMP / affinity starvation

```bash
qvm-guard simulate examples/affinity-starvation \
  --host examples/affinity-starvation/host.json \
  --workloads examples/affinity-starvation/workloads.json
```

Observed: pCPU 0 is 55% utilized, pCPU 1 is 35%, pCPU 2 is 20%, pCPU 3 is idle. `safety-vm/vCPU0` (pinned to pCPU 0) misses 10/10 deadlines, all late. Exit code 2.

```bash
qvm-guard simulate examples/affinity-starvation-fixed \
  --host examples/affinity-starvation-fixed/host.json \
  --workloads examples/affinity-starvation-fixed/workloads.json
```

Observed: safety on pCPU 0, infotainment on pCPU 1/3, cluster on pCPU 2; no deadline misses; exit code 0. `qvm-guard fix` on the broken scenario produces the same pCPU 1/3 placement.

## QNX 8.0 Tier 1 boot

QNX SDP 8.0 was installed in Colab and built a QNX 8.0 QEMU target:

```bash
source /content/qnx800/qnxsdp-env.sh
mkdir -p /content/qnx-vm && cd /content/qnx-vm
mkqnximage --type=qemu --arch=x86_64 --build
mkqnximage --build
```

`mkqnximage --run=-h` was not usable on Colab because it expects a Linux bridge
and setuid `qemu-bridge-helper`; the image was booted directly under QEMU TCG
with `-cpu max`. The full transcript is
[`qnx/runtime/qnx-tier1-console.log`](../qnx/runtime/qnx-tier1-console.log).

Observed:

```
=== QNX EVIDENCE START ===
QNX noname 8.0.0 2026/10/30-09:10:05EDT x86pc x86_64
CPU:X86_64 Release:8.0.0  FreeMem:3902MB/4095MB BootTime:Dec 13 04:06:15 UTC 2026
Processes: 18, Threads: 121
...
=== QNX EVIDENCE END ===
Startup complete
```

This proves a real QNX 8.0 target boot and target command execution. It does
**not** prove `qvm-check` or `qvm dryrun`; Colab has no hardware virtualization.

## QNX Hypervisor `qvm-check` (free GitHub Actions)

The GitHub Actions workflow [`.github/workflows/qnx-hypervisor-kvm.yml`](../.github/workflows/qnx-hypervisor-kvm.yml)
booted the QNX Hypervisor host under nested KVM on a standard public-repo
`ubuntu-latest` runner. The host image's startup probe captured:

```
=== QVM CHECK START ===
QNX noname 8.0.0 2026/10/30-09:10:05EDT x86pc x86_64
SVM Features (CPUID 8000_000A.ECX):
...
qvm-check exit: 0
virtualization:enabled
=== QVM CHECK END ===
```

Full transcript: [`qnx/runtime/qnx-hypervisor-check.log`](../qnx/runtime/qnx-hypervisor-check.log).

The runner pool is heterogeneous. A retry on a different runner failed
`qvm-check` with `secondary procbased controls can not turn on 0x1`
(`PROCBASED2_VIRTUALIZEAPIC`), so this is best-effort free infrastructure, not
a guaranteed CI platform.

## QNX sample `qvm dryrun`

The same host also ran QNX's built-in sample guest config with `dryrun`:

```
=== QVM SAMPLE DRYRUN START ===
[sample.dryrun.qvmconf:39] Vendor feature VIRTIO_NET_VF_GUEST_TS configured at bit 127
[sample.dryrun.qvmconf:23] Failed to arm a resource manager: Function not implemented
Exiting: dryrun complete
sample qvm dryrun exit: 0
=== QVM SAMPLE DRYRUN END ===
```

Transcript: [`qnx/runtime/qnx-hypervisor-dryrun-sample.log`](../qnx/runtime/qnx-hypervisor-dryrun-sample.log).

## Three runtime-adapted contrast VMs

Three **QNX-runtime copies** in `examples/dryrun-contrast-qnx/` passed
`qvm dryrun` on the same host:

```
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

Transcript: [`qnx/runtime/qnx-hypervisor-dryrun-3-vms.log`](../qnx/runtime/qnx-hypervisor-dryrun-3-vms.log).

The `Failed to arm a resource manager: Function not implemented` line from the
safety run is also emitted by QNX's own built-in sample config in
[`qnx-hypervisor-dryrun-sample.log`](../qnx/runtime/qnx-hypervisor-dryrun-sample.log);
it is not an error introduced by the QVM Guard example.

The copies were adapted for the QNX host: low guest-memory layout, controller-
qualified `pass intr` syntax (for example `intr safety-ioapic:57=57`), and the
host's `/data/hypervisor/guest/ifs.bin` + `/dev/qvmdisk0` paths. They are not the
unchanged synthetic files, and a per-VM `qvm` process cannot see their cross-VM
conflicts anyway. QVM Guard catches those on both the original and runtime
files.

## Unified runtime vs system verification

```bash
PYTHONPATH=src python3 -m qvm_guard verify examples/dryrun-contrast-qnx \
  --host examples/dryrun-contrast-qnx/host.json \
  --root examples/dryrun-contrast-qnx \
  --qvm-dryrun-log qnx/runtime/qnx-hypervisor-dryrun-3-vms.log | head -2
```

Observed:

```
QVM Guard verification
Per-VM qvm dryrun: PASS (3/3) | System-level QVM Guard: FAIL (3 critical, 3 warning)
```

The same side-by-side panel is rendered in HTML by `qvm-guard report ... --qvm-dryrun-log ...`.

## QNX target introspection, diff, includes, and suppressions

```bash
PYTHONPATH=src python3 -m qvm_guard host --from-qnx qnx/runtime/qnx-tier1-console.log --out /tmp/qnx-host.json
```

Observed: `Host: noname | 4 pCPUs | 4293918720 bytes RAM | arch: x86_64`, with clusters `_cpu-0`..`_cpu-3`. The parser also handles `pidin syspage=cluster` and `pidin syspage=asinfo` sections (tested in `tests/test_qnx_host.py`).

```bash
PYTHONPATH=src python3 -m qvm_guard diff examples/mixed-criticality examples/mixed-criticality-fixed
```

Observed: `0 new, 4 resolved` findings, guest RAM `17.0 GiB -> 14.0 GiB (-3.0 GiB)`, infotainment vCPUs `pCPU 0 -> pCPU 2` and `pCPU 0 -> pCPU 3`, and safety misses `10 -> 0 (-10)` with exit code 0. Reversing the order returns exit code 2 and reports four new findings.

Inline suppressions, `--ignore`, `@include`, shmem/peer/APS rules, and dryrun parsing are exercised by `tests/test_p1.py`.

## Static report screenshots

`docs/report.png`, `docs/report-fixed.png`, `docs/report-affinity.png`, `docs/studio.png`, `docs/interactive.png`, `docs/architecture.png`, and `docs/thumbnail.png` were captured with headless Chromium using the unified high-contrast dark theme. `docs/thumbnail.png` combines the `3/3 PASS` vs `10/10 safety misses` verdict with the live Gantt from the broken mixed-criticality report; `docs/interactive.png` and `docs/studio.png` show the browser sandbox and local Python Studio workbench on `examples/mixed-criticality`.
