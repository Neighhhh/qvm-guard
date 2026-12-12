from __future__ import annotations

import random
import tempfile
from pathlib import Path

from .host import load_host
from .model import build_system
from .parser import parse_text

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
    "0",
    "1",
    "10",
    "1000",
    "0x1000",
    "0d1000",
    "2G",
    "1024M",
    "4k",
    "_cpu-0",
    "_cpu-1",
    "apic",
    "gic",
    "myioapic:4",
    "pci:0:1",
    "/dev/qvmdisk0",
    "/vm/images/a.ifs",
    "$env{QVM_FUZZ}",
    "$asinfo_start{ram}",
    "$asinfo_length{ram}",
    '"quoted value"',
    "#comment",
    "{",
    "}",
    ",",
    ":",
    "=",
    "[",
    "]",
    "\\",
    "\n",
]


def random_text(rng: random.Random) -> str:
    count = rng.randint(1, 60)
    return " ".join(rng.choice(TOKENS) for _ in range(count))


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
    host = load_host(None)
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "fuzz.qvmconf"
        for index in range(iterations):
            text = random_text(rng)
            path.write_text(text, encoding="utf-8")
            try:
                build_system([path], host)
            except Exception as error:  # pragma: no cover - only on a real model bug
                return index, text, error
    return None
