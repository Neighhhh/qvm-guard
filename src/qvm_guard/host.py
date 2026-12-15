from __future__ import annotations

import json
import math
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
                    parsed = int(line.split()[1]) * 1024
                    if parsed > 0:
                        memory_bytes = parsed
                    break
        except (OSError, ValueError):
            pass
    clusters = {f"_cpu-{index}": [index] for index in range(pcpus)}
    # Reserve up to 1 GiB, but scale down on very small hosts so the synthetic
    # manifest never reserves more than half of the reported memory.
    reserve_bytes = min(1 * 1024**3, memory_bytes // 2)
    return Host(
        name="synthetic-host",
        pcpus=pcpus,
        memory_bytes=memory_bytes,
        reserve_bytes=reserve_bytes,
        arch=_normalize_arch(platform.machine()),
        clusters=clusters,
        devices={},
        asinfo={},
        criticality={},
        synthetic=True,
    )


def _union_length(intervals: list[tuple[int, int]]) -> int:
    """Length of the union of inclusive ``(start, end)`` intervals."""
    if not intervals:
        return 0
    ordered = sorted(intervals)
    total = 0
    current_start, current_end = ordered[0]
    for start, end in ordered[1:]:
        if start <= current_end + 1:
            if end > current_end:
                current_end = end
        else:
            total += current_end - current_start + 1
            current_start, current_end = start, end
    total += current_end - current_start + 1
    return total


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
            r"\b(?:cpumask|runmask|mask)\b\s*[=:]\s*(?:0[xX])?([0-9a-fA-F]+)",
            line,
            re.IGNORECASE,
        )
        name_match = re.search(
            r"\bname\s*[=:]\s*([^\s,]+)", line, re.IGNORECASE
        )
        if not (mask_match and name_match):
            continue
        try:
            mask = int(mask_match.group(1), 16)
        except ValueError:
            continue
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
        if end < start:
            continue
        path = match.group(3).strip()
        path_normalized = path.rstrip("/")
        if not path_normalized:
            continue
        length = end - start + 1
        entry = {"start": hex(start), "length": hex(length)}
        leaf = path_normalized.split("/")[-1]
        asinfo.setdefault(leaf, entry)
        asinfo.setdefault(path_normalized.lstrip("/"), entry)
        if path_normalized.endswith("/ram") and not path_normalized.endswith("/sysram"):
            asinfo_ram_ranges.append((start, end))

    memory_bytes = _union_length(asinfo_ram_ranges)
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
    window_match = re.search(
        r"\bwindow\s*size\s*[:=]\s*(\d+)\s*(ms|us)\b",
        text,
        re.IGNORECASE,
    )
    if window_match:
        win_val = int(window_match.group(1))
        candidate = (
            win_val * 1000 if window_match.group(2).lower() == "ms" else win_val
        )
        if candidate > 0:
            aps_window_us = candidate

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
            r"^\s*([A-Za-z_][A-Za-z0-9_.-]{1,31})\s+(\d+(?:\.\d+)?)%\s+(?:\d+(?:\.\d+)?\s*(?:ms|us|%)|--)(?=\s|$)",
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
    if host.aps_partitions or host.aps_window_us != 1000:
        payload["aps_window_us"] = host.aps_window_us
    if path.exists() and path.is_dir():
        raise IsADirectoryError(f"host manifest output path is a directory: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return host


def _require_int(
    value: object,
    path: Path,
    field_name: str,
    *,
    minimum: int | None = None,
) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{path}: host.{field_name} must be an integer")
    if minimum is not None and value < minimum:
        raise ValueError(f"{path}: host.{field_name} must be >= {minimum}")
    return value


def _require_percent(value: object, path: Path, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{path}: host.{field_name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{path}: host.{field_name} must be finite")
    if not 0.0 <= number <= 100.0:
        raise ValueError(f"{path}: host.{field_name} must be between 0 and 100")
    return number


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value!r}")


def load_host(path: Path | None) -> Host:
    if path is None:
        return _synthetic_host()

    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"{path}: host manifest is not valid UTF-8: {error}") from error
    data = json.loads(text, parse_constant=_reject_json_constant)
    if not isinstance(data, dict):
        raise ValueError(f"{path}: host manifest must be a JSON object")

    if "pcpus" not in data:
        raise ValueError(f"{path}: host.pcpus must be a positive integer")
    pcpus = _require_int(data["pcpus"], path, "pcpus", minimum=1)

    if "memory_bytes" not in data:
        raise ValueError(f"{path}: host.memory_bytes must be a positive integer")
    memory_bytes = _require_int(data["memory_bytes"], path, "memory_bytes", minimum=1)

    reserve_bytes = _require_int(
        data.get("reserve_bytes", 0), path, "reserve_bytes", minimum=0
    )
    if reserve_bytes > memory_bytes:
        raise ValueError(
            f"{path}: host.reserve_bytes ({reserve_bytes}) exceeds host.memory_bytes ({memory_bytes})"
        )

    host_raw = data.get("host", path.stem)
    if not isinstance(host_raw, str) or not host_raw.strip():
        raise ValueError(f"{path}: host.host must be a non-empty string")
    host_name = host_raw

    arch_raw = data.get("arch")
    if arch_raw is None:
        arch = None
    elif isinstance(arch_raw, str):
        arch = _normalize_arch(arch_raw)
    else:
        raise ValueError(f"{path}: host.arch must be a string or null")

    clusters_raw = data.get("clusters", {})
    if not isinstance(clusters_raw, dict):
        raise ValueError(f"{path}: host.clusters must be an object")
    clusters: dict[str, list[int]] = {}
    for name, value in clusters_raw.items():
        if not isinstance(name, str) or not name:
            raise ValueError(f"{path}: cluster names must be non-empty strings")
        if not isinstance(value, list) or not value:
            raise ValueError(f"{path}: cluster {name!r} must be a non-empty list")
        cpu_list: list[int] = []
        for item in value:
            pcpu = _require_int(item, path, f"clusters[{name!r}][]")
            if pcpu < 0 or pcpu >= pcpus:
                raise ValueError(
                    f"{path}: cluster {name!r} pCPU {pcpu} is outside 0..{pcpus - 1}"
                )
            cpu_list.append(pcpu)
        clusters[name] = cpu_list

    devices_raw = data.get("devices", {})
    if not isinstance(devices_raw, dict):
        raise ValueError(f"{path}: host.devices must be an object")
    devices: dict[str, dict] = {}
    for key, value in devices_raw.items():
        if not isinstance(key, str) or not key:
            raise ValueError(f"{path}: device paths must be non-empty strings")
        if not isinstance(value, dict):
            raise ValueError(f"{path}: host.devices[{key!r}] must be an object")
        if "type" in value and not isinstance(value["type"], str):
            raise ValueError(f"{path}: host.devices[{key!r}].type must be a string")
        devices[key] = dict(value)

    asinfo_raw = data.get("asinfo", {})
    if not isinstance(asinfo_raw, dict):
        raise ValueError(f"{path}: host.asinfo must be an object")
    asinfo: dict[str, dict] = {}
    for key, value in asinfo_raw.items():
        if not isinstance(key, str):
            raise ValueError(f"{path}: asinfo names must be strings")
        if not isinstance(value, dict):
            raise ValueError(f"{path}: host.asinfo[{key!r}] must be an object")
        entry: dict = {}
        for field_name, field_value in value.items():
            if not isinstance(field_name, str):
                raise ValueError(f"{path}: host.asinfo[{key!r}] keys must be strings")
            if field_name in {"start", "length"} and field_value is not None:
                if isinstance(field_value, bool) or not isinstance(
                    field_value, (str, int)
                ):
                    raise ValueError(
                        f"{path}: host.asinfo[{key!r}].{field_name} must be a string or integer"
                    )
            entry[field_name] = field_value
        asinfo[key] = entry

    criticality_raw = data.get("criticality", {})
    if not isinstance(criticality_raw, dict):
        raise ValueError(f"{path}: host.criticality must be an object")
    criticality: dict[str, str] = {}
    for key, value in criticality_raw.items():
        if not isinstance(key, str):
            raise ValueError(f"{path}: criticality VM names must be strings")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"{path}: host.criticality[{key!r}] must be a non-empty string"
            )
        criticality[key] = value

    aps_raw = data.get("aps_partitions", {})
    if not isinstance(aps_raw, dict):
        raise ValueError(f"{path}: host.aps_partitions must be an object")
    aps_partitions: dict[str, dict] = {}
    for key, value in aps_raw.items():
        if not isinstance(key, str) or not key:
            raise ValueError(f"{path}: APS partition names must be non-empty strings")
        if isinstance(value, bool):
            raise ValueError(
                f"{path}: host.aps_partitions[{key!r}] must be a number or object"
            )
        if isinstance(value, (int, float)):
            percent = _require_percent(
                value, path, f"aps_partitions[{key!r}].budget_percent"
            )
            aps_partitions[key] = {"budget_percent": percent}
        elif isinstance(value, dict):
            if "budget_percent" not in value:
                raise ValueError(
                    f"{path}: host.aps_partitions[{key!r}].budget_percent is required"
                )
            percent = _require_percent(
                value["budget_percent"],
                path,
                f"aps_partitions[{key!r}].budget_percent",
            )
            entry = dict(value)
            entry["budget_percent"] = percent
            aps_partitions[key] = entry
        else:
            raise ValueError(
                f"{path}: host.aps_partitions[{key!r}] must be a number or object"
            )

    aps_window_us = _require_int(
        data.get("aps_window_us", 1000), path, "aps_window_us", minimum=1
    )

    return Host(
        name=host_name,
        pcpus=pcpus,
        memory_bytes=memory_bytes,
        reserve_bytes=reserve_bytes,
        arch=arch,
        clusters=clusters,
        devices=devices,
        asinfo=asinfo,
        criticality=criticality,
        aps_partitions=aps_partitions,
        aps_window_us=aps_window_us,
        synthetic=False,
    )
