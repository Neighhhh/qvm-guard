#!/usr/bin/env python3
"""Boot the QNX host image and run qvm dryrun over the serial console."""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

import pexpect


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("host_dir", type=Path)
    parser.add_argument("--timeout", type=int, default=180)
    args = parser.parse_args()

    host = args.host_dir.resolve()
    log_path = host / "qnx-serial.out"

    cmd = [
        "qemu-system-x86_64",
        "-enable-kvm",
        "-cpu",
        "host",
        "-smp",
        "4",
        "-m",
        "4G",
        "-drive",
        "file=output/disk-qemu.vmdk,if=ide,id=drv0",
        "-nographic",
        "-kernel",
        "output/ifs.bin",
        "-serial",
        "mon:stdio",
        "-object",
        "rng-random,filename=/dev/urandom,id=rng0",
        "-device",
        "virtio-rng-pci,rng=rng0",
        "-vga",
        "none",
    ]

    print("starting:", " ".join(cmd), flush=True)
    child = pexpect.spawn(
        cmd[0],
        cmd[1:],
        cwd=str(host),
        encoding="utf-8",
        codec_errors="ignore",
        timeout=args.timeout,
    )
    log = open(log_path, "w", encoding="utf-8")
    child.logfile = log

    try:
        child.expect("QNX DRYRUN END", timeout=args.timeout)
        child.expect("Startup complete", timeout=60)
        time.sleep(3)
        child.sendline("")
        child.sendline("cd /tmp/qvm-guard-dryrun")
        time.sleep(1)
        child.sendline("ls -l")
        for name in ("safety", "infotainment", "cluster"):
            child.sendline(f"qvm @{name}.dryrun.qvmconf")
            time.sleep(8)
        child.sendline("echo SERIAL_EVIDENCE_END")
        child.expect("SERIAL_EVIDENCE_END", timeout=60)
    except (pexpect.TIMEOUT, pexpect.EOF) as error:
        print(f"serial interaction ended: {error}", file=sys.stderr)
    finally:
        child.terminate(force=True)
        log.close()

    text = log_path.read_text(encoding="utf-8", errors="replace")
    # Keep the interesting part; the QEMU/ANSI noise is large.
    marker = "QVM DRYRUN START"
    if marker in text:
        text = text[text.index(marker) :]
    print(text[-12000:])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
