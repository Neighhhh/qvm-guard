from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

# Options that can start a directive. This list is intentionally conservative:
# unknown tokens are treated as arguments to the current directive, which keeps
# the parser tolerant of vdev-specific options.
BLOB_TYPES = {"acpi", "fdt", "guest", "data", "raw", "initrd"}

TOP_LEVEL_OPTIONS = {
    "system",
    "ram",
    "rom",
    "reserve",
    "load",
    "initrd",
    "cmdline",
    "cpu",
    "vdev",
    "pass",
    "set",
    "user",
    "logger",
    "dryrun",
    "dump",
    "generate",
    "suppress",
    "tolerance",
    "unsupported",
    *BLOB_TYPES,
}

CPU_OPTIONS = {"cluster", "runmask", "sched", "partition"}

VDEV_OPTIONS = {
    "loc",
    "intr",
    "name",
    "hostdev",
    "peer",
    "peerfeats",
    "reg",
    "config",
    "args",
    "irq",
    "port",
    "bar",
    "msi",
    "msix",
    "create",
    "allow",
    "deny",
    "umask",
    "gid",
    "size",
    "mac",
    "legacy",
    "vendor-features",
}

PASS_OPTIONS = {"hostdev", "name", "loc", "intr", "devid", "sched"}

KNOWN_OPTIONS = TOP_LEVEL_OPTIONS | CPU_OPTIONS | VDEV_OPTIONS | PASS_OPTIONS

VM_LEVEL_OPTIONS = {
    "system",
    "ram",
    "rom",
    "reserve",
    "load",
    "initrd",
    "cmdline",
    "set",
    "user",
    "logger",
    "dryrun",
    "dump",
    "generate",
    "suppress",
    "tolerance",
    "unsupported",
    *BLOB_TYPES,
}

# Options whose value is a single token. When such an option is followed on the
# same physical line by a token that happens to be another option keyword (for
# example ``partition system`` or ``name user``), the keyword is the argument,
# not the start of a new directive.
SINGLE_VALUE_OPTIONS = {
    "system",
    "load",
    "user",
    "set",
    "cmdline",
    "logger",
    "dump",
    "generate",
    "suppress",
    "tolerance",
    "unsupported",
    "cluster",
    "runmask",
    "sched",
    "partition",
    "loc",
    "intr",
    "name",
    "hostdev",
    "peer",
    "peerfeats",
    "reg",
    "config",
    "args",
    "irq",
    "port",
    "bar",
    "msi",
    "msix",
    "create",
    "allow",
    "deny",
    "umask",
    "gid",
    "size",
    "mac",
    "legacy",
    "vendor-features",
    "devid",
}

# ``vdev`` and ``system`` consume their first same-line token even if it looks
# like an option keyword (for example ``vdev ioapic`` or ``system system``).
NEEDS_FIRST_ARG = SINGLE_VALUE_OPTIONS | {"vdev"}

MAX_INCLUDE_DEPTH = 32
MAX_INCLUDE_COUNT = 256
MAX_TOTAL_TOKENS = 100_000


@dataclass(frozen=True)
class Context:
    kind: str  # "vm", "cpu", "vdev", "pass"
    name: str


@dataclass
class Token:
    value: str
    line: int
    quoted: bool = False
    path: Path | None = None


@dataclass
class _Comment:
    text: str
    line: int
    column: int
    own_line: bool


