# Clean reference configuration

This is the repaired version of `examples/mixed-criticality/`:

- `infotainment-vm` vCPUs moved to pCPU 2 and 3,
- guest RAM reduced to 12 GB so the total fits the 16 GB host with headroom,
- the duplicate disk moved to `/dev/qvmdisk1`,
- placeholder guest images added under `vm/images/` so the example lints cleanly.

Run:

```bash
qvm-guard lint examples/mixed-criticality-fixed \
  --host examples/mixed-criticality-fixed/host.json \
  --root examples/mixed-criticality-fixed

qvm-guard simulate examples/mixed-criticality-fixed \
  --host examples/mixed-criticality-fixed/host.json \
  --workloads examples/mixed-criticality-fixed/workloads.json
```

Expected: `0 critical, 0 error, 0 warning, 0 info` and no deadline misses.

The `vm/images/*` files are empty placeholders. They exist only to exercise the `load` path check; they are not bootable QNX images.
