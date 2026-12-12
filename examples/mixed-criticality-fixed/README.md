# Clean reference configuration

This is the **re-prioritise** fix for `examples/mixed-criticality/`:

- `safety-vm` is raised to priority 20.
- `infotainment-vm` keeps both vCPUs on pCPU 0 but at priorities 5 and 4, below safety.
- Guest RAM is reduced to 11 GB, leaving 1 GiB of the 15 GiB guest budget unused.
- The duplicate backing path moves from `/dev/hd1t178` to `/dev/hd1t179`.
- Placeholder guest images live under `vm/images/`.

pCPU 0 is still 90% utilised. Safety runs first and completes at 200 µs; infotainment finishes by 900 µs; no deadlines are missed.

This is a **sharing design**: safety is at the top of the priority order, so QVM004 does not flag it as a critical inversion. That is a deliberate choice, not proof that sharing is safe. If your safety case requires physical isolation, use the isolation fix (`qvm-guard fix`) instead.

```bash
qvm-guard lint examples/mixed-criticality-fixed \
  --host examples/mixed-criticality-fixed/host.json \
  --root examples/mixed-criticality-fixed

qvm-guard simulate examples/mixed-criticality-fixed \
  --host examples/mixed-criticality-fixed/host.json \
  --workloads examples/mixed-criticality-fixed/workloads.json
```

Expected: `0 critical, 0 error, 0 warning, 0 info` and no deadline misses.

The alternative **isolation** fix — move infotainment to pCPU 2/3 — is what `qvm-guard fix` produces from the broken config. Both are valid; the reference here demonstrates the smaller change.

The `vm/images/*` files are empty placeholders. They exist only to exercise the `load` path check; they are not bootable QNX images.
