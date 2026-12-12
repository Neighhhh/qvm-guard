# `qvm dryrun` contrast

`qvm`'s `dryrun` option validates **one VM configuration** and exits before launching the guest. That is necessary, but it cannot see a cross-VM collision: two separate `.qvmconf` files can each be valid while together they claim the same physical CPU or host device.

This directory is a minimal proof of that gap.

| File | Individually | Together |
|---|---|---|
| `safety.qvmconf` | valid | vCPU on pCPU 0, priority 10 |
| `infotainment.qvmconf` | valid | vCPU on pCPU 0, priority 12; claims `/dev/qvmdisk0` |
| `cluster.qvmconf` | valid | claims `/dev/qvmdisk0` |

Each file is a complete, syntactically valid VM configuration. Run one at a time and `qvm dryrun` (or `qvm-guard lint <one-file>`) has nothing to complain about. Run all three through QVM Guard and the system-level bugs appear:

- **QVM004** — `safety.qvmconf` and `infotainment.qvmconf` both pin a vCPU to pCPU 0 with different priorities.
- **QVM009** — `infotainment.qvmconf` and `cluster.qvmconf` both claim `/dev/qvmdisk0`.

The combined run also emits a QVM003 warning because the three VMs have three vCPUs on a two-pCPU host; that is another system-level fact no single-file dry-run can see.

The `vm/images/*` files are empty placeholders so the `load` path check passes.

## Run it

```bash
# Each file is clean on its own
for f in examples/dryrun-contrast/*.qvmconf; do
  qvm-guard lint "$f" --host examples/dryrun-contrast/host.json --root examples/dryrun-contrast
done

# The system is not clean
qvm-guard lint examples/dryrun-contrast \
  --host examples/dryrun-contrast/host.json \
  --root examples/dryrun-contrast
```

The first loop exits `0`; the combined lint exits `2` with QVM004 and QVM009.

## On a QNX host

If you have QNX Hypervisor 8.0, run `qnx/validate-with-qvm.sh` against each file individually. The script appends `dryrun` and runs `qvm`; each is expected to initialize and exit before launching its guest. That does not contradict the QVM Guard result: `qvm` validated one VM at a time, while QVM Guard validated the multi-VM system.

Do not claim a `qvm` transcript you did not actually capture.
