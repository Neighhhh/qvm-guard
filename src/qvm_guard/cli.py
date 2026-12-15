from __future__ import annotations

import argparse
import json
import math
import platform
import re
import sys
import sysconfig
import time
from pathlib import Path

from . import __version__
from .diff import build_diff, diff_exit_code, render_diff_markdown, render_diff_text
from .dryrun import load_dryrun_log
from .explain import RULE_DOCS, get_rule_doc, render_explain_text, render_rules_list
from .fixer import write_fixed
from .host import load_host, parse_qnx_dump, write_host_manifest
from .model import build_system
from .report import render_json, render_text, report_exit_code, write_report
from .rules import (
    apply_suppressions,
    exit_code,
    lint,
    parse_ignore_rules,
    summarize,
)
from .sarif import render_sarif
from .scaffold import BOARD_PROFILES, scaffold_project
from .simulation import (
    DEFAULT_RR_QUANTUM_US,
    load_workloads,
    render_text as render_simulation_text,
    simulate,
)
from .studio import serve_studio


def _load_paths(paths: list[str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()

    def add(path: Path) -> None:
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key not in seen:
            seen.add(key)
            files.append(path)

    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            for child in sorted(path.glob("*.qvmconf")):
                if child.is_file():
                    add(child)
        elif path.is_file():
            add(path)
        else:
            raise FileNotFoundError(f"no such file or directory: {path}")
    files.sort(key=lambda item: str(item))
    if not files:
        raise FileNotFoundError("no .qvmconf files found")
    return files


def _common_dir(paths: list[str]) -> Path | None:
    dirs: set[Path] = set()
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            dirs.add(path.resolve())
        elif path.is_file():
            dirs.add(path.parent.resolve())
        else:
            return None
    return next(iter(dirs)) if len(dirs) == 1 else None


def _discover_companion(paths: list[str], filename: str, disabled: bool = False) -> Path | None:
    if disabled:
        return None
    common = _common_dir(paths)
    if common is None:
        return None
    candidate = common / filename
    return candidate if candidate.is_file() else None


def _build(args):
    no_auto = bool(getattr(args, "no_auto", False))
    host_path = Path(args.host) if args.host else _discover_companion(args.paths, "host.json", no_auto)
    args._resolved_host = str(host_path) if host_path and not args.host else None
    host = load_host(host_path)
    root = Path(args.root) if getattr(args, "root", None) else None
    files = _load_paths(args.paths)
    return build_system(files, host, root)


def _resolve_workloads_path(args) -> str | None:
    explicit = getattr(args, "workloads", None)
    if explicit:
        return explicit
    discovered = _discover_companion(
        args.paths, "workloads.json", bool(getattr(args, "no_auto", False))
    )
    return str(discovered) if discovered else None


def _print_summary(findings) -> None:
    summary = summarize(findings)
    print(
        f"{summary['critical']} critical, {summary['error']} error, "
        f"{summary['warning']} warning, {summary['info']} info"
    )


def _lint_for_args(system, args):
    findings = lint(system)
    ignore = parse_ignore_rules(getattr(args, "ignore", None))
    return apply_suppressions(system, findings, ignore)


def _print_verdict_line(active, dryrun) -> str:
    summary = summarize(active)
    if summary["critical"] or summary["error"]:
        static_label = "FAIL"
        parts = []
        if summary["critical"]:
            parts.append(f"{summary['critical']} critical")
        if summary["error"]:
            parts.append(f"{summary['error']} error")
        if summary["warning"]:
            parts.append(f"{summary['warning']} warning")
        static_detail = ", ".join(parts)
    elif summary["warning"]:
        static_label = "WARN"
        static_detail = f"{summary['warning']} warning"
    else:
        static_label = "PASS"
        static_detail = "0 critical, 0 error, 0 warning"
    return (
        f"Per-VM qvm dryrun: {dryrun.verdict()} | "
        f"System-level QVM Guard: {static_label} ({static_detail})"
    )


def _cmd_lint(args) -> int:
    system = _build(args)
    active, suppressed = _lint_for_args(system, args)
    if args.format == "json":
        print(render_json(system, active, suppressed))
    elif args.format == "sarif":
        print(render_sarif(system, active, suppressed))
    else:
        print(
            render_text(
                system,
                active,
                suppressed=suppressed,
                host_source=getattr(args, "_resolved_host", None),
            )
        )
    return exit_code(active)


def _build_simulation(
    system,
    workloads_path: str | None,
    horizon_us: int | None = None,
    rr_quantum_us: int | None = None,
    aps_window_us: int | None = None,
    switch_overhead_us: int = 0,
):
    if not workloads_path:
        return None
    workloads, horizon = load_workloads(Path(workloads_path), system)
    if horizon_us is not None:
        horizon = horizon_us
    return simulate(
        system,
        workloads,
        horizon,
        rr_quantum_us=rr_quantum_us if rr_quantum_us is not None else DEFAULT_RR_QUANTUM_US,
        aps_window_us=aps_window_us,
        switch_overhead_us=switch_overhead_us,
    )


def _cmd_report(args) -> int:
    system = _build(args)
    findings, suppressed = _lint_for_args(system, args)
    simulation = _build_simulation(
        system,
        _resolve_workloads_path(args),
        getattr(args, "horizon_us", None),
        getattr(args, "rr_quantum_us", None),
        getattr(args, "aps_window_us", None),
        getattr(args, "switch_overhead_us", 0),
    )
    dryrun = None
    if getattr(args, "qvm_dryrun_log", None):
        dryrun = load_dryrun_log(Path(args.qvm_dryrun_log))
    output = Path(args.html)
    write_report(output, system, findings, simulation, suppressed=suppressed, dryrun=dryrun)
    print(f"Wrote {output}")
    _print_summary(findings)
    if suppressed:
        print(f"Suppressed: {len(suppressed)}")
    if dryrun is not None:
        print(_print_verdict_line(findings, dryrun))
    if simulation is not None:
        print()
        print(render_simulation_text(simulation))
    return report_exit_code(findings, simulation, dryrun)


def _cmd_simulate(args) -> int:
    system = _build(args)
    workloads_path = _resolve_workloads_path(args)
    simulation = _build_simulation(
        system,
        workloads_path,
        args.horizon_us,
        getattr(args, "rr_quantum_us", None),
        getattr(args, "aps_window_us", None),
        getattr(args, "switch_overhead_us", 0),
    )
    if simulation is None:
        raise ValueError(
            "--workloads is required (no workloads.json found in the target directory)"
        )
    if args.format == "json":
        print(json.dumps(simulation.to_dict(), indent=2))
    else:
        print(render_simulation_text(simulation))
    if system.host.criticality:
        return 2 if simulation.safety_missed else 0
    return 2 if simulation.total_missed else 0


def _cmd_fix(args) -> int:
    system = _build(args)
    findings, suppressed = _lint_for_args(system, args)
    strategy = getattr(args, "strategy", "isolate")
    dry_run = bool(getattr(args, "dry_run", False))
    in_place = bool(getattr(args, "in_place", False))
    print("Before fix:")
    print(
        render_text(
            system,
            findings,
            suppressed=suppressed,
            host_source=getattr(args, "_resolved_host", None),
        )
    )
    print()

    result = write_fixed(
        system,
        None if dry_run else Path(args.out),
        strategy=strategy,
        dry_run=dry_run,
        in_place=in_place,
    )
    if dry_run:
        print(f"Dry run (strategy={strategy}; no files written):")
        if result.diff_text.strip():
            print(result.diff_text.rstrip())
    elif in_place:
        print(
            f"Updated {len(result.files)} config(s) in place (strategy={strategy}); "
            f"diff artifacts in {result.output_dir}"
        )
        if result.diff_path:
            print(f"Diff: {result.diff_path}")
    else:
        print(f"Wrote {len(result.files)} fixed config(s) to {result.output_dir} (strategy={strategy})")
        if result.diff_path:
            print(f"Diff: {result.diff_path}")
    if result.applied:
        print("Applied:")
        for item in result.applied:
            print(f"  - {item}")
    else:
        print("No automatic fixes were applied.")
    if getattr(result, "diagnostics", None):
        print("Diagnostics:")
        for item in result.diagnostics:
            print(f"  ! {item}")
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


def _build_path_with_host(path_value: str, host, root_value: str | None):
    files = _load_paths([path_value])
    root = Path(root_value) if root_value else None
    if root is None and Path(path_value).is_dir():
        root = Path(path_value)
    return build_system(files, host, root)


def _diff_variant(args, side: str):
    path_value = getattr(args, side)
    path = Path(path_value)
    companion_dir = _common_dir([path_value]) or (path if path.is_dir() else path.parent)
    host_value = getattr(args, f"{side}_host", None) or args.host
    if host_value:
        host_path = Path(host_value)
        if host_path.is_dir():
            raise IsADirectoryError(f"host manifest is a directory: {host_path}")
        host = load_host(host_path)
    else:
        candidate = companion_dir / "host.json"
        host = load_host(candidate if candidate.is_file() else None)
    root_value = getattr(args, f"{side}_root", None)
    if not root_value:
        root_value = str(path if path.is_dir() else path.parent)
    system = _build_path_with_host(path_value, host, root_value)
    active, suppressed = _lint_for_args(system, args)

    workloads_value = getattr(args, f"{side}_workloads", None) or args.workloads
    if not workloads_value:
        candidate = companion_dir / "workloads.json"
        if candidate.is_file():
            workloads_value = str(candidate)
    simulation = None
    if workloads_value:
        simulation = _build_simulation(
            system,
            workloads_value,
            getattr(args, "horizon_us", None),
            getattr(args, "rr_quantum_us", None),
            getattr(args, "aps_window_us", None),
            getattr(args, "switch_overhead_us", 0),
        )
    return system, active, suppressed, simulation


def _cmd_diff(args) -> int:
    before_system, before_findings, _, before_sim = _diff_variant(args, "before")
    after_system, after_findings, _, after_sim = _diff_variant(args, "after")
    report = build_diff(
        before_system,
        after_system,
        before_findings,
        after_findings,
        before_sim,
        after_sim,
    )
    if args.format == "json":
        print(json.dumps(report.to_dict(), indent=2))
    elif args.format == "markdown":
        print(render_diff_markdown(report))
    else:
        print(render_diff_text(report))
    return diff_exit_code(report)


def _coverage_token(name: str) -> str:
    text = Path(name).name.lower()
    for suffix in (".dryrun.qvmconf", ".qvmconf"):
        if text.endswith(suffix):
            text = text[: -len(suffix)]
            break
    if text.endswith("-vm"):
        text = text[:-3]
    return text.replace("_", "-")


def _dryrun_coverage(system, dryrun) -> tuple[int, list[str]]:
    entry_tokens = {_coverage_token(entry.name) for entry in dryrun.entries}
    uncovered: list[str] = []
    covered = 0
    for vm in system.vms:
        candidates = {
            _coverage_token(vm.name),
            _coverage_token(Path(vm.source).stem),
        }
        if candidates & entry_tokens:
            covered += 1
        else:
            uncovered.append(vm.name)
    return covered, uncovered


def _cmd_verify(args) -> int:
    system = _build(args)
    findings, suppressed = _lint_for_args(system, args)
    if not getattr(args, "qvm_dryrun_log", None):
        raise ValueError("--qvm-dryrun-log is required for verify")
    dryrun = load_dryrun_log(Path(args.qvm_dryrun_log))
    simulation = _build_simulation(
        system,
        _resolve_workloads_path(args),
        getattr(args, "horizon_us", None),
        getattr(args, "rr_quantum_us", None),
        getattr(args, "aps_window_us", None),
        getattr(args, "switch_overhead_us", 0),
    )
    covered, uncovered = _dryrun_coverage(system, dryrun)
    verdict = _print_verdict_line(findings, dryrun)
    if uncovered:
        verdict += f" | dryrun coverage: {covered}/{len(system.vms)} VMs (missing: {', '.join(uncovered)})"
    print("QVM Guard verification")
    print(verdict)
    print()
    print(
        render_text(
            system,
            findings,
            suppressed=suppressed,
            host_source=getattr(args, "_resolved_host", None),
        )
    )
    if simulation is not None:
        print()
        print(render_simulation_text(simulation))
    if getattr(args, "html", None):
        output = Path(args.html)
        write_report(output, system, findings, simulation, suppressed=suppressed, dryrun=dryrun)
        print()
        print(f"Wrote {output}")
    if uncovered:
        return 2
    return report_exit_code(findings, simulation, dryrun)


def _cmd_init(args) -> int:
    target = Path(args.dir)
    written = scaffold_project(
        target,
        board=args.board,
        include_ci=not args.no_ci,
        force=bool(getattr(args, "force", False)),
    )
    print(f"Initialized QVM Guard project ({args.board}) in {target}")
    for path in written:
        print(f"  + {path}")
    print()
    print("Next steps:")
    print(f"  qvm-guard lint {target}")
    print(f"  qvm-guard simulate {target}")
    print(f"  qvm-guard studio {target}")
    return 0


def _cmd_studio(args) -> int:
    if not 1 <= args.port <= 65535:
        raise ValueError(f"invalid --port {args.port}; expected 1..65535")
    target = Path(args.dir) if getattr(args, "dir", None) else _find_examples("mixed")
    if not target.is_dir():
        raise FileNotFoundError(f"studio workspace not found: {target}")
    return serve_studio(
        target,
        host=args.bind,
        port=args.port,
        open_browser=not args.no_open,
        allow_remote=bool(getattr(args, "allow_remote", False)),
        allow_new_files=bool(getattr(args, "allow_new_files", False)),
    )


def _collect_include_paths(path: Path, seen: set[Path]) -> None:
    try:
        resolved = path.resolve()
    except OSError:
        return
    if resolved in seen or not path.is_file():
        return
    seen.add(resolved)
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    for match in re.finditer(r"^\s*@([^\s#]+)", text, re.MULTILINE):
        raw = match.group(1)
        target = Path(raw)
        if not target.is_absolute():
            target = path.parent / target
        _collect_include_paths(target, seen)


def _watch_paths(args) -> list[Path]:
    candidates: set[Path] = set()
    seen_includes: set[Path] = set()
    for raw in args.paths:
        path = Path(raw)
        if path.is_dir():
            for item in path.rglob("*"):
                if item.is_file() and item.suffix.lower() in {".qvmconf", ".json", ".conf", ".inc"}:
                    candidates.add(item.resolve())
                    _collect_include_paths(item, seen_includes)
        elif path.is_file():
            candidates.add(path.resolve())
            _collect_include_paths(path, seen_includes)
            companion = path.parent
            for name in ("host.json", "workloads.json"):
                item = companion / name
                if item.is_file():
                    candidates.add(item.resolve())
        else:
            candidates.add(path)
    for attr in ("host", "workloads", "qvm_dryrun_log"):
        raw = getattr(args, attr, None)
        if raw:
            item = Path(raw)
            candidates.add(item.resolve() if item.exists() else item)
    for raw in ("host.json", "workloads.json"):
        # explicit auto-discovered companions are covered above
        pass
    candidates.update(seen_includes)
    return sorted(candidates, key=lambda item: str(item))


def _snapshot_mtimes(args) -> dict[str, int]:
    snap: dict[str, int] = {}
    for item in _watch_paths(args):
        if item.is_file():
            try:
                snap[str(item)] = item.stat().st_mtime_ns
            except OSError:
                pass
    return snap


def _watch_error_types() -> tuple[type[BaseException], ...]:
    return (OSError, ValueError, OverflowError, UnicodeDecodeError, json.JSONDecodeError)


def _cmd_watch(args) -> int:
    try:
        interval = float(args.interval)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"invalid --interval: {args.interval!r}") from exc
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError(f"invalid --interval {args.interval!r}; expected a positive finite number")
    interval = max(0.1, interval)
    last_snap: dict[str, int] | None = None
    runs = 0
    had_error = False
    try:
        while True:
            snap = _snapshot_mtimes(args)
            if snap != last_snap:
                last_snap = snap
                runs += 1
                if runs > 1:
                    print("\n" + "=" * 72)
                print(f"[watch] validating {', '.join(args.paths)}...")
                try:
                    system = _build(args)
                    active, suppressed = _lint_for_args(system, args)
                    print(
                        render_text(
                            system,
                            active,
                            suppressed=suppressed,
                            host_source=getattr(args, "_resolved_host", None),
                        )
                    )
                    wl = _resolve_workloads_path(args)
                    if wl:
                        sim = _build_simulation(
                            system,
                            wl,
                            getattr(args, "horizon_us", None),
                            getattr(args, "rr_quantum_us", None),
                            getattr(args, "aps_window_us", None),
                            getattr(args, "switch_overhead_us", 0),
                        )
                        if sim is not None:
                            print()
                            print(render_simulation_text(sim))
                    had_error = False
                except _watch_error_types() as exc:
                    had_error = True
                    print(f"qvm-guard: error: {exc}", file=sys.stderr)
                if args.once:
                    return 2 if had_error else 0
            time.sleep(interval)
    except KeyboardInterrupt:
        print("\nStopped watch mode.")
        return 0


def _cmd_explain(args) -> int:
    if args.list or not args.rule:
        if args.format == "json":
            payload = [RULE_DOCS[key].to_dict() for key in sorted(RULE_DOCS)]
            print(json.dumps(payload, indent=2))
        else:
            print(render_rules_list())
        return 0
    doc = get_rule_doc(args.rule)
    if args.format == "json":
        print(json.dumps(doc.to_dict(), indent=2))
    else:
        print(render_explain_text(doc.rule_id))
    return 0


def _cmd_host(args) -> int:
    reserve_mib = getattr(args, "reserve_mib", None)
    if reserve_mib is not None and reserve_mib < 0:
        raise ValueError(f"invalid --reserve-mib {reserve_mib}; expected a non-negative integer")
    reserve_bytes = (reserve_mib or 0) * 1024 * 1024
    output = Path(args.out)
    if output.exists() and output.is_dir():
        raise IsADirectoryError(f"host manifest output path is a directory: {output}")
    output.parent.mkdir(parents=True, exist_ok=True)
    if getattr(args, "from_qnx", None):
        source = Path(args.from_qnx)
        if source.is_dir():
            raise IsADirectoryError(f"--from-qnx expects a file, not a directory: {source}")
        text = source.read_text(encoding="utf-8", errors="replace")
        host = parse_qnx_dump(
            text,
            name=getattr(args, "name", None),
            reserve_bytes=reserve_bytes,
        )
    else:
        host = load_host(None)
        host.name = getattr(args, "name", None) or (platform.node() or "local-host")
        host.synthetic = False
        if reserve_mib is not None:
            host.reserve_bytes = reserve_bytes
    if host.reserve_bytes > host.memory_bytes:
        raise ValueError(
            f"host reserve ({host.reserve_bytes} bytes) exceeds host memory "
            f"({host.memory_bytes} bytes)"
        )
    write_host_manifest(output, host)
    print(f"Wrote host manifest: {args.out}")
    print(
        f"Host: {host.name} | {host.pcpus} pCPUs | {host.memory_bytes} bytes RAM | "
        f"arch: {host.arch or 'unknown'}"
    )
    print(f"Clusters: {len(host.clusters)} | asinfo entries: {len(host.asinfo)}")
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
    lint_parser.add_argument("--host", help="host resource manifest (JSON; auto-discovers host.json)")
    lint_parser.add_argument("--root", help="root directory for guest image checks")
    lint_parser.add_argument("--no-auto", action="store_true", help="disable host.json auto-discovery")
    lint_parser.add_argument("--format", choices=("text", "json", "sarif"), default="text")
    lint_parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="RULE[,RULE...]",
        help="suppress findings by rule id in this audit run (repeatable, for example QVM004)",
    )
    lint_parser.set_defaults(func=_cmd_lint)

    report_parser = subparsers.add_parser("report", help="write a static HTML topology report")
    report_parser.add_argument("paths", nargs="+", help=".qvmconf files or directories")
    report_parser.add_argument("--host", help="host resource manifest (JSON; auto-discovers host.json)")
    report_parser.add_argument("--root", help="root directory for guest image checks")
    report_parser.add_argument("--no-auto", action="store_true", help="disable host.json/workloads.json auto-discovery")
    report_parser.add_argument("--html", default="qvm-guard-report.html", help="output HTML path")
    report_parser.add_argument("--workloads", help="workload JSON (auto-discovers workloads.json)")
    report_parser.add_argument("--horizon-us", type=int, help="override the simulation horizon")
    report_parser.add_argument(
        "--rr-quantum-us",
        type=int,
        default=DEFAULT_RR_QUANTUM_US,
        help=f"round-robin timeslice in microseconds (default {DEFAULT_RR_QUANTUM_US})",
    )
    report_parser.add_argument("--aps-window-us", type=int, help="override QNX APS sliding window in microseconds")
    report_parser.add_argument("--switch-overhead-us", type=int, default=0, help="vCPU context-switch overhead in microseconds")
    report_parser.add_argument(
        "--qvm-dryrun-log",
        help="qnx/validate-with-qvm.sh output to compare with static lint",
    )
    report_parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="RULE[,RULE...]",
        help="suppress findings by rule id (repeatable)",
    )
    report_parser.set_defaults(func=_cmd_report)

    simulate_parser = subparsers.add_parser("simulate", help="run the deadline scheduling what-if")
    simulate_parser.add_argument("paths", nargs="+", help=".qvmconf files or directories")
    simulate_parser.add_argument("--host", help="host resource manifest (JSON; auto-discovers host.json)")
    simulate_parser.add_argument("--root", help="root directory for guest image checks")
    simulate_parser.add_argument("--no-auto", action="store_true", help="disable host.json/workloads.json auto-discovery")
    simulate_parser.add_argument("--workloads", help="workload JSON (auto-discovers workloads.json)")
    simulate_parser.add_argument("--horizon-us", type=int, help="override the simulation horizon")
    simulate_parser.add_argument(
        "--rr-quantum-us",
        type=int,
        default=DEFAULT_RR_QUANTUM_US,
        help=f"round-robin timeslice in microseconds (default {DEFAULT_RR_QUANTUM_US})",
    )
    simulate_parser.add_argument("--aps-window-us", type=int, help="override QNX APS sliding window in microseconds")
    simulate_parser.add_argument("--switch-overhead-us", type=int, default=0, help="vCPU context-switch overhead in microseconds")
    simulate_parser.add_argument("--format", choices=("text", "json"), default="text")
    simulate_parser.set_defaults(func=_cmd_simulate)

    fix_parser = subparsers.add_parser("fix", help="write repaired configs and a minimal diff")
    fix_parser.add_argument("paths", nargs="+", help=".qvmconf files or directories")
    fix_parser.add_argument("--host", help="host resource manifest (JSON; auto-discovers host.json)")
    fix_parser.add_argument("--root", help="root directory for guest image checks")
    fix_parser.add_argument("--no-auto", action="store_true", help="disable host.json auto-discovery")
    fix_parser.add_argument(
        "--strategy",
        choices=("isolate", "reprioritize", "aps"),
        default="isolate",
        help="isolate = move best-effort off safety cores; reprioritize = raise safety + APS; aps = assign APS partitions",
    )
    fix_parser.add_argument("--dry-run", action="store_true", help="print unified diff without writing files")
    fix_parser.add_argument("--in-place", action="store_true", help="explicitly allow writing repaired configs back into the source directory")
    fix_parser.add_argument("--out", default="qvm-guard-fixed", help="output directory")
    fix_parser.set_defaults(func=_cmd_fix)

    diff_parser = subparsers.add_parser(
        "diff", help="compare two config trees and report new findings and deltas"
    )
    diff_parser.add_argument("before", help="before .qvmconf file or directory")
    diff_parser.add_argument("after", help="after .qvmconf file or directory")
    diff_parser.add_argument("--host", help="shared host manifest for both trees")
    diff_parser.add_argument("--before-host", help="host manifest for the before tree")
    diff_parser.add_argument("--after-host", help="host manifest for the after tree")
    diff_parser.add_argument("--before-root", help="guest image root for the before tree")
    diff_parser.add_argument("--after-root", help="guest image root for the after tree")
    diff_parser.add_argument("--workloads", help="shared workload JSON for both trees")
    diff_parser.add_argument("--before-workloads", help="workload JSON for the before tree")
    diff_parser.add_argument("--after-workloads", help="workload JSON for the after tree")
    diff_parser.add_argument("--horizon-us", type=int, help="override simulation horizon")
    diff_parser.add_argument(
        "--rr-quantum-us",
        type=int,
        default=DEFAULT_RR_QUANTUM_US,
        help=f"round-robin timeslice in microseconds (default {DEFAULT_RR_QUANTUM_US})",
    )
    diff_parser.add_argument("--aps-window-us", type=int, help="override QNX APS sliding window in microseconds")
    diff_parser.add_argument("--switch-overhead-us", type=int, default=0, help="vCPU context-switch overhead in microseconds")
    diff_parser.add_argument("--format", choices=("text", "json", "markdown"), default="text")
    diff_parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="RULE[,RULE...]",
        help="ignore rules in both trees (repeatable)",
    )
    diff_parser.set_defaults(func=_cmd_diff)

    verify_parser = subparsers.add_parser(
        "verify", help="combine static QVM Guard lint with a qvm dryrun log"
    )
    verify_parser.add_argument("paths", nargs="+", help=".qvmconf files or directories")
    verify_parser.add_argument("--host", help="host resource manifest (JSON; auto-discovers host.json)")
    verify_parser.add_argument("--root", help="root directory for guest image checks")
    verify_parser.add_argument("--no-auto", action="store_true", help="disable host.json/workloads.json auto-discovery")
    verify_parser.add_argument(
        "--qvm-dryrun-log",
        required=True,
        help="output from qnx/validate-with-qvm.sh or a captured qvm dryrun log",
    )
    verify_parser.add_argument("--workloads", help="workload JSON for the scheduling what-if")
    verify_parser.add_argument("--horizon-us", type=int, help="override the simulation horizon")
    verify_parser.add_argument(
        "--rr-quantum-us",
        type=int,
        default=DEFAULT_RR_QUANTUM_US,
        help=f"round-robin timeslice in microseconds (default {DEFAULT_RR_QUANTUM_US})",
    )
    verify_parser.add_argument("--aps-window-us", type=int, help="override QNX APS sliding window in microseconds")
    verify_parser.add_argument("--switch-overhead-us", type=int, default=0, help="vCPU context-switch overhead in microseconds")
    verify_parser.add_argument("--html", help="optional full HTML report output path")
    verify_parser.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="RULE[,RULE...]",
        help="suppress findings by rule id (repeatable)",
    )
    verify_parser.set_defaults(func=_cmd_verify)

    explain_parser = subparsers.add_parser(
        "explain", help="explain a rule with QNX Hypervisor context and examples"
    )
    explain_parser.add_argument("rule", nargs="?", help="rule ID (for example QVM004 or 4)")
    explain_parser.add_argument("--list", action="store_true", help="list all rules by category")
    explain_parser.add_argument("--format", choices=("text", "json"), default="text")
    explain_parser.set_defaults(func=_cmd_explain)

    init_parser = subparsers.add_parser(
        "init", help="scaffold a clean QNX Hypervisor 8.0 starter workspace for a target board"
    )
    init_parser.add_argument("dir", help="target directory to create")
    init_parser.add_argument(
        "--board",
        choices=BOARD_PROFILES,
        default="automotive-x86",
        help="hardware profile (default: automotive-x86)",
    )
    init_parser.add_argument("--no-ci", action="store_true", help="omit .github/workflows/qvm-guard.yml")
    init_parser.add_argument("--force", action="store_true", help="overwrite existing scaffold files (including guest images)")
    init_parser.set_defaults(func=_cmd_init)

    studio_parser = subparsers.add_parser(
        "studio", help="launch the local interactive web workbench backed by the Python engine"
    )
    studio_parser.add_argument("dir", nargs="?", default=None, help="config directory (default: bundled mixed-criticality example)")
    studio_parser.add_argument("--port", type=int, default=8765, help="HTTP port (default 8765)")
    studio_parser.add_argument("--bind", default="127.0.0.1", help="bind address (default 127.0.0.1)")
    studio_parser.add_argument("--no-open", action="store_true", help="do not open a browser automatically")
    studio_parser.add_argument("--allow-remote", action="store_true", help="explicitly allow binding Studio to a non-loopback address (CSRF token + Origin checks still apply)")
    studio_parser.add_argument("--allow-new-files", action="store_true", help="allow /api/save to create new workspace files (default: edit existing files only)")
    studio_parser.set_defaults(func=_cmd_studio)

    watch_parser = subparsers.add_parser(
        "watch", help="re-run lint and simulation automatically whenever config files change"
    )
    watch_parser.add_argument("paths", nargs="+", help=".qvmconf files or directories")
    watch_parser.add_argument("--host", help="host resource manifest (JSON; auto-discovers host.json)")
    watch_parser.add_argument("--root", help="root directory for guest image checks")
    watch_parser.add_argument("--workloads", help="workload JSON (auto-discovers workloads.json)")
    watch_parser.add_argument("--no-auto", action="store_true", help="disable auto-discovery")
    watch_parser.add_argument("--interval", type=float, default=0.5, help="poll interval in seconds")
    watch_parser.add_argument("--once", action="store_true", help="run once and exit (useful for testing)")
    watch_parser.add_argument("--horizon-us", type=int, help="override the simulation horizon")
    watch_parser.add_argument("--rr-quantum-us", type=int, default=DEFAULT_RR_QUANTUM_US, help=f"round-robin timeslice in microseconds (default {DEFAULT_RR_QUANTUM_US})")
    watch_parser.add_argument("--aps-window-us", type=int, help="override QNX APS sliding window in microseconds")
    watch_parser.add_argument("--switch-overhead-us", type=int, default=0, help="vCPU context-switch overhead in microseconds")
    watch_parser.add_argument("--ignore", action="append", default=[], metavar="RULE[,RULE...]")
    watch_parser.set_defaults(func=_cmd_watch)

    host_parser = subparsers.add_parser("host", help="generate a starter host manifest")
    host_parser.add_argument("--out", default="host.json", help="output JSON path")
    host_parser.add_argument(
        "--from-qnx",
        help="parse QNX pidin info/syspage=cluster/syspage=asinfo output from a file",
    )
    host_parser.add_argument("--name", help="override the host name parsed from the dump")
    host_parser.add_argument(
        "--reserve-mib",
        type=int,
        default=None,
        help="host RAM reserve in MiB (default 0 for an introspected target; synthetic host keeps its default)",
    )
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
    except (
        OSError,
        ValueError,
        OverflowError,
        UnicodeDecodeError,
        json.JSONDecodeError,
    ) as error:
        print(f"qvm-guard: error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
