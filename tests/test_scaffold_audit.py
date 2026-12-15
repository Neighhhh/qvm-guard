from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.scaffold import scaffold_project  # noqa: E402


class ScaffoldAuditTests(unittest.TestCase):
    def test_existing_files_are_refused_and_listed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "project"
            (target / "vm" / "images").mkdir(parents=True)
            host = target / "host.json"
            host.write_text('{"custom": true}\n', encoding="utf-8")
            image = target / "vm" / "images" / "safety.ifs"
            image.write_bytes(b"REAL GUEST IMAGE")
            existing = target / "keep.txt"
            existing.write_text("keep", encoding="utf-8")

            with self.assertRaises(ValueError) as caught:
                scaffold_project(target, board="automotive-x86")

            message = str(caught.exception)
            self.assertIn("host.json", message)
            self.assertIn("vm/images/safety.ifs", message)
            # Nothing was truncated or created before the collision error.
            self.assertEqual(host.read_text(encoding="utf-8"), '{"custom": true}\n')
            self.assertEqual(image.read_bytes(), b"REAL GUEST IMAGE")
            self.assertEqual(existing.read_text(encoding="utf-8"), "keep")
            self.assertFalse((target / "safety.qvmconf").exists())
            self.assertFalse((target / ".github").exists())

    def test_force_overwrites_existing_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "project"
            (target / "vm" / "images").mkdir(parents=True)
            (target / "host.json").write_text("stale", encoding="utf-8")
            (target / "vm" / "images" / "safety.ifs").write_bytes(b"binary")

            written = scaffold_project(target, board="automotive-x86", force=True)

            self.assertTrue(any(path.name == "host.json" for path in written))
            host = json.loads((target / "host.json").read_text(encoding="utf-8"))
            self.assertEqual(host["arch"], "x86_64")
            self.assertEqual((target / "vm" / "images" / "safety.ifs").read_bytes(), b"")

    def test_overwrite_alias_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "project"
            (target / "vm" / "images").mkdir(parents=True)
            (target / "host.json").write_text("stale", encoding="utf-8")
            scaffold_project(target, board="rpi5", overwrite=True)
            self.assertEqual(json.loads((target / "host.json").read_text())["pcpus"], 4)

    def test_existing_empty_directory_is_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "project"
            target.mkdir()
            written = scaffold_project(target, board="qemu-x86")
            self.assertTrue(any(path.name == "safety.qvmconf" for path in written))

    def test_ci_only_collision_respects_include_ci(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "project"
            workflow = target / ".github" / "workflows" / "qvm-guard.yml"
            workflow.parent.mkdir(parents=True)
            workflow.write_text("custom workflow\n", encoding="utf-8")

            with self.assertRaises(ValueError) as caught:
                scaffold_project(target, board="automotive-arm64", include_ci=True)
            self.assertIn(".github/workflows/qvm-guard.yml", str(caught.exception))
            self.assertEqual(workflow.read_text(encoding="utf-8"), "custom workflow\n")

            written = scaffold_project(target, board="automotive-arm64", include_ci=False)
            self.assertTrue(written)
            self.assertEqual(workflow.read_text(encoding="utf-8"), "custom workflow\n")

    def test_target_file_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            target = Path(temporary) / "not-a-dir"
            target.write_text("file", encoding="utf-8")
            with self.assertRaises(ValueError):
                scaffold_project(target)


if __name__ == "__main__":
    unittest.main()
