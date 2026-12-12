# Clean reference configuration

This is the **isolation** fix for `examples/mixed-criticality/`:

- `safety-vm` keeps pCPU 0/1 at priority 10.
- `infotainment-vm` moves to pCPU 2 and 3, so no pCPU is shared.
- Guest RAM is reduced to 11 GiB, leaving 1 GiB of the 15 GiB guest budget unused.
- The duplicate backing path moves from `/dev/hd1t178` to `/dev/hd1t179`.
- Placeholder guest images live under `vm/images/`.

```bash
qvm-guard lint examples/mixed-criticality-fixed \
  --host examples/mixed-criticality-fixed/host.json \
  --root examples/mixed-criticality-fixed

qvm-guard simulate examples/mixed-criticality-fixed \
  --host examples/mixed-criticality-fixed/host.json \
  --workloads examples/mixed-criticality-fixed/workloads.json
```

Expected: `0 critical, 0 error, 0 warning, 0 info` and no deadline misses.

The alternative **re-prioritise** fix keeps both VMs on pCPU 0, raises safety above
infotainment, and still meets every deadline. QVM004 remains a warning: sharing a
pCPU with a safety VM adds interference even when the priority order is correct.
Use re-prioritisation only when that sharing is explicitly part of the safety case;
otherwise use this isolation reference.

The `vm/images/*` files are empty placeholders. They exist only to exercise the
`load` path check; they are not bootable QNX images.
