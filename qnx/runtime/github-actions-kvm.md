# Free nested-KVM attempt: GitHub Actions

GitHub-hosted x64 Linux runners expose `/dev/kvm` for Android virtualization.
Nested virtualization is **experimental and not officially supported**, but it is
free on public repositories. This is the no-credit-card alternative to renting a
GCP VM.

Do not claim a `qvm` pass unless the transcript shows `qvm-check exit: 0`.

Observed on 2026-12-13: one standard runner booted the QNX Hypervisor host and
reported `qvm-check exit: 0` / `virtualization:enabled` (see
`qnx-hypervisor-check.log`). QNX's built-in sample guest and three runtime-adapted
contrast VMs passed `qvm dryrun` (`Exiting: dryrun complete`, exit 0; see
`qnx-hypervisor-dryrun-sample.log` and `qnx-hypervisor-dryrun-3-vms.log`).

The runtime copies use the host's low guest-memory layout, controller-qualified
`pass intr` syntax, and real image/disk paths. They are not the unchanged
synthetic files.

A retry on a different runner failed with `PROCBASED2_VIRTUALIZEAPIC`, so the
free runner pool is heterogeneous and best-effort.

## 1. Supply the host image privately

Do **not** upload `qnx-hv-host.tgz` to a public GitHub release. It contains QNX
Software Development Platform / Hypervisor binaries, which are not redistributable
under the QNX Non-Commercial License. Keep the image in private storage (or a
short-lived signed URL).

In the repository, add Actions secrets:

- `QNX_HOST_IMAGE_URL` — private or signed URL for `qnx-hv-host.tgz`
- `QNX_HOST_IMAGE_TOKEN` — optional bearer token for that URL

Workflow artifacts contain only the console transcript `qnx-host.out`, never the
host image.

## 2. Run the workflow

```bash
gh workflow run qnx-hypervisor-kvm.yml
gh run watch
```

Or run it from **Actions → qnx-hypervisor-kvm → Run workflow** in the GitHub UI.

The workflow:

1. Enables `/dev/kvm` with a udev rule.
2. Fails immediately if the runner does not expose `vmx`/`svm`.
3. Installs QEMU.
4. Downloads `qnx-hv-host.tgz` from the private URL configured in repository secrets.
5. Boots the QNX Hypervisor host with `-enable-kvm -cpu host`.
6. Waits for the `QVM CHECK END` block from the image's `post_start` probe.
7. Uploads `qnx-host.out` as the `qnx-hypervisor-transcript` artifact.

Download it:

```bash
gh run download --name qnx-hypervisor-transcript
```

## 3. Read the transcript

Look for:

```text
=== QVM CHECK START ===
...
qvm-check exit: 0
virtualization:enabled
=== QVM CHECK END ===
```

If `qvm-check` is nonzero, the runner does not expose nested VMX usefully. Stop
and use the Freestyle option below rather than trying to reinterpret the output.

## Freestyle fallback (also no card)

Freestyle has a free tier with full nested virtualization, no credit card:
4 vCPU / 8 GB / 32 GB per VM and 200 vCPU-hours per month. Use the same host
tarball:

1. Create a Free account at <https://freestyle.sh/>.
2. Create an Ubuntu VM with nested virtualization.
3. Install `qemu-system-x86`.
4. Upload `qnx-hv-host.tgz`, extract it, and boot with:

```bash
qemu-system-x86_64 \
  -enable-kvm -cpu host -smp 4 -m 4G \
  -drive file=host/output/disk-qemu.vmdk,if=ide,id=drv0 \
  -nographic -kernel host/output/ifs.bin \
  -serial file:qnx-host.out \
  -object rng-random,filename=/dev/urandom,id=rng0 \
  -device virtio-rng-pci,rng=rng0 -vga none
```

5. Wait for the `QVM CHECK END` block and save `qnx-host.out`.

## What this proves

A captured `qvm-check exit: 0` plus `virtualization:enabled` is real QNX
Hypervisor host evidence. A failed boot or a nonzero check is still useful for
debugging, but it must not be presented as a pass.
