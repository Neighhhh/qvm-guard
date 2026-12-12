from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import load_host, write_host_manifest  # noqa: E402


class HostManifestTests(unittest.TestCase):
    def test_generate_and_reload(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "host.json"
            generated = write_host_manifest(path)

            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["pcpus"], generated.pcpus)
            self.assertGreater(payload["memory_bytes"], 0)
            self.assertGreater(payload["reserve_bytes"], 0)
            self.assertTrue(payload["clusters"])

            loaded = load_host(path)
            self.assertEqual(loaded.pcpus, generated.pcpus)
            self.assertEqual(loaded.memory_bytes, generated.memory_bytes)
            self.assertEqual(loaded.reserve_bytes, generated.reserve_bytes)
            self.assertEqual(loaded.clusters, generated.clusters)


if __name__ == "__main__":
    unittest.main()
