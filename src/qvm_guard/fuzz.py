from __future__ import annotations

import math
import random
import tempfile
from pathlib import Path

from .host import Host
from .model import build_system
from .parser import parse_text
from .rules import lint
from .simulation import Workload, simulate

TOKENS = [
    "system",
    "cpu",
    "vdev",
    "pass",
    "ram",
    "rom",
    "reserve",
    "load",
    "initrd",
    "cmdline",
    "cluster",
    "runmask",
    "sched",
    "partition",
    "loc",
    "intr",
    "name",
    "hostdev",
    "peer",
    "reg",
    "create",
    "allow",
    "deny",
    "session-bus",
    "session",
    "user",
    "port",
    "config",
    "data",
    "0",
    "1",
    "10",
    "1000",
    "0x1000",
    "0d1000",
    "-100",
    "-0x10",
    "2G",
    "1024M",
    "4k",
    "1_000",
    "١٢٣",
    "_cpu-0",
    "_cpu-1",
    "apic",
    "gic",
    "myioapic:4",
    "pci:0:1f.0",
    "pci:00:1F.0",
    "mem:0x10000000,0x1000=0xfe000000,rw",
    "io:0x3f8,8=io:0x2f8",
    "57=57,e",
    "devid:0x100",
    "/dev/hd1t178",
    "/vm/images/a.ifs",
    "$env{QVM_FUZZ}",
    "$asinfo_start{ram}",
    "$asinfo_length{ram}",
    '"quoted value"',
    '"unterminated value',
    "# qvm-guard: ignore QVM004 -- fuzz",
    "#qvm-guard: ignore ALL -- fuzz",
    "@inc.qvmconf",
    "@fuzz.qvmconf",
    "{",
    "}",
    ",",
    ":",
    "=",
    "[",
    "]",
    "\\",
    "\t",
    "\n",
    "\r\n",
    "10,5,4,1000,150 s",
    "sched 12 r partition safety_aps",
    "loc mem:0x1000,0x100",
]


def random_text(rng: random.Random) -> str:
    count = rng.randint(1, 60)
    pieces: list[str] = []
    for _ in range(count):
        token = rng.choice(TOKENS)
        pieces.append(token)
        if token in {"\t", "\n", "\r\n"}:
            continue
        if rng.random() < 0.75:
            pieces.append(" ")
    return "".join(pieces)


def _host() -> Host:
    return Host(
        name="fuzz-host",
        pcpus=4,
        memory_bytes=8 * 1024**3,
        reserve_bytes=0,
        arch="x86_64",
        clusters={f"_cpu-{index}": [index] for index in range(4)},
        devices={"/dev/hd1t178": {"type": "block"}, "/dev/hd1t179": {"type": "block"}},
        criticality={"safety-vm": "safety", "ivi-vm": "best-effort"},
    )


def _check_invariants(system, workloads, result, horizon: int) -> None:
    if len(result.tasks) != len(workloads):
        raise AssertionError("simulation task count does not match workloads")
    for task in result.tasks:
        if task.missed < 0 or task.late < 0 or task.unfinished < 0 or task.on_time < 0:
            raise AssertionError("negative task counters")
        if task.missed != task.late + task.unfinished:
            raise AssertionError("missed != late + unfinished")
        if task.jobs != task.on_time + task.late + task.unfinished:
            raise AssertionError("job accounting mismatch")
        if task.runtime_us < 0 or task.max_response_us < 0:
            raise AssertionError("negative task timing")
    for pcpu in result.pcpus:
        previous_end = -1
        for segment in pcpu.segments:
            if segment.start < 0 or segment.end <= segment.start or segment.end > horizon:
                raise AssertionError("segment outside horizon or empty")
            if segment.start < previous_end:
                raise AssertionError("overlapping segments on one pCPU")
            previous_end = segment.end
        if not math.isfinite(pcpu.utilization) or pcpu.utilization < 0:
            raise AssertionError("invalid pCPU utilization")


def _workloads_for(system) -> list[Workload]:
    workloads: list[Workload] = []
    for vm in system.vms[:8]:
        for vcpu in vm.vcpus[:8]:
            affinity = sorted(vcpu.pcpus(system.host)) or [0]
            workloads.append(
                Workload(
                    vm=vm.name,
                    vcpu=vcpu.index,
                    period_us=100,
                    exec_us=20,
                    deadline_us=100,
                    priority=vcpu.priority if vcpu.priority is not None else 10,
                    affinity=affinity,
                    policy=vcpu.policy,
                    criticality=system.host.criticality.get(vm.name),
                    partition=vcpu.partition,
                    sporadic=vcpu.sporadic,
                )
            )
    return workloads


def fuzz_parser(iterations: int, seed: int = 1) -> tuple[int, str, Exception] | None:
    rng = random.Random(seed)
    for index in range(iterations):
        text = random_text(rng)
        try:
            parse_text(text, Path("fuzz.qvmconf"))
        except Exception as error:  # pragma: no cover - only on a real parser bug
            return index, text, error
    return None


def fuzz_model(iterations: int, seed: int = 2) -> tuple[int, str, Exception] | None:
    rng = random.Random(seed)
    host = _host()
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        include = root / "inc.qvmconf"
        include.write_text(
            "# included fuzz fragment\ncpu cluster _cpu-0 sched 10\n",
            encoding="utf-8",
        )
        path = root / "fuzz.qvmconf"
        for index in range(iterations):
            text = random_text(rng)
            path.write_text(text, encoding="utf-8")
            try:
                system = build_system([path], host, root=root)
                lint(system)
                workloads = _workloads_for(system)
                if workloads:
                    result = simulate(system, workloads, 100)
                    _check_invariants(system, workloads, result, 100)
            except Exception as error:  # pragma: no cover - only on a real model bug
                return index, text, error
    return None
