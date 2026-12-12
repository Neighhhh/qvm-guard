# Running QVM Guard evidence on QNX

QVM Guard is a host-side analyzer. The static lint does not require QNX. This directory is for the optional runtime evidence: validating a config with the real `qvm` process on a QNX Hypervisor 8.0 host.

For the full build-and-boot path on actual QNX 8.0, see [`runtime/README.md`](runtime/README.md). Check the host with [`runtime/check-host.sh`](runtime/check-host.sh) before promising a `qvm` transcript.

## What you need

1. A QNX SDP 8.0 installation with QNX Hypervisor.
2. A QNX target or host with hardware virtualization enabled.
3. `qvm` and `qvm-check` on the target/host.

QNX Everywhere provides a free non-commercial license for QNX SDP 8.0, including the QNX Hypervisor for non-commercial use. See <https://qnx.software/en/developers/get-started/qnx-everywhere>.

## Check the host

```bash
qvm-check
```

Exit status:

- `0` — the system supports QNX hypervisor operation.
- `1` — it does not.
- `2` — inconclusive; read the message.

If `qvm-check` is not `0`, the runtime dry-run cannot prove anything. Use the static QVM Guard report instead; do not claim a runtime validation you did not run.

## Validate a config

`qvm` validates a config when it starts the VM. To validate without launching the guest, add the `dryrun` option to a copy of the config and run `qvm`:

```bash
./validate-with-qvm.sh examples/mixed-criticality/safety.qvmconf
```

The helper:

1. copies the config to a temporary file,
2. appends `dryrun`,
3. runs `qvm @ <tempfile>`,
4. cleans up.

Run it on the QNX target/host, not on the Linux host. The paths in `load` must exist on the target.

## What this proves

- The `.qvmconf` syntax is accepted by the real `qvm` parser.
- The VM can initialize its resources and exit before launching the guest.
- It does **not** prove the guest boots, that priorities are correct, or that the guest meets its deadlines. QVM Guard's static rules cover the design-time risks that `qvm` accepts but cannot reason about.

## Per-VM dryrun vs system-level validation

`qvm dryrun` validates one VM. [`examples/dryrun-contrast/`](../examples/dryrun-contrast/) contains three files that each pass individually but collide as a system (shared pCPU, shared host physical range and interrupt vector, shared writable vdev backing path). Run the helper against each file to capture the per-VM half; run `qvm-guard lint` on the directory for the system half.

## Recording evidence

For the submission, capture:

```bash
qvm-check
./validate-with-qvm.sh path/to/config.qvmconf
```

A transcript or short screen recording of those two commands is enough. Keep the output in `qnx/transcript.txt` if you want it in the repo.
