from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_START = re.compile(r"^==\s*qvm dryrun:\s*(.+?)\s*$")
_EXIT = re.compile(r"(?:^|\s)(?:sample\s+)?qvm dryrun exit:\s*(-?\d+)\s*$")
_PASS = re.compile(r"^PASS:\s*(.*)$")
_FAIL = re.compile(r"^FAIL:\s*(.*)$")


@dataclass
class DryrunEntry:
    name: str
    status: str = "unknown"  # pass, fail, unknown
    exit_code: int | None = None
    detail: str = ""
    output: list[str] = field(default_factory=list)


@dataclass
class DryrunLog:
    entries: list[DryrunEntry] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.entries)

    @property
    def passed(self) -> int:
        return sum(1 for entry in self.entries if entry.status == "pass")

    @property
    def failed(self) -> int:
        return sum(1 for entry in self.entries if entry.status == "fail")

    @property
    def unknown(self) -> int:
        return sum(1 for entry in self.entries if entry.status == "unknown")

    @property
    def ok(self) -> bool:
        return self.total > 0 and self.failed == 0 and self.unknown == 0

    def verdict(self) -> str:
        if self.total == 0:
            return "NO RESULTS"
        label = "PASS" if self.ok else "FAIL"
        return f"{label} ({self.passed}/{self.total})"


def parse_dryrun_log(text: str) -> DryrunLog:
    """Parse output from qnx/validate-with-qvm.sh or captured qvm logs."""
    log = DryrunLog()
    current: DryrunEntry | None = None
    saw_complete = False

    def ensure_current(name: str = "qvm dryrun") -> DryrunEntry:
        nonlocal current
        if current is None:
            current = DryrunEntry(name=name)
            log.entries.append(current)
        return current

    for raw_line in _ANSI.sub("", text).replace("\r", "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        start = _START.match(line)
        if start:
            current = DryrunEntry(name=start.group(1))
            log.entries.append(current)
            saw_complete = False
            continue
        passed = _PASS.match(line)
        if passed:
            entry = ensure_current()
            entry.status = "pass"
            entry.detail = passed.group(1)
            saw_complete = False
            continue
        failed = _FAIL.match(line)
        if failed:
            entry = ensure_current()
            entry.status = "fail"
            entry.detail = failed.group(1)
            saw_complete = False
            continue
        if "Exiting: dryrun complete" in line:
            entry = ensure_current()
            entry.output.append(line)
            saw_complete = True
            continue
        exit_match = _EXIT.search(line)
        if exit_match:
            code = int(exit_match.group(1))
            name = "sample" if "sample qvm dryrun exit" in line else "qvm dryrun"
            entry = ensure_current(name)
            entry.exit_code = code
            entry.status = "pass" if code == 0 else "fail"
            entry.detail = line
            saw_complete = False
            continue
        if current is not None:
            current.output.append(line)

    if current is not None and current.status == "unknown" and saw_complete:
        current.status = "pass"
        current.detail = "Exiting: dryrun complete"
    return log


def load_dryrun_log(path: Path) -> DryrunLog:
    return parse_dryrun_log(path.read_text(encoding="utf-8", errors="replace"))
