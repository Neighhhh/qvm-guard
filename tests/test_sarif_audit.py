from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import Host  # noqa: E402
from qvm_guard.model import HypervisorSystem  # noqa: E402
from qvm_guard.rules import Finding, SuppressedFinding  # noqa: E402
from qvm_guard.sarif import RULE_TITLES, render_sarif  # noqa: E402


def _system() -> HypervisorSystem:
    host = Host(name="sarif-host", pcpus=4, memory_bytes=8 * 1024**3, arch="x86_64")
    return HypervisorSystem(host=host, vms=[], parsed_files=[])


def _walk_uris(value: object) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key == "uri" and isinstance(child, str):
                found.append(child)
            found.extend(_walk_uris(child))
    elif isinstance(value, list):
        for child in value:
            found.extend(_walk_uris(child))
    return found


class SarifAuditTests(unittest.TestCase):
    def test_sarif_210_system_level_unknown_rule_lines_and_encoding(self) -> None:
        payload = json.loads(render_sarif(_system(), []))
        self.assertEqual(payload["version"], "2.1.0")
        self.assertIn("sarif-2.1.0", payload["$schema"])
        rules = payload["runs"][0]["tool"]["driver"]["rules"]
        self.assertEqual({rule["id"] for rule in rules}, set(RULE_TITLES))
        self.assertEqual(len(rules), 31)

        original_cwd = Path.cwd()
        with tempfile.TemporaryDirectory() as cwd_tmp, tempfile.TemporaryDirectory() as out_tmp:
            cwd_path = Path(cwd_tmp)
            outside_path = Path(out_tmp) / "other host.qvmconf"
            source_file = cwd_path / "my #1 vm.qvmconf"
            source_file.write_text(
                "system vm\nram 0,1G\ncpu cluster _cpu-0 sched 10\n",
                encoding="utf-8",
            )
            os.chdir(cwd_path)
            try:
                findings = [
                    Finding(
                        "QVM008",
                        "error",
                        "Guest RAM totals 8.0 GiB, but the host budget is 4.0 GiB.",
                        file=None,
                        line=None,
                    ),
                    Finding(
                        "QVM004",
                        "critical",
                        "shared pCPU",
                        file="my #1 vm.qvmconf",
                        line=3,
                        vm="vm",
                    ),
                    Finding(
                        "QVM999",
                        "warning",
                        "custom rule",
                        file=str(outside_path),
                        line=-7,
                    ),
                ]
                suppressed = [
                    SuppressedFinding(
                        finding=Finding(
                            "QVM029",
                            "error",
                            "overlap",
                            file="my #1 vm.qvmconf",
                            line=2,
                        ),
                        reason="legacy-map",
                        source="inline /tmp/my #1 vm.qvmconf:1",
                    ),
                    SuppressedFinding(
                        finding=Finding(
                            "QVM028",
                            "warning",
                            "shared file",
                            file="my #1 vm.qvmconf",
                            line=2,
                        ),
                        reason="ignored by --ignore",
                        source="--ignore",
                    ),
                ]
                payload = json.loads(render_sarif(_system(), findings, suppressed))
            finally:
                os.chdir(original_cwd)

        results = payload["runs"][0]["results"]
        self.assertEqual(len(results), 5)
        self.assertTrue(all(uri != "" for uri in _walk_uris(payload)))

        by_id: dict[str, list[dict]] = {}
        for result in results:
            by_id.setdefault(result["ruleId"], []).append(result)
            self.assertIn(result["level"], {"error", "warning", "note"})
            self.assertTrue(result["message"]["text"])
            self.assertTrue(result["locations"])

        system_result = by_id["QVM008"][0]
        location = system_result["locations"][0]
        physical = location.get("physicalLocation", {})
        self.assertNotIn("artifactLocation", physical)
        self.assertIn("address", physical)
        self.assertEqual(location["logicalLocations"][0]["name"], "system")
        self.assertIn("ruleIndex", system_result)

        relative_result = by_id["QVM004"][0]
        relative_location = relative_result["locations"][0]
        uri = relative_location["physicalLocation"]["artifactLocation"]["uri"]
        self.assertEqual(uri, "my%20%231%20vm.qvmconf")
        self.assertEqual(
            relative_location["physicalLocation"]["region"]["startLine"], 3
        )
        self.assertEqual(
            relative_location["physicalLocation"]["region"]["snippet"]["text"],
            "cpu cluster _cpu-0 sched 10",
        )

        unknown_result = by_id["QVM999"][0]
        self.assertNotIn("ruleIndex", unknown_result)
        unknown_uri = unknown_result["locations"][0]["physicalLocation"][
            "artifactLocation"
        ]["uri"]
        self.assertTrue(unknown_uri.startswith("file://"))
        self.assertNotIn(" ", unknown_uri)
        self.assertIn("%20", unknown_uri)
        self.assertGreaterEqual(
            unknown_result["locations"][0]["physicalLocation"]["region"]["startLine"],
            1,
        )

        inline_result = by_id["QVM029"][0]
        self.assertEqual(inline_result["suppressions"][0]["kind"], "inSource")
        self.assertTrue(inline_result["properties"]["suppressed"])
        ignore_result = by_id["QVM028"][0]
        self.assertEqual(ignore_result["suppressions"][0]["kind"], "external")

        # Every rule result has an index that points at the matching rule id.
        rule_ids = [rule["id"] for rule in payload["runs"][0]["tool"]["driver"]["rules"]]
        for result in results:
            if "ruleIndex" in result:
                self.assertEqual(rule_ids[result["ruleIndex"]], result["ruleId"])

    def test_sarif_regions_are_valid_for_negative_and_missing_lines(self) -> None:
        findings = [
            Finding("QVM004", "critical", "msg", file="vm.qvmconf", line=-5),
            Finding("QVM004", "critical", "msg", file="vm.qvmconf", line=None),
            Finding("QVM003", "warning", "system", file=None, line=-1),
        ]
        payload = json.loads(render_sarif(_system(), findings))
        results = payload["runs"][0]["results"]
        for result in results:
            for location in result["locations"]:
                physical = location.get("physicalLocation", {})
                if "region" in physical:
                    self.assertGreaterEqual(physical["region"]["startLine"], 1)
                if "artifactLocation" in physical:
                    self.assertTrue(physical["artifactLocation"]["uri"])
        self.assertTrue(all(uri != "" for uri in _walk_uris(payload)))


if __name__ == "__main__":
    unittest.main()
