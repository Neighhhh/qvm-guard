from __future__ import annotations

import json
import os
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.host import Host, _synthetic_host, load_host, parse_qnx_dump, write_host_manifest  # noqa: E402
from qvm_guard.model import (  # noqa: E402
    MemoryRegion,
    build_system,
    format_pci_bdf,
    parse_pci_bdf,
)
from qvm_guard.parser import (  # noqa: E402
    MAX_INCLUDE_DEPTH,
    scan_suppressions,
    tokenize,
)
from qvm_guard.rules import lint  # noqa: E402
from qvm_guard.util import (  # noqa: E402
    format_bytes,
    parse_address,
    parse_int_list,
    parse_length,
    parse_number,
    parse_range,
    resolve_arg,
)

HOST = Host(
    name="audit-host",
    pcpus=2,
    memory_bytes=8 * 1024**3,
    arch="x86_64",
    clusters={"_cpu-0": [0], "_cpu-1": [1]},
    devices={"/dev/hd0": {"type": "block"}},
)


def write_config(root: Path, body: str, name: str = "vm.qvmconf") -> Path:
    path = root / name
    path.write_text(textwrap.dedent(body).lstrip(), encoding="utf-8")
    return path


def build_config(root: Path, body: str, *, host: Host = HOST, **kwargs):
    path = write_config(root, body)
    return build_system([path], host, **kwargs)


