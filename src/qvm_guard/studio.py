from __future__ import annotations

import difflib
import json
import tempfile
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__
from .explain import RULE_DOCS
from .fixer import write_fixed
from .host import Host, load_host
from .model import build_system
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


def _read_workspace_files(workspace: Path) -> tuple[dict[str, str], str | None, str | None]:
    configs: dict[str, str] = {}
    for path in sorted(workspace.glob("*.qvmconf")):
        configs[path.name] = path.read_text(encoding="utf-8", errors="replace")
    host_path = workspace / "host.json"
    host_text = host_path.read_text(encoding="utf-8", errors="replace") if host_path.is_file() else None
    workloads_path = workspace / "workloads.json"
    workloads_text = (
        workloads_path.read_text(encoding="utf-8", errors="replace")
        if workloads_path.is_file()
        else None
    )
    return configs, host_text, workloads_text


def _safe_filename(name: str) -> str:
    cleaned = Path(name).name
    if not cleaned or cleaned in {".", ".."} or "/" in name or "\\" in name:
        raise ValueError(f"invalid filename: {name!r}")
    return cleaned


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
    root: Path | None = None,
    rr_quantum_us: int = DEFAULT_RR_QUANTUM_US,
    aps_window_us: int | None = None,
    switch_overhead_us: int = 0,
) -> dict[str, Any]:
    """Run the real Python QVM Guard engine on in-memory studio files."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        qvm_paths: list[Path] = []
        for raw_name, content in sorted(configs.items()):
            safe = _safe_filename(raw_name)
            if not safe.endswith(".qvmconf"):
                continue
            target = tmp_dir / safe
            target.write_text(content, encoding="utf-8")
            qvm_paths.append(target)

        if not qvm_paths:
            raise ValueError("workspace contains no .qvmconf files")

        host_obj: Host
        if host_text and host_text.strip():
            host_file = tmp_dir / "host.json"
            host_file.write_text(host_text, encoding="utf-8")
            host_obj = load_host(host_file)
        else:
            host_obj = load_host(None)

        system = build_system(qvm_paths, host_obj, root=root)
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
        diff_text = _unified_diff_map(baseline_configs or configs, configs)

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
) -> dict[str, Any]:
    """Run the real Python fixer in dry-run mode and return patched files + diff."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        qvm_paths: list[Path] = []
        for raw_name, content in sorted(configs.items()):
            safe = _safe_filename(raw_name)
            if not safe.endswith(".qvmconf"):
                continue
            target = tmp_dir / safe
            target.write_text(content, encoding="utf-8")
            qvm_paths.append(target)

        if not qvm_paths:
            raise ValueError("workspace contains no .qvmconf files")

        if host_text and host_text.strip():
            host_file = tmp_dir / "host.json"
            host_file.write_text(host_text, encoding="utf-8")
            host_obj = load_host(host_file)
        else:
            host_obj = load_host(None)

        system = build_system(qvm_paths, host_obj, root=root)
        result = write_fixed(system, None, strategy=strategy, dry_run=True)
        merged = dict(configs)
        merged.update(result.patched_files)
        return {
            "strategy": strategy,
            "applied": result.applied,
            "diff": result.diff_text,
            "configs": merged,
            "remaining_summary": summarize(result.remaining),
        }


_STUDIO_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>QVM Guard Studio — Local QNX Hypervisor Workbench</title>
<style>
:root {
  --bg:#0d1117; --panel:#161b22; --panel2:#1c2330; --border:#30363d;
  --text:#c9d1d9; --muted:#8b949e; --critical:#f85149; --error:#ff7b72;
  --warning:#d29922; --info:#58a6ff; --ok:#3fb950;
}
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--text);
  font:13.5px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif; }
.topbar { display:flex; justify-content:space-between; align-items:center; gap:16px;
  padding:14px 22px; background:var(--panel); border-bottom:1px solid var(--border); position:sticky; top:0; z-index:10; }
.brand { display:flex; align-items:center; gap:12px; }
.brand h1 { margin:0; font-size:19px; letter-spacing:-.02em; }
.brand h1 span { color:var(--info); }
.pill { padding:2px 9px; border-radius:999px; font-size:11px; font-weight:700;
  background:rgba(88,166,255,.14); color:var(--info); border:1px solid rgba(88,166,255,.35); }
