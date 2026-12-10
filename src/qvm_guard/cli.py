from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .fixer import write_fixed
from .host import load_host, write_host_manifest
from .model import build_system
from .report import render_json, render_text, write_report
from .rules import exit_code, lint, summarize


def _load_paths(paths: list[str]) -> list[Path]:
    files: list[Path] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            files.extend(sorted(path.glob("*.qvmconf")))
        elif path.is_file():
            files.append(path)
        else:
            raise FileNotFoundError(f"no such file or directory: {path}")
    files = sorted(dict.fromkeys(files))
    if not files:
        raise FileNotFoundError("no .qvmconf files found")
    return files


def _build(args):
    host = load_host(Path(args.host) if args.host else None)
    root = Path(args.root) if getattr(args, "root", None) else None
    files = _load_paths(args.paths)
    return build_system(files, host, root)


def _print_summary(findings) -> None:
    summary = summarize(findings)
    print(
        f"{summary['critical']} critical, {summary['error']} error, "
        f"{summary['warning']} warning, {summary['info']} info"
    )


def _cmd_lint(args) -> int:
    system = _build(args)
    findings = lint(system)
    if args.format == "json":
        print(render_json(system, findings))
    else:
        print(render_text(system, findings))
    return exit_code(findings)


def _cmd_report(args) -> int:
    system = _build(args)
    findings = lint(system)
    output = Path(args.html)
    write_report(output, system, findings)
    print(f"Wrote {output}")
    _print_summary(findings)
    return exit_code(findings)


def _cmd_fix(args) -> int:
    system = _build(args)
    findings = lint(system)
    print("Before fix:")
    print(render_text(system, findings))
    print()

    result = write_fixed(system, Path(args.out))
    print(f"Wrote {len(result.files)} fixed config(s) to {result.output_dir}")
    if result.diff_path:
        print(f"Diff: {result.diff_path}")
    if result.applied:
        print("Applied:")
        for item in result.applied:
            print(f"  - {item}")
    else:
        print("No automatic fixes were applied.")
    print()
    print("After fix:")
    _print_summary(result.remaining)
    return exit_code(result.remaining)


def _find_examples() -> Path:
    candidates = [
        Path("examples") / "mixed-criticality",
        Path.cwd() / "examples" / "mixed-criticality",
        Path(__file__).resolve().parents[2] / "examples" / "mixed-criticality",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError("examples/mixed-criticality not found; run from the repo root")


def _cmd_host(args) -> int:
    host = write_host_manifest(Path(args.out))
    print(f"Wrote host manifest: {args.out}")
    print(f"Host: {host.name} | {host.pcpus} pCPUs | {host.memory_bytes} bytes RAM")
    print("Review the clusters and add pass-through devices before linting real configs.")
    return 0


def _cmd_demo(args) -> int:
    examples = _find_examples()
    host_path = examples / "host.json"
    files = sorted(examples.glob("*.qvmconf"))
    host = load_host(host_path)
    system = build_system(files, host, root=examples)
    findings = lint(system)

    print(render_text(system, findings))
    print()

    output_dir = Path(args.out)
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.html"
    write_report(report_path, system, findings)
    print(f"Report: {report_path}")

    result = write_fixed(system, output_dir / "fixed")
    print(f"Fixed configs: {result.output_dir}")
    if result.diff_path:
        print(f"Diff: {result.diff_path}")
    for item in result.applied:
        print(f"  - {item}")
    print()
    print("After fix:")
    _print_summary(result.remaining)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qvm-guard",
        description="Pre-flight validation and visualization for QNX Hypervisor configurations.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)

    lint_parser = subparsers.add_parser("lint", help="validate .qvmconf files")
    lint_parser.add_argument("paths", nargs="+", help=".qvmconf files or directories")
    lint_parser.add_argument("--host", help="host resource manifest (JSON)")
    lint_parser.add_argument("--root", help="root directory for guest image checks")
    lint_parser.add_argument("--format", choices=("text", "json"), default="text")
    lint_parser.set_defaults(func=_cmd_lint)

    report_parser = subparsers.add_parser("report", help="write a static HTML topology report")
    report_parser.add_argument("paths", nargs="+", help=".qvmconf files or directories")
    report_parser.add_argument("--host", help="host resource manifest (JSON)")
    report_parser.add_argument("--root", help="root directory for guest image checks")
    report_parser.add_argument("--html", default="qvm-guard-report.html", help="output HTML path")
    report_parser.set_defaults(func=_cmd_report)

    fix_parser = subparsers.add_parser("fix", help="write normalized, repaired configs and a diff")
    fix_parser.add_argument("paths", nargs="+", help=".qvmconf files or directories")
    fix_parser.add_argument("--host", help="host resource manifest (JSON)")
    fix_parser.add_argument("--root", help="root directory for guest image checks")
    fix_parser.add_argument("--out", default="qvm-guard-fixed", help="output directory")
    fix_parser.set_defaults(func=_cmd_fix)

    host_parser = subparsers.add_parser("host", help="generate a starter host manifest")
    host_parser.add_argument("--out", default="host.json", help="output JSON path")
    host_parser.set_defaults(func=_cmd_host)

    demo_parser = subparsers.add_parser("demo", help="run the mixed-criticality demo")
    demo_parser.add_argument("--out", default="qvm-guard-demo", help="output directory")
    demo_parser.set_defaults(func=_cmd_demo)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (FileNotFoundError, ValueError, json.JSONDecodeError) as error:
        print(f"qvm-guard: error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
