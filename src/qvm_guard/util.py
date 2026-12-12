from __future__ import annotations

import os
import re
from typing import Iterable, Mapping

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


def parse_number(token: str, default_base: int = 10) -> int:
    """Parse a QNX-style number.

    QNX defaults memory *addresses* to hexadecimal and *sizes/lengths* to
    decimal. ``0x`` and ``0d`` prefixes override the default; K/M/G suffixes
    are decimal multipliers.
    """
    text = token.strip()
    if not text:
        raise ValueError("empty number")

    lower = text.lower()
    if lower.startswith("0x"):
        return int(text, 16)
    if lower.startswith("0d"):
        return int(text[2:], 10)

    match = re.fullmatch(r"([0-9]+)([kmg])", lower)
    if match:
        multiplier = {"k": 1024, "m": 1024**2, "g": 1024**3}[match.group(2)]
        return int(match.group(1)) * multiplier

    return int(text, default_base)


def parse_int(token: str) -> int:
    """Parse a decimal integer (CPU numbers, priorities, and counts)."""
    return parse_number(token, 10)


def parse_address(token: str) -> int:
    """Parse a memory address; a bare value is hexadecimal in QNX qvmconf."""
    return parse_number(token, 16)


def parse_length(token: str) -> int:
    """Parse a size/length; a bare value is decimal in QNX qvmconf."""
    return parse_number(token, 10)


def parse_range(token: str) -> tuple[int | None, int]:
    """Parse ``length`` or ``start,length`` into ``(start_or_none, length)``.

    The first element of a two-part range is an address (bare = hex); the second
    is a length (bare = decimal). A one-part value is a length.
    """
    parts = [part.strip() for part in token.split(",")]
    if len(parts) == 1:
        return None, parse_length(parts[0])
    if len(parts) == 2:
        return parse_address(parts[0]), parse_length(parts[1])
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


_SUBSTITUTION = re.compile(r"\$(env|asinfo_start|asinfo_length)\{([^}]+)\}")


def resolve_arg(
    token: str,
    env: Mapping[str, str] | None = None,
    asinfo: Mapping[str, Mapping[str, object]] | None = None,
) -> str:
    """Resolve QNX textual substitutions.

    Supports ``$env{var}``, ``$asinfo_start{name}``, and
    ``$asinfo_length{name}``. Unresolved tokens are preserved so the parser and
    the QVM026 rule can report them instead of crashing.
    """
    env_map = os.environ if env is None else env
    asinfo_map = asinfo or {}

    def replace(match: re.Match[str]) -> str:
        kind = match.group(1)
        name = match.group(2)
        if kind == "env":
            value = env_map.get(name)
            return str(value) if value is not None else match.group(0)

        entry = asinfo_map.get(name, {})
        key = "start" if kind == "asinfo_start" else "length"
        value = entry.get(key)
        return str(value) if value is not None else match.group(0)

    return _SUBSTITUTION.sub(replace, token)


def unique_preserve_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result
