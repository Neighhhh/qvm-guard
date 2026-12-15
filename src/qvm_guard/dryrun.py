from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_START = re.compile(r"^==\s*qvm dryrun:\s*(.+?)\s*$")
_HEADER = re.compile(r"^==(?:\s+.*|$)")
_WRAPPER = re.compile(r"^===\s*.*===\s*$")
_MISSING = re.compile(r"^missing config:\s*(.*)$")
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
    """Parse output from qnx/validate-with-qvm.sh or captured qvm logs.

    Handles raw single/multi-VM ``qvm`` logs, ``validate-with-qvm.sh`` output,
    ``collect-qvm-evidence.sh`` summaries, concatenated headerless logs, and
    missing-config errors.
    """
    log = DryrunLog()
    current: DryrunEntry | None = None
    saw_complete = False
    current_from_header = False

    def finalize_current() -> None:
        nonlocal current, saw_complete, current_from_header
        if current is not None and current.status == "unknown" and saw_complete:
            current.status = "pass"
            current.detail = "Exiting: dryrun complete"
        current = None
        saw_complete = False
        current_from_header = False

    def start_entry(name: str, *, from_header: bool) -> DryrunEntry:
        nonlocal current, saw_complete, current_from_header
        entry = DryrunEntry(name=name)
        log.entries.append(entry)
        current = entry
        saw_complete = False
        current_from_header = from_header
        return entry

    for raw_line in _ANSI.sub("", text).replace("\r", "").splitlines():
        line = raw_line.strip()
        if not line:
            continue

        start = _START.match(line)
        if start:
            finalize_current()
            start_entry(start.group(1), from_header=True)
            continue

        if _HEADER.match(line) or _WRAPPER.match(line):
            # Section headers such as `== qvm-check`, `== qvm dryrun summary`,
            # or the evidence wrapper must never leak status into a VM entry.
            finalize_current()
            continue

        missing = _MISSING.match(line)
        if missing:
            finalize_current()
            name = missing.group(1).strip() or "missing config"
            log.entries.append(DryrunEntry(name=name, status="fail", detail=line))
            current = None
            saw_complete = False
            current_from_header = False
            continue

        passed = _PASS.match(line)
        if passed:
            # Ignore pre-header qvm-check PASS lines; they are not dryrun VMs.
            if current is None:
                continue
            if current.exit_code is not None and not current_from_header:
                # A PASS line after a closed headerless run begins a new entry.
                start_entry("qvm dryrun", from_header=False)
            if current.status == "fail":
                # Never overwrite a failure with a later PASS.
                continue
            current.status = "pass"
            current.detail = passed.group(1)
            continue

        failed = _FAIL.match(line)
        if failed:
            if current is None:
                continue
            if current.exit_code is not None and not current_from_header:
                start_entry("qvm dryrun", from_header=False)
            current.status = "fail"
            current.detail = failed.group(1)
            continue

        if "Exiting: dryrun complete" in line:
            if current is None:
                start_entry("qvm dryrun", from_header=False)
            elif current.exit_code is not None:
                start_entry("qvm dryrun", from_header=False)
            current.output.append(line)
            saw_complete = True
            continue

        exit_match = _EXIT.search(line)
        if exit_match:
            code = int(exit_match.group(1))
            is_sample = "sample qvm dryrun exit" in line
            name = "sample" if is_sample else "qvm dryrun"
            if current is None or current.exit_code is not None:
                start_entry(name, from_header=False)
            if is_sample and not current_from_header and current.name == "qvm dryrun":
                current.name = "sample"
            current.exit_code = code
            if code == 0:
                if current.status != "fail":
                    current.status = "pass"
                    current.detail = line
            else:
                current.status = "fail"
                current.detail = line
            saw_complete = False
            continue

        if current is not None:
            current.output.append(line)

    finalize_current()
    return log


def load_dryrun_log(path: Path) -> DryrunLog:
    return parse_dryrun_log(path.read_text(encoding="utf-8", errors="replace"))