class IncludeAndEnvSecurityTests(unittest.TestCase):
    def test_include_root_confines_relative_absolute_and_symlink_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            workspace = base / "ws"
            workspace.mkdir()
            (workspace / "inside.qvmconf").write_text("ram 0,1G\n", encoding="utf-8")
            outside = base / "outside.qvmconf"
            outside.write_text("ram 0,2G\n", encoding="utf-8")
            (workspace / "escape.qvmconf").symlink_to(outside)
            main = workspace / "main.qvmconf"
            main.write_text(
                "system vm\n"
                "@inside.qvmconf\n"
                "@../outside.qvmconf\n"
                f"@{outside}\n"
                "@escape.qvmconf\n",
                encoding="utf-8",
            )
            system = build_system([main], HOST, include_root=workspace)
            self.assertEqual(system.vms[0].ram_bytes, 1024**3)
            parsed = system.parsed_files[0]
            self.assertEqual(len(parsed.parse_errors), 3)
            for error in parsed.parse_errors:
                self.assertIn("outside include root", error)

    def test_include_dag_fanout_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            depth = 25
            for index in range(depth):
                body = (
                    f"@f{index + 1}.qvmconf @f{index + 1}.qvmconf\n"
                    if index < depth - 1
                    else "ram 0,1G\n"
                )
                (workspace / f"f{index}.qvmconf").write_text(body, encoding="utf-8")
            main = workspace / "main.qvmconf"
            main.write_text("system vm\n@f0.qvmconf\n", encoding="utf-8")
            system = build_system([main], HOST, include_root=workspace)
            self.assertLess(len(system.vms[0].memory), 400)
            self.assertTrue(
                any(
                    "include" in error and ("limit" in error or "maximum" in error)
                    for error in system.parsed_files[0].parse_errors
                )
            )

    def test_include_depth_is_limited(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            count = MAX_INCLUDE_DEPTH + 5
            for index in range(count):
                body = (
                    f"@d{index + 1}.qvmconf\n"
                    if index < count - 1
                    else "ram 0,1G\n"
                )
                (workspace / f"d{index}.qvmconf").write_text(body, encoding="utf-8")
            main = workspace / "main.qvmconf"
            main.write_text("system vm\n@d0.qvmconf\n", encoding="utf-8")
            system = build_system([main], HOST, include_root=workspace)
            self.assertTrue(
                any("depth" in error for error in system.parsed_files[0].parse_errors)
            )
            self.assertEqual(system.vms[0].memory, [])

    def test_total_token_cap_stops_expansion(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary)
            included = workspace / "many.qvmconf"
            included.write_text(" ".join("cpu" for _ in range(50)) + "\n", encoding="utf-8")
            main = workspace / "main.qvmconf"
            main.write_text("system vm\n@many.qvmconf\n", encoding="utf-8")
            with mock.patch("qvm_guard.parser.MAX_TOTAL_TOKENS", 10):
                system = build_system([main], HOST, include_root=workspace)
                parsed = system.parsed_files[0]
            self.assertTrue(any("token limit" in error for error in parsed.parse_errors))
            self.assertLessEqual(len(parsed.directives), 12)

    def test_env_substitution_uses_explicit_mapping_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            os.environ["QVM_AUDIT_SECRET"] = "sekrit"
            os.environ["QVM_AUDIT_NAME"] = "env-vm"
            try:
                path = write_config(
                    root,
                    """
                    system $env{QVM_AUDIT_NAME}
                    ram 0,1G
                    load $env{QVM_AUDIT_SECRET}
                    """,
                )
                safe = build_system([path], HOST, env={})
                self.assertEqual(safe.vms[0].name, "$env{QVM_AUDIT_NAME}")
                self.assertEqual(safe.vms[0].loads[0][0], "$env{QVM_AUDIT_SECRET}")

                explicit = build_system(
                    [path],
                    HOST,
                    env={"QVM_AUDIT_NAME": "explicit-vm", "QVM_AUDIT_SECRET": "/img"},
                )
                self.assertEqual(explicit.vms[0].name, "explicit-vm")
                self.assertEqual(explicit.vms[0].loads[0][0], "/img")

                default = build_system([path], HOST)
                self.assertEqual(default.vms[0].name, "env-vm")
                self.assertEqual(default.vms[0].loads[0][0], "sekrit")
            finally:
                os.environ.pop("QVM_AUDIT_SECRET", None)
                os.environ.pop("QVM_AUDIT_NAME", None)

    def test_invalid_utf8_errors_are_handled_cleanly(self) -> None:
        from qvm_guard.parser import parse_file

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bad = root / "bad.qvmconf"
            bad.write_bytes(b"\xff\xfe")
            with self.assertRaises(ValueError):
                parse_file(bad)

            (root / "badinc.qvmconf").write_bytes(b"\xff")
            main = root / "main.qvmconf"
            main.write_text("system vm\n@badinc.qvmconf\n", encoding="utf-8")
            parsed = parse_file(main, include_root=root)
            self.assertTrue(
                any("UTF-8" in error for error in parsed.parse_errors)
            )
            self.assertIn("badinc.qvmconf", " ".join(parsed.parse_errors))


class SuppressionAndParserRobustnessTests(unittest.TestCase):
    def test_suppression_regex_requires_word_boundaries(self) -> None:
        suppressions = scan_suppressions(
            "# qvm-guard: ignore all -- real\n"
            "# qvm-guard: ignore firewall -- bogus\n"
            "# qvm-guard: ignore notQVM015 -- bogus\n"
            "# qvm-guard: ignore QVM015 -- real\n",
            Path("a.qvmconf"),
        )
        self.assertEqual([item.rules for item in suppressions], [("ALL",), ("QVM015",)])
        self.assertEqual([item.line for item in suppressions], [1, 4])

    def test_suppression_scanner_matches_multiline_and_escaped_quote_tokenizer(self) -> None:
        text = (
            'system vm\n'
            'cmdline "say \\"# not a comment\\" \\\n'
            '# still in quote"\n'
            'ram 0,1G # qvm-guard: ignore QVM008 -- trailing\n'
            'cpu\rload /x # qvm-guard: ignore QVM013 -- cr-not-newline\n'
        )
        suppressions = scan_suppressions(text, Path("a.qvmconf"))
        self.assertEqual(len(suppressions), 2)
        self.assertEqual((suppressions[0].rules, suppressions[0].line, suppressions[0].target_line), (("QVM008",), 4, 4))
        self.assertEqual((suppressions[1].rules, suppressions[1].line, suppressions[1].target_line), (("QVM013",), 5, 5))
        tokens = tokenize(text, Path("a.qvmconf"))
        self.assertEqual(tokens[-1].line, 5)

    def test_suppression_on_own_line_targets_next_token_line(self) -> None:
        text = (
            "# qvm-guard: ignore QVM029 -- standalone\n"
            "\n"
            'cmdline "line one\n'
            'line two"\n'
            "ram 0,1G\n"
        )
        suppressions = scan_suppressions(text, Path("a.qvmconf"))
        self.assertEqual(len(suppressions), 1)
        self.assertEqual(suppressions[0].target_line, 3)

    def test_unterminated_quote_is_parse_error(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = write_config(root, 'system vm\ncmdline "unterminated\n', name="u.qvmconf")
            parsed = build_system([path], HOST).parsed_files[0]
            self.assertTrue(any("unterminated" in error for error in parsed.parse_errors))

    def test_option_keywords_as_unquoted_arguments_do_not_spawn_directives(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system = build_config(
                root,
                """
                system vm
                ram 0,1G
                cpu
                    partition system
                    sched 10
                vdev virtio-net
                    name user
                    peer /dev/vdevpeers/vp0
                """,
            )
            self.assertEqual(len(system.vms), 1)
            vm = system.vms[0]
            self.assertEqual(vm.vcpus[0].partition, "system")
            self.assertEqual(vm.vcpus[0].priority, 10)
            self.assertEqual(vm.vdevs[0].name, "user")
            self.assertEqual(vm.vdevs[0].peer, "/dev/vdevpeers/vp0")

    def test_directives_before_system_attach_to_single_vm(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system = build_config(
                root,
                """
                ram 0,1G
                system late
                cpu
                """,
            )
            self.assertEqual(len(system.vms), 1)
            vm = system.vms[0]
            self.assertEqual(vm.name, "late")
            self.assertFalse(vm.system_first)
            self.assertIn("QVM001", {finding.rule_id for finding in lint(system)})

    def test_multiple_system_directives_are_separate_vms_with_fresh_vcpu_indices(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system = build_config(
                root,
                """
                system first
                ram 0,1G
                cpu
                cpu
                system second
                ram 0,2G
                cpu
                """,
            )
            self.assertEqual(len(system.vms), 2)
            first = next(vm for vm in system.vms if vm.name == "first")
            second = next(vm for vm in system.vms if vm.name == "second")
            self.assertEqual([vcpu.index for vcpu in first.vcpus], [0, 1])
            self.assertEqual([vcpu.index for vcpu in second.vcpus], [0])
            self.assertTrue(first.system_first)
            self.assertTrue(second.system_first)
            self.assertEqual(first.ram_bytes, 1024**3)
            self.assertEqual(second.ram_bytes, 2 * 1024**3)

    def test_bare_system_does_not_bypass_qvm001(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system = build_config(root, "system\nram 0,1G\n")
            vm = system.vms[0]
            self.assertFalse(vm.has_system)
            self.assertIn("QVM001", {finding.rule_id for finding in lint(system)})

    def test_empty_directives_do_not_swallow_next_line(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system = build_config(
                root,
                """
                system vm
                ram 0,1G
                vdev
                    loc 0x1000
                pass
                    loc mem:0xfe000000,0x1000,rn
                """,
            )
            vm = system.vms[0]
            self.assertEqual(len(vm.vdevs), 1)
            self.assertEqual(vm.vdevs[0].loc, (0x1000, 0))
            self.assertEqual(len(vm.passthrough), 1)
            self.assertEqual(vm.passthrough[0].locations[0].guest_start, 0xFE000000)

    def test_standalone_blob_types_reset_vdev_cpu_context(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system = build_config(
                root,
                """
                system vm
                ram 0,1G
                cpu cluster _cpu-0 sched 10
                vdev ioapic
                    loc 0xf8000000
                    intr apic
                fdt
                    name blob
                """,
            )
            vm = system.vms[0]
            self.assertEqual(len(vm.vdevs), 1)
            self.assertIsNone(vm.vdevs[0].name)
            fdt = next(d for d in vm.directives if d.option == "fdt")
            self.assertEqual(fdt.context[0].kind, "vm")
            self.assertEqual(len(fdt.context), 1)

    def test_blob_pass_across_include_preserves_source_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            blob = root / "blob.qvmconf"
            blob.write_text("pass\n loc mem:0xfe000000,0x1000,rn\n", encoding="utf-8")
            main = root / "main.qvmconf"
            main.write_text("system vm\nram 0,1G\nacpi @blob.qvmconf\n", encoding="utf-8")
            system = build_system([main], HOST, include_root=root)
            passthrough = system.vms[0].passthrough[0]
            directive = next(d for d in system.vms[0].directives if d.option == "pass")
            self.assertEqual(directive.file, blob.resolve())
            self.assertEqual(directive.line, 1)
            self.assertEqual(passthrough.blob_type, "acpi")


class NumericAndModelIssueTests(unittest.TestCase):
    def test_strict_number_grammar_rejects_non_qnx_forms(self) -> None:
        for token in (
            "-1",
            "-0x10",
            "0d-100",
            "1_000",
            "١٢٣",
            "0d 100",
            " 10",
            "10 ",
            "0x",
            "0d",
            "",
        ):
            with self.subTest(token=token):
                with self.assertRaises(ValueError):
                    parse_number(token)
        self.assertEqual(parse_number("0d10"), 10)
        self.assertEqual(parse_number("0x10"), 16)
        self.assertEqual(parse_number("2G"), 2 * 1024**3)
        self.assertEqual(parse_number("1m", 16), 1024**2)

    def test_ranges_require_positive_lengths(self) -> None:
        for token in ("0,0", "0x1000,0", "0,-1G", "0", "0x10,0x0"):
            with self.subTest(token=token):
                with self.assertRaises(ValueError):
                    parse_range(token)
        self.assertEqual(parse_range("0x1000, 2G"), (0x1000, 2 * 1024**3))
        self.assertEqual(parse_int_list("0, 1"), [0, 1])
        with self.assertRaises(ValueError):
            parse_int_list("0,,1")
        self.assertEqual(parse_length("0x10"), 16)
        self.assertEqual(parse_address("1000"), 0x1000)

    def test_integer_asinfo_values_are_formatted_with_explicit_radix(self) -> None:
        token = resolve_arg(
            "$asinfo_start{ram},$asinfo_length{ram}",
            asinfo={"ram": {"start": 0x80000000, "length": 2 * 1024**3}},
        )
        self.assertEqual(token, "0x80000000,0d2147483648")
        self.assertEqual(parse_range(token), (0x80000000, 2 * 1024**3))

    def test_negative_and_zero_lengths_emit_qvm027_without_corrupting_ram(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system = build_config(
                root,
                """
                system vm
                ram -9663676416
                ram 0,0
                rom 0,-2G
                reserve loc 0xa0000,0
                vdev ioapic
                    loc 0x1000,0
                vdev hpet
                    loc 0xf8008000
                """,
            )
            vm = system.vms[0]
            self.assertEqual(vm.ram_bytes, 0)
            self.assertIsNone(vm.vdevs[0].loc)
            self.assertEqual(vm.vdevs[1].loc, (0xF8008000, 0))
            qvm027 = [finding for finding in lint(system) if finding.rule_id == "QVM027"]
            self.assertEqual(len(qvm027), 5)

    def test_vdev_loc_prefixes_and_issue_line(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = write_config(
                root,
                """
                system vm
                ram 0,1G
                vdev ser8250
                    loc io:0x3f8,8
                vdev foo
                    loc mem:0x1000,0x100
                vdev bad
                    intr apic
                    loc not-a-loc
                """,
            )
            system = build_system([path], HOST)
            vm = system.vms[0]
            self.assertEqual(vm.vdevs[0].loc, (0x3F8, 8))
            self.assertEqual(vm.vdevs[0].loc_kind, "io")
            self.assertEqual(vm.vdevs[1].loc, (0x1000, 0x100))
            self.assertEqual(vm.vdevs[1].loc_kind, "mem")
            self.assertIn("invalid loc value 'not-a-loc'", vm.issues[0][0])
            self.assertEqual(vm.issues[0][2], 9)

    def test_ram_range_allows_space_after_comma(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system = build_config(
                root,
                """
                system vm
                ram 0x80000000, 1G
                """,
            )
            region = system.vms[0].memory[0]
            self.assertEqual(region.resolved_start, 0x80000000)
            self.assertEqual(region.length, 1024**3)

    def test_memory_region_end_and_range_label(self) -> None:
        region = MemoryRegion("ram", 0x1000, 0x200, Path("a"), 1)
        self.assertEqual(region.end, 0x1200)
        self.assertEqual(region.range_label(), "0x1000-0x11ff")
        empty = MemoryRegion("ram", 0x1000, 0, Path("a"), 1)
        self.assertEqual(empty.end, 0x1000)
        self.assertEqual(empty.range_label(), "0x1000")

    def test_format_bytes_negative_values_use_largest_unit(self) -> None:
        self.assertEqual(format_bytes(-1024**3), "-1.0 GiB")
        self.assertEqual(format_bytes(-1024**2), "-1.0 MiB")
        self.assertEqual(format_bytes(-1), "-1 B")
        self.assertEqual(format_bytes(0), "0 B")

    def test_sched_spec_strictness(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system = build_config(
                root,
                """
                system vm
                ram 0,1G
                cpu sched 0d10
                cpu sched 10z
                cpu sched
                cpu sched 15,5,0,0,150 s
                """,
            )
            vcpus = system.vms[0].vcpus
            self.assertEqual(vcpus[0].priority, 10)
            self.assertEqual(vcpus[0].sched_raw, "0d10")
            self.assertIsNone(vcpus[1].priority)
            self.assertEqual(vcpus[1].sched_raw, "10z")
            self.assertIsNone(vcpus[2].priority)
            self.assertEqual(vcpus[2].sched_raw, "")
            self.assertIsNotNone(vcpus[3].sporadic)
            self.assertEqual(vcpus[3].sporadic.max_replenishments, 0)
            self.assertEqual(vcpus[3].sporadic.replenishment_period_us, 0)
            qvm006 = [finding for finding in lint(system) if finding.rule_id == "QVM006"]
            self.assertEqual(len(qvm006), 3)


class PassthroughParsingTests(unittest.TestCase):
    def test_valid_qnx_pass_forms_preserve_host_attrs_and_devid_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system = build_config(
                root,
                """
                system vm
                ram 0,1G
                pass loc mem:0x10000000,0x1000=0xfe000000,rw
                pass intr 57=57,e
                pass
                    devid 0,0x10000
                pass devid:0x100
                pass devid:0x200=devid:0x500
                pass hostdev /dev/hd0
                """,
            )
            vm = system.vms[0]
            loc_pass, intr_pass, devid_block, devid_single, devid_host, hostdev_pass = vm.passthrough
            self.assertEqual(loc_pass.loc.host_start, 0xFE000000)
            self.assertEqual(loc_pass.loc.length, 0x1000)
            self.assertEqual((intr_pass.intr, intr_pass.host_vector), ("57", 57))
            self.assertEqual(devid_block.loc.kind, "devid")
            self.assertEqual(devid_block.loc.guest_start, 0)
            self.assertEqual(devid_block.loc.length, 0x10000)
            self.assertEqual(devid_block.locations[0].length, 0x10000)
            self.assertEqual(devid_single.loc.guest_start, 0x100)
            self.assertEqual(devid_single.loc.length, 1)
            self.assertEqual(devid_host.loc.host_start, 0x500)
            self.assertEqual(hostdev_pass.hostdev, "/dev/hd0")
            self.assertEqual(vm.issues, [])

    def test_pci_bdf_normalization_and_cross_vm_conflict(self) -> None:
        self.assertEqual(parse_pci_bdf("pci:0:1f.0"), (0, 0, 0x1F, 0))
        self.assertEqual(parse_pci_bdf("pci:00:1F.0"), (0, 0, 0x1F, 0))
        self.assertEqual(parse_pci_bdf("pci:1:0:1f.0"), (1, 0, 0x1F, 0))
        self.assertEqual(parse_pci_bdf("pci:0:1f.0,rw"), (0, 0, 0x1F, 0))
        self.assertIsNone(parse_pci_bdf("pci:0:zz.0"))
        self.assertEqual(format_pci_bdf((0, 0, 0x1F, 0)), "0000:00:1f.0")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = write_config(
                root,
                "system a\nram 0,1G\ncpu\npass\n    loc pci:0:1f.0\n",
                name="a.qvmconf",
            )
            second = write_config(
                root,
                "system b\nram 0,1G\ncpu\npass\n    loc pci:00:1F.0\n",
                name="b.qvmconf",
            )
            system = build_system([first, second], HOST)
            conflicts = [finding for finding in lint(system) if finding.rule_id == "QVM009"]
            self.assertTrue(any("Host PCI function" in finding.message for finding in conflicts))

    def test_unparseable_pass_specs_emit_qvm027_issues(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system = build_config(
                root,
                """
                system vm
                ram 0,1G
                pass
                    loc mem:not-a-number,0x100
                    intr 57=not-a-vector
                pass loc pci:0:zz.0
                pass devid:0x10,0
                """,
            )
            system_obj = system.vms[0]
            self.assertGreaterEqual(len(system_obj.issues), 4)
            qvm027 = [finding for finding in lint(system) if finding.rule_id == "QVM027"]
            self.assertGreaterEqual(len(qvm027), 4)

    def test_pass_name_count_and_multiple_locations_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            system = build_config(
                root,
                """
                system vm
                ram 0,1G
                pass
                    name one
                    name two
                    loc mem:0xfe200000,0x1000,rn
                    loc mem:0xfe300000,0x1000,rn
                """,
            )
            passthrough = system.vms[0].passthrough[0]
            self.assertEqual(passthrough.name, "two")
            self.assertEqual(passthrough.name_count, 2)
            self.assertEqual(len(passthrough.locations), 2)
            self.assertEqual(
                [loc.guest_start for loc in passthrough.locations],
                [0xFE200000, 0xFE300000],
            )


class HostAuditTests(unittest.TestCase):
    def test_parse_qnx_dump_leading_zero_masks_umask_and_0X(self) -> None:
        dump = textwrap.dedent(
            """
            Header #Cpu=4
            Cluster: name=_cpu-0-1 cpumask=00000003
            Cluster: name=_cpu-2-3 cpumask=0000000c
            Cluster: name=_cpu-3 cpumask=0X00000008
            umask=0022
            """
        )
        host = parse_qnx_dump(dump)
        self.assertEqual(host.clusters["_cpu-0-1"], [0, 1])
        self.assertEqual(host.clusters["_cpu-2-3"], [2, 3])
        self.assertEqual(host.clusters["_cpu-3"], [3])

    def test_parse_qnx_dump_dedupes_ram_skips_inverted_ranges_and_roundtrips_zero_window(self) -> None:
        dump = textwrap.dedent(
            """
            Header #Cpu=2
            CPU:X86_64 Release:8.0.0 FreeMem:3902MB/4095MB
            0030) 0000000000000000-000000000009ffff o:0018 /memory/isa/ram
            0048) 0000000000000000-000000000009ffff o:0018 /memory/ram
            0060) 0000000001000000-000000000fffffff o:0018 /memory/device/ram
            0078) 0000000010000000-0000000000000000 o:0018 /memory/bad/ram
            APS window size: 0 ms
            """
        )
        host = parse_qnx_dump(dump)
        self.assertEqual(host.memory_bytes, 0xA0000 + 0xF000000)
        self.assertGreater(host.aps_window_us, 0)
        self.assertEqual(host.asinfo["ram"]["length"], "0xa0000")
        with tempfile.TemporaryDirectory() as temporary:
            manifest = Path(temporary) / "host.json"
            write_host_manifest(manifest, host)
            loaded = load_host(manifest)
        self.assertEqual(loaded.aps_window_us, host.aps_window_us)
        self.assertEqual(loaded.memory_bytes, host.memory_bytes)
        self.assertIn("_cpu-1", loaded.clusters)

    def test_load_host_rejects_malformed_schema_with_value_error(self) -> None:
        base = {
            "host": "strict-host",
            "pcpus": 2,
            "memory_bytes": 8 * 1024**3,
            "clusters": {"_cpu-0": [0]},
        }
        bad_payloads = [
            [],
            {**base, "pcpus": None},
            {**base, "pcpus": True},
            {**base, "memory_bytes": float("nan")},
            {**base, "reserve_bytes": -1},
            {**base, "reserve_bytes": 9 * 1024**3},
            {**base, "host": None},
            {**base, "arch": 64},
            {**base, "clusters": None},
            {**base, "clusters": {"_cpu-0": [5]}},
            {**base, "clusters": {"_cpu-0": [True]}},
            {**base, "devices": {"/dev/a": None}},
            {**base, "devices": {"/dev/a": {"type": 3}}},
            {**base, "asinfo": {"ram": None}},
            {**base, "asinfo": {"ram": {"start": True}}},
            {**base, "criticality": {"vm": None}},
            {**base, "aps_partitions": {"p": {"budget_percent": None}}},
            {**base, "aps_partitions": {"p": {"budget_percent": 101}}},
            {**base, "aps_window_us": 0},
        ]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for index, payload in enumerate(bad_payloads):
                with self.subTest(index=index):
                    path = root / f"host{index}.json"
                    path.write_text(json.dumps(payload), encoding="utf-8")
                    with self.assertRaises(ValueError):
                        load_host(path)

    def test_synthetic_host_reserve_never_exceeds_memory(self) -> None:
        host = _synthetic_host()
        self.assertGreaterEqual(host.reserve_bytes, 0)
        self.assertLessEqual(host.reserve_bytes, host.memory_bytes // 2)


if __name__ == "__main__":
    unittest.main()
