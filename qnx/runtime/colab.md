# Optional Colab QNX 8.0 boot path

This is an **optional** path for capturing a real QNX 8.0 target boot with no local
QNX installation. It does not run QNX Hypervisor or `qvm`: Colab does not expose
hardware virtualization. The submitted evidence does not depend on this path, and
it has not been executed for the submission.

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

Run headless and capture the console:

```bash
mkqnximage --run=-h
sleep 90
tail -120 output/qemu.out
mkqnximage --stop
cp output/qemu.out /content/qnx-evidence.txt
```

Download `/content/qnx-evidence.txt` from Colab and, if you publish it, say
exactly what it shows: a QNX 8.0 boot and target commands, not a `qvm` run.

The QNX Hypervisor build and `qvm` commands for a KVM/board host are in
[`README.md`](README.md).
