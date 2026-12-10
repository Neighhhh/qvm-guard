from __future__ import annotations

import sys
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.parser import parse_text  # noqa: E402


class ParserTests(unittest.TestCase):
    def test_contexts_and_special_cases(self) -> None:
        text = textwrap.dedent(
            """
            # leading comment
            system test-vm

            ram 0x80000000,2G
            load /vm/images/test.ifs

            cpu cluster _cpu-0 sched 10
            cpu cluster _cpu-1 sched 8r

            vdev ioapic
                loc 0xf8000000
                intr apic
                name myioapic
            vdev ser8250
                intr myioapic:4

            reserve loc 0xa0000,0x20000
            initrd load ./initrd.gz
            cmdline "console=ttyS0
                root=/dev/vda1"
            """
        )

        parsed = parse_text(text, Path("test.qvmconf"))

        self.assertTrue(parsed.has_system)
        self.assertTrue(parsed.system_first)
        self.assertEqual(parsed.vm_name, "test-vm")
        self.assertEqual(parsed.parse_errors, [])

        options = [directive.option for directive in parsed.directives]
        self.assertEqual(options.count("cpu"), 2)
        self.assertEqual(options.count("vdev"), 2)

        reserve = next(d for d in parsed.directives if d.option == "reserve")
        self.assertEqual(reserve.args, ["loc", "0xa0000,0x20000"])

        initrd = next(d for d in parsed.directives if d.option == "initrd")
        self.assertEqual(initrd.args, ["load", "./initrd.gz"])

        cmdline = next(d for d in parsed.directives if d.option == "cmdline")
        self.assertIn("root=/dev/vda1", cmdline.args[0])

        vdev_names = [d for d in parsed.directives if d.option == "name"]
        self.assertEqual(len(vdev_names), 1)
        self.assertEqual(vdev_names[0].args, ["myioapic"])

    def test_system_not_first(self) -> None:
        parsed = parse_text("ram 1G\nsystem late\n", Path("late.qvmconf"))
        self.assertTrue(parsed.has_system)
        self.assertFalse(parsed.system_first)

    def test_missing_system(self) -> None:
        parsed = parse_text("ram 1G\nload /vm/images/a.ifs\n", Path("nosys.qvmconf"))
        self.assertFalse(parsed.has_system)
        self.assertIsNone(parsed.vm_name)


if __name__ == "__main__":
    unittest.main()
