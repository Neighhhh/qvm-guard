from __future__ import annotations

import difflib
import hmac
import inspect
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import tempfile
import webbrowser
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__
from .explain import RULE_DOCS
from .fixer import write_fixed
from .host import Host, load_host
from .model import build_system
from .parser import tokenize as _tokenize_tokens
from .report import (
    _render_cpu_topology,
    _render_simulation,
    _render_verdict_banner,
    render_memory_maps_html,
    render_topology_graph_svg,
)
from .rules import apply_suppressions, lint, summarize
from .simulation import (
    DEFAULT_RR_QUANTUM_US,
    load_workloads,
    simulate,
)

MAX_REQUEST_BODY_BYTES = 10 * 1024 * 1024
STUDIO_TOKEN_HEADER = "X-QVM-Studio-Token"
_STUDIO_TOKEN_PLACEHOLDER = "__QVM_STUDIO_TOKEN__"
_UNSET = object()
_BLOCKED_INCLUDE_TOKEN = "@_qvm_guard_blocked_include_"
_ENV_REDACTED_TOKEN = "$env{QVM_GUARD_REDACTED}"


class _HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _read_workspace_files(workspace: Path) -> tuple[dict[str, str], str | None, str | None]:
    configs: dict[str, str] = {}
    for path in sorted(workspace.glob("*.qvmconf")):
        if path.is_symlink() or not path.is_file():
            continue
        configs[path.name] = path.read_text(encoding="utf-8", errors="replace")
    host_path = workspace / "host.json"
    host_text = (
        host_path.read_text(encoding="utf-8", errors="replace")
        if host_path.is_file() and not host_path.is_symlink()
        else None
    )
    workloads_path = workspace / "workloads.json"
    workloads_text = (
        workloads_path.read_text(encoding="utf-8", errors="replace")
        if workloads_path.is_file() and not workloads_path.is_symlink()
        else None
    )
    return configs, host_text, workloads_text


