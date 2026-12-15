from __future__ import annotations

import json
import os
from pathlib import Path
from urllib.parse import quote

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


def _artifact_uri(file: str | None) -> str | None:
    """Return a SARIF artifact URI, or ``None`` for system-level findings.

    SARIF 2.1.0 forbids an empty ``artifactLocation.uri`` (§3.4.3). Relative
    paths inside the current working directory use RFC 3986 percent-encoded
    POSIX paths; paths outside the CWD use an absolute ``file://`` URI.
    """
    if not file:
        return None
    path = Path(file)
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    try:
        cwd = Path.cwd().resolve()
        relative = resolved.relative_to(cwd)
    except (OSError, ValueError):
        try:
            return resolved.as_uri()
        except ValueError:
            return quote(resolved.as_posix(), safe="/")
    return quote(relative.as_posix(), safe="/")


def _start_line(line: int | None) -> int:
    if line is None or isinstance(line, bool):
        return 1
    try:
        value = int(line)
    except (TypeError, ValueError):
        return 1
    return max(1, value)


def _source_snippet(finding: Finding) -> str | None:
    if not finding.file or not finding.line:
        return None
    line_no = _start_line(finding.line)
    try:
        with Path(finding.file).open("r", encoding="utf-8", errors="replace") as stream:
            for index, text in enumerate(stream, start=1):
                if index == line_no:
                    snippet = text.rstrip("\r\n")
                    return snippet if snippet.strip() else None
                if index > line_no:
                    break
    except OSError:
        return None
    return None


def _location(finding: Finding) -> list[dict]:
    uri = _artifact_uri(finding.file)
    if uri is None:
        # System-level findings have no artifact. Do not emit an empty
        # ``artifactLocation.uri``; identify the VM via logical/address
        # metadata while keeping a schema-valid physicalLocation object.
        return [
            {
                "physicalLocation": {
                    "address": {"name": finding.vm or "system"}
                },
                "logicalLocations": [
                    {
                        "name": finding.vm or "system",
                        "kind": "resource",
                    }
                ],
            }
        ]
    region: dict = {"startLine": _start_line(finding.line), "startColumn": 1}
    snippet = _source_snippet(finding)
    if snippet is not None:
        region["snippet"] = {"text": snippet}
    return [
        {
            "physicalLocation": {
                "artifactLocation": {"uri": uri},
                "region": region,
            }
        }
    ]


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

    def base_result(finding: Finding) -> dict:
        result = {
            "ruleId": finding.rule_id,
            "level": SARIF_LEVEL.get(finding.severity, "note"),
            "message": {"text": finding.message},
            "locations": _location(finding),
            "properties": {
                "severity": finding.severity,
                "vm": finding.vm,
            },
        }
        index = rule_index.get(finding.rule_id)
        if index is not None:
            result["ruleIndex"] = index
        return result

    results = []
    for finding in findings:
        results.append(base_result(finding))

    for item in suppressed or []:
        finding = item.finding
        result = base_result(finding)
        source = str(item.source or "")
        kind = "inSource" if source.strip().lower().startswith("inline") else "external"
        result["suppressions"] = [
            {
                "kind": kind,
                "justification": f"{item.reason} ({item.source})",
            }
        ]
        result["properties"]["suppressed"] = True
        results.append(result)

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
