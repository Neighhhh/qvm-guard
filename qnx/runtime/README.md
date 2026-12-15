# Running QVM Guard evidence on actual QNX 8.0

There are two different things we can run:

| Goal | What it proves | What it needs |
|---|---|---|
| Run the Python tool on QNX | QVM Guard is portable to QNX | QNX image with Python 3.10+ |
| Run `qvm-check` / `qvm dryrun` | The real QNX hypervisor accepts the configs | QNX Hypervisor host with hardware virtualization |

The second is the valuable one. `qvm dryrun` initializes a VM and exits before launching the guest; it is the on-target counterpart to our static parser.

## Requirements

1. **A no-charge non-commercial QNX SDP 8.0 license** and a myQNX account.
   - QNX may label it "QNX Non-Commercial License" or "QNX Everywhere"; the non-commercial license is the core of QNX Everywhere.
   - QNX Everywhere now includes QNX Hypervisor 8.0; the plain SDP entitlement is enough for the Tier 1 QNX OS boot.
2. **QNX SDP 8.0 + QNX Hypervisor** installed through QNX Software Center. The Hypervisor group package is `com.qnx.qnx800.target.hypervisor.group`.
3. **A supported development host.** QNX SDP officially supports Ubuntu 20.04/22.04/24.04 and RHEL 9. Colab is Ubuntu 22.04; Arch is not officially supported.
4. **Hardware virtualization for `qvm`.** The hypervisor needs VMX/SVM. If QNX runs inside QEMU, the host must expose KVM and nested virtualization.

Check the local host:

```bash
./qnx/runtime/check-host.sh
```

If `check-host.sh` reports no `vmx`/`svm` flag or no `/dev/kvm`, `qvm` cannot run on that machine. QNX can still boot under QEMU TCG for a portability check, but the hypervisor needs hardware virtualization. The host-side analyzer remains valid without it; capture `qvm` evidence only on a supported host or board.

Two viable paths remain:

- **Tier 1 — boot QNX 8.0 under QEMU TCG:** the captured transcript proves QNX 8.0 target execution. If the image includes Python, QVM Guard can also be run inside QNX; that is optional and not claimed by the current transcript.
- **Tier 2 — run `qvm dryrun`:** requires a KVM/nested-virtualization Linux host or a real QNX board/Raspberry Pi 4B with QNX Hypervisor. This is the stronger evidence.

## Colab path

A Tier 1 boot was captured on 2026-12-13; the transcript is [`qnx-tier1-console.log`](qnx-tier1-console.log). It proves QNX 8.0 target execution, not `qvm`. Tier 2 evidence was captured on free GitHub Actions: `qvm-check` passed, and QNX's sample plus three runtime-adapted contrast VMs passed `qvm dryrun`. See [`qnx-hypervisor-check.log`](qnx-hypervisor-check.log), [`qnx-hypervisor-dryrun-sample.log`](qnx-hypervisor-dryrun-sample.log), [`qnx-hypervisor-dryrun-3-vms.log`](qnx-hypervisor-dryrun-3-vms.log), and [`github-actions-kvm.md`](github-actions-kvm.md). If you have no credit card, the free GitHub Actions route is in [`github-actions-kvm.md`](github-actions-kvm.md) (Freestyle fallback included).

## Build the images

Following the QNX Hypervisor 8.0 guide:

```bash
source ~/qnx800/qnxsdp-env.sh

# 1. Build a guest image
mkdir -p ~/qnx-hv/guest
cd ~/qnx-hv/guest
mkqnximage --type=qvm

# 2. Build the hypervisor host in a separate directory
mkdir -p ~/qnx-hv/host
cd ~/qnx-hv/host
mkqnximage --qvm=yes --guest=~/qnx-hv/guest
```

The official reference is [Using mkqnximage to build a QNX hypervisor system](https://www.qnx.com/developers/docs/8.0/com.qnx.doc.hypervisor.user/topic/build/build_methods.html). The generated host image includes the guest passed with `--guest`; keep the host and guest build directories separate. The `mkqnximage` output directory contains the QEMU launch script/disk image. If the generated script does not use KVM, add:

```bash
-enable-kvm -cpu host
```

to the QEMU command. Use `--nographic` or a serial console if you need headless output.

## Validate on the QNX host

Inside the booted QNX hypervisor host:

```sh
qvm-check
grep virtualization /proc/config
```

`qvm-check` should return `0`; `/proc/config` should say `virtualization:enabled`.

The synthetic configs reference `/vm/images/*` and `/dev/hd1t178`; replace those with real paths in copies before running dryrun, and record what changed. Then run the helper on the adapted copies:

```sh
./qnx/validate-with-qvm.sh /tmp/qvm-guard-dryrun/safety.qvmconf
./qnx/validate-with-qvm.sh /tmp/qvm-guard-dryrun/infotainment.qvmconf
./qnx/validate-with-qvm.sh /tmp/qvm-guard-dryrun/cluster.qvmconf
```

Each helper call copies the config, appends `dryrun`, runs `qvm @ <file>`, and prints the result. Save the combined output:

```sh
./qnx/runtime/collect-qvm-evidence.sh /tmp/qvm-guard-dryrun/*.qvmconf \
  | tee qnx/transcript.txt
```

For the contrast story, capture both:

1. each file individually passes `qvm dryrun`;
2. `qvm-guard lint examples/dryrun-contrast` still reports QVM004, QVM009 (host range and host interrupt vector), QVM028 (shared backing path), QVM030 (APS isolation), and QVM003.
3. `qvm-guard verify examples/dryrun-contrast-qnx ... --qvm-dryrun-log qnx/runtime/qnx-hypervisor-dryrun-3-vms.log` prints `Per-VM qvm dryrun: PASS (3/3) | System-level QVM Guard: FAIL (3 critical, 3 warning)`.

That is the per-VM vs system-level proof.

## Persistence and sharing

- Keep the transcript in `qnx/transcript.txt` and reference it from `docs/verification.md`.
- Include the `qvm-check` output, QNX version, and the exact `mkqnximage` commands used.
- Do not commit QNX SDP binaries, license keys, credentials, or proprietary images. The transcript and commands are enough.

## Running QVM Guard itself on QNX

The tool uses only the Python standard library, so it can run on a QNX image with Python 3.10+. The QNX Developer Desktop includes Python; a minimal `mkqnximage` target may not. This is optional: the tool is designed host-side, and the important runtime evidence is `qvm dryrun`.

## Colab

Colab is useful for the **build** half: it is Ubuntu 22.04 and can install QNX SDP and run `mkqnximage`. It probably does **not** expose `/dev/kvm`, so running QNX Hypervisor inside Colab's QEMU is unlikely to work. Build the image in Colab, download it, and boot it on a KVM-capable local machine if one is available.

## If no virtualization is available

Do not fake it. The submission already has:

- QNX's documented `.qvmconf` compatibility fixture;
- the `qvm dryrun` per-VM vs QVM Guard system-level contrast;
- a 31-rule test matrix and 109 unit tests;
- 1,000,000-input parser fuzzing.

The runtime transcript is a bonus, not the foundation.