@dataclass
class Directive:
    option: str
    args: list[str]
    file: Path
    line: int
    context: tuple[Context, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class Suppression:
    rules: tuple[str, ...]
    reason: str
    path: Path
    line: int
    target_line: int
    raw: str


@dataclass
class ParsedFile:
    path: Path
    directives: list[Directive]
    vm_name: str | None
    system_first: bool
    has_system: bool
    parse_errors: list[str] = field(default_factory=list)
    included_files: list[Path] = field(default_factory=list)
    suppressions: list[Suppression] = field(default_factory=list)
    env: Mapping[str, str] | None = None


def _lex(
    text: str,
    path: Path | None = None,
    errors: list[str] | None = None,
) -> tuple[list[Token], list[_Comment]]:
    tokens: list[Token] = []
    comments: list[_Comment] = []
    index = 0
    line = 1
    length = len(text)

    while index < length:
        char = text[index]

        if char == "\n":
            line += 1
            index += 1
            continue

        if char in " \t\r":
            index += 1
            continue

        if char == "#":
            start = index
            start_line = line
            while index < length and text[index] != "\n":
                index += 1
            raw = text[start:index]
            if raw.endswith("\r"):
                raw = raw[:-1]
            line_start = text.rfind("\n", 0, start) + 1
            own_line = not text[line_start:start].strip()
            comments.append(
                _Comment(
                    text=raw,
                    line=start_line,
                    column=start - line_start,
                    own_line=own_line,
                )
            )
            continue

        if char == '"':
            index += 1
            start_line = line
            buffer: list[str] = []
            closed = False
            while index < length:
                char = text[index]
                if char == "\\" and index + 1 < length:
                    escaped = text[index + 1]
                    if escaped == "\n":
                        line += 1
                    buffer.append(escaped)
                    index += 2
                    continue
                if char == '"':
                    index += 1
                    closed = True
                    break
                if char == "\n":
                    line += 1
                buffer.append(char)
                index += 1
            if not closed and errors is not None:
                errors.append(
                    f"{path or '?'}:{start_line}: unterminated quoted string"
                )
            tokens.append(Token("".join(buffer), start_line, True, path))
            continue

        start = index
        while index < length and text[index] not in " \t\r\n#":
            index += 1
        tokens.append(Token(text[start:index], line, False, path))

    return tokens, comments


def tokenize(
    text: str,
    path: Path | None = None,
    errors: list[str] | None = None,
) -> list[Token]:
    """Tokenize a qvmconf file.

    Handles ``#`` comments and quoted strings, including quoted strings that
    span multiple lines (used by ``cmdline``). Line numbers count ``\\n`` only,
    matching the suppression scanner. Unterminated quotes are reported through
    ``errors`` when a list is supplied.
    """
    tokens, _ = _lex(text, path, errors)
    return tokens


def _comment_column(line: str) -> int:
    """Return the index of the first unquoted ``#`` comment marker, or -1."""
    in_quote = False
    escaped = False
    for index, char in enumerate(line):
        if escaped:
            escaped = False
            continue
        if char == "\\" and in_quote:
            escaped = True
            continue
        if char == '"':
            in_quote = not in_quote
            continue
        if char == "#" and not in_quote:
            return index
    return -1


_IGNORE_RE = re.compile(r"#\s*qvm-guard\s*:\s*ignore\b(.*)$", re.IGNORECASE)
_RULE_RE = re.compile(r"\b(?:QVM\d{3}|all)\b", re.IGNORECASE)


def _suppressions_from_comments(
    comments: list[_Comment],
    tokens: list[Token],
    path: Path,
) -> list[Suppression]:
    suppressions: list[Suppression] = []
    for comment in comments:
        match = _IGNORE_RE.match(comment.text)
        if not match:
            continue
        rest = match.group(1).strip()
        if "--" in rest:
            rules_part, _, reason = rest.partition("--")
            reason = reason.strip() or "no reason given"
        else:
            rules_part = rest
            reason = "no reason given"
        rules = tuple(
            dict.fromkeys(
                rule.upper() for rule in _RULE_RE.findall(rules_part)
            )
        )
        if not rules:
            continue
        if not comment.own_line:
            target_line = comment.line
        else:
            target_line = comment.line
            for token in tokens:
                if token.line > comment.line:
                    target_line = token.line
                    break
        suppressions.append(
            Suppression(
                rules=rules,
                reason=reason,
                path=path,
                line=comment.line,
                target_line=target_line,
                raw=comment.text.strip(),
            )
        )
    return suppressions


def scan_suppressions(text: str, path: Path) -> list[Suppression]:
    """Extract ``# qvm-guard: ignore QVM004 -- reason`` comments.

    The scanner shares the tokenizer's quote/escape/line accounting so comments
    embedded in multi-line strings, escaped newlines, CR characters, and
    embedded quotes are classified exactly like the parser sees them.
    """
    tokens, comments = _lex(text, path)
    return _suppressions_from_comments(comments, tokens, path)


@dataclass
class _IncludeState:
    include_count: int = 0
    token_count: int = 0
    include_limit_reported: bool = False
    token_limit_reported: bool = False
    included_suppressions: list[Suppression] = field(default_factory=list)
    seen_suppression_files: set[Path] = field(default_factory=set)


def _expand_includes(
    tokens: list[Token],
    stack: list[Path],
    included: list[Path],
    errors: list[str],
    include_root: Path | None,
    state: _IncludeState,
) -> list[Token]:
    expanded: list[Token] = []
    for token in tokens:
        if state.token_count >= MAX_TOTAL_TOKENS:
            if not state.token_limit_reported:
                errors.append(
                    f"include expansion exceeded maximum token limit ({MAX_TOTAL_TOKENS})"
                )
                state.token_limit_reported = True
            return expanded

        if token.quoted or not token.value.startswith("@") or len(token.value) == 1:
            expanded.append(token)
            state.token_count += 1
            continue

        raw_path = token.value[1:]
        base = token.path
        target = Path(raw_path)
        if not target.is_absolute() and base is not None:
            target = base.parent / target
        try:
            target = target.resolve()
        except OSError:
            pass
        location = f"{base or '?'}:{token.line}"

        if include_root is not None:
            try:
                confined = target.is_relative_to(include_root)
            except (OSError, ValueError):
                confined = False
            if not confined:
                errors.append(
                    f"{location}: @include {raw_path!r} is outside include root "
                    f"{str(include_root)!r}"
                )
                continue

        if target in stack:
            errors.append(f"{location}: cyclic @include {raw_path!r}")
            continue
        if len(stack) > MAX_INCLUDE_DEPTH:
            errors.append(
                f"{location}: @include depth exceeds {MAX_INCLUDE_DEPTH}: {raw_path!r}"
            )
            continue
        if state.include_count >= MAX_INCLUDE_COUNT:
            if not state.include_limit_reported:
                errors.append(
                    f"{location}: @include count limit exceeded (maximum {MAX_INCLUDE_COUNT})"
                )
                state.include_limit_reported = True
            continue
        try:
            target_is_file = target.is_file()
        except OSError as error:
            errors.append(
                f"{location}: cannot inspect include {raw_path!r}: {error}"
            )
            continue
        if not target_is_file:
            errors.append(f"{location}: include file not found: {raw_path!r}")
            continue
        try:
            included_text = target.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            errors.append(
                f"{location}: include file {raw_path!r} is not valid UTF-8"
            )
            continue
        except OSError as error:
            errors.append(
                f"{location}: cannot read include {raw_path!r}: {error}"
            )
            continue

        state.include_count += 1
        if target not in included:
            included.append(target)
        nested_tokens, nested_comments = _lex(included_text, target, errors)
        if target not in state.seen_suppression_files:
            state.seen_suppression_files.add(target)
            state.included_suppressions.extend(
                _suppressions_from_comments(nested_comments, nested_tokens, target)
            )
        expanded.extend(
            _expand_includes(
                nested_tokens,
                stack + [target],
                included,
                errors,
                include_root,
                state,
            )
        )
    return expanded


@dataclass
class _Segment:
    key: str
    system_name: str | None = None
    has_system: bool = False


def parse_text(
    text: str,
    path: Path,
    include_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> ParsedFile:
    try:
        root_resolved = path.resolve()
    except OSError:
        root_resolved = path
    root_dir: Path | None = None
    if include_root is not None:
        include_root_path = (
            include_root if isinstance(include_root, Path) else Path(include_root)
        )
        try:
            root_dir = include_root_path.resolve()
        except OSError:
            root_dir = include_root_path

    lex_errors: list[str] = []
    root_tokens, root_comments = _lex(text, path, lex_errors)
    state = _IncludeState()
    included_files: list[Path] = []
    include_errors: list[str] = list(lex_errors)
    tokens = _expand_includes(
        root_tokens,
        [root_resolved],
        included_files,
        include_errors,
        root_dir,
        state,
    )

    suppressions = _suppressions_from_comments(root_comments, root_tokens, path)
    suppressions.extend(state.included_suppressions)

    directives: list[Directive] = []
    stack: list[Context] = []
    current: Directive | None = None
    parse_errors: list[str] = list(include_errors)
    cpu_count = 0
    vdev_count = 0
    pass_count = 0
    implicit_vm = path.stem

    segments: list[_Segment] = [_Segment(key="__vm0__")]
    current_segment = segments[0]
    segment_counter = 1

    def start_new_segment() -> None:
        nonlocal current_segment, segment_counter, cpu_count, vdev_count, pass_count
        current_segment = _Segment(key=f"__vm{segment_counter}__")
        segment_counter += 1
        segments.append(current_segment)
        cpu_count = 0
        vdev_count = 0
        pass_count = 0

    def flush() -> None:
        nonlocal current
        if current is not None:
            directives.append(current)
            current = None

    def ensure_vm() -> None:
        nonlocal stack
        if not stack or stack[0].kind != "vm":
            stack = [Context("vm", current_segment.key)]

    def same_line(directive: Directive, token: Token) -> bool:
        token_path = token.path or path
        return token_path == directive.file and token.line == directive.line

    def needs_first_arg(directive: Directive) -> bool:
        return not directive.args and directive.option in NEEDS_FIRST_ARG

    def recognized_options(kind: str) -> set[str]:
        if kind == "cpu":
            return TOP_LEVEL_OPTIONS | CPU_OPTIONS
        if kind == "vdev":
            return TOP_LEVEL_OPTIONS | VDEV_OPTIONS
        if kind == "pass":
            return TOP_LEVEL_OPTIONS | PASS_OPTIONS
        return TOP_LEVEL_OPTIONS

    index = 0
    while index < len(tokens):
        token = tokens[index]
        value = token.value
        source_path = token.path or path
        starts_directive = False

        if not token.quoted:
            active_kind = stack[-1].kind if stack else "vm"
            if (
                current is not None
                and current.option == "initrd"
                and value == "load"
                and same_line(current, token)
            ):
                starts_directive = False
            elif value in recognized_options(active_kind):
                if (
                    current is not None
                    and needs_first_arg(current)
                    and same_line(current, token)
                ):
                    starts_directive = False
                else:
                    starts_directive = True

        if starts_directive:
            if (
                value == "pass"
                and current is not None
                and current.option in BLOB_TYPES
                and not current.args
            ):
                # QNX syntax is `[blob_type] pass ...`; fold the blob type into
                # the pass directive instead of emitting a standalone token.
                blob_type = current.option
                pass_count += 1
                stack = [stack[0], Context("pass", str(pass_count - 1))]
                current.option = "pass"
                current.args = [blob_type]
                current.file = source_path
                current.line = token.line
                current.context = tuple(stack)
                index += 1
                continue

            flush()

            if value == "system":
                if current_segment.has_system:
                    start_new_segment()
                stack = [Context("vm", current_segment.key)]
                current_segment.has_system = True
                current = Directive(value, [], source_path, token.line, tuple(stack))
            elif value == "cpu":
                ensure_vm()
                cpu_count += 1
                stack = [stack[0], Context("cpu", str(cpu_count - 1))]
                current = Directive(value, [], source_path, token.line, tuple(stack))
            elif value == "vdev":
                ensure_vm()
                vdev_count += 1
                stack = [stack[0], Context("vdev", str(vdev_count - 1))]
                current = Directive(value, [], source_path, token.line, tuple(stack))
            elif value == "pass":
                ensure_vm()
                pass_count += 1
                stack = [stack[0], Context("pass", str(pass_count - 1))]
                current = Directive(value, [], source_path, token.line, tuple(stack))
            else:
                ensure_vm()
                if value in VM_LEVEL_OPTIONS:
                    stack = [stack[0]]
                current = Directive(value, [], source_path, token.line, tuple(stack))

            index += 1
            continue

        if current is None:
            parse_errors.append(
                f"{source_path}:{token.line}: unexpected token {value!r}"
            )
            index += 1
            continue

        current.args.append(value)

        # The first argument names the VM for a `system` entry.
        if current.option == "system" and len(current.args) == 1:
            current_segment.system_name = value

        index += 1

    flush()

    segment_names = {
        segment.key: (segment.system_name or implicit_vm) for segment in segments
    }
    for directive in directives:
        if directive.context and directive.context[0].kind == "vm":
            old_key = directive.context[0].name
            new_name = segment_names.get(old_key, old_key)
            if new_name != old_key:
                directive.context = (
                    Context("vm", new_name),
                    *directive.context[1:],
                )

    vm_name = None
    for directive in directives:
        if directive.option == "system" and directive.args:
            vm_name = directive.args[0]
            break

    has_system = any(directive.option == "system" for directive in directives)
    system_first = bool(directives) and directives[0].option == "system"

    return ParsedFile(
        path=path,
        directives=directives,
        vm_name=vm_name,
        system_first=system_first,
        has_system=has_system,
        parse_errors=parse_errors,
        included_files=included_files,
        suppressions=suppressions,
        env=env,
    )


def parse_file(
    path: Path,
    include_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> ParsedFile:
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"{path}: file is not valid UTF-8: {error}") from error
    return parse_text(text, path, include_root=include_root, env=env)
