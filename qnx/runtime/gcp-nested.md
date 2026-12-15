# Tier 2: booting the QNX Hypervisor host on a nested KVM VM

This runbook is for the **only** remaining high-value runtime evidence:
`qvm-check` and `qvm dryrun` running on a real QNX Hypervisor host.

It has **not** been executed for the submitted evidence. Do not update
`README.md` or `docs/verification.md` with a `qvm` transcript
until the commands below actually succeed.

## What you need

- The QNX Hypervisor host image tarball built in Colab (`qnx-hv-host.tgz`), kept private; do not upload it to a public GitHub release.
- A Linux VM with **nested Intel VT-x** exposed. GCP is the least surprising
  option; Hetzner Cloud does **not** support nested virtualization.
- About two hours: VM setup, image upload, QEMU boot, and transcript capture.

## 1. Create the GCP VM

Use an Intel family (`n2-standard-2` or larger), not E2 or an ordinary AMD
instance:

```bash
gcloud compute instances create qvm-guard-kvm \
  --zone=us-central1-a \
  --machine-type=n2-standard-2 \
  --image-family=ubuntu-2204-lts \
  --image-project=ubuntu-os-cloud \
  --enable-nested-virtualization \
  --boot-disk-size=50GB
```

Check the current price before starting. Delete the VM when the transcript is
captured.

## 2. Verify nested virtualization before doing anything else

```bash
gcloud compute ssh qvm-guard-kvm --zone=us-central1-a

/path/to/qvm-guard/qnx/runtime/check-nested-host.sh
```

The script must print `PASS: nested KVM is available`. If not, stop and delete
the VM; the QNX hypervisor cannot run there.

Install QEMU and tools:

```bash
sudo apt-get update -qq
sudo apt-get install -y qemu-system-x86 qemu-utils
```

## 3. Upload the QNX host image

From the machine that has the tarball:

```bash
gcloud compute scp qnx-hv-host.tgz qvm-guard-kvm:/tmp/ \
  --zone=us-central1-a
```

On the VM:

```bash
mkdir -p ~/qnx-hv
tar -xzf /tmp/qnx-hv-host.tgz -C ~/qnx-hv
find ~/qnx-hv -maxdepth 3 -type f | head -40
```

The host image built for this run also has a `post_start.custom` snippet that
prints `qvm-check` and `/proc/config` automatically. If you rebuild the host,
add the same snippet before the final `mkqnximage --build`:

```sh
cat > local/snippets/post_start.custom <<'EOF'
echo "=== QVM CHECK START ==="
uname -a
qvm-check
echo "qvm-check exit: $?"
grep virtualization /proc/config || true
echo "=== QVM CHECK END ==="
EOF
```

`mkqnximage` normally writes a run script and an `output/` directory. Find the
launch script and inspect it:

```bash
find ~/qnx-hv -name '*.sh' -o -name 'run*' | head -20
```

If the script does not pass through KVM, add these to the QEMU invocation:

```bash
-enable-kvm -cpu host
```

Use `-nographic -serial mon:stdio` for a headless console. If the generated
script uses a bridge that does not exist, replace the network arguments with
user-mode networking:

```bash
-netdev user,id=net0 -device virtio-net-pci,netdev=net0
```

## 4. Boot QNX and check the hypervisor

Inside the QNX host console:

```sh
uname -a
qvm-check
grep virtualization /proc/config
```

Expected:

```text
virtualization:enabled
```

`qvm-check` must return **0**. If it returns 1 or 2, stop. Do not claim a
runtime validation; the host does not support the hypervisor configuration.

## 5. Prepare the dryrun configs

The synthetic examples reference `/vm/images/*` and `/dev/hd1t178`, which
probably do not exist on the QNX host. Use **copies** and point them at real
paths:

```sh
mkdir -p /tmp/qvm-guard-dryrun
cp /path/to/qvm-guard/examples/dryrun-contrast/*.qvmconf /tmp/qvm-guard-dryrun/

find / -name '*.ifs' 2>/dev/null | head
ls /dev/hd* 2>/dev/null
```

Edit the copies so each `load` points at an existing guest image. If there is
no suitable block device for `hostdev`, remove the `vdev virtio-blk` block from
the runtime copies; the per-VM dryrun still exercises the pCPU and pass-through
claims. Record exactly what you changed.

Each file should be run separately:

```sh
/path/to/qvm-guard/qnx/validate-with-qvm.sh /tmp/qvm-guard-dryrun/*.qvmconf
```

The expected result is that each per-VM dryrun passes. The cross-VM conflicts
(QVM004/QVM009/QVM028) are intentionally not visible to a single `qvm` process;
that is the contrast QVM Guard exists to show.

## 6. Capture and save the transcript

```sh
/path/to/qvm-guard/qnx/runtime/collect-qvm-evidence.sh \
  /tmp/qvm-guard-dryrun/*.qvmconf \
  | tee /tmp/qnx-transcript.txt
```

Download:

```bash
gcloud compute scp qvm-guard-kvm:/tmp/qnx-transcript.txt . \
  --zone=us-central1-a
```

Keep the exact `qvm-check` output, QNX version, QEMU command, and any config
adaptations. Then, and only then, update the submission evidence.

## 7. Clean up

```bash
gcloud compute instances delete qvm-guard-kvm --zone=us-central1-a
```

## Failure rules

- No `vmx`/`svm` or `/dev/kvm` → delete the VM; do not rent another blind.
- `qvm-check` nonzero → stop; do not claim a runtime pass.
- `qvm dryrun` fails because a synthetic image/device path is missing → adapt
  the copies and record the change; do not claim the original file passed.
- Do not commit QNX SDP binaries, license keys, credentials, or proprietary
  images.
