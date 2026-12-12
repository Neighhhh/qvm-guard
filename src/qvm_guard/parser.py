from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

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
}


@dataclass(frozen=True)
class Context:
    kind: str  # "vm", "cpu", "vdev", "pass"
    name: str


@dataclass
class Token:
    value: str
    line: int
    quoted: bool = False


@dataclass
class Directive:
    option: str
    args: list[str]
    file: Path
    line: int
    context: tuple[Context, ...] = field(default_factory=tuple)


@dataclass
class ParsedFile:
    path: Path
    directives: list[Directive]
    vm_name: str | None
    system_first: bool
    has_system: bool
    parse_errors: list[str] = field(default_factory=list)


def tokenize(text: str) -> list[Token]:
    """Tokenize a qvmconf file.

    Handles ``#`` comments and quoted strings, including quoted strings that
    span multiple lines (used by ``cmdline``).
    """
    tokens: list[Token] = []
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
            while index < length and text[index] != "\n":
                index += 1
            continue

        if char == '"':
            index += 1
            start_line = line
            buffer: list[str] = []
            while index < length:
                char = text[index]
                if char == "\\" and index + 1 < length:
                    buffer.append(text[index + 1])
                    index += 2
                    continue
                if char == '"':
                    index += 1
                    break
                if char == "\n":
                    line += 1
                buffer.append(char)
                index += 1
            tokens.append(Token("".join(buffer), start_line, quoted=True))
            continue

        start = index
        while index < length and text[index] not in " \t\r\n#":
            index += 1
        tokens.append(Token(text[start:index], line, quoted=False))

    return tokens


def parse_text(text: str, path: Path) -> ParsedFile:
    tokens = tokenize(text)
    directives: list[Directive] = []
    stack: list[Context] = []
    current: Directive | None = None
    parse_errors: list[str] = []
    cpu_count = 0
    vdev_count = 0
    pass_count = 0
    implicit_vm = path.stem
    system_directive_index: int | None = None
    directive_index = 0

    def flush() -> None:
        nonlocal current
        if current is not None:
            directives.append(current)
            current = None

    def ensure_vm() -> None:
        nonlocal stack
        if not stack or stack[0].kind != "vm":
            stack = [Context("vm", implicit_vm)]

    index = 0
    while index < len(tokens):
        token = tokens[index]
        value = token.value
        starts_directive = False

        if not token.quoted and value in KNOWN_OPTIONS:
            starts_directive = True
            if current is not None:
                # Options that are really arguments in a specific context.
                if current.option == "initrd" and value == "load":
                    starts_directive = False
                elif current.option == "reserve" and value == "loc":
                    starts_directive = False
                elif current.option == "vdev" and not current.args:
                    starts_directive = False
                elif current.option == "pass" and not current.args and value not in PASS_OPTIONS:
                    starts_directive = False
                elif current.option == "cpu" and not current.args and value not in KNOWN_OPTIONS:
                    starts_directive = False
                elif current.option == "system" and not current.args:
                    starts_directive = False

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
                current.line = token.line
                current.context = tuple(stack)
                index += 1
                continue

            flush()
            directive_index += 1

            if value == "system":
                stack = [Context("vm", "?")]
                current = Directive(value, [], path, token.line, tuple(stack))
            elif value == "cpu":
                ensure_vm()
                cpu_count += 1
                stack = [stack[0], Context("cpu", str(cpu_count - 1))]
                current = Directive(value, [], path, token.line, tuple(stack))
            elif value == "vdev":
                ensure_vm()
                vdev_count += 1
                stack = [stack[0], Context("vdev", str(vdev_count - 1))]
                current = Directive(value, [], path, token.line, tuple(stack))
            elif value == "pass":
                ensure_vm()
                pass_count += 1
                stack = [stack[0], Context("pass", str(pass_count - 1))]
                current = Directive(value, [], path, token.line, tuple(stack))
            else:
                ensure_vm()
                if value in VM_LEVEL_OPTIONS:
                    stack = [stack[0]]
                current = Directive(value, [], path, token.line, tuple(stack))

            if value == "system" and system_directive_index is None:
                system_directive_index = directive_index - 1

            index += 1
            continue

        if current is None:
            parse_errors.append(f"{path}:{token.line}: unexpected token {value!r}")
            index += 1
            continue

        current.args.append(value)

        # The first argument names the VM, vdev, or passthrough context.
        if current.option == "system" and len(current.args) == 1:
            stack = [Context("vm", value)]
            current.context = tuple(stack)

        index += 1

    flush()

    vm_name = None
    for directive in directives:
        if directive.option == "system" and directive.args:
            vm_name = directive.args[0]
            break

    has_system = any(directive.option == "system" for directive in directives)
    system_first = system_directive_index == 0

    return ParsedFile(
        path=path,
        directives=directives,
        vm_name=vm_name,
        system_first=system_first,
        has_system=has_system,
        parse_errors=parse_errors,
    )


def parse_file(path: Path) -> ParsedFile:
    return parse_text(path.read_text(encoding="utf-8"), path)
