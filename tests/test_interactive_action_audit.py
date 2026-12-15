"""Regression tests for the GitHub Action, browser lint mirror, and QNX shell helpers."""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
ACTION_YML = REPO_ROOT / "action.yml"
INTERACTIVE_HTML = REPO_ROOT / "docs" / "interactive.html"
VALIDATE_SCRIPT = REPO_ROOT / "qnx" / "validate-with-qvm.sh"
CHECK_HOST_SCRIPT = REPO_ROOT / "qnx" / "runtime" / "check-host.sh"


def _extract_action_run_script() -> str:
    lines = ACTION_YML.read_text(encoding="utf-8").splitlines()
    start = None
    for index, line in enumerate(lines):
        if line.strip() == "run: |":
            start = index + 1
            break
    if start is None:
        raise AssertionError("action.yml has no composite run step")
    block: list[str] = []
    for line in lines[start:]:
        if line.strip() and not line.startswith("        "):
            break
        block.append(line[8:] if line.startswith("        ") else "")
    return "\n".join(block) + "\n"


def _extract_interactive_core_js() -> str:
    page = INTERACTIVE_HTML.read_text(encoding="utf-8")
    script = page.split("<script>", 1)[1].split("</script>", 1)[0]
    marker = "  // Browser application state + rendering"
    index = script.index(marker)
    return script[:index] + textwrap.dedent(
        """
        globalThis.__qvmTest = {
          parseNumber, parseRange, parseSched, parsePassLoc, parsePassIntr,
          normalizeBdf, parseText, buildModel, lintModel, simulate, _isRr,
          unifiedDiff, buildPatch,
        };
        })();
        """
    )


