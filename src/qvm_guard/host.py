from __future__ import annotations

import json
import os
import platform
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Host:
    name: str
    pcpus: int
    memory_bytes: int
    clusters: dict[str, list[int]] = field(default_factory=dict)
    devices: dict[str, dict] = field(default_factory=dict)
    synthetic: bool = False

    def cluster_pcpus(self, name: str) -> list[int] | None:
        return self.clusters.get(name)

    def device(self, path: str) -> dict | None:
        return self.devices.get(path)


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
        clusters=clusters,
        devices={},
        synthetic=True,
    )


def write_host_manifest(path: Path) -> Host:
    """Generate a starter host manifest from the local machine."""
    host = _synthetic_host()
    host.name = platform.node() or "local-host"
    host.synthetic = False

    payload = {
        "host": host.name,
        "pcpus": host.pcpus,
        "memory_bytes": host.memory_bytes,
        "clusters": host.clusters,
        "devices": host.devices,
    }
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

    return Host(
        name=str(data.get("host", path.stem)),
        pcpus=pcpus,
        memory_bytes=memory_bytes,
        clusters=clusters,
        devices=devices,
        synthetic=False,
    )
