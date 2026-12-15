from __future__ import annotations

import json
from pathlib import Path

BOARD_PROFILES = ("automotive-x86", "automotive-arm64", "rpi5", "qemu-x86")

_CI_WORKFLOW = """name: qvm-guard

on:
  push:
  pull_request:

jobs:
  validate:
    runs-on: ubuntu-latest
    permissions:
      security-events: write
      contents: read
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Validate QNX Hypervisor configs & simulate deadlines
        uses: Neighhhh/qvm-guard@main
        with:
          paths: .
          root: .
          workloads: workloads.json
          sarif-output: qvm-guard.sarif
          html-output: qvm-guard-report.html
      - uses: github/codeql-action/upload-sarif@v3
        if: always()
        with:
          sarif_file: qvm-guard.sarif
"""


def _automotive_x86() -> dict[str, str]:
    host = {
        "host": "automotive-cockpit-x86_64",
        "arch": "x86_64",
        "pcpus": 8,
        "memory_bytes": 16 * 1024**3,
        "reserve_bytes": 1 * 1024**3,
        "criticality": {
            "safety-vm": "safety",
            "cluster-vm": "safety",
            "infotainment-vm": "best-effort",
        },
        "aps_partitions": {
            "safety_aps": {"budget_percent": 60},
            "ivi_aps": {"budget_percent": 40},
        },
        "aps_window_us": 1000,
        "clusters": {f"_cpu-{i}": [i] for i in range(8)},
        "devices": {
            "/dev/hd1t178": {"type": "block", "description": "cluster rootfs"},
            "/dev/hd1t179": {"type": "block", "description": "infotainment rootfs"},
            "/dev/ser1": {"type": "serial", "description": "safety console"},
        },
    }
    workloads = {
        "horizon_us": 10000,
        "vms": {
            "safety-vm": {"vcpus": {"0": {"period_us": 1000, "exec_us": 200, "deadline_us": 500}, "1": {"period_us": 1000, "exec_us": 200, "deadline_us": 500}}},
            "cluster-vm": {"vcpus": {"0": {"period_us": 1000, "exec_us": 200, "deadline_us": 1000}, "1": {"period_us": 1000, "exec_us": 200, "deadline_us": 1000}}},
            "infotainment-vm": {"vcpus": {"0": {"period_us": 1000, "exec_us": 350, "deadline_us": 1000}, "1": {"period_us": 1000, "exec_us": 350, "deadline_us": 1000}}},
        },
    }
    return {
        "host.json": json.dumps(host, indent=2) + "\n",
        "workloads.json": json.dumps(workloads, indent=2) + "\n",
        "safety.qvmconf": (
            "# QNX OS for Safety (isolated on pCPU 0/1, split x86_64 memory map)\n"
            "system safety-vm\n\n"
            "ram 0x0,0xa0000\n"
            "rom 0xc0000,0x40000\n"
            "ram 0x100000,511M\n"
            "ram 0x100000000,1536M\n"
            "load /vm/images/safety.ifs\n\n"
            "cpu cluster _cpu-0 sched 20 r partition safety_aps\n"
            "cpu cluster _cpu-1 sched 20 r partition safety_aps\n\n"
            "vdev ioapic\n"
            "    loc 0xf8000000\n"
            "    intr apic\n"
            "    name safety-ioapic\n"
            "vdev ser8250\n"
            "    intr safety-ioapic:4\n"
            "    name safety-console\n"
        ),
        "cluster.qvmconf": (
            "# QNX Instrument Cluster (isolated on pCPU 6/7)\n"
            "system cluster-vm\n\n"
            "ram 0x0,0xa0000\n"
            "rom 0xc0000,0x40000\n"
            "ram 0x100000,1023M\n"
            "load /vm/images/cluster.ifs\n\n"
            "cpu cluster _cpu-6 sched 15 r partition safety_aps\n"
            "cpu cluster _cpu-7 sched 15 r partition safety_aps\n\n"
            "vdev ioapic\n"
            "    loc 0xf8000000\n"
            "    intr apic\n"
            "    name cluster-ioapic\n"
            "vdev virtio-blk\n"
            "    hostdev /dev/hd1t178\n"
            "    name cluster-disk\n"
        ),
        "infotainment.qvmconf": (
            "# Android Automotive IVI (isolated on pCPU 2/3, dedicated disk)\n"
            "system infotainment-vm\n\n"
            "ram 0x100000,1023M\n"
            "ram 0x100000000,9G\n"
            "load /vm/images/ivi.img\n\n"
            "cpu cluster _cpu-2 sched 10 r partition ivi_aps\n"
            "cpu cluster _cpu-3 sched 10 r partition ivi_aps\n\n"
            "vdev ioapic\n"
            "    loc 0xf8000000\n"
            "    intr apic\n"
            "    name ivi-ioapic\n"
            "vdev virtio-blk\n"
            "    hostdev /dev/hd1t179\n"
            "    name ivi-disk\n"
        ),
        "vm/images/safety.ifs": "",
        "vm/images/cluster.ifs": "",
        "vm/images/ivi.img": "",
    }