.actions { display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
button, select, input { font:inherit; color:var(--text); background:var(--panel2);
  border:1px solid var(--border); border-radius:7px; padding:5px 10px; }
button { cursor:pointer; font-weight:600; }
button:hover { border-color:var(--info); }
button.primary { background:rgba(88,166,255,.18); border-color:rgba(88,166,255,.55); color:#e6edf3; }
button.ok { background:rgba(63,185,80,.16); border-color:rgba(63,185,80,.5); color:var(--ok); }
.shell { display:grid; grid-template-columns:365px minmax(0,1fr); min-height:calc(100vh - 58px); }
@media (max-width:1080px) { .shell { grid-template-columns:1fr; } }
.sidebar { border-right:1px solid var(--border); padding:14px; display:flex; flex-direction:column; gap:10px; background:#11161f; height:calc(100vh - 58px); position:sticky; top:58px; }
.main { padding:16px 20px 36px; overflow-x:hidden; }
.file-tabs { display:flex; flex-wrap:wrap; gap:6px; }
.file-tab { font-size:12px; padding:4px 9px; border-radius:6px; background:var(--panel2); border:1px solid var(--border); cursor:pointer; }
.file-tab.active { border-color:var(--info); background:rgba(88,166,255,.16); color:#e6edf3; }
textarea.editor { width:100%; flex:1; min-height:220px; background:#0b0f14; color:#e6edf3;
  border:1px solid var(--border); border-radius:8px; padding:10px; resize:none;
  font:11.5px/1.5 ui-monospace,SFMono-Regular,Menlo,monospace; tab-size:4; }
.sim-controls { display:grid; grid-template-columns:repeat(3,1fr); gap:8px; background:var(--panel); border:1px solid var(--border); border-radius:9px; padding:10px; }
.sim-controls label { display:flex; flex-direction:column; gap:3px; font-size:11px; color:var(--muted); }
.sim-controls input { width:100%; padding:4px 6px; font-size:12px; }
.view-tabs { display:flex; flex-wrap:wrap; gap:8px; margin:14px 0 12px; border-bottom:1px solid var(--border); padding-bottom:10px; }
.view-tab.active { border-color:var(--info); background:rgba(88,166,255,.16); color:#e6edf3; }
.pane { display:none; }
.pane.active { display:block; }
.verdict { border-radius:10px; padding:12px 14px; margin:0 0 14px; border:1px solid var(--border); }
.verdict.bad { border-color:rgba(248,81,73,.5); background:rgba(248,81,73,.09); }
.verdict.warn { border-color:rgba(210,153,34,.45); background:rgba(210,153,34,.08); }
.verdict.good { border-color:rgba(63,185,80,.45); background:rgba(63,185,80,.08); }
.verdict-row { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:4px; color:#e6edf3; }
.muted { color:var(--muted); }
.small { font-size:12px; }
.mono { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; }
.badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; white-space:nowrap; }
.badge.critical { background:rgba(248,81,73,.16); color:var(--critical); border:1px solid rgba(248,81,73,.35); }
.badge.error { background:rgba(255,123,114,.14); color:var(--error); border:1px solid rgba(255,123,114,.35); }
.badge.warning { background:rgba(210,153,34,.14); color:var(--warning); border:1px solid rgba(210,153,34,.35); }
.badge.info { background:rgba(88,166,255,.14); color:var(--info); border:1px solid rgba(88,166,255,.35); }
.badge.ok { background:rgba(63,185,80,.14); color:var(--ok); border:1px solid rgba(63,185,80,.35); }
.badge.muted { background:rgba(139,148,158,.12); color:var(--muted); border:1px solid rgba(139,148,158,.3); }
.findings-list { display:flex; flex-direction:column; gap:8px; }
.finding-card { background:var(--panel); border:1px solid var(--border); border-radius:9px; padding:10px 12px; }
.finding-head { display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
.rule-btn { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; color:var(--info);
  background:rgba(88,166,255,.1); border:1px solid rgba(88,166,255,.3); border-radius:6px; padding:1px 7px; cursor:pointer; }
.explain-box { margin-top:8px; padding:10px; border-radius:8px; background:#0b0f14; border:1px solid var(--border); font-size:12px; display:none; }
.explain-box.open { display:block; }
.explain-box pre { margin:6px 0; padding:7px 9px; background:var(--panel2); border-radius:6px; overflow-x:auto; font-size:11.5px; }
.sim-cards { display:grid; grid-template-columns:repeat(3,1fr); gap:10px; margin-bottom:10px; }
.sim-card { background:var(--panel); border:1px solid var(--border); border-radius:9px; padding:10px 12px; }
.sim-card .num { font-size:22px; font-weight:700; line-height:1.1; }
.sim-card .label { color:var(--muted); font-size:10px; text-transform:uppercase; letter-spacing:.08em; }
.sim-card.bad .num { color:var(--critical); }
.sim-card.good .num { color:var(--ok); }
.meta-pills { display:flex; flex-wrap:wrap; gap:8px; margin:0 0 10px; }
.callout { border-radius:9px; padding:10px 12px; margin:8px 0 12px; border:1px solid var(--border); }
.callout.bad { border-color:rgba(248,81,73,.45); background:rgba(248,81,73,.08); }
.callout.good { border-color:rgba(63,185,80,.4); background:rgba(63,185,80,.07); }
.gantt { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:10px 12px; }
.gantt-axis { display:flex; justify-content:space-between; color:var(--muted); font-size:11px; margin:0 0 6px 124px; font-family:ui-monospace,monospace; }
.gantt-row { display:flex; align-items:center; gap:10px; margin:8px 0; }
.gantt-label { width:114px; flex:none; font-size:12px; color:var(--muted); white-space:nowrap; }
.gantt-label .badge { margin-left:4px; }
.gantt-track { flex:1; min-width:0; }
.gantt-track svg { display:block; width:100%; height:28px; }
.legend { display:flex; flex-wrap:wrap; gap:14px; margin:8px 0 12px; color:var(--muted); font-size:12px; }
.legend span { display:inline-flex; align-items:center; gap:6px; }
.dot { display:inline-block; width:8px; height:8px; border-radius:50%; }
table { width:100%; border-collapse:collapse; background:var(--panel); border:1px solid var(--border); border-radius:9px; overflow:hidden; }
table.sim-table th, table.sim-table td { white-space:nowrap; padding:6px 6px; font-size:11px; }
th,td { text-align:left; padding:7px 9px; border-bottom:1px solid var(--border); font-size:12px; }
th { background:var(--panel2); color:var(--muted); font-size:10px; text-transform:uppercase; letter-spacing:.08em; }
tr:last-child td { border-bottom:none; }
.miss-row td { background:rgba(248,81,73,.08); }
.miss-row td:first-child { border-left:2px solid var(--critical); }
.slack-bad { color:var(--critical); font-weight:700; white-space:nowrap; }
.slack-ok { color:var(--ok); font-weight:600; white-space:nowrap; }
.topo-graph, .mem-map-card { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:12px; overflow-x:auto; margin-bottom:12px; }
.topo-graph svg { display:block; width:100%; height:auto; min-width:640px; }
.mem-map-head { display:flex; justify-content:space-between; align-items:center; margin-bottom:6px; }
.mem-map-svg { display:block; width:100%; height:68px; min-width:600px; }
.cpu-grid { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:10px; margin-top:12px; }
.cpu-column { background:var(--panel); border:1px solid var(--border); border-radius:9px; padding:9px; }
.cpu-column.conflict { border-color:rgba(248,81,73,.65); }
.cpu-column.warning { border-color:rgba(210,153,34,.65); }
.cpu-head { display:flex; justify-content:space-between; font-size:12px; color:var(--muted); margin-bottom:6px; }
.chip { background:var(--panel2); border-left:3px solid var(--info); border-radius:6px; padding:5px 7px; margin:5px 0; font-size:11px; }
.chip-vm { font-weight:650; }
.chip-detail { color:var(--muted); font-size:10px; }
.empty-chip { border-left-color:var(--border); color:var(--muted); font-size:11px; }
.chip-row { display:flex; flex-wrap:wrap; gap:8px; }
.floating { margin-top:10px; }
.diff-box { background:#0b0f14; border:1px solid var(--border); border-radius:9px; padding:12px; font:12px/1.55 ui-monospace,monospace; white-space:pre-wrap; overflow:auto; max-height:460px; }
.diff-box .minus { color:#ff7b72; }
.diff-box .plus { color:#3fb950; }
.diff-box .hunk { color:var(--info); }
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
      <label>APS window (µs)<input id="inp-aps" type="number" value="1000" min="1"></label>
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
  let state = { configs: {}, host_text: "", workloads_text: "", baseline: {}, activeFile: "", rules: {} };
  let timer = null;

  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;" }[c]));
  const setStatus = (msg) => { document.getElementById("status-msg").textContent = msg; };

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
      const res = await fetch("/api/analyze", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          configs: state.configs,
          host_text: state.host_text,
          workloads_text: state.workloads_text,
          rr_quantum_us: Number(document.getElementById("inp-rr").value) || 4000,
          aps_window_us: Number(document.getElementById("inp-aps").value) || 1000,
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
    state.configs = data.configs;
    state.host_text = data.host_text;
    state.workloads_text = data.workloads_text;
    document.getElementById("ws-label").textContent = data.workspace_name || data.workspace;
    document.getElementById("ws-label").title = data.workspace;
    renderTabs();
    renderAnalysis(data.analysis);
    setStatus("Loaded");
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
      headers: { "Content-Type": "application/json" },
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
      headers: { "Content-Type": "application/json" },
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


def serve_studio(
    workspace: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    open_browser: bool = True,
) -> int:
    workspace = workspace.resolve()
    if not workspace.is_dir():
        raise FileNotFoundError(f"studio requires a directory: {workspace}")

    class StudioHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:  # noqa: A002
            return

        def _send_json(self, payload: dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            if self.path in {"/", "/index.html"}:
                raw = _STUDIO_HTML.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
                return

            if self.path == "/api/state":
                try:
                    configs, host_text, workloads_text = _read_workspace_files(workspace)
                    analysis = analyze_workspace_payload(
                        configs=configs,
                        host_text=host_text,
                        workloads_text=workloads_text,
                        baseline_configs=configs,
                        root=workspace,
                    )
                    self._send_json(
                        {
                            "workspace": str(workspace),
                            "workspace_name": workspace.name,
                            "configs": configs,
                            "host_text": host_text,
                            "workloads_text": workloads_text,
                            "analysis": analysis,
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    self._send_json({"error": str(exc)}, status=400)
                return

            self.send_error(HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            try:
                body = self._read_json()
                baseline_configs, _, _ = _read_workspace_files(workspace)
                if self.path == "/api/analyze":
                    analysis = analyze_workspace_payload(
                        configs=body.get("configs", {}),
                        host_text=body.get("host_text"),
                        workloads_text=body.get("workloads_text"),
                        baseline_configs=baseline_configs,
                        root=workspace,
                        rr_quantum_us=int(body.get("rr_quantum_us", DEFAULT_RR_QUANTUM_US)),
                        aps_window_us=int(body["aps_window_us"]) if body.get("aps_window_us") else None,
                        switch_overhead_us=int(body.get("switch_overhead_us", 0)),
                    )
                    self._send_json(analysis)
                    return

                if self.path == "/api/fix":
                    preview = preview_workspace_fix(
                        configs=body.get("configs", {}),
                        host_text=body.get("host_text"),
                        strategy=str(body.get("strategy", "isolate")),
                        root=workspace,
                    )
                    self._send_json(preview)
                    return

                if self.path == "/api/save":
                    saved: list[str] = []
                    for raw_name, content in (body.get("configs") or {}).items():
                        safe = _safe_filename(raw_name)
                        if not safe.endswith(".qvmconf"):
                            continue
                        (workspace / safe).write_text(str(content), encoding="utf-8")
                        saved.append(safe)
                    if body.get("host_text") is not None:
                        (workspace / "host.json").write_text(str(body["host_text"]), encoding="utf-8")
                        saved.append("host.json")
                    if body.get("workloads_text") is not None:
                        (workspace / "workloads.json").write_text(
                            str(body["workloads_text"]), encoding="utf-8"
                        )
                        saved.append("workloads.json")
                    self._send_json({"saved": saved})
                    return

                self.send_error(HTTPStatus.NOT_FOUND)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": str(exc)}, status=400)

    server = ThreadingHTTPServer((host, port), StudioHandler)
    url = f"http://{host}:{server.server_address[1]}/"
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
