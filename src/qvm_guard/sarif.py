from __future__ import annotations

import json
import os
from pathlib import Path

from . import __version__
from .model import HypervisorSystem
from .rules import Finding, SuppressedFinding

RULE_TITLES = {
    "QVM001": "system entry must be present and first",
    "QVM002": "memory must be allocated before load",
    "QVM003": "vCPU count exceeds host pCPU count",
    "QVM004": "multiple vCPUs share a physical CPU",
    "QVM005": "undefined cluster or out-of-range runmask",
    "QVM006": "invalid scheduling priority",
    "QVM007": "guest memory regions overlap",
    "QVM008": "guest RAM exceeds host memory",
    "QVM009": "host resource passed through to multiple VMs",
    "QVM010": "host resource passed through more than once in one VM",
    "QVM011": "vdev MMIO regions overlap",
    "QVM012": "interrupt references an undefined controller",
    "QVM013": "guest image path does not exist",
    "QVM014": "duplicate vdev name",
    "QVM015": "unknown vdev type",
    "QVM016": "no cpu entries; qvm creates a default vCPU",
    "QVM017": "floating vCPUs exceed host pCPUs",
    "QVM018": "hostdev missing from host manifest",
    "QVM019": "duplicate VM name across files",
    "QVM020": "duplicate name option in one vdev",
    "QVM021": "parser error",
    "QVM022": "repeated option is shadowed in the same context",
    "QVM023": "interrupt references a controller declared later",
    "QVM024": "x86-only vdev used on an ARM host",
    "QVM025": "ARM-only vdev used on an x86 host",
    "QVM026": "unresolved textual substitution",
    "QVM027": "malformed numeric value",
    "QVM028": "shared host backing file for emulated vdevs",
    "QVM029": "guest memory overlaps a vdev, pass-through mapping, or the x86 LAPIC",
    "QVM030": "APS partition isolation is missing or collides on a shared pCPU",
    "QVM031": "invalid virtio-net peer topology or shmem restriction list",
}

SARIF_LEVEL = {
    "critical": "error",
    "error": "error",
    "warning": "warning",
    "info": "note",
}


def _artifact_uri(file: str | None) -> str:
    if not file:
        return ""
    path = Path(file)
    try:
        return path.resolve().relative_to(Path.cwd().resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def render_sarif(
    system: HypervisorSystem,
    findings: list[Finding],
    suppressed: list[SuppressedFinding] | None = None,
) -> str:
    help_uri = os.environ.get("QVM_GUARD_HELP_URI")
    rules = []
    for rule_id, title in RULE_TITLES.items():
        rule = {
            "id": rule_id,
            "shortDescription": {"text": title},
        }
        if help_uri:
            rule["helpUri"] = help_uri
        rules.append(rule)
    rule_index = {rule["id"]: index for index, rule in enumerate(rules)}

    results = []
    for finding in findings:
        location = {
            "physicalLocation": {
                "artifactLocation": {"uri": _artifact_uri(finding.file)},
                "region": {"startLine": finding.line or 1, "startColumn": 1},
            }
        }
        results.append(
            {
                "ruleId": finding.rule_id,
                "ruleIndex": rule_index.get(finding.rule_id, 0),
                "level": SARIF_LEVEL.get(finding.severity, "note"),
                "message": {"text": finding.message},
                "locations": [location],
                "properties": {
                    "severity": finding.severity,
                    "vm": finding.vm,
                },
            }
        )

    for item in suppressed or []:
        finding = item.finding
        location = {
            "physicalLocation": {
                "artifactLocation": {"uri": _artifact_uri(finding.file)},
                "region": {"startLine": finding.line or 1, "startColumn": 1},
            }
        }
        results.append(
            {
                "ruleId": finding.rule_id,
                "ruleIndex": rule_index.get(finding.rule_id, 0),
                "level": SARIF_LEVEL.get(finding.severity, "note"),
                "message": {"text": finding.message},
                "locations": [location],
                "suppressions": [
                    {
                        "kind": "external",
                        "justification": f"{item.reason} ({item.source})",
                    }
                ],
                "properties": {
                    "severity": finding.severity,
                    "vm": finding.vm,
                    "suppressed": True,
                },
            }
        )

    payload = {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "qvm-guard",
                        "version": __version__,
                        "semanticVersion": __version__,
                        "rules": rules,
                    }
                },
                "results": results,
                "properties": {
                    "host": system.host.name,
                    "arch": system.host.arch,
                    "pcpus": system.host.pcpus,
                    "vms": len(system.vms),
                },
            }
        ],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)
