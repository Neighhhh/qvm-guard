from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.fuzz import fuzz_model, fuzz_parser  # noqa: E402


class FuzzTests(unittest.TestCase):
    def test_parser_smoke_fuzz(self) -> None:
        failure = fuzz_parser(2_000, seed=7)
        self.assertIsNone(failure, failure)

    def test_model_smoke_fuzz(self) -> None:
        failure = fuzz_model(100, seed=8)
        self.assertIsNone(failure, failure)


if __name__ == "__main__":
    unittest.main()
