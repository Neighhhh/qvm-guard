# Colab evidence path (actual QNX 8.0, no KVM)

This is the **Tier 1** path: run QNX 8.0 itself under QEMU TCG in Colab, capture real QNX boot/toolchain evidence, and optionally run QVM Guard inside QNX if the image has Python.

A **no-charge non-commercial QNX SDP 8.0 license is sufficient** for this path. The portal may label it "QNX Non-Commercial License" instead of "QNX Everywhere"; the QNX Non-Commercial License is the core of QNX Everywhere. You do not need the QNX Hypervisor entitlement for Tier 1.

It does **not** prove `qvm`/QNX Hypervisor. Colab has no VMX/SVM or `/dev/kvm`; the hypervisor needs hardware virtualization. Do not present this as a `qvm` transcript.

## 0. What to capture

- `uname -a` on QNX 8.0
- `pidin info` and a short `pidin ar`
- the `mkqnximage --type=qemu` build output
- optionally a `qcc`-compiled hello-world running on the QNX target
- the QEMU headless console log (`output/qemu.out`)

Save the combined output as `qnx/transcript.txt`.

## 1. Get the license and installer

Follow the license steps in the parent README. You need:

- a myQNX account with the free QNX Everywhere license deployed;
- the QNX Software Center installer for Linux;
- the license key from myQNX License Manager.

## 2. Colab cells

Run these in separate cells, in order.

### Environment

```python
!lsb_release -a
!df -h /content
!nproc; free -h
!sudo apt-get update -qq
!sudo apt-get install -y -qq qemu-system-x86 openjdk-17-jre-headless sshpass
!qemu-system-x86_64 --version
```

### Upload the QNX Software Center installer

```python
from google.colab import files
uploaded = files.upload()   # choose qnx-setup-*-linux.run
```

Move it to a predictable path:

```python
import glob, shutil
installer = glob.glob("qnx-setup-*-linux.run")[0]
shutil.move(installer, "/content/qnx-setup.run")
print("/content/qnx-setup.run")
```

### Credentials (do not print them)

```python
import os, getpass
os.environ["QNX_USER"] = input("myQNX username: ")
os.environ["QNX_PASSWORD"] = getpass.getpass("myQNX password: ")
os.environ["QNX_LICENSE_KEY"] = getpass.getpass("QNX license key: ")
```

Alternatively use Colab secrets via `google.colab.userdata`.

### Install QNX Software Center and SDP 8.0

QNX documents a headless installer invocation that accepts the EULA and skips the GUI/auto-start:

```bash
chmod +x /content/qnx-setup.run
/content/qnx-setup.run force-override disable-auto-start agree-to-license-terms /content/qnxinstall
```

The QSC CLI is then at `/content/qnxinstall/qnxsoftwarecenter/qnxsoftwarecenter_clt`.

Activate the license. If only one license is deployed to the account, `-activateAll` avoids copying the key:

```bash
QSC=/content/qnxinstall/qnxsoftwarecenter/qnxsoftwarecenter_clt

$QSC -syncLicenseKeys \
  -myqnx.user="$QNX_USER" -myqnx.password="$QNX_PASSWORD" \
  -activateAll -listLicenseKeys
```

If `-activateAll` is not accepted, use `-addLicenseKey "$QNX_LICENSE_KEY"` instead.

Mirror package metadata, then install SDP 8.0:

```bash
$QSC -mirror -myqnx.user="$QNX_USER" -myqnx.password="$QNX_PASSWORD"

$QSC -cleanInstall \
  -destination /content/qnx800 \
  -installBaseline com.qnx.qnx800 \
  -myqnx.user="$QNX_USER" -myqnx.password="$QNX_PASSWORD"
```

The SDP install is several gigabytes; give it time. If the license is not found, check that the QSC command runs as the same user whose home directory contains the license (`~/.qnx/license`).

Verify:

```bash
source /content/qnx800/qnxsdp-env.sh
which qcc mkqnximage
qcc -V
```

### Build a QNX 8.0 QEMU image

```bash
source /content/qnx800/qnxsdp-env.sh
mkdir -p /content/qnx-vm
cd /content/qnx-vm
mkqnximage --type=qemu --arch=x86_64 --build
```

### Inject a post-start evidence snippet

`mkqnximage` creates `local/snippets/`. Add commands that run at the end of startup and print to the console:

```bash
cat > /content/qnx-vm/local/snippets/post_start.custom <<'EOF'
echo "=== QNX EVIDENCE START ==="
uname -a
pidin info
pidin ar | head -40
echo "=== QNX EVIDENCE END ==="
EOF

source /content/qnx800/qnxsdp-env.sh
cd /content/qnx-vm
mkqnximage --build
```

If the snippet does not appear on the serial console, retrieve it through SSH after boot (`mkqnximage --getip`, users `root`/`root` or `qnxuser`/`qnxuser`) or add the commands to `local/snippets/ifs_start.custom`.

### Run headless and capture the console

```bash
source /content/qnx800/qnxsdp-env.sh
cd /content/qnx-vm
mkqnximage --run=-h
sleep 90
tail -120 output/qemu.out
mkqnximage --stop
```

The headless console log is `output/qemu.out`. If QEMU is slow under TCG, increase the wait time.

### Save the evidence

```bash
cp /content/qnx-vm/output/qemu.out /content/qnx-evidence.txt
```

```python
from google.colab import files
files.download("/content/qnx-evidence.txt")
```

## 3. Optional: compile and run a target binary

On the Colab host:

```bash
source /content/qnx800/qnxsdp-env.sh
cat > /content/hello.c <<'EOF'
#include <stdio.h>
int main(void) {
    printf("hello from QNX 8.0 target\n");
    return 0;
}
EOF
qcc -Vgcc_ntox86_64 -o /content/hello /content/hello.c
```

Add the binary to the image via a snippet and run it from `post_start.custom`, or copy it to the running guest with `scp` and execute it. This is optional; the `uname`/`pidin` evidence already proves QNX 8.0 target execution.

## 4. What this proves

- QNX SDP 8.0 installed and built a QNX target image.
- QNX 8.0 booted under QEMU and ran target commands.
- Optionally, a `qcc`-cross-compiled binary ran on the target.

It does **not** prove:

- `qvm-check` or `qvm dryrun`;
- QNX Hypervisor execution;
- anything about the scheduler on real hardware.

Those require a KVM/nested host or a QNX board. Keep that distinction explicit in the submission.
