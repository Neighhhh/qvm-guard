# QNX runtime copies

These are the QNX-host runtime copies of `../dryrun-contrast/`. They differ only
where the QNX 8.0 QEMU host required it:

- low guest RAM (`0xa0000`/`0xc0000` layout) instead of the larger synthetic
  memory ranges;
- `pass intr` uses the controller-qualified form
  (`safety-ioapic:57=57`, `infotainment-ioapic:58=57`);
- `load` points at `/data/hypervisor/guest/ifs.bin`;
- `hostdev` points at `/dev/qvmdisk0`.

The cross-VM conflicts are unchanged. Each file lints clean on its own; together
they produce QVM004, QVM009 (host range and host vector), QVM028, QVM030, and QVM003. These adapted copies each passed real per-VM `qvm dryrun` (3/3, exit 0); use `qvm-guard verify ... --qvm-dryrun-log qnx/runtime/qnx-hypervisor-dryrun-3-vms.log` to see the per-VM runtime PASS beside the system-level lint FAIL.

QNX evidence: `qnx/runtime/qnx-hypervisor-dryrun-3-vms.log` from
`.github/workflows/qnx-hypervisor-kvm.yml`.
