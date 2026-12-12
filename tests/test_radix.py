from __future__ import annotations

import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.util import parse_address, parse_int, parse_length  # noqa: E402


class RadixTests(unittest.TestCase):
    def test_default_radix(self) -> None:
        self.assertEqual(parse_address("1000"), 0x1000)
        self.assertEqual(parse_length("1000"), 1000)
        self.assertEqual(parse_int("1000"), 1000)

    def test_prefix_overrides(self) -> None:
        self.assertEqual(parse_address("0d1000"), 1000)
        self.assertEqual(parse_length("0x1000"), 0x1000)
        self.assertEqual(parse_address("0x1000"), 0x1000)

    def test_size_suffix(self) -> None:
        self.assertEqual(parse_length("2G"), 2 * 1024**3)
        self.assertEqual(parse_length("4k"), 4096)

    def _build(self, body: str):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "radix.qvmconf"
            path.write_text(textwrap.dedent(body), encoding="utf-8")
            return build_system([path], load_host(None)).vms[0]

    def test_ram_bare_address_is_hex_and_length_is_decimal(self) -> None:
        vm = self._build(
            """
            system radix
            ram 1000,2000
            load /vm/images/a.ifs
            cpu
            """
        )
        region = vm.memory[0]
        self.assertEqual(region.resolved_start, 0x1000)
        self.assertEqual(region.length, 2000)

    def test_ram_single_value_is_a_length(self) -> None:
        vm = self._build(
            """
            system radix
            ram 1000
            load /vm/images/a.ifs
            cpu
            """
        )
        region = vm.memory[0]
        self.assertEqual(region.length, 1000)
        self.assertEqual(region.resolved_start, 0)

    def test_bare_loc_is_hex_address(self) -> None:
        vm = self._build(
            """
            system radix
            ram 0,1G
            load /vm/images/a.ifs
            cpu
            vdev a
                loc 1000,100
            """
        )
        self.assertEqual(vm.vdevs[0].loc, (0x1000, 100))


if __name__ == "__main__":
    unittest.main()