def _automotive_arm64() -> dict[str, str]:
    host = {
        "host": "automotive-soc-aarch64",
        "arch": "aarch64",
        "pcpus": 8,
        "memory_bytes": 16 * 1024**3,
        "reserve_bytes": 1 * 1024**3,
        "criticality": {"safety-vm": "safety", "ivi-vm": "best-effort"},
        "aps_partitions": {"safety_aps": {"budget_percent": 65}, "ivi_aps": {"budget_percent": 35}},
        "aps_window_us": 1000,
        "clusters": {f"_cpu-{i}": [i] for i in range(8)},
        "devices": {
            "/dev/hd0t178": {"type": "block", "description": "safety storage"},
            "/dev/hd0t179": {"type": "block", "description": "ivi storage"},
        },
    }
    workloads = {
        "horizon_us": 10000,
        "vms": {
            "safety-vm": {"vcpus": {"0": {"period_us": 1000, "exec_us": 200, "deadline_us": 500}, "1": {"period_us": 1000, "exec_us": 200, "deadline_us": 500}}},
            "ivi-vm": {"vcpus": {"0": {"period_us": 1000, "exec_us": 350, "deadline_us": 1000}, "1": {"period_us": 1000, "exec_us": 350, "deadline_us": 1000}, "2": {"period_us": 1000, "exec_us": 350, "deadline_us": 1000}, "3": {"period_us": 1000, "exec_us": 350, "deadline_us": 1000}}},
        },
    }
    return {
        "host.json": json.dumps(host, indent=2) + "\n",
        "workloads.json": json.dumps(workloads, indent=2) + "\n",
        "safety.qvmconf": (
            "# ARM64 Safety VM (QNX OS for Safety, GIC + PL011)\n"
            "system safety-vm\n\n"
            "ram 0x80000000,2G\n"
            "load /vm/images/safety-arm64.ifs\n\n"
            "cpu cluster _cpu-0 sched 20 r partition safety_aps\n"
            "cpu cluster _cpu-1 sched 20 r partition safety_aps\n\n"
            "vdev gic\n"
            "    loc 0x08000000\n"
            "    name safety-gic\n"
            "vdev pl011\n"
            "    loc 0x09000000\n"
            "    intr safety-gic:33\n"
            "    name safety-uart\n"
            "vdev virtio-blk\n"
            "    hostdev /dev/hd0t178\n"
            "    name safety-disk\n"
        ),
        "ivi.qvmconf": (
            "# ARM64 Infotainment VM (4 isolated cores)\n"
            "system ivi-vm\n\n"
            "ram 0x80000000,8G\n"
            "load /vm/images/ivi-arm64.img\n\n"
            "cpu cluster _cpu-4 sched 10 r partition ivi_aps\n"
            "cpu cluster _cpu-5 sched 10 r partition ivi_aps\n"
            "cpu cluster _cpu-6 sched 10 r partition ivi_aps\n"
            "cpu cluster _cpu-7 sched 10 r partition ivi_aps\n\n"
            "vdev gic\n"
            "    loc 0x08000000\n"
            "    name ivi-gic\n"
            "vdev pl011\n"
            "    loc 0x09000000\n"
            "    intr ivi-gic:33\n"
            "    name ivi-uart\n"
            "vdev virtio-blk\n"
            "    hostdev /dev/hd0t179\n"
            "    name ivi-disk\n"
        ),
        "vm/images/safety-arm64.ifs": "",
        "vm/images/ivi-arm64.img": "",
    }


