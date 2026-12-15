# `qvm dryrun` contrast

`qvm`'s `dryrun` option validates **one VM configuration** and exits before launching the guest. That is necessary, but it cannot see a cross-VM collision: two separate `.qvmconf` files can each be valid while together they claim the same pCPU, the same host physical range, or the same host interrupt vector.

| File | Individually | Together |
|---|---|---|
| `safety.qvmconf` | valid | vCPU on pCPU 0, priority 10; passes host range `0xfe200000` and host vector 57 |
| `infotainment.qvmconf` | valid | vCPU on pCPU 0, priority 12; passes the same range and vector; uses `/dev/hd1t178` |
| `cluster.qvmconf` | valid | uses `/dev/hd1t178` as a vdev backing path |

Each file is a complete, syntactically valid VM configuration. `qvm dryrun` (or `qvm-guard lint <one-file>`) has nothing to complain about. Run all three through QVM Guard and the system-level bugs appear:

- **QVM004** — safety and infotainment both pin a vCPU to pCPU 0 with different priorities.
- **QVM009** — the same host physical range (`0xfe200000–0xfe3fffff`) is passed to two VMs.
- **QVM009** — the same host interrupt vector (57) is passed to two VMs.
- **QVM028** — infotainment and cluster use the same file as an emulated vdev backend (a copying/coherency hazard, not hardware pass-through).
- **QVM030** — safety and best-effort share pCPU 0 without distinct APS partitions.

The combined run also emits a QVM003 warning because three vCPUs share a two-pCPU host, another system-level fact a single-file dry-run cannot see.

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

The first loop exits `0`; the combined lint exits `2` with three critical findings and three warnings.

The guest interrupt numbers intentionally differ (`57` vs `58`) but both map to host vector 57 with `=57`. Guest interrupt numbers are per-VM and are not a conflict by themselves; only the explicitly pinned host vector is. QVM Guard therefore does not flag two guests that happen to use guest IRQ 57 unless they collide on the host side.

The `vm/images/*` files are empty placeholders so the `load` path check passes.

## On a QNX host

If you have QNX Hypervisor 8.0, run `qnx/validate-with-qvm.sh` against each file individually. The script appends `dryrun` and runs `qvm`; each is expected to initialize and exit before launching its guest. That does not contradict the QVM Guard result: `qvm` validated one VM at a time, while QVM Guard validated the multi-VM system.

Do not claim a `qvm` transcript you did not actually capture.
