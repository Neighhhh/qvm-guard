from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import parse_qnx_dump  # noqa: E402

LOG = REPO_ROOT / "qnx" / "runtime" / "qnx-tier1-console.log"


class QnxHostDumpTests(unittest.TestCase):
    def test_parses_captured_qnx_tier1_console_log(self) -> None:
        host = parse_qnx_dump(LOG.read_text(encoding="utf-8", errors="replace"))
        self.assertEqual(host.pcpus, 4)
        self.assertEqual(host.arch, "x86_64")
        self.assertEqual(host.memory_bytes, 4095 * 1024**2)
        self.assertEqual(host.clusters["_cpu-3"], [3])
        self.assertEqual(host.name, "noname")

    def test_parses_cluster_and_asinfo_sections(self) -> None:
        dump = """
        Header size=0x000000f0, Total Size=0x00000950, Version=2.0, #Cpu=4, Type=4352
        Cluster: name=_cpu-0-1 cpumask=0x00000003
        Cluster: name=_cpu-2-3 cpumask=0x0000000c
        0000) 0000000000000000-000000000000ffff o:ffff /io
        0030) 0000000000000000-00000000ffffffff o:0018 /memory/below4G
        0048) 0000000000000000-0000000009ffff o:0018 /memory/isa/ram
        0060) 0000000001000000-000000000fffffff o:0018 /memory/device/ram
        0078) 0000000000001000-000000000009efff o:0018 /memory/isa/ram/sysram
        """
        host = parse_qnx_dump(dump, name="board", reserve_bytes=1024**3)
        self.assertEqual(host.name, "board")
        self.assertEqual(host.pcpus, 4)
        self.assertEqual(host.clusters["_cpu-0-1"], [0, 1])
        self.assertIn("_cpu-3", host.clusters)
        self.assertEqual(host.memory_bytes, 0xA0000 + 0xF000000)
        self.assertEqual(host.asinfo["ram"]["start"], "0x0")
        self.assertEqual(host.reserve_bytes, 1024**3)

    def test_write_manifest_from_qnx_output(self) -> None:
        from qvm_guard.cli import main
        import contextlib
        import io
        import json

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            dump = root / "pidin.txt"
            dump.write_text(LOG.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
            output = root / "host.json"
            with contextlib.redirect_stdout(io.StringIO()):
                code = main(["host", "--from-qnx", str(dump), "--out", str(output)])
            self.assertEqual(code, 0)
            payload = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(payload["pcpus"], 4)
            self.assertEqual(payload["arch"], "x86_64")


if __name__ == "__main__":
    unittest.main()