def _rpi5() -> dict[str, str]:
    host = {
        "host": "raspberry-pi-5-aarch64",
        "arch": "aarch64",
        "pcpus": 4,
        "memory_bytes": 8 * 1024**3,
        "reserve_bytes": 1 * 1024**3,
        "criticality": {"rt-control-vm": "safety", "companion-vm": "best-effort"},
        "clusters": {f"_cpu-{i}": [i] for i in range(4)},
        "devices": {
            "/dev/sd0t178": {"type": "block", "description": "rt-control image"},
            "/dev/sd0t179": {"type": "block", "description": "companion image"},
        },
    }
    workloads = {
        "horizon_us": 10000,
        "vms": {
            "rt-control-vm": {"vcpus": {"0": {"period_us": 1000, "exec_us": 200, "deadline_us": 500}}},
            "companion-vm": {"vcpus": {"0": {"period_us": 1000, "exec_us": 300, "deadline_us": 1000}, "1": {"period_us": 1000, "exec_us": 300, "deadline_us": 1000}}},
        },
    }
    return {
        "host.json": json.dumps(host, indent=2) + "\n",
        "workloads.json": json.dumps(workloads, indent=2) + "\n",
        "rt-control.qvmconf": (
            "# Raspberry Pi 5 real-time control guest (core 0 dedicated)\n"
            "system rt-control-vm\n\n"
            "ram 0x80000000,1G\n"
            "load /vm/images/qnx-rpi5-rt.ifs\n\n"
            "cpu cluster _cpu-0 sched 20 r\n\n"
            "vdev gic\n"
            "    loc 0x08000000\n"
            "    name rt-gic\n"
            "vdev pl011\n"
            "    loc 0x09000000\n"
            "    intr rt-gic:33\n"
            "    name rt-console\n"
            "vdev virtio-blk\n"
            "    hostdev /dev/sd0t178\n"
            "    name rt-disk\n"
        ),
        "companion.qvmconf": (
            "# Raspberry Pi 5 companion Linux guest (cores 2/3)\n"
            "system companion-vm\n\n"
            "ram 0x80000000,4G\n"
            "load /vm/images/linux-rpi5.img\n\n"
            "cpu cluster _cpu-2 sched 10 r\n"
            "cpu cluster _cpu-3 sched 10 r\n\n"
            "vdev gic\n"
            "    loc 0x08000000\n"
            "    name comp-gic\n"
            "vdev pl011\n"
            "    loc 0x09000000\n"
            "    intr comp-gic:33\n"
            "    name comp-console\n"
            "vdev virtio-blk\n"
            "    hostdev /dev/sd0t179\n"
            "    name comp-disk\n"
        ),
        "vm/images/qnx-rpi5-rt.ifs": "",
        "vm/images/linux-rpi5.img": "",
    }