class ActionYmlTests(unittest.TestCase):
    def _write_fake_package(self, root: Path) -> None:
        package = root / "src" / "qvm_guard"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        (package / "__main__.py").write_text(
            textwrap.dedent(
                """\
                import json
                import os
                import sys
                from pathlib import Path

                args = sys.argv[1:]
                log = os.environ.get("FAKE_QVM_LOG")
                if log:
                    with open(log, "a", encoding="utf-8") as handle:
                        handle.write(json.dumps(args) + "\\n")

                cmd = args[0] if args else ""
                if cmd == "lint":
                    if "--format" in args and "sarif" in args:
                        code = int(os.environ.get("FAKE_QVM_SARIF_EXIT", "0"))
                        if code <= 2:
                            sys.stdout.write('{"version": "2.1.0", "runs": []}\\n')
                        sys.exit(code)
                    sys.exit(int(os.environ.get("FAKE_QVM_LINT_EXIT", "0")))
                if cmd == "report":
                    if os.environ.get("FAKE_QVM_SKIP_HTML") != "1":
                        for index, arg in enumerate(args):
                            if arg == "--html" and index + 1 < len(args):
                                Path(args[index + 1]).write_text(
                                    "<!doctype html><html><body>ok</body></html>\\n",
                                    encoding="utf-8",
                                )
                    sys.exit(int(os.environ.get("FAKE_QVM_REPORT_EXIT", "0")))
                if cmd == "simulate":
                    sys.exit(int(os.environ.get("FAKE_QVM_SIM_EXIT", "0")))
                sys.exit(0)
                """
            ),
            encoding="utf-8",
        )

    def _run_action(self, work: Path, fake_root: Path, extra_env: dict[str, str] | None = None):
        env = os.environ.copy()
        env.update(
            {
                "QVM_ACTION_PATH": str(fake_root),
                "QVM_PATHS": '"dir with space/a.qvmconf" b.qvmconf *.qvmconf',
                "QVM_HOST": "host.json",
                "QVM_ROOT": "root",
                "QVM_WORKLOADS": "workloads.json",
                "QVM_SARIF": "qvm.sarif",
                "QVM_HTML": "qvm.html",
                "QVM_IGNORE": "QVM015",
                "FAKE_QVM_LOG": str(work / "calls.jsonl"),
            }
        )
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["bash", "-c", _extract_action_run_script()],
            cwd=work,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_action_ignore_with_workloads_and_path_quoting(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake = root / "fake"
            self._write_fake_package(fake)
            work = root / "work"
            work.mkdir()
            (work / "dir with space").mkdir()
            (work / "dir with space" / "a.qvmconf").write_text("", encoding="utf-8")
            (work / "b.qvmconf").write_text("", encoding="utf-8")
            (work / "host.json").write_text("{}", encoding="utf-8")
            (work / "workloads.json").write_text("{}", encoding="utf-8")
            (work / "root").mkdir()

            result = self._run_action(work, fake)
            self.assertEqual(result.returncode, 0, result.stderr)
            calls = [
                json.loads(line)
                for line in (work / "calls.jsonl").read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(len(calls), 4, calls)
            expected_paths = ["dir with space/a.qvmconf", "b.qvmconf", "*.qvmconf"]
            for call in calls:
                self.assertEqual(call[1:4], expected_paths, call)

            lint_calls = [c for c in calls if c[0] == "lint"]
            report_calls = [c for c in calls if c[0] == "report"]
            simulate_calls = [c for c in calls if c[0] == "simulate"]
            self.assertEqual(len(lint_calls), 2)
            self.assertEqual(len(report_calls), 1)
            self.assertEqual(len(simulate_calls), 1)

            for call in lint_calls + report_calls:
                self.assertIn("--ignore", call)
                self.assertIn("QVM015", call)
                self.assertIn("--host", call)
                self.assertIn("--root", call)
            self.assertIn("--workloads", report_calls[0])
            self.assertIn("--html", report_calls[0])

            self.assertNotIn("--ignore", simulate_calls[0])
            self.assertIn("--host", simulate_calls[0])
            self.assertIn("--root", simulate_calls[0])
            self.assertIn("--workloads", simulate_calls[0])
            self.assertTrue((work / "qvm.sarif").read_text(encoding="utf-8").startswith("{"))
            self.assertIn("<html>", (work / "qvm.html").read_text(encoding="utf-8"))
            self.assertEqual(list(work.glob(".qvm-guard-*")), [])

    def test_action_fails_when_sarif_or_html_output_cannot_be_written(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake = root / "fake"
            self._write_fake_package(fake)
            work = root / "work"
            work.mkdir()
            (work / "b.qvmconf").write_text("", encoding="utf-8")
            (work / "host.json").write_text("{}", encoding="utf-8")
            (work / "workloads.json").write_text("{}", encoding="utf-8")
            (work / "root").mkdir()
            (work / "outdir").mkdir()

            env = {
                "QVM_PATHS": "b.qvmconf",
                "QVM_HOST": "",
                "QVM_ROOT": "",
                "QVM_WORKLOADS": "",
                "QVM_HTML": "",
            }
            missing_parent = self._run_action(
                work, fake, {**env, "QVM_SARIF": "missing/qvm.sarif"}
            )
            self.assertNotEqual(missing_parent.returncode, 0)
            self.assertIn("Cannot create SARIF output", missing_parent.stderr)

            sarif_dir = self._run_action(work, fake, {**env, "QVM_SARIF": "outdir"})
            self.assertNotEqual(sarif_dir.returncode, 0)
            self.assertIn("SARIF output path is a directory", sarif_dir.stderr)

            html_dir = self._run_action(
                work, fake, {**env, "QVM_SARIF": "", "QVM_HTML": "outdir"}
            )
            self.assertNotEqual(html_dir.returncode, 0)
            self.assertIn("HTML output path is a directory", html_dir.stderr)

            # Report writing nothing must also fail rather than the old silent `|| true`.
            empty_html = self._run_action(
                work,
                fake,
                {**env, "QVM_SARIF": "", "QVM_HTML": "qvm.html", "FAKE_QVM_SKIP_HTML": "1"},
            )
            self.assertNotEqual(empty_html.returncode, 0)
            self.assertIn("Failed to write HTML output", empty_html.stderr)
            self.assertEqual(list(work.glob(".qvm-guard-*")), [])

    def test_action_propagates_lint_exit_code_and_keeps_sarif(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fake = root / "fake"
            self._write_fake_package(fake)
            work = root / "work"
            work.mkdir()
            (work / "b.qvmconf").write_text("", encoding="utf-8")
            result = self._run_action(
                work,
                fake,
                {
                    "QVM_PATHS": "b.qvmconf",
                    "QVM_HOST": "",
                    "QVM_ROOT": "",
                    "QVM_WORKLOADS": "",
                    "QVM_HTML": "",
                    "QVM_IGNORE": "",
                    "FAKE_QVM_LINT_EXIT": "2",
                },
            )
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertTrue((work / "qvm.sarif").exists())


class InteractiveCoreNodeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.node = shutil.which("node")
        if not cls.node:
            raise unittest.SkipTest("node is not available")

    def test_interactive_parser_lint_and_scheduler_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            core = root / "interactive_core.js"
            core.write_text(_extract_interactive_core_js(), encoding="utf-8")
            harness = root / "harness.js"
            harness.write_text(
                textwrap.dedent(
                    f"""\
                    require({json.dumps(str(core))});
                    const assert = require("node:assert/strict");
                    const T = globalThis.__qvmTest;
                    const {{
                      parseNumber, parseRange, parseSched, parsePassLoc, parsePassIntr,
                      normalizeBdf, buildModel, lintModel, simulate, _isRr,
                    }} = T;

                    const throws = (fn, message) => assert.throws(fn, message);
                    throws(() => parseNumber("bogus", 10));
                    throws(() => parseNumber("0x", 16));
                    throws(() => parseNumber("-1", 10));
                    throws(() => parseNumber("9007199254740993", 10));
                    assert.equal(parseNumber("0x10", 16), 16);
                    assert.equal(parseNumber("0d10", 10), 10);
                    assert.equal(parseNumber("1G", 10), 1024 ** 3);
                    assert.equal(parseNumber("fe200000", 16), 0xfe200000);

                    const host = {{
                      name: "h", arch: "x86_64", pcpus: 4,
                      memoryBytes: 4 * 1024 ** 3, reserveBytes: 0,
                      criticality: {{}},
                      clusters: {{ "_cpu-0": [0], "_cpu-1": [1], "_cpu-2": [2], "_cpu-3": [3] }},
                      devices: {{}},
                    }};
                    const rules = (files, h = host) => lintModel(buildModel(files, h)).findings;

                    // H25: invalid length emits QVM027 and cannot poison QVM008.
                    const f1 = {{
                      "a.qvmconf": "system a\\nram 0x100000,bogus\\n",
                      "b.qvmconf": "system b\\nram 0x100000000,8G\\n",
                    }};
                    const r1 = rules(f1);
                    assert.ok(r1.some((f) => f.ruleId === "QVM027"), "QVM027 for bogus ram");
                    assert.ok(r1.some((f) => f.ruleId === "QVM008"), "QVM008 still fires");
                    assert.ok(Number.isFinite(buildModel(f1, host).vms[0].ramBytes));

                    // H25: io: host slice, trailing attrs, PCI normalization and devid conflicts.
                    const lp = parsePassLoc("io:0x3f8,8=io:0x2f8");
                    assert.equal(lp.kind, "io");
                    assert.equal(lp.hostStart, 0x2f8);
                    assert.equal(lp.length, 8);
                    assert.equal(parsePassIntr("57=57,e").hostVector, 57);
                    assert.equal(parsePassLoc("mem:0x10000000,0x1000=0xfe000000,rw").hostStart, 0xfe000000);
                    assert.equal(normalizeBdf("0:1f.0"), normalizeBdf("00:1F.0"));

                    const f2 = {{
                      "a.qvmconf": "system a\\nram 0x100000,1G\\npass\\n loc io:0x3f8,8=io:0x2f8\\n",
                      "b.qvmconf": "system b\\nram 0x100000,1G\\npass\\n loc io:0x3f8,8=io:0x2f8\\n",
                    }};
                    assert.ok(rules(f2).some((f) => f.ruleId === "QVM009" && /I\\/O port/.test(f.message)));
                    const f3 = {{
                      "a.qvmconf": "system a\\nram 0x100000,1G\\npass\\n loc pci:0:1f.0\\n",
                      "b.qvmconf": "system b\\nram 0x100000,1G\\npass\\n loc pci:00:1F.0\\n",
                    }};
                    assert.ok(rules(f3).some((f) => f.ruleId === "QVM009" && /PCI function/.test(f.message)));
                    const f4 = {{
                      "a.qvmconf": "system a\\nram 0x100000,1G\\npass\\n devid 0,0x100\\n",
                      "b.qvmconf": "system b\\nram 0x100000,1G\\npass\\n devid 0,0x100\\n",
                    }};
                    assert.ok(rules(f4).some((f) => f.ruleId === "QVM009" && /Device ID/.test(f.message)));

                    // H7: nested memory overlap and point MMIO locs.
                    const f5 = {{ "a.qvmconf": "system a\\nram 0x1000,0x1000\\nram 0x1100,0x100\\nram 0x1f00,0x200\\n" }};
                    assert.ok(rules(f5).filter((f) => f.ruleId === "QVM007").some((f) => f.message.includes("0x1f00")));
                    const f6 = {{
                      "a.qvmconf": "system a\\nram 0x100000,1G\\nvdev a\\n loc 0x1000,0x100\\nvdev b\\n loc 0x1040\\nvdev c\\n loc 0x1080,0x100\\n",
                    }};
                    assert.ok(rules(f6).filter((f) => f.ruleId === "QVM011").some((f) => f.message.includes("0x1080")));

                    // Scheduler: FIFO not preempted by same-priority RR; overrun oldest-job admission.
                    const wf = {{ id: "f", vm: "f", vcpu: 0, prio: 10, policy: "f", affinity: [0], exec: 10, deadline: 1000, criticality: null, partition: null }};
                    const wr = {{ id: "r", vm: "r", vcpu: 0, prio: 10, policy: "r", affinity: [0], exec: 10, deadline: 1000, criticality: null, partition: null }};
                    const sf = simulate([wf, wr], 1, 20);
                    const fseg = sf.segments[0].find((s) => s.vm === "f" && s.start === 0);
                    assert.ok(fseg && fseg.end === 10, "FIFO must not be timesliced by RR");
                    const wo = {{ id: "o", vm: "o", vcpu: 0, prio: 10, policy: "r", affinity: [0], exec: 4200, deadline: 5000, criticality: null, partition: null }};
                    const so = simulate([wo], 1, 5200);
                    assert.equal(so.tasks[0].missed, 0);
                    assert.equal(_isRr("s"), false);
                    assert.equal(_isRr("f"), false);
                    assert.equal(_isRr("r"), true);
                    assert.equal(_isRr(null), true);

                    // Rules previously missing from the browser mirror: QVM017, QVM022-QVM026.
                    const host1 = {{ ...host, pcpus: 1, clusters: {{}} }};
                    const f7 = {{ "a.qvmconf": "system a\\nram 0x100000,1G\\n", "b.qvmconf": "system b\\nram 0x100000,1G\\n" }};
                    assert.ok(rules(f7, host1).some((f) => f.ruleId === "QVM017"));
                    const f8 = {{ "a.qvmconf": "system a\\nram 0x100000,1G\\ncpu\\n sched 10\\n sched 20\\n" }};
                    assert.ok(rules(f8).some((f) => f.ruleId === "QVM022"));
                    const f9 = {{ "a.qvmconf": "system a\\nram 0x100000,1G\\nvdev ser8250\\n intr ioapic:4\\n name console\\nvdev ioapic\\n loc 0xf8000000\\n intr apic\\n name ioapic\\n" }};
                    assert.ok(rules(f9).some((f) => f.ruleId === "QVM023"));
                    const f10 = {{ "a.qvmconf": "system a\\nram 0x100000,1G\\nvdev ioapic\\n loc 0xf8000000\\n intr apic\\n" }};
                    assert.ok(rules(f10, {{ ...host, arch: "aarch64" }}).some((f) => f.ruleId === "QVM024"));
                    const f11 = {{ "a.qvmconf": "system a\\nram 0x100000,1G\\nvdev gic\\n" }};
                    assert.ok(rules(f11).some((f) => f.ruleId === "QVM025"));
                    const f12 = {{ "a.qvmconf": "system a\\nram 0x100000,1G\\ncmdline run $env{{SECRET}}\\n" }};
                    assert.ok(rules(f12).some((f) => f.ruleId === "QVM026"));

                    // H6/QVM004: known starvation remains critical when another vCPU lacks sched.
                    const hCrit = {{ ...host, criticality: {{ safe: "safety" }} }};
                    const f13 = {{
                      "a.qvmconf": "system safe\\nram 0x100000,1G\\ncpu cluster _cpu-0 sched 10\\n",
                      "b.qvmconf": "system best\\nram 0x100000,1G\\ncpu cluster _cpu-0 sched 20\\ncpu cluster _cpu-0\\n",
                    }};
                    const q4 = rules(f13, hCrit).find((f) => f.ruleId === "QVM004");
                    assert.equal(q4 && q4.severity, "critical");

                    // Sched parser rejects invalid suffixes and supports separated policy tokens.
                    assert.deepEqual(parseSched(["10", "f"]), {{ priority: 10, policy: "f", raw: "10 f" }});
                    assert.equal(parseSched(["10z"]).priority, null);
                    assert.equal(parseSched(["0d10"]).priority, 10);

                    // QVM029 pass loc message must not double the mem: prefix; QVM028 ignores all-RO sharing.
                    const f14 = {{ "a.qvmconf": "system a\\nram 0x100000,1G\\npass\\n loc mem:0x100000,0x1000\\n" }};
                    const q29 = rules(f14).filter((f) => f.ruleId === "QVM029");
                    assert.ok(q29.length > 0);
                    assert.ok(q29.every((f) => !f.message.includes("mem:mem:")), q29.map((f) => f.message).join("; "));
                    const f15 = {{
                      "a.qvmconf": "system a\\nram 0x100000,1G\\nvdev virtio-blk\\n hostdev </dev/hd\\n name d1\\n",
                      "b.qvmconf": "system b\\nram 0x100000,1G\\nvdev virtio-blk\\n hostdev </dev/hd\\n name d2\\n",
                    }};
                    assert.ok(!rules(f15).some((f) => f.ruleId === "QVM028"));
                    const f16 = {{
                      "a.qvmconf": "system a\\nram 0x100000,1G\\nvdev virtio-blk\\n hostdev </dev/hd\\n name d1\\n",
                      "b.qvmconf": "system b\\nram 0x100000,1G\\nvdev virtio-blk\\n hostdev /dev/hd\\n name d2\\n",
                    }};
                    assert.ok(rules(f16).some((f) => f.ruleId === "QVM028"));

                    console.log("OK");
                    """
                ),
                encoding="utf-8",
            )
            result = subprocess.run(
                [self.node, str(harness)],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertIn("OK", result.stdout)

    def test_browser_notes_match_rule_coverage(self) -> None:
        page = INTERACTIVE_HTML.read_text(encoding="utf-8")
        self.assertIn("Mirrors 30 of 31 rules", page)
        self.assertIn("QVM013", page)
        self.assertIn("30 of the 31 QVM Guard rules", page)


class InteractiveBrowserSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.chromium = shutil.which("chromium") or shutil.which("chromium-browser") or shutil.which("google-chrome")

    def test_ui_controls_colon_vm_ids_inline_sched_and_ro_topology(self) -> None:
        if not self.chromium:
            self.skipTest("chromium/chrome is not available")
        page = INTERACTIVE_HTML.read_text(encoding="utf-8")
        injected = r"""
<pre id="audit-result"></pre>
<script>
(function () {
  const out = {};
  try {
    const q = window.__qvmGuard;
    q.setFiles({
      "colon.qvmconf": "system vm:colon\nram 0x100000,1G\nload /vm/images/x.ifs\ncpu cluster _cpu-0 sched 10 f\nvdev ioapic\n loc 0xf8000000\n intr apic\n name aio\n"
    });
    const controls = document.getElementById("controls");
    const control = [...controls.querySelectorAll(".control")].find(
      (c) => c.querySelector("b").textContent.includes("vm:colon/vCPU0")
    );
    out.colonControl = Boolean(control);
    control.querySelector('[data-prio][data-delta="1"]').click();
    out.afterPrio = q.getState().files["colon.qvmconf"];

    q.setFiles({
      "block.qvmconf": "system block\nram 0x100000,1G\nload /vm/images/x.ifs\ncpu\n    runmask 0\n    sched 10\n    partition p1\nvdev ioapic\n loc 0xf8000000\n intr apic\n name aio\n"
    });
    const sel = document.querySelector('[data-affinity]');
    sel.value = "cluster:_cpu-1";
    sel.dispatchEvent(new Event("change"));
    out.afterAffinity = q.getState().files["block.qvmconf"];

    q.setFiles({
      "block2.qvmconf": "system block2\nram 0x100000,1G\nload /vm/images/x.ifs\ncpu\n    cluster _cpu-0 # keep\n    sched 10\nvdev ioapic\n loc 0xf8000000\n intr apic\n name aio\n"
    });
    const sel2 = document.querySelector('[data-affinity]');
    sel2.value = "cluster:_cpu-1";
    sel2.dispatchEvent(new Event("change"));
    out.afterCluster = q.getState().files["block2.qvmconf"];

    q.setFiles({
      "ro1.qvmconf": "system ro1\nram 0x100000,1G\ncpu cluster _cpu-0 sched 10\nvdev virtio-blk\n hostdev </dev/hd1t178\n name d1\n",
      "ro2.qvmconf": "system ro2\nram 0x100000,1G\ncpu cluster _cpu-1 sched 10\nvdev virtio-blk\n hostdev </dev/hd1t178\n name d2\n"
    });
    const topo = document.getElementById("topo-graph").innerHTML;
    out.roTopo = {
      hasConflict: topo.includes("CONFLICT"),
      hasDisk: topo.includes("disk/file"),
      findings: q.getState().lint.findings.map((f) => f.ruleId),
    };
  } catch (e) {
    out.error = String((e && e.stack) || e);
  }
  document.getElementById("audit-result").textContent = JSON.stringify(out);
})();
</script>
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            xdg_config = root / "xdg-config"
            xdg_cache = root / "xdg-cache"
            for directory in (home, xdg_config, xdg_cache):
                directory.mkdir(parents=True, exist_ok=True)
            harness = root / "interactive_smoke.html"
            harness.write_text(page.replace("</body>", injected + "\n</body>"), encoding="utf-8")
            env = {
                **os.environ,
                "HOME": str(home),
                "XDG_CONFIG_HOME": str(xdg_config),
                "XDG_CACHE_HOME": str(xdg_cache),
            }
            result = subprocess.run(
                [
                    self.chromium,
                    "--headless=new",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-crash-reporter",
                    f"--user-data-dir={root / 'profile'}",
                    "--disable-background-networking",
                    "--disable-dev-shm-usage",
                    "--virtual-time-budget=500",
                    "--dump-dom",
                    harness.as_uri(),
                ],
                capture_output=True,
                text=True,
                timeout=45,
                env=env,
            )
            match = re.search(r'<pre id="audit-result">(.*?)</pre>', result.stdout, re.S)
            self.assertIsNotNone(match, result.stderr[-2000:])
            payload = json.loads(html.unescape(match.group(1)))
            self.assertNotIn("error", payload)
            self.assertTrue(payload["colonControl"])
            self.assertIn("sched 11f", payload["afterPrio"])
            self.assertNotIn("sched 11f f", payload["afterPrio"])
            self.assertNotRegex(payload["afterAffinity"], r"(?m)^\s*runmask\s*$")
            self.assertIn("cluster _cpu-1", payload["afterAffinity"])
            self.assertNotIn("runmask 0", payload["afterAffinity"])
            self.assertIn("cluster _cpu-1  # keep", payload["afterCluster"])
            self.assertEqual(payload["afterCluster"].count("cluster "), 1)
            self.assertFalse(payload["roTopo"]["hasConflict"])
            self.assertTrue(payload["roTopo"]["hasDisk"])
            self.assertNotIn("QVM028", payload["roTopo"]["findings"])


class QnxScriptTests(unittest.TestCase):
    def test_validate_script_read_only_config_cleanup_and_relative_include(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bindir = root / "bin"
            bindir.mkdir()
            fake_qvm = bindir / "qvm"
            fake_qvm.write_text(
                textwrap.dedent(
                    """\
                    #!/bin/sh
                    printf '%s\\n' "$@" >> "$FAKE_QVM_LOG"
                    if [ "$1" = "@" ] && [ -f "$2" ]; then
                        cp "$2" "$FAKE_QVM_CAPTURE"
                        if [ "${FAKE_QVM_EXPECT_INCLUDE:-0}" = "1" ]; then
                            [ -f "$(dirname "$2")/common.qvmconf" ] || exit 8
                        fi
                    fi
                    exit "${FAKE_QVM_EXIT:-0}"
                    """
                ),
                encoding="utf-8",
            )
            fake_qvm.chmod(0o755)
            config_dir = root / "cfg"
            config_dir.mkdir()
            config = config_dir / "safety.qvmconf"
            config.write_text("system safety\n@include common.qvmconf\n", encoding="utf-8")
            (config_dir / "common.qvmconf").write_text("ram 0x100000,1G\n", encoding="utf-8")
            config.chmod(0o444)

            log = root / "qvm.log"
            capture = root / "captured.qvmconf"
            env = os.environ.copy()
            env.update(
                {
                    "PATH": f"{bindir}{os.pathsep}{env['PATH']}",
                    "QVM_GUARD_SKIP_CHECK": "1",
                    "FAKE_QVM_LOG": str(log),
                    "FAKE_QVM_CAPTURE": str(capture),
                    "FAKE_QVM_EXPECT_INCLUDE": "1",
                }
            )
            result = subprocess.run(
                ["sh", str(VALIDATE_SCRIPT), str(config)],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("PASS:", result.stdout)
            self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o444)
            self.assertIn("@include common.qvmconf", config.read_text(encoding="utf-8"))
            logged = log.read_text(encoding="utf-8").splitlines()
            self.assertEqual(logged[0], "@")
            staged = Path(logged[1])
            self.assertEqual(staged.parent, config_dir)
            self.assertFalse(staged.exists(), "temporary dryrun copy was not removed")
            self.assertTrue(capture.read_text(encoding="utf-8").endswith("\ndryrun\n"))
            self.assertEqual(sorted(p.name for p in config_dir.iterdir()), ["common.qvmconf", "safety.qvmconf"])

            # Failure path also cleans up its temporary file and propagates qvm's exit code.
            env["FAKE_QVM_EXIT"] = "3"
            result = subprocess.run(
                ["sh", str(VALIDATE_SCRIPT), str(config)],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 3)
            self.assertIn("FAIL: qvm exited 3", result.stderr)
            staged = Path(log.read_text(encoding="utf-8").splitlines()[-1])
            self.assertFalse(staged.exists())
            self.assertEqual(sorted(p.name for p in config_dir.iterdir()), ["common.qvmconf", "safety.qvmconf"])

    def test_shell_scripts_syntax_and_check_host_grep_word_boundary(self) -> None:
        for script in (VALIDATE_SCRIPT, CHECK_HOST_SCRIPT):
            check = subprocess.run(["sh", "-n", str(script)], capture_output=True, text=True)
            self.assertEqual(check.returncode, 0, check.stderr)
        text = CHECK_HOST_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("grep -m1 -qwE 'vmx|svm' /proc/cpuinfo", text)
        self.assertIn("grep -m1 -owE 'vmx|svm' /proc/cpuinfo", text)
        validate_text = VALIDATE_SCRIPT.read_text(encoding="utf-8")
        self.assertIn("mktemp", validate_text)
        self.assertIn("trap cleanup", validate_text)
        self.assertIn("cat \"$config\"", validate_text)
        self.assertNotIn(">> \"$tmp\"", validate_text)

    def test_test_p1_unittest_main_after_all_test_classes(self) -> None:
        text = (REPO_ROOT / "tests" / "test_p1.py").read_text(encoding="utf-8")
        self.assertGreater(
            text.rindex('if __name__ == "__main__":'),
            text.index("class InteractiveAndCodelabTests"),
        )


class WorkflowHardeningTests(unittest.TestCase):
    def test_workflow_permissions_and_pinned_actions(self) -> None:
        for name in ("test.yml", "qnx-hypervisor-kvm.yml"):
            text = (REPO_ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
            self.assertIn("permissions:", text, name)
            self.assertIn("contents: read", text, name)
            uses = re.findall(r"uses:\s+([^#\s]+)", text)
            for ref in uses:
                if ref.startswith("./"):
                    continue
                self.assertRegex(ref, r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$", f"{name}: {ref}")

        qnx = (REPO_ROOT / ".github" / "workflows" / "qnx-hypervisor-kvm.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("QNX_HOST_IMAGE_SHA256", qnx)
        self.assertIn("sha256sum", qnx)
        self.assertIn('if [ -f qnx-host.out ]', qnx)
        self.assertIn("if-no-files-found: warn", qnx)


if __name__ == "__main__":
    unittest.main()
