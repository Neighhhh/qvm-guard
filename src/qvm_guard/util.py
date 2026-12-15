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


_HEX_NUMBER = re.compile(r"0[xX][0-9a-fA-F]+")
_DEC_NUMBER = re.compile(r"0[dD][0-9]+")
_SIZE_NUMBER = re.compile(r"([0-9]+)([kKmMgG])")
_BARE_DEC = re.compile(r"[0-9]+")
_BARE_HEX = re.compile(r"[0-9a-fA-F]+")


def parse_number(token: str, default_base: int = 10) -> int:
    """Parse a QNX-style number.

    QNX defaults memory *addresses* to hexadecimal and *sizes/lengths* to
    decimal. ``0x`` and ``0d`` prefixes override the default; K/M/G suffixes
    are binary multipliers. Only the documented QNX grammar is accepted:
    Python-specific underscores, Unicode digits, signs, whitespace, and
    empty tokens are rejected with :class:`ValueError`.
    """
    if not isinstance(token, str) or not token:
        raise ValueError(f"invalid number: {token!r}")

    if _HEX_NUMBER.fullmatch(token):
        return int(token[2:], 16)
    if _DEC_NUMBER.fullmatch(token):
        return int(token[2:], 10)

    match = _SIZE_NUMBER.fullmatch(token)
    if match:
        multiplier = {"k": 1024, "m": 1024**2, "g": 1024**3}[match.group(2).lower()]
        return int(match.group(1), 10) * multiplier

    if default_base == 16:
        if not _BARE_HEX.fullmatch(token):
            raise ValueError(f"invalid hexadecimal number: {token!r}")
        return int(token, 16)
    if default_base == 10:
        if not _BARE_DEC.fullmatch(token):
            raise ValueError(f"invalid decimal number: {token!r}")
        return int(token, 10)

    if not 2 <= default_base <= 36:
        raise ValueError(f"invalid base {default_base}")
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"[:default_base]
    if not re.fullmatch(f"[{re.escape(digits)}]+", token, re.IGNORECASE):
        raise ValueError(f"invalid base-{default_base} number: {token!r}")
    return int(token, default_base)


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
    is a length (bare = decimal). A one-part value is a length. Lengths must be
    strictly positive; point locations use ``parse_address`` directly.
    """
    if not isinstance(token, str) or not token.strip():
        raise ValueError(f"invalid range: {token!r}")
    parts = [part.strip() for part in token.split(",")]
    if len(parts) == 1:
        length = parse_length(parts[0])
        if length <= 0:
            raise ValueError(f"range length must be positive: {token!r}")
        return None, length
    if len(parts) == 2:
        start = parse_address(parts[0])
        length = parse_length(parts[1])
        if length <= 0:
            raise ValueError(f"range length must be positive: {token!r}")
        return start, length
    raise ValueError(f"invalid range: {token!r}")


def parse_int_list(token: str) -> list[int]:
    if not isinstance(token, str) or not token.strip():
        raise ValueError(f"invalid integer list: {token!r}")
    parts = token.split(",")
    result: list[int] = []
    for part in parts:
        text = part.strip()
        if not text:
            raise ValueError(f"invalid integer list: {token!r}")
        result.append(parse_int(text))
    return result


def format_bytes(value: int) -> str:
    if value < 0:
        return f"-{format_bytes(-value)}"
    units = (("GiB", 1024**3), ("MiB", 1024**2), ("KiB", 1024), ("B", 1))
    for suffix, size in units:
        if value >= size or size == 1:
            if suffix == "B":
                return f"{value} B"
            try:
                rendered = value / size
            except OverflowError:
                return f"{value} B"
            return f"{rendered:.1f} {suffix}"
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
        if not isinstance(entry, Mapping):
            entry = {}
        key = "start" if kind == "asinfo_start" else "length"
        value = entry.get(key)
        if value is None:
            return match.group(0)
        if isinstance(value, int) and not isinstance(value, bool):
            # QVM asinfo addresses are hexadecimal by default and lengths are
            # decimal. Format integers explicitly so a bare decimal address is
            # never misread as a hexadecimal number.
            if kind == "asinfo_start":
                return hex(value)
            return f"0d{value}"
        return str(value)

    return _SUBSTITUTION.sub(replace, token)


def unique_preserve_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result
