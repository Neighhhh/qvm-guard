# Verification log

This is the reproducible evidence for the v1.0 submission. Run from the repo root.

## Clean clone, install, demo

```bash
python3 -m venv /tmp/qvm-venv
/tmp/qvm-venv/bin/pip install -e .
/tmp/qvm-venv/bin/qvm-guard demo --out /tmp/qvm-demo
```

Observed:

```
Summary: 2 critical, 1 error, 3 warning, 0 info
  safety-vm/vCPU0  prio 10  300/1000us  10/10 job(s) missed
  ...
After fix:
0 critical, 0 error, 3 warning, 0 info
After fix — scheduling what-if:
  No deadline misses in the modeled horizon.
```

The exit code is 0; the remaining warnings are the intentionally missing guest images.

## Unit tests and 1-to-1 rule matrix

```bash
python3 -m unittest discover -s tests -q
```

Observed:

```
Ran 48 tests
OK
```

`tests/test_rule_matrix.py` has one minimal failing fixture and one minimal passing fixture for every rule, QVM001 through QVM027.

## Parser and model fuzzing

```bash
PYTHONPATH=src python3 scripts/fuzz.py --iterations 1000000 --model-iterations 10000 --seed 42
```

Observed:

```
parser: 1,000,000 inputs, 0 crashes
model:  10,000 inputs, 0 crashes
elapsed: 81.9s
```

The parser fuzz corpus includes comments, quotes, braces, invalid numbers, substitutions, `cpu`/`vdev` contexts, and random tokens. The model fuzz corpus exercises `build_system` against the same inputs.

## SARIF 2.1.0

```bash
PYTHONPATH=src python3 -m qvm_guard lint examples/mixed-criticality \
  --host examples/mixed-criticality/host.json \
  --root examples/mixed-criticality \
  --format sarif > /tmp/qvm.sarif.json
```

Observed: valid JSON, `version: 2.1.0`, six results for the demo, each with a `physicalLocation` and file/line. Exit code is 2 because the demo intentionally has critical/error findings.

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
cluster.qvmconf:0
infotainment.qvmconf:0
safety.qvmconf:0
combined:2
```

The combined run reports QVM004 (pCPU 0 shared with different priorities), QVM009 (`/dev/qvmdisk0` claimed twice), and QVM003 (three vCPUs on two pCPUs). No single file has a per-VM error. This is the system-level gap `qvm dryrun` cannot see.

We did not have a QNX Hypervisor host in this environment, so no `qvm` transcript is claimed. `qnx/runtime/check-host.sh` reports Arch Linux with no `vmx`/`svm` flag and no `/dev/kvm`; `qvm` cannot run here. `qnx/validate-with-qvm.sh` is provided for a real host, and `qnx/runtime/` documents the QNX SDP + `mkqnximage --qvm=yes` path for running it on a KVM/nested host or QNX board.

## QNX documentation compatibility

```bash
PYTHONPATH=src python3 -m qvm_guard lint examples/qnx-docs/qnx8-x86_64-guest.qvmconf
```

Observed: `No issues found.` for QNX's documented `qnx8-x86_64-guest` example.

## Scheduling what-if

```bash
qvm-guard simulate examples/mixed-criticality \
  --host examples/mixed-criticality/host.json \
  --workloads examples/mixed-criticality/workloads.json
```

Observed: pCPU 0 is 100% utilized; `safety-vm/vCPU0` misses 10/10 deadlines because the best-effort infotainment vCPUs run at priorities 12/11 and the safety vCPU runs at 10. Exit code 2.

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

Observed: pCPU 0 and 1 run the two infotainment vCPUs (affinity `{0,1}`), pCPU 2 runs the cluster, pCPU 3 is idle, and `safety-vm/vCPU0` (pinned to pCPU 0) misses 10/10 deadlines. Exit code 2.

```bash
qvm-guard simulate examples/affinity-starvation-fixed \
  --host examples/affinity-starvation-fixed/host.json \
  --workloads examples/affinity-starvation-fixed/workloads.json
```

Observed: pCPU 0 safety, pCPU 1/3 infotainment, pCPU 2 cluster; no deadline misses; exit code 0. `qvm-guard fix` on the broken scenario produces the same pCPU 1/3 placement.
