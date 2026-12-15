from __future__ import annotations

import json
import os
import platform
import re
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Host:
    name: str
    pcpus: int
    memory_bytes: int
    reserve_bytes: int = 0
    arch: str | None = None
    clusters: dict[str, list[int]] = field(default_factory=dict)
    devices: dict[str, dict] = field(default_factory=dict)
    asinfo: dict[str, dict] = field(default_factory=dict)
    criticality: dict[str, str] = field(default_factory=dict)
    aps_partitions: dict[str, dict] = field(default_factory=dict)
    aps_window_us: int = 1000
    synthetic: bool = False

    def cluster_pcpus(self, name: str) -> list[int] | None:
        return self.clusters.get(name)

    def device(self, path: str) -> dict | None:
        return self.devices.get(path)


def _normalize_arch(value: str | None) -> str | None:
    if not value:
        return None
    arch = value.strip().lower()
    if arch in {"x86_64", "x86-64", "amd64"}:
        return "x86_64"
    if arch in {"aarch64", "arm64"}:
        return "aarch64"
    return arch


def _synthetic_host() -> Host:
    pcpus = os.cpu_count() or 1
    memory_bytes = 16 * 1024**3
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        try:
            for line in meminfo.read_text().splitlines():
                if line.startswith("MemTotal:"):
                    memory_bytes = int(line.split()[1]) * 1024
                    break
        except (OSError, ValueError):
            pass
    clusters = {f"_cpu-{index}": [index] for index in range(pcpus)}
    return Host(
        name="synthetic-host",
        pcpus=pcpus,
        memory_bytes=memory_bytes,
        reserve_bytes=1 * 1024**3,
        arch=_normalize_arch(platform.machine()),
        clusters=clusters,
        devices={},
        asinfo={},
        criticality={},
        synthetic=True,
    )


def parse_qnx_dump(
    text: str,
    *,
    name: str | None = None,
    reserve_bytes: int = 0,
) -> Host:
    """Build a host manifest from QNX ``pidin`` output.

    Accepts `pidin info`, `pidin syspage=cluster`, and `pidin syspage=asinfo`
    sections in one dump (including a captured console log). Missing sections
    fall back to per-CPU clusters and memory from ``pidin info`` FreeMem.
    """
    processor_numbers = {
        int(match.group(1))
        for match in re.finditer(r"(?m)^Processor(\d+):", text)
    }
    if not processor_numbers:
        header_cpu = re.search(r"#Cpu=(\d+)", text)
        if header_cpu:
            processor_numbers = set(range(int(header_cpu.group(1))))
    pcpus = max(processor_numbers) + 1 if processor_numbers else (os.cpu_count() or 1)
    if processor_numbers and 0 not in processor_numbers:
        pcpus = len(processor_numbers)

    arch = None
    if re.search(r"\bX86_64\b|\bx86_64\b|\bx86pc\b", text):
        arch = "x86_64"
    elif re.search(r"\bAARCH64\b|\baarch64\b|\barm64\b", text):
        arch = "aarch64"

    node_match = re.search(r"(?m)^QNX\s+(\S+)", text)
    host_name = name or (node_match.group(1) if node_match else "qnx-target")

    clusters: dict[str, list[int]] = {}
    for line in text.splitlines():
        mask_match = re.search(
            r"(?:cpumask|mask|runmask)\s*[=:]\s*(0x[0-9a-fA-F]+|\d+)", line
        )
        name_match = re.search(r"\bname\s*[=:]\s*([^\s,]+)", line)
        if not (mask_match and name_match):
            continue
        mask = int(mask_match.group(1), 0)
        cpu_list = [index for index in range(pcpus) if mask & (1 << index)]
        if cpu_list:
            clusters[name_match.group(1).strip("'\"")] = cpu_list
    for index in range(pcpus):
        clusters.setdefault(f"_cpu-{index}", [index])

    asinfo: dict[str, dict] = {}
    asinfo_ram_ranges: list[tuple[int, int]] = []
    asinfo_pattern = re.compile(
        r"^\s*[0-9a-fA-F]+\)\s+([0-9a-fA-F]{8,16})-([0-9a-fA-F]{8,16})\s+.*?(/(?:memory|io)/[^\s]+)"
    )
    for line in text.splitlines():
        match = asinfo_pattern.match(line)
        if not match:
            continue
        start = int(match.group(1), 16)
        end = int(match.group(2), 16)
        path = match.group(3).strip()
        length = end - start + 1
        entry = {"start": hex(start), "length": hex(length)}
        leaf = path.rstrip("/").split("/")[-1]
        asinfo.setdefault(leaf, entry)
        asinfo.setdefault(path.lstrip("/"), entry)
        if path.endswith("/ram") and not path.endswith("/sysram"):
            asinfo_ram_ranges.append((start, length))

    memory_bytes = sum(length for _, length in asinfo_ram_ranges)
    if memory_bytes <= 0:
        free_match = re.search(
            r"FreeMem:[^/]+/(\d+)\s*([BKMG])", text, re.IGNORECASE
        )
        if free_match:
            value = int(free_match.group(1))
            unit = free_match.group(2).upper()
            memory_bytes = value * {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3}[unit]
    if memory_bytes <= 0:
        memory_bytes = 16 * 1024**3

    aps_partitions: dict[str, dict] = {}
    aps_window_us = 1000
    window_match = re.search(r"window\s*size\s*[:=]\s*(\d+)\s*(ms|us)", text, re.IGNORECASE)
    if window_match:
        win_val = int(window_match.group(1))
        aps_window_us = win_val * 1000 if window_match.group(2).lower() == "ms" else win_val

    for line in text.splitlines():
        aps_kv = re.search(
            r"\bpartition\s*[=:]\s*([^\s,]+).*?\bbudget\s*[=:]\s*(\d+(?:\.\d+)?)%",
            line,
            re.IGNORECASE,
        )
        if aps_kv:
            aps_partitions[aps_kv.group(1).strip("'\"")] = {
                "budget_percent": float(aps_kv.group(2))
            }
            continue
        aps_row = re.match(
            r"^\s*([A-Za-z_][A-Za-z0-9_.-]{1,31})\s+(\d+(?:\.\d+)?)%\s+(?:\d+(?:\.\d+)?\s*(?:ms|us|%)|--)\b",
            line,
        )
        if aps_row and aps_row.group(1).lower() not in {"total", "partition", "name", "cpu", "freemem"}:
            aps_partitions[aps_row.group(1)] = {"budget_percent": float(aps_row.group(2))}

    devices: dict[str, dict] = {}
    for dev_match in re.finditer(r"(/dev/(?:hd\w+|qvmdisk\w+|nvme\w+|ser\d+|vdevpeers/[\w.-]+))", text):
        path = dev_match.group(1)
        if path.startswith("/dev/ser"):
            dev_type = "serial"
        elif path.startswith("/dev/vdevpeers/"):
            dev_type = "peer"
        else:
            dev_type = "block"
        devices.setdefault(path, {"type": dev_type, "source": "qnx-dump"})

    return Host(
        name=host_name,
        pcpus=pcpus,
        memory_bytes=memory_bytes,
        reserve_bytes=reserve_bytes,
        arch=arch,
        clusters=clusters,
        devices=devices,
        asinfo=asinfo,
        criticality={},
        aps_partitions=aps_partitions,
        aps_window_us=aps_window_us,
        synthetic=False,
    )


