# QNX documentation example

`qnx8-x86_64-guest.qvmconf` is copied from the QNX Hypervisor 8.0 User's Guide:

<https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/config/qvm_file.html>

It is a compatibility fixture: QVM Guard must parse QNX's own documented syntax and must not invent findings for it.

Run:

```bash
qvm-guard lint examples/qnx-docs/qnx8-x86_64-guest.qvmconf
```

Expected: no critical, error, or warning findings. The fixture exercises:

- `system` first
- `ram` with and without an explicit start address
- `rom`
- multiple `cpu` entries
- `load`
- vdev contexts with `loc`, `intr`, `name`, `peer`, and `hostdev`
- two `8259` vdevs of the same type (unique context indices)

The `load` path is intentionally a placeholder; without `--root` QVM Guard does not check it.