def _qemu_x86() -> dict[str, str]:
    host = {
        "host": "qnx8-qemu-x86_64",
        "arch": "x86_64",
        "pcpus": 4,
        "memory_bytes": 4 * 1024**3,
        "reserve_bytes": 1 * 1024**3,
        "criticality": {"safety-vm": "safety", "ivi-vm": "best-effort"},
        "clusters": {f"_cpu-{i}": [i] for i in range(4)},
        "devices": {
            "/dev/qvmdisk0": {"type": "block", "description": "safety disk"},
            "/dev/qvmdisk1": {"type": "block", "description": "ivi disk"},
        },
    }
    workloads = {
        "horizon_us": 10000,
        "vms": {
            "safety-vm": {"vcpus": {"0": {"period_us": 1000, "exec_us": 200, "deadline_us": 500}}},
            "ivi-vm": {"vcpus": {"0": {"period_us": 1000, "exec_us": 350, "deadline_us": 1000}}},
        },
    }
    return {
        "host.json": json.dumps(host, indent=2) + "\n",
        "workloads.json": json.dumps(workloads, indent=2) + "\n",
        "safety.qvmconf": (
            "# QNX 8.0 QEMU-ready low-RAM layout (passes qvm dryrun)\n"
            "system safety-vm\n\n"
            "ram 0xa0000\n"
            "rom 0xc0000,0x40000\n"
            "ram 512M\n"
            "load /data/hypervisor/guest/ifs.bin\n\n"
            "cpu cluster _cpu-0 sched 20 r\n\n"
            "vdev ioapic\n"
            "    intr apic\n"
            "    name safety-ioapic\n"
            "vdev ser8250\n"
            "    intr safety-ioapic:4\n"
            "    name safety-console\n"
            "vdev virtio-blk\n"
            "    hostdev /dev/qvmdisk0\n"
            "    name safety-disk\n"
        ),
        "ivi.qvmconf": (
            "# QNX 8.0 QEMU-ready companion VM\n"
            "system ivi-vm\n\n"
            "ram 0xa0000\n"
            "rom 0xc0000,0x40000\n"
            "ram 1024M\n"
            "load /data/hypervisor/guest/ifs.bin\n\n"
            "cpu cluster _cpu-2 sched 10 r\n\n"
            "vdev ioapic\n"
            "    intr apic\n"
            "    name ivi-ioapic\n"
            "vdev virtio-blk\n"
            "    hostdev /dev/qvmdisk1\n"
            "    name ivi-disk\n"
        ),
        "data/hypervisor/guest/ifs.bin": "",
    }


def scaffold_project(
    target_dir: Path,
    board: str = "automotive-x86",
    *,
    include_ci: bool = True,
    force: bool = False,
    overwrite: bool = False,
) -> list[Path]:
    builders = {
        "automotive-x86": _automotive_x86,
        "automotive-arm64": _automotive_arm64,
        "rpi5": _rpi5,
        "qemu-x86": _qemu_x86,
    }
    if board not in builders:
        raise ValueError(f"unknown board profile {board!r}; expected one of {', '.join(BOARD_PROFILES)}")

    if target_dir.exists() and not target_dir.is_dir():
        raise ValueError(f"target path exists and is not a directory: {target_dir}")

    files = builders[board]()
    if include_ci:
        files[".github/workflows/qvm-guard.yml"] = _CI_WORKFLOW

    # Check every destination before creating directories or writing anything so
    # a refused scaffold never leaves the workspace half-initialized.
    collisions: list[str] = []
    for rel in files:
        path = target_dir / rel
        if path.exists() or path.is_symlink():
            collisions.append(rel)
    if collisions and not (force or overwrite):
        listing = "\n".join(f"  - {rel}" for rel in sorted(collisions))
        raise ValueError(
            "refusing to overwrite existing files (use force=True / --force to replace them):\n"
            + listing
        )

    written: list[Path] = []
    for rel, content in files.items():
        path = target_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.is_dir():
            raise ValueError(f"cannot write file over existing directory: {path}")
        path.write_text(content, encoding="utf-8")
        written.append(path)
    return written
