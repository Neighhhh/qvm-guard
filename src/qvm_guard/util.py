from __future__ import annotations

import re
from typing import Iterable

SEVERITY_ORDER = {
    "critical": 0,
    "error": 1,
    "warning": 2,
    "info": 3,
}

_SEVERITY_LABEL = {
    "critical": "CRITICAL",
    "error": "ERROR",
    "warning": "WARNING",
    "info": "INFO",
}


def parse_int(token: str) -> int:
    """Parse a QNX-style integer: decimal, 0x hex, 0d decimal, or K/M/G suffix."""
    text = token.strip()
    if not text:
        raise ValueError("empty integer")

    lower = text.lower()
    if lower.startswith("0x"):
        return int(text, 16)
    if lower.startswith("0d"):
        return int(text[2:], 10)

    match = re.fullmatch(r"([0-9]+)([kmg])", lower)
    if match:
        multiplier = {"k": 1024, "m": 1024**2, "g": 1024**3}[match.group(2)]
        return int(match.group(1)) * multiplier

    return int(text, 10)


def parse_range(token: str) -> tuple[int | None, int]:
    """Parse ``length`` or ``start,length`` into ``(start_or_none, length)``."""
    parts = [part.strip() for part in token.split(",")]
    if len(parts) == 1:
        return None, parse_int(parts[0])
    if len(parts) == 2:
        return parse_int(parts[0]), parse_int(parts[1])
    raise ValueError(f"invalid range: {token!r}")


def parse_int_list(token: str) -> list[int]:
    return [parse_int(part) for part in token.split(",") if part.strip()]


def format_bytes(value: int) -> str:
    units = (("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024), ("B", 1))
    for suffix, size in units:
        if value >= size or size == 1:
            if suffix == "B":
                return f"{value} B"
            return f"{value / size:.1f} {suffix}"
    return f"{value} B"


def severity_label(severity: str) -> str:
    return _SEVERITY_LABEL.get(severity, severity.upper())


def sort_key(item: object) -> tuple:
    """Sort findings by severity, file, line, rule id."""
    severity = getattr(item, "severity", "info")
    file = getattr(item, "file", "") or ""
    line = getattr(item, "line", 0) or 0
    rule = getattr(item, "rule_id", "")
    return (SEVERITY_ORDER.get(severity, 99), str(file), line, rule)


def unique_preserve_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result