def _safe_filename(name: str) -> str:
    if not isinstance(name, str):
        raise ValueError(f"invalid filename: {name!r}")
    cleaned = Path(name).name
    if (
        not cleaned
        or cleaned in {".", ".."}
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise ValueError(f"invalid filename: {name!r}")
    return cleaned


def _resolve_save_target(
    workspace: Path,
    raw_name: str,
    *,
    allow_new_files: bool = False,
) -> Path:
    safe = _safe_filename(raw_name)
    workspace_root = workspace.resolve()
    target = workspace_root / safe
    if target.is_symlink():
        raise ValueError(f"refusing to write symlink target: {safe!r}")
    if target.exists():
        if not target.is_file():
            raise ValueError(f"refusing to write non-regular file: {safe!r}")
    elif not allow_new_files:
        raise ValueError(
            f"refusing to create new file {safe!r}; create it on disk or enable allow_new_files"
        )
    try:
        resolved = target.resolve(strict=False)
    except OSError as error:
        raise ValueError(f"cannot resolve target {safe!r}: {error}") from error
    if not resolved.is_relative_to(workspace_root):
        raise ValueError(f"path escapes workspace: {safe!r}")
    return target


def _engine_kwarg_support(function: object, names: tuple[str, ...]) -> dict[str, bool]:
    try:
        signature = inspect.signature(function)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return {name: False for name in names}
    params = signature.parameters
    accepts_var_keyword = any(
        param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
    )
    return {
        name: accepts_var_keyword or name in params
        for name in names
    }


def _validate_config_map(value: object, field: str = "configs") -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be a JSON object mapping filenames to text")
    validated: dict[str, str] = {}
    for key, content in value.items():
        if not isinstance(key, str):
            raise ValueError(f"{field} keys must be strings")
        if not isinstance(content, str):
            raise ValueError(f"{field}[{key!r}] must be a string")
        validated[key] = content
    return validated


def _optional_text(body: Mapping[str, Any], field: str) -> str | None:
    if field not in body or body[field] is None:
        return None
    value = body[field]
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string or null")
    return value


def _optional_int(
    body: Mapping[str, Any],
    field: str,
    *,
    default: int | None,
    minimum: int | None = None,
) -> int | None:
    if field not in body or body[field] is None:
        return default
    value = body[field]
    if isinstance(value, bool):
        raise ValueError(f"{field} must be an integer")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{field} must be an integer")
        parsed = int(value)
    elif isinstance(value, str):
        if not re.fullmatch(r"[+-]?\d+", value.strip()):
            raise ValueError(f"{field} must be an integer")
        parsed = int(value.strip())
    else:
        raise ValueError(f"{field} must be an integer")
    if minimum is not None and parsed < minimum:
        raise ValueError(f"{field} must be >= {minimum}")
    return parsed


def _run_build_system(
    qvm_paths: list[Path],
    host_obj: Host,
    *,
    root: Path | None,
    temp_dir: Path,
    include_root: Path | None,
    copied_includes: bool,
    env: Mapping[str, str] | None,
):
    support = _engine_kwarg_support(build_system, ("root", "include_root", "env"))
    kwargs: dict[str, Any] = {}
    if support.get("root"):
        kwargs["root"] = root
    if support.get("include_root"):
        # Includes are copied into (or must stay within) the temporary
        # workspace; confine the engine to that copy unconditionally.
        kwargs["include_root"] = temp_dir
    if support.get("env"):
        kwargs["env"] = dict(env or {})
    if support.get("root") or support.get("include_root") or support.get("env"):
        return build_system(qvm_paths, host_obj, **kwargs)
    return build_system(qvm_paths, host_obj)


def _include_tokens(text: str, path: Path | None) -> list[str]:
    try:
        tokens = _tokenize_tokens(text, path)
    except Exception:  # noqa: BLE001 - fallback tokenizer failure should not crash studio
        return []
    found: list[str] = []
    for token in tokens:
        if token.quoted:
            continue
        if token.value.startswith("@") and len(token.value) > 1:
            if token.value not in found:
                found.append(token.value)
    return found


def _relative_include_token(dest_rel: str, target_rel: str) -> str:
    parent = str(Path(dest_rel).parent.as_posix())
    if parent == ".":
        parent = ""
    rel = os.path.relpath(target_rel, start=parent or ".")
    return "@" + Path(rel).as_posix()


def _resolve_include_target(raw: str, base_dir: Path | None) -> Path:
    target = Path(raw)
    if not target.is_absolute() and base_dir is not None:
        target = base_dir / target
    try:
        return target.resolve()
    except OSError:
        return target


def _populate_temp_workspace(
    *,
    temp_dir: Path,
    configs: dict[str, str],
    host_text: str | None,
    workspace_root: Path | None,
    engine_confines_includes: bool,
    redact_env: bool,
) -> tuple[list[Path], Host, bool]:
    workspace_abs = workspace_root.resolve() if workspace_root is not None else None
    config_names = {
        _safe_filename(raw_name): content
        for raw_name, content in sorted(configs.items())
    }
    config_dests = set(config_names)
    visited_includes: set[str] = set()
    saw_include = False

    def transform(
        text: str,
        *,
        dest_rel: str,
        base_dir: Path | None,
    ) -> str:
        nonlocal saw_include
        if redact_env:
            text = re.sub(r"\$env\{[^}]*\}", _ENV_REDACTED_TOKEN, text)
        tokens = sorted(_include_tokens(text, base_dir), key=len, reverse=True)
        for token_value in tokens:
            raw = token_value[1:]
            if workspace_abs is None:
                # No workspace root: allow in-memory config references below,
                # but block every filesystem include before the engine sees it.
                if not Path(raw).is_absolute():
                    candidate = os.path.normpath(
                        os.path.join(os.path.dirname(dest_rel), raw)
                    )
                    if not candidate.startswith("..") and candidate in config_names:
                        saw_include = True
                        continue
                text = text.replace(token_value, _BLOCKED_INCLUDE_TOKEN)
                continue
            resolved = _resolve_include_target(raw, base_dir)
            target_rel: Path | None = None
            if workspace_abs is not None:
                try:
                    candidate_rel = resolved.relative_to(workspace_abs)
                except ValueError:
                    candidate_rel = None
                if candidate_rel is None:
                    # Never allow a workspace config to pull in host files.
                    text = text.replace(token_value, _BLOCKED_INCLUDE_TOKEN)
                    continue
                if resolved.is_file():
                    saw_include = True
                    lexical = Path(raw) if Path(raw).is_absolute() else (
                        base_dir / raw if base_dir is not None else Path(raw)
                    )
                    try:
                        lexical_rel = Path(os.path.abspath(lexical)).relative_to(
                            workspace_abs
                        )
                    except ValueError:
                        lexical_rel = None
                    target_rel = (
                        lexical_rel
                        if lexical_rel is not None and str(lexical_rel) != "."
                        else candidate_rel
                    )
                    replacement = _relative_include_token(
                        dest_rel, target_rel.as_posix()
                    )
                    if replacement != token_value:
                        text = text.replace(token_value, replacement)
                    rel_posix = target_rel.as_posix()
                    if rel_posix not in config_dests:
                        dest = temp_dir / target_rel
                        if rel_posix not in visited_includes:
                            visited_includes.add(rel_posix)
                            try:
                                included_text = resolved.read_text(encoding="utf-8")
                            except (OSError, UnicodeDecodeError):
                                included_text = None
                            if included_text is not None:
                                nested_base = resolved.parent
                                transformed = transform(
                                    included_text,
                                    dest_rel=rel_posix,
                                    base_dir=nested_base,
                                )
                                if not dest.exists():
                                    dest.parent.mkdir(parents=True, exist_ok=True)
                                    dest.write_text(transformed, encoding="utf-8")
                    continue
            # Allow references to other in-memory config files written to temp.
            if not Path(raw).is_absolute():
                candidate = os.path.normpath(
                    os.path.join(os.path.dirname(dest_rel), raw)
                )
                if not candidate.startswith("..") and candidate in config_names:
                    saw_include = True
                    continue
            if not engine_confines_includes:
                text = text.replace(token_value, _BLOCKED_INCLUDE_TOKEN)
        return text

    qvm_paths: list[Path] = []
    for safe_name, content in sorted(config_names.items()):
        if not safe_name.endswith(".qvmconf"):
            continue
        transformed = transform(
            content,
            dest_rel=safe_name,
            base_dir=workspace_abs,
        )
        target = temp_dir / safe_name
        target.write_text(transformed, encoding="utf-8")
        qvm_paths.append(target)

    if not qvm_paths:
        raise ValueError("workspace contains no .qvmconf files")

    if host_text and host_text.strip():
        host_file = temp_dir / "host.json"
        host_file.write_text(host_text, encoding="utf-8")
        host_obj = load_host(host_file)
    else:
        host_obj = load_host(None)
    return qvm_paths, host_obj, saw_include


def _unified_diff_map(baseline: dict[str, str], current: dict[str, str]) -> str:
    chunks: list[str] = []
    for name in sorted(set(baseline) | set(current)):
        old_lines = (baseline.get(name) or "").splitlines()
        new_lines = (current.get(name) or "").splitlines()
        if old_lines == new_lines:
            continue
        diff = "\n".join(
            difflib.unified_diff(
                old_lines,
                new_lines,
                fromfile=f"a/{name}",
                tofile=f"b/{name}",
                lineterm="",
            )
        )
        if diff:
            chunks.append(diff)
    return "\n\n".join(chunks) + ("\n" if chunks else "")


def analyze_workspace_payload(
    *,
    configs: dict[str, str],
    host_text: str | None = None,
    workloads_text: str | None = None,
    baseline_configs: dict[str, str] | None = None,
    baseline_host_text: Any = _UNSET,
    baseline_workloads_text: Any = _UNSET,
    root: Path | None = None,
    include_root: Path | None = None,
    env: Mapping[str, str] | None = None,
    rr_quantum_us: int = DEFAULT_RR_QUANTUM_US,
    aps_window_us: int | None = None,
    switch_overhead_us: int = 0,
) -> dict[str, Any]:
    """Run the real Python QVM Guard engine on in-memory studio files."""
    configs = _validate_config_map(configs, "configs")
    if host_text is not None and not isinstance(host_text, str):
        raise ValueError("host_text must be a string or null")
    if workloads_text is not None and not isinstance(workloads_text, str):
        raise ValueError("workloads_text must be a string or null")
    include_base = include_root if include_root is not None else root
    support = _engine_kwarg_support(build_system, ("include_root", "env"))
    engine_confines = support.get("include_root", False)
    engine_env = support.get("env", False)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        qvm_paths, host_obj, copied_includes = _populate_temp_workspace(
            temp_dir=tmp_dir,
            configs=configs,
            host_text=host_text,
            workspace_root=include_base,
            engine_confines_includes=engine_confines,
            redact_env=not engine_env,
        )

        system = _run_build_system(
            qvm_paths,
            host_obj,
            root=root,
            temp_dir=tmp_dir,
            include_root=include_base,
            copied_includes=copied_includes,
            env=env if env is not None else {},
        )
        raw_findings = lint(system)
        findings, suppressed = apply_suppressions(system, raw_findings)

        simulation = None
        if workloads_text and workloads_text.strip():
            wl_file = tmp_dir / "workloads.json"
            wl_file.write_text(workloads_text, encoding="utf-8")
            workloads, horizon = load_workloads(wl_file, system)
            simulation = simulate(
                system,
                workloads,
                horizon,
                rr_quantum_us=rr_quantum_us,
                aps_window_us=aps_window_us,
                switch_overhead_us=switch_overhead_us,
            )

        summary = summarize(findings)
        baseline_map = dict(baseline_configs if baseline_configs is not None else configs)
        current_map = dict(configs)
        if baseline_host_text is not _UNSET:
            baseline_map["host.json"] = baseline_host_text or "" if baseline_host_text is not None else ""
            current_map["host.json"] = host_text or ""
        if baseline_workloads_text is not _UNSET:
            baseline_map["workloads.json"] = (
                baseline_workloads_text or "" if baseline_workloads_text is not None else ""
            )
            current_map["workloads.json"] = workloads_text or ""
        diff_text = _unified_diff_map(baseline_map, current_map)

        return {
            "version": __version__,
            "host": {
                "name": system.host.name,
                "arch": system.host.arch,
                "pcpus": system.host.pcpus,
                "memory_bytes": system.host.memory_bytes,
                "reserve_bytes": system.host.reserve_bytes,
                "aps_partitions": system.host.aps_partitions,
                "aps_window_us": system.host.aps_window_us,
            },
            "summary": summary,
            "findings": [
                {
                    **f.to_dict(),
                    "file_name": Path(f.file).name if f.file else None,
                }
                for f in findings
            ],
            "suppressed": [item.to_dict() for item in suppressed],
            "simulation": simulation.to_dict() if simulation is not None else None,
            "html": {
                "verdict": _render_verdict_banner(findings, simulation, suppressed),
                "topology_graph": render_topology_graph_svg(system, findings),
                "cpu_topology": _render_cpu_topology(system, findings),
                "simulation": _render_simulation(system, simulation),
                "memory_maps": render_memory_maps_html(system, findings),
            },
            "diff": diff_text,
            "rules": {rid: doc.to_dict() for rid, doc in RULE_DOCS.items()},
        }


def preview_workspace_fix(
    *,
    configs: dict[str, str],
    host_text: str | None = None,
    strategy: str = "isolate",
    root: Path | None = None,
    include_root: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Run the real Python fixer in dry-run mode and return patched files + diff."""
    configs = _validate_config_map(configs, "configs")
    if host_text is not None and not isinstance(host_text, str):
        raise ValueError("host_text must be a string or null")
    include_base = include_root if include_root is not None else root
    support = _engine_kwarg_support(build_system, ("include_root", "env"))
    engine_confines = support.get("include_root", False)
    engine_env = support.get("env", False)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        qvm_paths, host_obj, copied_includes = _populate_temp_workspace(
            temp_dir=tmp_dir,
            configs=configs,
            host_text=host_text,
            workspace_root=include_base,
            engine_confines_includes=engine_confines,
            redact_env=not engine_env,
        )

        system = _run_build_system(
            qvm_paths,
            host_obj,
            root=root,
            temp_dir=tmp_dir,
            include_root=include_base,
            copied_includes=copied_includes,
            env=env if env is not None else {},
        )
        result = write_fixed(system, None, strategy=strategy, dry_run=True)
        merged = dict(configs)
        merged.update(result.patched_files)
        remaining = result.remaining
        if any(parsed.included_files for parsed in system.parsed_files):
            # Re-evaluate patched configs together with workspace-local include
            # files in our own confined temporary copy.
            verify_dir = tmp_dir / "verify"
            verify_dir.mkdir(exist_ok=True)
            vpaths, vhost, vcopied = _populate_temp_workspace(
                temp_dir=verify_dir,
                configs=merged,
                host_text=host_text,
                workspace_root=include_base,
                engine_confines_includes=engine_confines,
                redact_env=not engine_env,
            )
            verified = _run_build_system(
                vpaths,
                vhost,
                root=root,
                temp_dir=verify_dir,
                include_root=include_base,
                copied_includes=vcopied,
                env=env if env is not None else {},
            )
            remaining, _ = apply_suppressions(verified, lint(verified))
        return {
            "strategy": strategy,
            "applied": result.applied,
            "diff": result.diff_text,
            "configs": merged,
            "remaining_summary": summarize(remaining),
        }


_STUDIO_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="qvm-studio-token" content="__QVM_STUDIO_TOKEN__">
<meta name="csrf-token" content="__QVM_STUDIO_TOKEN__">
<title>QVM Guard Studio — Local QNX Hypervisor Workbench</title>
<style>
:root {
  --bg:#000000; --panel:#0a0a0a; --panel2:#141414; --border:#262626;
  --text:#e5e5e5; --heading:#ffffff; --muted:#808080; --critical:#f4212e; --error:#ff5a65;
  --warning:#f59e0b; --info:#d4d4d4; --ok:#00ba7c;
}
* { box-sizing:border-box; }
html { background:#000000; color-scheme:dark; }
body { margin:0; background:#000000; color:var(--text);
  font:13.5px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  -webkit-font-smoothing:antialiased; }
.topbar { display:flex; justify-content:space-between; align-items:center; gap:16px;
  padding:13px 22px; background:#000000; border-bottom:1px solid var(--border); position:sticky; top:0; z-index:10; }
.brand { display:flex; align-items:center; gap:12px; }
.brand h1 { margin:0; font-size:19px; font-weight:700; letter-spacing:-.025em; color:var(--heading); }
.brand h1 span { color:var(--heading); }
.pill { padding:2px 10px; border-radius:9999px; font-size:11px; font-weight:600;
  background:#141414; color:#e5e5e5; border:1px solid #333333; }
.actions { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
button, select, input { font:inherit; font-size:12.5px; color:var(--text); background:#000000;
  border:1px solid var(--border); border-radius:9999px; padding:5px 13px; }
select, input { border-radius:8px; background:var(--panel2); padding:5px 10px; }
button { cursor:pointer; font-weight:600; transition:background .12s ease, border-color .12s ease, color .12s ease; }
button:hover { background:#1e1e1e; border-color:#404040; color:#ffffff; }
button.primary { background:#ffffff; border-color:#ffffff; color:#000000; }
button.primary:hover { background:#e6e6e6; border-color:#e6e6e6; color:#000000; }
button.ok { background:rgba(0,186,124,.14); border-color:rgba(0,186,124,.45); color:var(--ok); }
button.ok:hover { background:rgba(0,186,124,.22); border-color:var(--ok); color:var(--ok); }
.shell { display:grid; grid-template-columns:365px minmax(0,1fr); min-height:calc(100vh - 58px); }
@media (max-width:1080px) { .shell { grid-template-columns:1fr; } }
.sidebar { border-right:1px solid var(--border); padding:14px; display:flex; flex-direction:column; gap:10px; background:#050505; height:calc(100vh - 58px); position:sticky; top:58px; }
.main { padding:16px 22px 36px; overflow-x:hidden; background:#000000; }
.file-tabs { display:flex; flex-wrap:wrap; gap:6px; }
.file-tab { font-size:12px; padding:4px 10px; border-radius:9999px; background:#0a0a0a; border:1px solid var(--border); cursor:pointer; color:var(--text); }
.file-tab:hover { background:#1c1c1c; border-color:#404040; color:#ffffff; }
.file-tab.active { border-color:#ffffff; background:#ffffff; color:#000000; }
textarea.editor { width:100%; flex:1; min-height:220px; background:#050505; color:#ffffff;
  border:1px solid var(--border); border-radius:12px; padding:11px 12px; resize:none;
  font:11.5px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace; tab-size:4; }
.sim-controls { display:grid; grid-template-columns:repeat(3,1fr); gap:8px; background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:10px; }
.sim-controls label { display:flex; flex-direction:column; gap:3px; font-size:11px; color:var(--muted); }
.sim-controls input { width:100%; padding:4px 7px; font-size:12px; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }
.view-tabs { display:flex; flex-wrap:wrap; gap:8px; margin:14px 0 12px; border-bottom:1px solid var(--border); padding-bottom:11px; }
.view-tab.active { border-color:#ffffff; background:#ffffff; color:#000000; }
.view-tab.active:hover { background:#e6e6e6; border-color:#e6e6e6; color:#000000; }
.pane { display:none; }
.pane.active { display:block; }
.verdict { border-radius:14px; padding:12px 15px; margin:0 0 14px; border:1px solid var(--border); border-left-width:3px; background:var(--panel); }
.verdict.bad { border-color:rgba(244,33,46,.45); border-left-color:var(--critical); background:rgba(244,33,46,.08); }
.verdict.warn { border-color:rgba(245,158,11,.42); border-left-color:var(--warning); background:rgba(245,158,11,.07); }
.verdict.good { border-color:rgba(0,186,124,.42); border-left-color:var(--ok); background:rgba(0,186,124,.07); }
.verdict-row { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:4px; color:var(--heading); }
.muted { color:var(--muted); }
.small { font-size:12px; }
.mono { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; }
.badge { display:inline-block; padding:2px 8px; border-radius:9999px; font-size:10.5px; font-weight:700; white-space:nowrap; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }
.badge.critical { background:rgba(244,33,46,.15); color:var(--critical); border:1px solid rgba(244,33,46,.38); }
.badge.error { background:rgba(255,90,101,.14); color:var(--error); border:1px solid rgba(255,90,101,.34); }
.badge.warning { background:rgba(245,158,11,.14); color:var(--warning); border:1px solid rgba(245,158,11,.36); }
.badge.info { background:rgba(255,255,255,.08); color:#d4d4d4; border:1px solid #3a3a3a; }
.badge.ok { background:rgba(0,186,124,.14); color:var(--ok); border:1px solid rgba(0,186,124,.36); }
.badge.muted { background:rgba(255,255,255,.06); color:var(--muted); border:1px solid var(--border); }
.findings-list { display:flex; flex-direction:column; gap:8px; }
.finding-card { background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:11px 13px; }
.finding-head { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.rule-btn { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:11.5px; color:#ffffff;
  background:#171717; border:1px solid #333333; border-radius:9999px; padding:1px 8px; cursor:pointer; }
.rule-btn:hover { background:#242424; border-color:#525252; }
.explain-box { margin-top:8px; padding:10px 12px; border-radius:10px; background:#050505; border:1px solid var(--border); font-size:12px; display:none; }
.explain-box.open { display:block; }
.explain-box pre { margin:6px 0; padding:7px 9px; background:var(--panel2); border-radius:8px; overflow-x:auto; font-size:11.5px; }
.sim-cards { display:grid; grid-template-columns:repeat(3,1fr); gap:10px; margin-bottom:10px; }
.sim-card { background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:11px 13px; }
.sim-card .num { font-size:22px; font-weight:700; line-height:1.1; font-variant-numeric:tabular-nums; color:var(--heading); }
.sim-card .label { color:var(--muted); font-size:10px; font-weight:600; text-transform:uppercase; letter-spacing:.07em; margin-top:3px; }
.sim-card.bad .num { color:var(--critical); }
.sim-card.good .num { color:var(--ok); }
.meta-pills { display:flex; flex-wrap:wrap; gap:8px; margin:0 0 10px; }
.callout { border-radius:12px; padding:10px 13px; margin:8px 0 12px; border:1px solid var(--border); border-left-width:3px; background:var(--panel); }
.callout.bad { border-color:rgba(244,33,46,.4); border-left-color:var(--critical); background:rgba(244,33,46,.07); }
.callout.good { border-color:rgba(0,186,124,.38); border-left-color:var(--ok); background:rgba(0,186,124,.07); }
.callout b { color:var(--heading); }
.gantt { background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:11px 13px; }
.gantt-axis { display:flex; justify-content:space-between; color:var(--muted); font-size:11px; margin:0 0 6px 124px; font-family:ui-monospace,monospace; }
.gantt-row { display:flex; align-items:center; gap:10px; margin:8px 0; }
.gantt-label { width:114px; flex:none; font-size:12px; color:var(--muted); white-space:nowrap; font-family:ui-monospace,monospace; }
.gantt-label .badge { margin-left:4px; }
.gantt-track { flex:1; min-width:0; }
.gantt-track svg { display:block; width:100%; height:28px; }
.legend { display:flex; flex-wrap:wrap; gap:14px; margin:9px 0 12px; color:var(--muted); font-size:12px; font-family:ui-monospace,monospace; }
.legend span { display:inline-flex; align-items:center; gap:6px; }
.dot { display:inline-block; width:8px; height:8px; border-radius:2px; }
table { width:100%; border-collapse:collapse; background:var(--panel); border:1px solid var(--border); border-radius:14px; overflow:hidden; }
table.sim-table th, table.sim-table td { white-space:nowrap; padding:7px 7px; font-size:11.5px; font-variant-numeric:tabular-nums; }
th,td { text-align:left; padding:8px 9px; border-bottom:1px solid var(--border); font-size:12px; }
th { background:var(--panel2); color:var(--muted); font-size:10px; font-weight:600; text-transform:uppercase; letter-spacing:.06em; font-family:ui-monospace,monospace; }
tr:last-child td { border-bottom:none; }
.miss-row td { background:rgba(244,33,46,.08); }
.miss-row td:first-child { border-left:2px solid var(--critical); }
.slack-bad { color:var(--critical); font-weight:700; white-space:nowrap; }
.slack-ok { color:var(--ok); font-weight:600; white-space:nowrap; }
.topo-graph, .mem-map-card { background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:13px; overflow-x:auto; margin-bottom:12px; }
.topo-graph svg { display:block; width:100%; height:auto; min-width:640px; }
.mem-map-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:6px; }
.mem-map-head strong { color:var(--heading); }
.mem-map-svg { display:block; width:100%; height:68px; min-width:600px; }
.cpu-grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:10px; margin-top:12px; }
.cpu-column { background:var(--panel); border:1px solid var(--border); border-radius:14px; padding:10px; }
.cpu-column.conflict { border-color:rgba(244,33,46,.6); }
.cpu-column.warning { border-color:rgba(245,158,11,.6); }
.cpu-head { display:flex; justify-content:space-between; font-size:12px; color:var(--muted); margin-bottom:6px; font-family:ui-monospace,monospace; }
.chip { background:var(--panel2); border-left:3px solid #d4d4d4; border-radius:8px; padding:6px 8px; margin:5px 0; font-size:11px; }
.chip-vm { font-weight:650; color:var(--heading); }
.chip-detail { color:var(--muted); font-size:10px; font-family:ui-monospace,monospace; }
.empty-chip { border-left-color:var(--border); color:var(--muted); font-size:11px; }
.chip-row { display:flex; flex-wrap:wrap; gap:8px; }
.floating { margin-top:10px; }
.diff-box { background:#050505; border:1px solid var(--border); border-radius:12px; padding:12px; font:12px/1.55 ui-monospace,monospace; white-space:pre-wrap; overflow:auto; max-height:460px; }
.diff-box .minus { color:#ff5a65; }
.diff-box .plus { color:#00ba7c; }
.diff-box .hunk { color:#a3a3a3; }
.sim-note { color:var(--muted); font-size:12px; margin-top:8px; }
.status-msg { font-size:12px; color:var(--muted); }
</style>
</head>
<body>
<div class="topbar">
  <div class="brand">
    <h1>QVM <span>Guard</span> Studio</h1>
    <span class="pill">Live Python 31-Rule Engine</span>
    <span id="ws-label" class="muted small mono"></span>
  </div>
  <div class="actions">
    <select id="fix-strategy" title="Auto-fix strategy">
      <option value="isolate">Fix: Isolate cores</option>
      <option value="reprioritize">Fix: Re-prioritise + APS</option>
      <option value="aps">Fix: Assign APS partitions</option>
    </select>
    <button id="btn-fix" class="primary">Apply Strategy Preview</button>
    <button id="btn-save" class="ok">Save to Disk</button>
    <button id="btn-reload">Reload Disk</button>
    <span id="status-msg" class="status-msg">Ready</span>
  </div>
</div>

<div class="shell">
  <aside class="sidebar">
    <div style="display:flex;justify-content:space-between;align-items:center">
      <strong>Workspace Files</strong>
      <span class="muted small">Edits re-lint live</span>
    </div>
    <div id="file-tabs" class="file-tabs"></div>
    <textarea id="editor" class="editor" spellcheck="false"></textarea>
    <div class="sim-controls">
      <label>RR quantum (µs)<input id="inp-rr" type="number" value="4000" min="1"></label>
      <label>APS window (µs)<input id="inp-aps" type="number" min="1"></label>
      <label>Switch cost (µs)<input id="inp-sw" type="number" value="0" min="0"></label>
    </div>
  </aside>

  <main class="main">
    <div id="verdict"></div>

    <div class="view-tabs">
      <button class="view-tab active" data-pane="pane-schedule">Schedule &amp; WCRT</button>
      <button class="view-tab" data-pane="pane-findings">Findings &amp; Explain <span id="findings-count" class="badge muted">0</span></button>
      <button class="view-tab" data-pane="pane-topology">Topology Graph &amp; CPUs</button>
      <button class="view-tab" data-pane="pane-memory">Guest Memory Maps</button>
      <button class="view-tab" data-pane="pane-diff">Unified Diff</button>
    </div>

    <section id="pane-schedule" class="pane active"></section>
    <section id="pane-findings" class="pane"></section>
    <section id="pane-topology" class="pane"></section>
    <section id="pane-memory" class="pane"></section>
    <section id="pane-diff" class="pane">
      <div id="diff-box" class="diff-box">No changes vs disk.</div>
    </section>
  </main>
</div>

<script>
(() => {
  let state = { configs: {}, host_text: null, workloads_text: null, baseline: {}, activeFile: "", rules: {} };
  let timer = null;

  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;" }[c]));
  const setStatus = (msg) => { document.getElementById("status-msg").textContent = msg; };
  const STUDIO_TOKEN = "__QVM_STUDIO_TOKEN__";
  const studioToken = document.querySelector('meta[name="qvm-studio-token"]')?.content || STUDIO_TOKEN;
  const postHeaders = () => ({
    "Content-Type": "application/json",
    "X-QVM-Studio-Token": studioToken,
  });

  function allFileNames() {
    const names = Object.keys(state.configs).sort();
    if (state.host_text !== null) names.push("host.json");
    if (state.workloads_text !== null) names.push("workloads.json");
    return names;
  }

  function getFileText(name) {
    if (name === "host.json") return state.host_text || "";
    if (name === "workloads.json") return state.workloads_text || "";
    return state.configs[name] || "";
  }

  function setFileText(name, val) {
    if (name === "host.json") state.host_text = val;
    else if (name === "workloads.json") state.workloads_text = val;
    else state.configs[name] = val;
  }

  function renderTabs() {
    const host = document.getElementById("file-tabs");
    const names = allFileNames();
    if (!state.activeFile || !names.includes(state.activeFile)) state.activeFile = names[0] || "";
    host.innerHTML = names.map((n) =>
      `<button class="file-tab ${n === state.activeFile ? "active" : ""}" data-file="${esc(n)}">${esc(n)}</button>`
    ).join("");
    host.querySelectorAll(".file-tab").forEach((b) => b.addEventListener("click", () => {
      state.activeFile = b.dataset.file;
      document.getElementById("editor").value = getFileText(state.activeFile);
      renderTabs();
    }));
    const ed = document.getElementById("editor");
    if (document.activeElement !== ed) ed.value = getFileText(state.activeFile);
  }

  function renderAnalysis(data) {
    state.rules = data.rules || state.rules;
    document.getElementById("verdict").innerHTML = data.html.verdict;
    document.getElementById("pane-schedule").innerHTML = data.html.simulation;
    document.getElementById("pane-topology").innerHTML = data.html.topology_graph + data.html.cpu_topology;
    document.getElementById("pane-memory").innerHTML = data.html.memory_maps || '<div class="muted">No memory regions configured.</div>';

    const countEl = document.getElementById("findings-count");
    countEl.textContent = data.findings.length;
    countEl.className = "badge " + (data.summary.critical || data.summary.error ? "critical" : (data.summary.warning ? "warning" : "ok"));

    const fPane = document.getElementById("pane-findings");
    if (!data.findings.length) {
      fPane.innerHTML = '<div class="finding-card" style="color:var(--ok)"><b>Clean:</b> 0 active lint findings.</div>';
    } else {
      fPane.innerHTML = '<div class="findings-list">' + data.findings.map((f, idx) => {
        const doc = state.rules[f.rule_id];
        const explainHtml = doc ? `
          <div class="explain-box" id="exp-${idx}">
            <div><b>${esc(doc.rule_id)} — ${esc(doc.title)}</b> (${esc(doc.category)})</div>
            <p style="margin:6px 0">${esc(doc.why)}</p>
            <div class="muted small">Problematic:</div><pre>${esc(doc.bad)}</pre>
            <div class="muted small">Recommended:</div><pre>${esc(doc.good)}</pre>
            <div class="small"><a href="${esc(doc.doc_url)}" target="_blank" rel="noopener">QNX 8.0 Hypervisor Docs ↗</a></div>
          </div>` : "";
        return `<div class="finding-card">
          <div class="finding-head">
            <span class="badge ${esc(f.severity)}">${esc(f.severity.toUpperCase())}</span>
            <button class="rule-btn" data-toggle="exp-${idx}" title="Click for QNX 8.0 explanation">${esc(f.rule_id)} ▾</button>
            <span class="muted small mono">${esc(f.file_name || "")}${f.line ? ":" + f.line : ""}</span>
          </div>
          <div style="margin-top:6px">${esc(f.message)}</div>
          ${f.fix ? `<div class="muted small" style="margin-top:4px">Fix: ${esc(f.fix)}</div>` : ""}
          ${explainHtml}
        </div>`;
      }).join("") + '</div>';
      fPane.querySelectorAll("[data-toggle]").forEach((btn) => btn.addEventListener("click", () => {
        document.getElementById(btn.dataset.toggle).classList.toggle("open");
      }));
    }

    const diffBox = document.getElementById("diff-box");
    if (!data.diff || !data.diff.trim()) {
      diffBox.textContent = "No unsaved changes vs disk.";
    } else {
      diffBox.innerHTML = data.diff.trimEnd().split("\\n").map((line) => {
        if (line.startsWith("@@")) return `<span class="hunk">${esc(line)}</span>`;
        if (line.startsWith("+") && !line.startsWith("+++")) return `<span class="plus">${esc(line)}</span>`;
        if (line.startsWith("-") && !line.startsWith("---")) return `<span class="minus">${esc(line)}</span>`;
        return esc(line);
      }).join("\\n");
    }
  }

  async function analyze() {
    setStatus("Analyzing…");
    try {
      const apsInput = document.getElementById("inp-aps");
      const apsRaw = apsInput.value.trim();
      const apsWindow = apsRaw === "" ? null : Number(apsRaw);
      const res = await fetch("/api/analyze", {
        method: "POST",
        headers: postHeaders(),
        body: JSON.stringify({
          configs: state.configs,
          host_text: state.host_text,
          workloads_text: state.workloads_text,
          rr_quantum_us: Number(document.getElementById("inp-rr").value) || 4000,
          aps_window_us: Number.isFinite(apsWindow) ? apsWindow : null,
          switch_overhead_us: Math.max(0, Number(document.getElementById("inp-sw").value) || 0),
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.error || "analysis failed");
      renderAnalysis(data);
      setStatus("Live · " + data.findings.length + " finding(s)");
    } catch (err) {
      setStatus("Error: " + err.message);
    }
  }

  async function loadInitial() {
    setStatus("Loading workspace…");
    const res = await fetch("/api/state");
    const data = await res.json();
    state.configs = data.configs || {};
    state.host_text = data.host_text ?? null;
    state.workloads_text = data.workloads_text ?? null;
    document.getElementById("ws-label").textContent = data.workspace_name || data.workspace;
    document.getElementById("ws-label").title = data.workspace;
    renderTabs();
    const apsInput = document.getElementById("inp-aps");
    const hostApsWindow = (data.analysis && data.analysis.host) ? data.analysis.host.aps_window_us : null;
    if (hostApsWindow && document.activeElement !== apsInput) apsInput.value = hostApsWindow;
    if (data.analysis) {
      renderAnalysis(data.analysis);
      setStatus("Loaded");
    } else {
      const message = data.error || (Array.isArray(data.errors) ? data.errors.join("; ") : "") || "Workspace analysis failed";
      document.getElementById("verdict").innerHTML = `<div class="verdict bad"><div class="verdict-row"><b>Workspace error:</b><span>${esc(message)}</span></div><div class="muted small">Fix host.json / workloads.json and re-analyze; your file contents are loaded in the editor.</div></div>`;
      ["pane-schedule", "pane-findings", "pane-topology", "pane-memory"].forEach((id) => {
        document.getElementById(id).innerHTML = "";
      });
      document.getElementById("diff-box").textContent = "No changes vs disk.";
      setStatus("Error: " + message);
    }
  }

  document.getElementById("editor").addEventListener("input", (e) => {
    setFileText(state.activeFile, e.target.value);
    if (timer) clearTimeout(timer);
    timer = setTimeout(analyze, 260);
  });
  ["inp-rr", "inp-aps", "inp-sw"].forEach((id) => {
    document.getElementById(id).addEventListener("change", analyze);
  });
  document.getElementById("btn-reload").addEventListener("click", loadInitial);
  document.getElementById("btn-fix").addEventListener("click", async () => {
    const strategy = document.getElementById("fix-strategy").value;
    setStatus("Computing " + strategy + " fix…");
    const res = await fetch("/api/fix", {
      method: "POST",
      headers: postHeaders(),
      body: JSON.stringify({ configs: state.configs, host_text: state.host_text, strategy }),
    });
    const data = await res.json();
    if (!res.ok) { setStatus("Fix error: " + data.error); return; }
    state.configs = data.configs;
    document.getElementById("editor").value = getFileText(state.activeFile);
    await analyze();
    setStatus("Previewed '" + strategy + "' (" + data.applied.length + " edit(s))");
  });
  document.getElementById("btn-save").addEventListener("click", async () => {
    setStatus("Saving…");
    const res = await fetch("/api/save", {
      method: "POST",
      headers: postHeaders(),
      body: JSON.stringify({
        configs: state.configs,
        host_text: state.host_text,
        workloads_text: state.workloads_text,
      }),
    });
    const data = await res.json();
    if (!res.ok) { setStatus("Save error: " + data.error); return; }
    await loadInitial();
    setStatus("Saved " + data.saved.length + " file(s) to disk");
  });

  document.querySelectorAll(".view-tab").forEach((btn) => btn.addEventListener("click", () => {
    document.querySelectorAll(".view-tab").forEach((b) => b.classList.toggle("active", b === btn));
    document.querySelectorAll(".pane").forEach((p) => p.classList.toggle("active", p.id === btn.dataset.pane));
  }));

  loadInitial();
})();
</script>
</body>
</html>
"""


def _render_studio_html(token: str) -> str:
    return _STUDIO_HTML.replace(_STUDIO_TOKEN_PLACEHOLDER, token)


def _is_ipv6_bind(host: str) -> bool:
    stripped = host.strip().strip("[]")
    try:
        return ipaddress.ip_address(stripped).version == 6
    except ValueError:
        return ":" in stripped


def _allowed_studio_hostnames(host: str, allow_remote: bool) -> set[str] | None:
    raw = host.strip()
    if not raw:
        raise ValueError("studio bind host must not be empty")
    host_only = raw.strip("[]").lower()
    try:
        address = ipaddress.ip_address(host_only)
        is_loopback = address.is_loopback
        is_wildcard = address.is_unspecified
    except ValueError:
        is_loopback = host_only == "localhost"
        is_wildcard = False
    if not is_loopback and not allow_remote:
        raise ValueError(
            f"studio refuses to bind non-loopback address {host!r}; "
            "use 127.0.0.1/::1/localhost or enable allow_remote explicitly"
        )
    if is_loopback:
        allowed = {host_only, "localhost"}
        if host_only == "localhost":
            allowed.update({"127.0.0.1", "::1"})
        return allowed
    if is_wildcard or host_only in {"0.0.0.0", "::"}:
        # Explicit remote bind: hostnames vary with deployment, but the CSRF
        # token and Origin/Referer checks still apply.
        return None
    return {host_only}


def _parse_host_header(value: str | None) -> tuple[str, int | None] | None:
    if not value:
        return None
    raw = value.strip()
    if not raw:
        return None
    hostname: str
    port: int | None = None
    if raw.startswith("["):
        end = raw.find("]")
        if end < 0:
            return None
        hostname = raw[1:end].strip().lower()
        rest = raw[end + 1 :]
        if not hostname:
            return None
        if rest:
            if not rest.startswith(":"):
                return None
            port_text = rest[1:]
            if not port_text.isdigit():
                return None
            port = int(port_text)
    elif raw.count(":") == 1:
        hostname, port_text = raw.rsplit(":", 1)
        hostname = hostname.strip().lower()
        if not hostname or not port_text.isdigit():
            return None
        port = int(port_text)
    elif raw.count(":") > 1:
        try:
            ipaddress.ip_address(raw)
        except ValueError:
            return None
        hostname = raw.lower()
    else:
        hostname = raw.lower()
    if any(char in hostname for char in " \t\r\n/@\\"):
        return None
    return hostname, port


def _host_header_allowed(
    value: str | None,
    allowed_hostnames: set[str] | None,
    expected_port: int,
) -> bool:
    parsed = _parse_host_header(value)
    if parsed is None:
        return False
    hostname, port = parsed
    if allowed_hostnames is not None and hostname not in allowed_hostnames:
        return False
    if port is not None and port != expected_port:
        return False
    return True


def _origin_allowed(
    value: str | None,
    allowed_hostnames: set[str] | None,
    expected_port: int,
) -> bool:
    if not value:
        return False
    try:
        parts = urlsplit(value.strip())
        scheme = parts.scheme.lower()
        if scheme not in {"http", "https"} or not parts.hostname:
            return False
        port = parts.port
    except ValueError:
        return False
    hostname = parts.hostname.lower()
    if allowed_hostnames is not None and hostname not in allowed_hostnames:
        return False
    if port is None:
        default_port = 443 if scheme == "https" else 80
        return default_port == expected_port
    return port == expected_port


class _StudioHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _StudioIPv6HTTPServer(_StudioHTTPServer):
    address_family = socket.AF_INET6


class _StudioSecurityState:
    def __init__(
        self,
        workspace: Path,
        token: str,
        allowed_hostnames: set[str] | None,
        allow_new_files: bool,
    ) -> None:
        self.workspace = workspace
        self.token = token
        self.allowed_hostnames = allowed_hostnames
        self.allow_new_files = allow_new_files


def create_studio_server(
    workspace: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    allow_remote: bool = False,
    allow_new_files: bool = False,
) -> ThreadingHTTPServer:
    workspace = Path(workspace).resolve()
    if not workspace.is_dir():
        raise FileNotFoundError(f"studio requires a directory: {workspace}")
    if isinstance(port, bool) or not isinstance(port, int) or not (0 <= port <= 65535):
        raise ValueError(f"invalid studio port: {port!r}")
    allowed_hostnames = _allowed_studio_hostnames(host, allow_remote)
    token = secrets.token_urlsafe(32)
    security = _StudioSecurityState(workspace, token, allowed_hostnames, allow_new_files)

    class StudioHandler(BaseHTTPRequestHandler):
        server: _StudioHTTPServer

        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        @property
        def _security(self) -> _StudioSecurityState:
            return self.server.studio_security  # type: ignore[attr-defined]

        def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)

        def _reject(self, status: int, message: str) -> None:
            raise _HttpError(status, message)

        def _check_host(self) -> None:
            if not _host_header_allowed(
                self.headers.get("Host"),
                self._security.allowed_hostnames,
                self.server.server_address[1],
            ):
                self._reject(403, "invalid Host header")

        def _check_post_security(self) -> None:
            self._check_host()
            content_type = self.headers.get("Content-Type", "")
            media_type = content_type.split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                self._reject(415, "Content-Type must be application/json")
            token = self.headers.get(STUDIO_TOKEN_HEADER, "")
            if not isinstance(token, str) or not hmac.compare_digest(
                token, self._security.token
            ):
                self._reject(403, f"invalid or missing {STUDIO_TOKEN_HEADER} header")
            expected_port = self.server.server_address[1]
            origin = self.headers.get("Origin")
            if origin is not None and not _origin_allowed(
                origin, self._security.allowed_hostnames, expected_port
            ):
                self._reject(403, "Origin header is not allowed")
            referer = self.headers.get("Referer")
            if referer is not None and not _origin_allowed(
                referer, self._security.allowed_hostnames, expected_port
            ):
                self._reject(403, "Referer header is not allowed")

        def _read_json(self) -> dict[str, Any]:
            if self.headers.get("Transfer-Encoding"):
                self._reject(400, "chunked request bodies are not supported")
            raw_length = self.headers.get("Content-Length")
            if raw_length is None:
                length = 0
            else:
                try:
                    length = int(raw_length)
                except ValueError:
                    self._reject(400, "invalid Content-Length header")
                if length < 0:
                    self._reject(400, "invalid Content-Length header")
            if length > MAX_REQUEST_BODY_BYTES:
                self._reject(
                    413,
                    f"request body exceeds {MAX_REQUEST_BODY_BYTES} byte limit",
                )
            raw = self.rfile.read(length) if length > 0 else b"{}"
            if length > 0 and len(raw) != length:
                self._reject(400, "incomplete request body")
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as error:
                self._reject(400, f"request body is not valid UTF-8: {error}")
            try:
                payload = json.loads(text)
            except json.JSONDecodeError as error:
                self._reject(400, f"invalid JSON body: {error}")
            if not isinstance(payload, dict):
                self._reject(400, "request body must be a JSON object")
            return payload

        def do_GET(self) -> None:  # noqa: N802
            try:
                self._check_host()
            except _HttpError as exc:
                self._send_json({"error": exc.message}, status=exc.status)
                return
            path = urlsplit(self.path).path
            if path in {"/", "/index.html"}:
                raw = _render_studio_html(self._security.token).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/api/state":
                configs: dict[str, str] = {}
                host_text: str | None = None
                workloads_text: str | None = None
                analysis: dict[str, Any] | None = None
                error: str | None = None
                try:
                    configs, host_text, workloads_text = _read_workspace_files(
                        self._security.workspace
                    )
                    analysis = analyze_workspace_payload(
                        configs=configs,
                        host_text=host_text,
                        workloads_text=workloads_text,
                        baseline_configs=configs,
                        baseline_host_text=host_text,
                        baseline_workloads_text=workloads_text,
                        root=self._security.workspace,
                        include_root=self._security.workspace,
                        env={},
                    )
                except Exception as exc:  # noqa: BLE001
                    error = str(exc) or exc.__class__.__name__
                payload: dict[str, Any] = {
                    "workspace": str(self._security.workspace),
                    "workspace_name": self._security.workspace.name,
                    "configs": configs,
                    "host_text": host_text,
                    "workloads_text": workloads_text,
                    "analysis": analysis,
                    "errors": [error] if error else [],
                }
                if error:
                    payload["error"] = error
                self._send_json(payload, status=200)
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            try:
                self._check_post_security()
                body = self._read_json()
                path = urlsplit(self.path).path
                workspace = self._security.workspace
                if path == "/api/analyze":
                    configs = _validate_config_map(body.get("configs", {}), "configs")
                    host_text = _optional_text(body, "host_text")
                    workloads_text = _optional_text(body, "workloads_text")
                    rr_quantum_us = _optional_int(
                        body,
                        "rr_quantum_us",
                        default=DEFAULT_RR_QUANTUM_US,
                        minimum=1,
                    )
                    aps_window_us = _optional_int(
                        body,
                        "aps_window_us",
                        default=None,
                        minimum=1,
                    )
                    switch_overhead_us = _optional_int(
                        body,
                        "switch_overhead_us",
                        default=0,
                        minimum=0,
                    )
                    baseline_configs, baseline_host, baseline_workloads = (
                        _read_workspace_files(workspace)
                    )
                    analysis = analyze_workspace_payload(
                        configs=configs,
                        host_text=host_text,
                        workloads_text=workloads_text,
                        baseline_configs=baseline_configs,
                        baseline_host_text=baseline_host,
                        baseline_workloads_text=baseline_workloads,
                        root=workspace,
                        include_root=workspace,
                        env={},
                        rr_quantum_us=rr_quantum_us or DEFAULT_RR_QUANTUM_US,
                        aps_window_us=aps_window_us,
                        switch_overhead_us=switch_overhead_us or 0,
                    )
                    self._send_json(analysis)
                    return

                if path == "/api/fix":
                    configs = _validate_config_map(body.get("configs", {}), "configs")
                    host_text = _optional_text(body, "host_text")
                    strategy_value = body.get("strategy", "isolate")
                    if not isinstance(strategy_value, str) or not strategy_value.strip():
                        raise ValueError("strategy must be a non-empty string")
                    preview = preview_workspace_fix(
                        configs=configs,
                        host_text=host_text,
                        strategy=strategy_value,
                        root=workspace,
                        include_root=workspace,
                        env={},
                    )
                    self._send_json(preview)
                    return

                if path == "/api/save":
                    configs = _validate_config_map(body.get("configs", {}), "configs")
                    host_text = _optional_text(body, "host_text")
                    workloads_text = _optional_text(body, "workloads_text")
                    pending: list[tuple[Path, str, str]] = []
                    for raw_name, content in sorted(configs.items()):
                        safe = _safe_filename(raw_name)
                        if not safe.endswith(".qvmconf"):
                            continue
                        target = _resolve_save_target(
                            workspace,
                            safe,
                            allow_new_files=self._security.allow_new_files,
                        )
                        pending.append((target, safe, content))
                    if host_text is not None:
                        target = _resolve_save_target(
                            workspace,
                            "host.json",
                            allow_new_files=self._security.allow_new_files,
                        )
                        pending.append((target, "host.json", host_text))
                    if workloads_text is not None:
                        target = _resolve_save_target(
                            workspace,
                            "workloads.json",
                            allow_new_files=self._security.allow_new_files,
                        )
                        pending.append((target, "workloads.json", workloads_text))
                    saved: list[str] = []
                    for target, name, content in pending:
                        target.write_text(content, encoding="utf-8")
                        saved.append(name)
                    self._send_json({"saved": saved})
                    return

                self.send_error(HTTPStatus.NOT_FOUND)
            except _HttpError as exc:
                self._send_json({"error": exc.message}, status=exc.status)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": str(exc)}, status=400)

    server_cls = _StudioIPv6HTTPServer if _is_ipv6_bind(host) else _StudioHTTPServer
    bind_host = host.strip()
    if bind_host.startswith("[") and bind_host.endswith("]"):
        bind_host = bind_host[1:-1]
    server = server_cls((bind_host, port), StudioHandler)
    server.studio_security = security  # type: ignore[attr-defined]
    server.studio_token = token  # type: ignore[attr-defined]
    return server


def serve_studio(
    workspace: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
    allow_remote: bool = False,
    allow_new_files: bool = False,
) -> int:
    workspace = workspace.resolve()
    server = create_studio_server(
        workspace,
        host=host,
        port=port,
        allow_remote=allow_remote,
        allow_new_files=allow_new_files,
    )
    display_host = host.strip()
    if display_host.startswith("[") and display_host.endswith("]"):
        display_host = display_host[1:-1]
    url_host = f"[{display_host}]" if ":" in display_host else display_host
    url = f"http://{url_host}:{server.server_address[1]}/"
    print(f"QVM Guard Studio running at {url}")
    print(f"Workspace: {workspace}")
    print("Press Ctrl+C to stop.")
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped QVM Guard Studio.")
    finally:
        server.server_close()
    return 0
