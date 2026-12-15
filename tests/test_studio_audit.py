from __future__ import annotations

import http.client
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.studio import (  # noqa: E402
    MAX_REQUEST_BODY_BYTES,
    STUDIO_TOKEN_HEADER,
    analyze_workspace_payload,
    create_studio_server,
    preview_workspace_fix,
    serve_studio,
)

HOST_JSON = {
    "host": "studio-test-host",
    "arch": "x86_64",
    "pcpus": 2,
    "memory_bytes": 8 * 1024**3,
    "reserve_bytes": 0,
    "clusters": {"_cpu-0": [0], "_cpu-1": [1]},
    "criticality": {"vm": "safety"},
    "aps_partitions": {"safety_aps": {"budget_percent": 70}},
    "aps_window_us": 100000,
    "devices": {},
}
VM_CONFIG = "system vm\nram 0,512M\ncpu cluster _cpu-0 sched 10 partition safety_aps\n"


class StudioAuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workspace = Path(self._tmp.name)
        (self.workspace / "vm.qvmconf").write_text(VM_CONFIG, encoding="utf-8")
        (self.workspace / "host.json").write_text(json.dumps(HOST_JSON), encoding="utf-8")
        (self.workspace / "workloads.json").write_text(
            json.dumps(
                {
                    "horizon_us": 2000,
                    "vms": {
                        "vm": {
                            "vcpus": {
                                "0": {
                                    "period_us": 1000,
                                    "exec_us": 100,
                                    "deadline_us": 500,
                                }
                            }
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.server = create_studio_server(self.workspace, port=0)
        self.port = self.server.server_address[1]
        self.token = self.server.studio_token
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        self._tmp.cleanup()

    def request(
        self,
        method: str,
        path: str,
        *,
        body: object | None = None,
        headers: dict[str, str] | None = None,
        raw_body: bytes | None = None,
        host_header: str | None = None,
        timeout: float = 5.0,
    ) -> tuple[int, dict[str, str], bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        request_headers = dict(headers or {})
        if host_header is not None:
            request_headers["Host"] = host_header
        payload: bytes | None = raw_body
        if payload is None and body is not None:
            payload = json.dumps(body).encode("utf-8")
        connection.request(method, path, body=payload, headers=request_headers)
        response = connection.getresponse()
        data = response.read()
        response_headers = {k.lower(): v for k, v in response.getheaders()}
        connection.close()
        return response.status, response_headers, data

    def json_request(self, method: str, path: str, body: object | None, **kwargs):
        headers = {
            "Content-Type": "application/json",
            STUDIO_TOKEN_HEADER: self.token,
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        headers.update(kwargs.pop("headers", {}))
        status, response_headers, data = self.request(
            method, path, body=body, headers=headers, **kwargs
        )
        return status, response_headers, json.loads(data.decode("utf-8"))

    def test_routes_token_embedding_state_analyze_fix_save(self) -> None:
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers["content-type"])
        html = body.decode("utf-8")
        self.assertNotIn("__QVM_STUDIO_TOKEN__", html)
        match = re.search(r'name="qvm-studio-token" content="([^"]+)"', html)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1), self.token)
        self.assertIn(f'const STUDIO_TOKEN = "{self.token}"', html)
        self.assertGreaterEqual(len(self.token), 24)
        self.assertIn(STUDIO_TOKEN_HEADER, html)
        self.assertIn("host.aps_window_us", html)
        self.assertNotIn('id="inp-aps" type="number" value="1000"', html)

        status, _, data = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        state = json.loads(data.decode("utf-8"))
        self.assertIn("vm.qvmconf", state["configs"])
        self.assertIn("studio-test-host", state["host_text"])
        self.assertIn("period_us", state["workloads_text"])
        self.assertIsNotNone(state["analysis"])
        self.assertEqual(state["analysis"]["host"]["aps_window_us"], 100000)
        self.assertEqual(state["analysis"]["diff"], "")
        self.assertEqual(state["errors"], [])

        status, _, analysis = self.json_request(
            "POST",
            "/api/analyze",
            {
                "configs": state["configs"],
                "host_text": state["host_text"],
                "workloads_text": state["workloads_text"],
                "aps_window_us": 100000,
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("findings", analysis)
        self.assertEqual(analysis["summary"]["critical"] + analysis["summary"]["error"], 0)

        status, _, preview = self.json_request(
            "POST",
            "/api/fix",
            {
                "configs": state["configs"],
                "host_text": state["host_text"],
                "strategy": "isolate",
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("configs", preview)
        self.assertIn("remaining_summary", preview)

        updated = VM_CONFIG.replace("partition safety_aps", "partition safety_aps  # saved")
        status, _, saved = self.json_request(
            "POST",
            "/api/save",
            {
                "configs": {"vm.qvmconf": updated},
                "host_text": state["host_text"],
                "workloads_text": state["workloads_text"],
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("vm.qvmconf", saved["saved"])
        self.assertIn("host.json", saved["saved"])
        self.assertEqual(
            (self.workspace / "vm.qvmconf").read_text(encoding="utf-8"), updated
        )

        status, _, _ = self.request("GET", "/does-not-exist")
        self.assertEqual(status, 404)

    def test_csrf_origin_referer_host_content_type_and_validation(self) -> None:
        valid_body = {"configs": {"vm.qvmconf": VM_CONFIG}}

        status, _, _ = self.request(
            "GET", "/api/state", host_header="evil.rebind.example:18765"
        )
        self.assertEqual(status, 403)

        status, _, _ = self.request(
            "POST",
            "/api/analyze",
            body=valid_body,
            headers={
                "Content-Type": "application/json",
                STUDIO_TOKEN_HEADER: self.token,
                "Origin": f"http://127.0.0.1:{self.port}",
            },
            host_header="evil.rebind.example:18765",
        )
        self.assertEqual(status, 403)

        status, _, _ = self.request(
            "POST",
            "/api/analyze",
            body=valid_body,
            headers={
                "Content-Type": "application/json",
                "Origin": f"http://127.0.0.1:{self.port}",
            },
        )
        self.assertEqual(status, 403, "missing CSRF token must be rejected")

        status, _, _ = self.request(
            "POST",
            "/api/analyze",
            body=valid_body,
            headers={
                "Content-Type": "application/json",
                STUDIO_TOKEN_HEADER: "wrong-token",
                "Origin": f"http://127.0.0.1:{self.port}",
            },
        )
        self.assertEqual(status, 403)

        status, _, _ = self.request(
            "POST",
            "/api/analyze",
            body=valid_body,
            headers={
                "Content-Type": "text/plain",
                STUDIO_TOKEN_HEADER: self.token,
                "Origin": f"http://127.0.0.1:{self.port}",
            },
        )
        self.assertEqual(status, 415)

        status, _, _ = self.request(
            "POST",
            "/api/analyze",
            body=valid_body,
            headers={
                "Content-Type": "application/json",
                STUDIO_TOKEN_HEADER: self.token,
                "Origin": "https://evil.example",
            },
        )
        self.assertEqual(status, 403)

        status, _, _ = self.request(
            "POST",
            "/api/analyze",
            body=valid_body,
            headers={
                "Content-Type": "application/json",
                STUDIO_TOKEN_HEADER: self.token,
                "Origin": "null",
            },
        )
        self.assertEqual(status, 403)

        status, _, _ = self.request(
            "POST",
            "/api/analyze",
            body=valid_body,
            headers={
                "Content-Type": "application/json",
                STUDIO_TOKEN_HEADER: self.token,
                "Referer": "https://evil.example/page",
            },
        )
        self.assertEqual(status, 403)

        status, _, _ = self.request(
            "POST",
            "/api/analyze",
            body=valid_body,
            headers={
                "Content-Type": "application/json",
                STUDIO_TOKEN_HEADER: self.token,
                "Origin": f"http://localhost:{self.port}",
                "Referer": f"http://localhost:{self.port}/",
            },
        )
        self.assertEqual(status, 200)

        # Body size cap rejects before reading a giant payload.
        status, _, _ = self.request(
            "POST",
            "/api/analyze",
            raw_body=b"{}",
            headers={
                "Content-Type": "application/json",
                STUDIO_TOKEN_HEADER: self.token,
                "Content-Length": str(MAX_REQUEST_BODY_BYTES + 1),
            },
        )
        self.assertEqual(status, 413)

        # Non-dict JSON bodies and malformed fields are rejected.
        for raw in (b"[]", b'"text"', b"null", b"{not json"):
            status, _, _ = self.request(
                "POST",
                "/api/analyze",
                raw_body=raw,
                headers={
                    "Content-Type": "application/json",
                    STUDIO_TOKEN_HEADER: self.token,
                    "Origin": f"http://127.0.0.1:{self.port}",
                },
            )
            self.assertEqual(status, 400, raw)

        invalid_payloads = [
            {"configs": []},
            {"configs": {"vm.qvmconf": None}},
            {"configs": {"vm.qvmconf": 123}},
            {"configs": {"vm.qvmconf": VM_CONFIG}, "host_text": 5},
            {"configs": {"vm.qvmconf": VM_CONFIG}, "rr_quantum_us": True},
            {"configs": {"vm.qvmconf": VM_CONFIG}, "aps_window_us": 0},
            {"configs": {"vm.qvmconf": VM_CONFIG}, "switch_overhead_us": -1},
        ]
        for payload in invalid_payloads:
            status, _, _ = self.json_request("POST", "/api/analyze", payload)
            self.assertEqual(status, 400, payload)

    def test_save_symlinks_traversal_nonstring_and_new_file_gate(self) -> None:
        outside_tmp = tempfile.TemporaryDirectory()
        self.addCleanup(outside_tmp.cleanup)
        victim = Path(outside_tmp.name) / "victim.txt"
        victim.write_text("untouched", encoding="utf-8")
        try:
            link = self.workspace / "link.qvmconf"
            link.symlink_to(victim)

            status, _, _ = self.json_request(
                "POST",
                "/api/save",
                {"configs": {"link.qvmconf": "system pwned\n"}},
            )
            self.assertEqual(status, 400)
            self.assertEqual(victim.read_text(encoding="utf-8"), "untouched")

            status, _, _ = self.json_request(
                "POST",
                "/api/save",
                {"configs": {"../escape.qvmconf": "system pwned\n"}},
            )
            self.assertEqual(status, 400)
            self.assertFalse((self.workspace.parent / "escape.qvmconf").exists())

            status, _, _ = self.json_request(
                "POST",
                "/api/save",
                {"configs": {"brand-new.qvmconf": "system new\n"}},
            )
            self.assertEqual(status, 400)
            self.assertFalse((self.workspace / "brand-new.qvmconf").exists())

            for bad_content in (None, 42, ["x"], {"x": 1}):
                status, _, _ = self.json_request(
                    "POST",
                    "/api/save",
                    {"configs": {"vm.qvmconf": bad_content}},
                )
                self.assertEqual(status, 400, bad_content)
            self.assertEqual(
                (self.workspace / "vm.qvmconf").read_text(encoding="utf-8"), VM_CONFIG
            )

            status, _, _ = self.json_request(
                "POST", "/api/save", {"host_text": 42}
            )
            self.assertEqual(status, 400)

            host_link = self.workspace / "host.json"
            host_link.unlink()
            host_link.symlink_to(victim)
            status, _, _ = self.json_request(
                "POST", "/api/save", {"host_text": "{}"}
            )
            self.assertEqual(status, 400)
            self.assertEqual(victim.read_text(encoding="utf-8"), "untouched")
        finally:
            link = self.workspace / "link.qvmconf"
            if link.is_symlink():
                link.unlink()

    def test_allow_new_files_explicit_server_flag(self) -> None:
        other_dir = Path(tempfile.mkdtemp())
        try:
            (other_dir / "vm.qvmconf").write_text(VM_CONFIG, encoding="utf-8")
            server = create_studio_server(
                other_dir, port=0, allow_new_files=True
            )
            port = server.server_address[1]
            token = server.studio_token
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                connection.request(
                    "POST",
                    "/api/save",
                    body=json.dumps({"configs": {"new.qvmconf": "system new\n"}}),
                    headers={
                        "Content-Type": "application/json",
                        STUDIO_TOKEN_HEADER: token,
                        "Origin": f"http://127.0.0.1:{port}",
                    },
                )
                response = connection.getresponse()
                data = json.loads(response.read())
                connection.close()
                self.assertEqual(response.status, 200)
                self.assertIn("new.qvmconf", data["saved"])
                self.assertTrue((other_dir / "new.qvmconf").is_file())
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
        finally:
            for child in other_dir.iterdir():
                child.unlink(missing_ok=True)
            other_dir.rmdir()

    def test_state_recovers_from_broken_host_and_workloads(self) -> None:
        (self.workspace / "host.json").write_text("{broken", encoding="utf-8")
        status, _, data = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        state = json.loads(data.decode("utf-8"))
        self.assertEqual(state["host_text"], "{broken")
        self.assertIn("vm.qvmconf", state["configs"])
        self.assertIsNone(state["analysis"])
        self.assertTrue(state["error"])
        self.assertTrue(state["errors"])

        (self.workspace / "host.json").write_text(json.dumps(HOST_JSON), encoding="utf-8")
        (self.workspace / "workloads.json").write_text("[]", encoding="utf-8")
        status, _, data = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        state = json.loads(data.decode("utf-8"))
        self.assertEqual(state["workloads_text"], "[]")
        self.assertIsNone(state["analysis"])
        self.assertTrue(state["error"])
        self.assertIn("vm.qvmconf", state["configs"])

    def test_include_confinement_workspace_copy_and_env_no_exfil(self) -> None:
        include_dir = self.workspace / "inc"
        include_dir.mkdir()
        (include_dir / "defs.qvmconf").write_text(
            "cpu cluster _cpu-0 sched 10 partition safety_aps\n", encoding="utf-8"
        )
        configs = {
            "vm.qvmconf": "system vm\nram 0,512M\n@inc/defs.qvmconf\n",
        }
        host_text = json.dumps(HOST_JSON)
        status, _, analysis = self.json_request(
            "POST",
            "/api/analyze",
            {"configs": configs, "host_text": host_text},
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            [f["rule_id"] for f in analysis["findings"] if f["rule_id"] == "QVM021"],
            [],
        )
        self.assertEqual(analysis["summary"]["critical"], 0)
        self.assertEqual(analysis["summary"]["error"], 0)

        status, _, preview = self.json_request(
            "POST",
            "/api/fix",
            {"configs": configs, "host_text": host_text, "strategy": "isolate"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(preview["remaining_summary"]["error"], 0)

        # Environment variables must never be substituted in Studio.
        marker = "sk-live-studio-secret-999"
        old_value = os.environ.get("QVM_STUDIO_AUDIT_SECRET")
        os.environ["QVM_STUDIO_AUDIT_SECRET"] = marker
        try:
            env_config = (
                "system vm\nram 0,512M\n"
                "cpu cluster _cpu-0 sched $env{QVM_STUDIO_AUDIT_SECRET}\n"
            )
            status, _, data = self.json_request(
                "POST",
                "/api/analyze",
                {"configs": {"vm.qvmconf": env_config}, "host_text": host_text},
            )
            self.assertEqual(status, 200)
            self.assertNotIn(marker, json.dumps(data))
        finally:
            if old_value is None:
                os.environ.pop("QVM_STUDIO_AUDIT_SECRET", None)
            else:
                os.environ["QVM_STUDIO_AUDIT_SECRET"] = old_value

        outside_marker = "OUTSIDE_SECRET_MARKER_42"
        outside_dir = Path(tempfile.mkdtemp(dir=self.workspace.parent))
        try:
            outside = outside_dir / "secret.txt"
            outside.write_text(f"system {outside_marker}\n", encoding="utf-8")
            for include_spec in (
                f"@{outside}",
                "@../" + outside_dir.name + "/secret.txt",
            ):
                escape_config = f"system vm\nram 0,512M\n{include_spec}\n"
                status, _, data = self.json_request(
                    "POST",
                    "/api/analyze",
                    {
                        "configs": {"vm.qvmconf": escape_config},
                        "host_text": host_text,
                    },
                )
                self.assertEqual(status, 200)
                text = json.dumps(data)
                self.assertNotIn(outside_marker, text)
                self.assertTrue(
                    any(f["rule_id"] == "QVM021" for f in data["findings"])
                )

            link = self.workspace / "link.qvmconf"
            link.symlink_to(outside)
            try:
                status, _, data = self.json_request(
                    "POST",
                    "/api/analyze",
                    {
                        "configs": {
                            "vm.qvmconf": "system vm\nram 0,512M\n@link.qvmconf\n"
                        },
                        "host_text": host_text,
                    },
                )
                self.assertEqual(status, 200)
                self.assertNotIn(outside_marker, json.dumps(data))
            finally:
                link.unlink(missing_ok=True)
        finally:
            outside.unlink(missing_ok=True)
            outside_dir.rmdir()

    def test_diff_includes_host_and_workloads_and_preview_include(self) -> None:
        state = json.loads(self.request("GET", "/api/state")[2].decode("utf-8"))
        modified_host = state["host_text"].replace(
            '"aps_window_us": 100000', '"aps_window_us": 200000'
        )
        modified_workloads = state["workloads_text"].replace("2000", "4000")
        status, _, analysis = self.json_request(
            "POST",
            "/api/analyze",
            {
                "configs": state["configs"],
                "host_text": modified_host,
                "workloads_text": modified_workloads,
                "aps_window_us": 200000,
            },
        )
        self.assertEqual(status, 200)
        self.assertIn("host.json", analysis["diff"])
        self.assertIn("workloads.json", analysis["diff"])
        self.assertIn("200000", analysis["diff"])
        self.assertIn("4000", analysis["diff"])

        # Direct API baseline parameters also work.
        direct = analyze_workspace_payload(
            configs=state["configs"],
            host_text=modified_host,
            workloads_text=modified_workloads,
            baseline_configs=state["configs"],
            baseline_host_text=state["host_text"],
            baseline_workloads_text=state["workloads_text"],
            root=self.workspace,
        )
        self.assertIn("host.json", direct["diff"])
        self.assertIn("workloads.json", direct["diff"])

        preview = preview_workspace_fix(
            configs=state["configs"],
            host_text=state["host_text"],
            root=self.workspace,
        )
        self.assertEqual(preview["remaining_summary"]["error"], 0)

    def test_bind_defaults_reject_remote_and_support_ipv6(self) -> None:
        with self.assertRaises(ValueError):
            serve_studio(self.workspace, host="0.0.0.0", port=0, open_browser=False)
        with self.assertRaises(ValueError):
            create_studio_server(self.workspace, host="192.0.2.10", port=0)

        server = create_studio_server(self.workspace, port=0)
        try:
            self.assertTrue(
                str(server.server_address[0]).startswith("127.")
                or server.server_address[0] == "localhost"
            )
        finally:
            server.server_close()

        try:
            ipv6_server = create_studio_server(self.workspace, host="::1", port=0)
        except OSError:
            self.skipTest("IPv6 loopback unavailable")
        ipv6_thread = threading.Thread(
            target=ipv6_server.serve_forever, daemon=True
        )
        ipv6_thread.start()
        try:
            connection = http.client.HTTPConnection(
                "::1", ipv6_server.server_address[1], timeout=5
            )
            connection.request("GET", "/api/state")
            response = connection.getresponse()
            response.read()
            connection.close()
            self.assertEqual(response.status, 200)
        finally:
            ipv6_server.shutdown()
            ipv6_server.server_close()
            ipv6_thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
