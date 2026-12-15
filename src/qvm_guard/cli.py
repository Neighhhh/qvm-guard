from __future__ import annotations

import argparse
import json
import sys
import sysconfig
from pathlib import Path

from . import __version__
from .fixer import write_fixed
from .host import load_host, write_host_manifest
from .model import build_system
from .report import render_json, render_text, write_report
from .rules import exit_code, lint, summarize
from .sarif import render_sarif
from .simulation import (
    DEFAULT_RR_QUANTUM_US,
    load_workloads,
    render_text as render_simulation_text,
    simulate,
)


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
    elif args.format == "sarif":
        print(render_sarif(system, findings))
    else:
        print(render_text(system, findings))
    return exit_code(findings)


def _build_simulation(
    system,
    workloads_path: str | None,
    horizon_us: int | None = None,
    rr_quantum_us: int | None = None,
):
    if not workloads_path:
        return None
    workloads, horizon = load_workloads(Path(workloads_path), system)
    if horizon_us:
        horizon = horizon_us
    return simulate(
        system,
        workloads,
        horizon,
        rr_quantum_us=rr_quantum_us or DEFAULT_RR_QUANTUM_US,
    )


def _cmd_report(args) -> int:
    system = _build(args)
    findings = lint(system)
    simulation = _build_simulation(
        system,
        getattr(args, "workloads", None),
        getattr(args, "horizon_us", None),
        getattr(args, "rr_quantum_us", None),
    )
    output = Path(args.html)
    write_report(output, system, findings, simulation)
    print(f"Wrote {output}")
    _print_summary(findings)
    if simulation is not None:
        print()
        print(render_simulation_text(simulation))
    return exit_code(findings)


def _cmd_simulate(args) -> int:
    system = _build(args)
    simulation = _build_simulation(
        system, args.workloads, args.horizon_us, getattr(args, "rr_quantum_us", None)
    )
    if simulation is None:
        raise ValueError("--workloads is required for simulate")
    if args.format == "json":
        print(json.dumps(simulation.to_dict(), indent=2))
    else:
        print(render_simulation_text(simulation))
    if system.host.criticality:
        return 2 if simulation.safety_missed else 0
    return 2 if simulation.total_missed else 0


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


def _find_examples(scenario: str = "mixed") -> Path:
    name = "affinity-starvation" if scenario == "affinity" else "mixed-criticality"
    data_roots = {
        Path(sysconfig.get_path("data")),
        Path.home() / ".local",
    }
    candidates = [
        Path("examples") / name,
        Path.cwd() / "examples" / name,
        Path(__file__).resolve().parents[2] / "examples" / name,
        *(root / "share" / "qvm-guard" / "examples" / name for root in data_roots),
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError(
        f"examples/{name} not found; reinstall qvm-guard or run from the repo root"
    )


def _cmd_host(args) -> int:
    host = write_host_manifest(Path(args.out))
    print(f"Wrote host manifest: {args.out}")
    print(f"Host: {host.name} | {host.pcpus} pCPUs | {host.memory_bytes} bytes RAM")
    print("Review the clusters and add pass-through devices before linting real configs.")
    return 0


def _cmd_demo(args) -> int:
    examples = _find_examples(getattr(args, "scenario", "mixed"))
    host_path = examples / "host.json"
    files = sorted(examples.glob("*.qvmconf"))
    host = load_host(host_path)
    system = build_system(files, host, root=examples)
    findings = lint(system)

    print(render_text(system, findings))
    print()

    simulation = None
    workloads_path = examples / "workloads.json"
    if workloads_path.exists():
        simulation = _build_simulation(system, str(workloads_path))
        print(render_simulation_text(simulation))
        print()

    output_dir = Path(args.out)
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "report.html"
    write_report(report_path, system, findings, simulation)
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

    if workloads_path.exists():
        fixed_system = build_system(result.files, host, root=examples)
        fixed_simulation = _build_simulation(fixed_system, str(workloads_path))
        if fixed_simulation is not None:
            print()
            print("After fix — scheduling what-if:")
            print(render_simulation_text(fixed_simulation))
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
    lint_parser.add_argument("--format", choices=("text", "json", "sarif"), default="text")
    lint_parser.set_defaults(func=_cmd_lint)

    report_parser = subparsers.add_parser("report", help="write a static HTML topology report")
    report_parser.add_argument("paths", nargs="+", help=".qvmconf files or directories")
    report_parser.add_argument("--host", help="host resource manifest (JSON)")
    report_parser.add_argument("--root", help="root directory for guest image checks")
    report_parser.add_argument("--html", default="qvm-guard-report.html", help="output HTML path")
    report_parser.add_argument("--workloads", help="workload JSON for the scheduling what-if")
    report_parser.add_argument("--horizon-us", type=int, help="override the simulation horizon")
    report_parser.add_argument(
        "--rr-quantum-us",
        type=int,
        default=DEFAULT_RR_QUANTUM_US,
        help=f"round-robin timeslice in microseconds (default {DEFAULT_RR_QUANTUM_US})",
    )
    report_parser.set_defaults(func=_cmd_report)

    simulate_parser = subparsers.add_parser("simulate", help="run the deadline scheduling what-if")
    simulate_parser.add_argument("paths", nargs="+", help=".qvmconf files or directories")
    simulate_parser.add_argument("--host", help="host resource manifest (JSON)")
    simulate_parser.add_argument("--root", help="root directory for guest image checks")
    simulate_parser.add_argument("--workloads", required=True, help="workload JSON")
    simulate_parser.add_argument("--horizon-us", type=int, help="override the simulation horizon")
    simulate_parser.add_argument(
        "--rr-quantum-us",
        type=int,
        default=DEFAULT_RR_QUANTUM_US,
        help=f"round-robin timeslice in microseconds (default {DEFAULT_RR_QUANTUM_US})",
    )
    simulate_parser.add_argument("--format", choices=("text", "json"), default="text")
    simulate_parser.set_defaults(func=_cmd_simulate)

    fix_parser = subparsers.add_parser("fix", help="write repaired configs and a minimal diff")
    fix_parser.add_argument("paths", nargs="+", help=".qvmconf files or directories")
    fix_parser.add_argument("--host", help="host resource manifest (JSON)")
    fix_parser.add_argument("--root", help="root directory for guest image checks")
    fix_parser.add_argument("--out", default="qvm-guard-fixed", help="output directory")
    fix_parser.set_defaults(func=_cmd_fix)

    host_parser = subparsers.add_parser("host", help="generate a starter host manifest")
    host_parser.add_argument("--out", default="host.json", help="output JSON path")
    host_parser.set_defaults(func=_cmd_host)

    demo_parser = subparsers.add_parser("demo", help="run a mixed-criticality demo")
    demo_parser.add_argument(
        "--scenario",
        choices=("mixed", "affinity"),
        default="mixed",
        help="mixed = pinned priority conflict; affinity = multi-pCPU migration conflict",
    )
    demo_parser.add_argument("--out", default="demo-out", help="output directory")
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