def write_host_manifest(path: Path, host: Host | None = None) -> Host:
    """Write a host manifest, optionally from an already-built Host."""
    if host is None:
        host = _synthetic_host()
        host.name = platform.node() or "local-host"
        host.synthetic = False

    payload = {
        "host": host.name,
        "arch": host.arch,
        "pcpus": host.pcpus,
        "memory_bytes": host.memory_bytes,
        "reserve_bytes": host.reserve_bytes,
        "clusters": host.clusters,
        "devices": host.devices,
        "asinfo": host.asinfo,
        "criticality": host.criticality,
    }
    if host.aps_partitions:
        payload["aps_partitions"] = host.aps_partitions
        payload["aps_window_us"] = host.aps_window_us
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return host


def load_host(path: Path | None) -> Host:
    if path is None:
        return _synthetic_host()

    data = json.loads(path.read_text(encoding="utf-8"))
    pcpus = int(data.get("pcpus", 0))
    if pcpus <= 0:
        raise ValueError(f"{path}: host.pcpus must be a positive integer")

    memory_bytes = int(data.get("memory_bytes", 0))
    if memory_bytes <= 0:
        raise ValueError(f"{path}: host.memory_bytes must be a positive integer")

    clusters_raw = data.get("clusters", {})
    clusters: dict[str, list[int]] = {}
    for name, value in clusters_raw.items():
        if not isinstance(value, list) or not value:
            raise ValueError(f"{path}: cluster {name!r} must be a non-empty list")
        clusters[str(name)] = [int(item) for item in value]

    devices_raw = data.get("devices", {})
    if not isinstance(devices_raw, dict):
        raise ValueError(f"{path}: host.devices must be an object")
    devices = {str(key): dict(value) for key, value in devices_raw.items()}

    asinfo_raw = data.get("asinfo", {})
    if not isinstance(asinfo_raw, dict):
        raise ValueError(f"{path}: host.asinfo must be an object")
    asinfo = {str(key): dict(value) for key, value in asinfo_raw.items()}

    criticality_raw = data.get("criticality", {})
    if not isinstance(criticality_raw, dict):
        raise ValueError(f"{path}: host.criticality must be an object")
    criticality = {str(key): str(value) for key, value in criticality_raw.items()}

    aps_raw = data.get("aps_partitions", {})
    if not isinstance(aps_raw, dict):
        raise ValueError(f"{path}: host.aps_partitions must be an object")
    aps_partitions: dict[str, dict] = {}
    for key, value in aps_raw.items():
        if isinstance(value, (int, float)):
            aps_partitions[str(key)] = {"budget_percent": float(value)}
        elif isinstance(value, dict):
            aps_partitions[str(key)] = dict(value)
        else:
            raise ValueError(f"{path}: host.aps_partitions[{key!r}] must be a number or object")
    aps_window_us = int(data.get("aps_window_us", 1000))
    if aps_window_us <= 0:
        raise ValueError(f"{path}: host.aps_window_us must be positive")

    return Host(
        name=str(data.get("host", path.stem)),
        pcpus=pcpus,
        memory_bytes=memory_bytes,
        reserve_bytes=int(data.get("reserve_bytes", 0)),
        arch=_normalize_arch(data.get("arch")),
        clusters=clusters,
        devices=devices,
        asinfo=asinfo,
        criticality=criticality,
        aps_partitions=aps_partitions,
        aps_window_us=aps_window_us,
        synthetic=False,
    )
