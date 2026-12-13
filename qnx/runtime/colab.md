# Optional Colab QNX 8.0 boot path

This path was executed on **2026-12-13**: QNX SDP 8.0 built a QNX 8.0 target
image, and it booted under QEMU TCG in Colab. The captured console transcript is
[`qnx-tier1-console.log`](qnx-tier1-console.log).

It does not run QNX Hypervisor or `qvm`: Colab does not expose hardware
virtualization. It proves QNX 8.0 target execution, not a `qvm` run.

A no-charge non-commercial QNX SDP 8.0 license is sufficient for the QNX OS boot.
You do not need the QNX Hypervisor entitlement for this path.

## What it can prove

- QNX SDP 8.0 installed and built a QNX target image.
- QNX 8.0 booted under QEMU TCG and ran target commands.
- Optionally, a `qcc`-cross-compiled binary ran on the target.

It does **not** prove `qvm-check`, `qvm dryrun`, or QNX Hypervisor execution.
Those require a KVM/nested host or a QNX board.

## Prerequisites

- a myQNX account with the non-commercial QNX SDP 8.0 license deployed;
- the QNX Software Center Linux installer;
- a Colab runtime with enough disk for the SDP (several GB).

## 1. Environment

```python
!sudo apt-get update -qq
!sudo apt-get install -y -qq qemu-system-x86 openjdk-17-jre-headless
!qemu-system-x86_64 --version
```

Upload the QNX installer through the Colab file picker, then:

```python
import glob, shutil
shutil.move(glob.glob("qnx-setup-*-linux.run")[0], "/content/qnx-setup.run")
```

## 2. Install QNX Software Center and SDP 8.0

```bash
chmod +x /content/qnx-setup.run
/content/qnx-setup.run force-override disable-auto-start agree-to-license-terms /content/qnxinstall
```

Activate the license (use `-addLicenseKey` instead of `-activateAll` if your
account has more than one key):

```bash
QSC=/content/qnxinstall/qnxsoftwarecenter/qnxsoftwarecenter_clt
# Offline key activation (preferred):
$QSC -addLicenseKey "$QNX_LICENSE_KEY"

# Or, if the key is already deployed to your account:
$QSC -syncLicenseKeys -myqnx.user="$QNX_USER" -myqnx.password="$QNX_PASSWORD" \
  -activateAll -listLicenseKeys

$QSC -mirrorBaseline qnx800 \
  -myqnx.user="$QNX_USER" -myqnx.password="$QNX_PASSWORD"

$QSC -cleanInstall -destination /content/qnx800 \
  -installBaseline com.qnx.qnx800 \
  -myqnx.user="$QNX_USER" -myqnx.password="$QNX_PASSWORD"
source /content/qnx800/qnxsdp-env.sh
which qcc mkqnximage
```

Install the Hypervisor group package too:

```bash
QSC=/content/qnxinstall/qnxsoftwarecenter/qnxsoftwarecenter_clt
$QSC -destination /content/qnx800 \
  -installPackage com.qnx.qnx800.target.hypervisor.group \
  -myqnx.user="$QNX_USER" -myqnx.password="$QNX_PASSWORD"
```

## 3. Build and boot a QEMU image

```bash
source /content/qnx800/qnxsdp-env.sh
mkdir -p /content/qnx-vm && cd /content/qnx-vm
mkqnximage --type=qemu --arch=x86_64 --build
```

To print target evidence on the serial console, add a snippet before the final
build:

```bash
cat > local/snippets/post_start.custom <<'EOF'
echo "=== QNX EVIDENCE START ==="
uname -a
pidin info
echo "=== QNX EVIDENCE END ==="
EOF
mkqnximage --build
```

`mkqnximage --run=-h` expects a Linux bridge and `qemu-bridge-helper`. On Colab
that fails with `Cannot find brctl` / `qemu-bridge-helper not setuid`. Boot the
generated image directly with QEMU TCG instead:

```bash
cd /content/qnx-vm
qemu-system-x86_64 \
  -smp 4 --cpu max -m 4G \
  -drive file=output/disk-qemu.vmdk,if=ide,id=drv0 \
  -pidfile output/qemu.pid -nographic \
  -kernel output/ifs.bin \
  -serial file:output/qemu.out \
  -object rng-random,filename=/dev/urandom,id=rng0 \
  -device virtio-rng-pci,rng=rng0 -vga none
```

Run it in the background or from a second shell, wait about two minutes, then:

```bash
grep -A30 "QNX EVIDENCE START" /content/qnx-vm/output/qemu.out
kill "$(cat /content/qnx-vm/output/qemu.pid)"
```

The observed boot reached `QNX noname 8.0.0 ... x86pc x86_64` and printed the
`pidin` output. The sshd startup logged a `Memory fault` because the QEMU
instance had no `vtnet0` interface; that does not affect the target boot or the
evidence block.

Download the transcript from Colab. Do not call this a `qvm` run.

The QNX Hypervisor build and `qvm` commands for a KVM/board host are in
[`README.md`](README.md).
