from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "src"))

from qvm_guard.fixer import (  # noqa: E402
    _replace_affinity,
    _replace_hostdev_value,
    apply_fixes,
    write_fixed,
)
from qvm_guard.host import load_host  # noqa: E402
from qvm_guard.model import build_system  # noqa: E402
from qvm_guard.rules import apply_suppressions, lint  # noqa: E402


def make_host(
    root: Path,
    *,
    pcpus: int = 4,
    memory_bytes: int = 8 * 1024**3,
    reserve_bytes: int = 0,
    arch: str = "x86_64",
    criticality: dict[str, str] | None = None,
    clusters: dict[str, list[int]] | None = None,
    devices: dict[str, dict] | None = None,
    aps_partitions: dict[str, dict] | None = None,
):
    if clusters is None:
        clusters = {f"c{i}": [i] for i in range(pcpus)}
    data = {
        "host": "audit-test",
        "arch": arch,
        "pcpus": pcpus,
        "memory_bytes": memory_bytes,
        "reserve_bytes": reserve_bytes,
        "clusters": clusters,
        "devices": devices or {},
    }
    if criticality is not None:
        data["criticality"] = criticality
    if aps_partitions is not None:
        data["aps_partitions"] = aps_partitions
    host_path = root / "host.json"
    host_path.write_text(json.dumps(data), encoding="utf-8")
    return load_host(host_path)


def write_configs(root: Path, configs: dict[str, str]) -> list[Path]:
    paths: list[Path] = []
    for rel, content in configs.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        paths.append(path)
    return paths


def rule_ids(findings) -> set[str]:
    return {finding.rule_id for finding in findings}


def active_rule_ids(system) -> set[str]:
    active, _ = apply_suppressions(system, lint(system))
    return {finding.rule_id for finding in active}


class IncludeAndLineEditAuditTests(unittest.TestCase):
    def test_include_fix_patches_included_file_without_corrupting_parent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={"safety": "safety", "best": "best-effort"},
            )
            write_configs(
                root,
                {
                    "inc/common.qvmconf": "cpu cluster c0 sched 10\n",
                    "safety.qvmconf": (
                        "system safety\n"
                        "ram 0x100000,1G\n"
                        "load /vm/images/safety.ifs\n"
                        "cpu cluster c0 sched 20\n"
                    ),
                    "best.qvmconf": (
                        "system best\n"
                        "ram 0x100000,1G\n"
                        "load /vm/images/best.ifs\n"
                        "@inc/common.qvmconf\n"
                    ),
                    "vm/images/safety.ifs": "",
                    "vm/images/best.ifs": "",
                },
            )
            sources = [root / "safety.qvmconf", root / "best.qvmconf"]
            system = build_system(sources, host, root=root)
            self.assertIn("QVM004", rule_ids(lint(system)))

            output_dir = root / "fixed"
            result = write_fixed(system, output_dir)

            safety_text = result.patched_files["safety.qvmconf"]
            self.assertTrue(safety_text.startswith("system safety\n"))
            self.assertIn("cpu cluster c0 sched 20", safety_text)
            best_text = result.patched_files["best.qvmconf"]
            self.assertIn("@inc/common.qvmconf", best_text)

            included_out = output_dir / "inc" / "common.qvmconf"
            self.assertTrue(included_out.exists())
            self.assertNotIn("cluster c0", included_out.read_text(encoding="utf-8"))
            self.assertEqual(
                (root / "inc" / "common.qvmconf").read_text(encoding="utf-8"),
                "cpu cluster c0 sched 10\n",
            )

            fixed_system = build_system(result.files, host, root=root)
            fixed_active = active_rule_ids(fixed_system)
            self.assertNotIn("QVM004", fixed_active)
            self.assertNotIn("QVM021", fixed_active)
            self.assertNotIn("QVM028", fixed_active)

    def test_nested_workspace_include_is_copied_and_patched(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(root, criticality={"safety": "safety", "best": "best-effort"})
            write_configs(
                root,
                {
                    "sub/leaf.qvmconf": "    sched 10\n",
                    "sub/common.qvmconf": "cpu cluster c0\n@leaf.qvmconf\n",
                    "safety.qvmconf": "system safety\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 20\n",
                    "best.qvmconf": "system best\nram 0x100000,1G\nload /b\n@sub/common.qvmconf\n",
                },
            )
            system = build_system(
                [root / "safety.qvmconf", root / "best.qvmconf"], host, root=root
            )
            self.assertIn("QVM004", rule_ids(lint(system)))
            result = write_fixed(system, root / "out")
            self.assertTrue((root / "out" / "sub" / "common.qvmconf").exists())
            self.assertTrue((root / "out" / "sub" / "leaf.qvmconf").exists())
            self.assertIn("@sub/common.qvmconf", result.patched_files["best.qvmconf"])
            fixed = build_system(result.files, host, root=root)
            self.assertNotIn("QVM004", active_rule_ids(fixed))
            self.assertNotIn("QVM021", active_rule_ids(fixed))

    def test_inline_hostdev_rewrite_preserves_declaration_tokens_and_comment(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={"safe": "safety", "best": "best-effort"},
                devices={
                    "/dev/hd0": {"type": "block"},
                    "/dev/hd1": {"type": "block"},
                },
            )
            write_configs(
                root,
                {
                    "a_safe.qvmconf": (
                        "system safe\nram 0x100000,1G\nload /a\n"
                        "cpu cluster c0 sched 20\n"
                        "vdev virtio-blk\n    hostdev /dev/hd0\n    name disk-a\n"
                    ),
                    "z_best.qvmconf": (
                        "system best\nram 0x100000,1G\nload /b\n"
                        "cpu cluster c1 sched 10\n"
                        "vdev virtio-blk hostdev /dev/hd0 name disk-b # keep\n"
                    ),
                },
            )
            system = build_system(
                [root / "a_safe.qvmconf", root / "z_best.qvmconf"], host, root=root
            )
            self.assertIn("QVM028", rule_ids(lint(system)))
            result = write_fixed(system, root / "out")
            best_text = result.patched_files["z_best.qvmconf"]
            self.assertIn(
                "vdev virtio-blk hostdev /dev/hd1 name disk-b # keep", best_text
            )
            fixed = build_system(result.files, host, root=root)
            self.assertNotIn("QVM028", active_rule_ids(fixed))

    def test_ordering_repairs_keep_newlines_and_are_scoped_per_vm(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(root)
            single = root / "single.qvmconf"
            single.write_text(
                "system one\nload /a\nram 0x100000,1G", encoding="utf-8"
            )
            system = build_system([single], host, root=root)
            self.assertIn("QVM002", rule_ids(lint(system)))
            result = write_fixed(system, root / "out-single")
            fixed_text = result.patched_files["single.qvmconf"]
            self.assertNotIn("1Gload", fixed_text)
            self.assertIn("ram 0x100000,1G\nload /a", fixed_text)
            self.assertNotIn("QVM027", active_rule_ids(build_system(result.files, host, root=root)))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(root)
            multi = root / "multi.qvmconf"
            multi.write_text(
                "system one\nload /a\nram 0x100000,1G\n"
                "system two\nload /b\nram 0x200000,1G\n",
                encoding="utf-8",
            )
            system = build_system([multi], host, root=root)
            result = write_fixed(system, root / "out")
            text = result.patched_files["multi.qvmconf"]
            self.assertLess(text.index("ram 0x100000,1G"), text.index("load /a"))
            self.assertLess(text.index("ram 0x200000,1G"), text.index("load /b"))
            self.assertLess(text.index("load /a"), text.index("system two"))
            fixed = build_system(result.files, host, root=root)
            self.assertFalse(
                {"QVM002", "QVM007", "QVM027"} & active_rule_ids(fixed)
            )

    def test_qvm029_split_only_for_active_finding_and_avoids_high_collision(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(root)
            config = root / "vm.qvmconf"
            config.write_text(
                "system vm\n"
                "ram 0x80000000,2G # keep comment\n"
                "ram 0x100000000,1G\n"
                "load /a\ncpu\n",
                encoding="utf-8",
            )
            system = build_system([config], host, root=root)
            self.assertIn("QVM029", rule_ids(lint(system)))
            result = write_fixed(system, root / "out")
            text = result.patched_files["vm.qvmconf"]
            self.assertIn("ram 0x80000000,1G # keep comment", text)
            self.assertIn("ram 0x140000000,1G", text)
            fixed = build_system(result.files, host, root=root)
            self.assertFalse({"QVM029", "QVM007"} & rule_ids(lint(fixed)))

    def test_qvm029_bare_ram_split_and_no_clean_config_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(root)
            bare = root / "bare.qvmconf"
            bare.write_text("system vm\nram 4G\nload /a\ncpu\n", encoding="utf-8")
            system = build_system([bare], host, root=root)
            self.assertIn("QVM029", rule_ids(lint(system)))
            result = write_fixed(system, root / "out")
            text = result.patched_files["bare.qvmconf"]
            self.assertIn("ram 0x0,3G", text)
            self.assertIn("ram 0x100000000,1G", text)
            fixed = build_system(result.files, host, root=root)
            self.assertFalse({"QVM029", "QVM007"} & rule_ids(lint(fixed)))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(root)
            clean = root / "clean.qvmconf"
            clean_text = "system vm\nram 0xE8000000,0x16000000\nload /a\ncpu\n"
            clean.write_text(clean_text, encoding="utf-8")
            system = build_system([clean], host, root=root)
            self.assertNotIn("QVM029", rule_ids(lint(system)))
            result = write_fixed(system, root / "out")
            self.assertEqual(result.applied, [])
            self.assertEqual(result.patched_files["clean.qvmconf"], clean_text)

    def test_qvm029_inline_suppression_prevents_split(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(root)
            config = root / "suppressed.qvmconf"
            text = (
                "system vm\n"
                "ram 0x80000000,2G # qvm-guard: ignore QVM029 -- accepted\n"
                "load /a\ncpu\n"
            )
            config.write_text(text, encoding="utf-8")
            system = build_system([config], host, root=root)
            result = write_fixed(system, root / "out")
            self.assertEqual(result.applied, [])
            self.assertEqual(result.patched_files["suppressed.qvmconf"], text)


class VcpuAndHostdevFixAuditTests(unittest.TestCase):
    def test_stale_free_list_does_not_create_new_collision_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={
                    "safe": "safety",
                    "other": "best-effort",
                    "best": "best-effort",
                },
            )
            write_configs(
                root,
                {
                    "a_safe.qvmconf": "system safe\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 20\n",
                    "b_other.qvmconf": "system other\nram 0x100000,1G\nload /a\ncpu cluster c1 sched 5\n",
                    "c_best.qvmconf": "system best\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 10\n",
                },
            )
            system = build_system(
                [root / "a_safe.qvmconf", root / "b_other.qvmconf", root / "c_best.qvmconf"],
                host,
                root=root,
            )
            result = write_fixed(system, root / "out")
            fixed = build_system(result.files, host, root=root)
            self.assertNotIn("QVM004", rule_ids(lint(fixed)))
            by_name = {vm.name: vm for vm in fixed.vms}
            self.assertEqual(by_name["safe"].vcpus[0].pcpus(host), {0})
            self.assertEqual(by_name["other"].vcpus[0].pcpus(host), {1})
            self.assertNotIn(2, {0})
            self.assertNotEqual(by_name["best"].vcpus[0].pcpus(host), {0})
            self.assertNotEqual(by_name["best"].vcpus[0].pcpus(host), {1})

            second = write_fixed(fixed, root / "out2")
            self.assertEqual(second.applied, [])
            self.assertEqual(second.diagnostics, [])
            self.assertEqual(second.diff_text, "")

    def test_safety_vs_safety_and_multi_pcpu_priority_collisions_are_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={"s1": "safety", "s2": "safety"},
            )
            write_configs(
                root,
                {
                    "s1.qvmconf": "system s1\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 20\n",
                    "s2.qvmconf": "system s2\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 10\n",
                },
            )
            system = build_system([root / "s1.qvmconf", root / "s2.qvmconf"], host, root=root)
            self.assertIn("QVM004", rule_ids(lint(system)))
            result = write_fixed(system, root / "out")
            fixed = build_system(result.files, host, root=root)
            self.assertNotIn("QVM004", rule_ids(lint(fixed)))
            second = write_fixed(fixed, root / "out2")
            self.assertEqual(second.applied, [])

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                clusters={"c01": [0, 1], "c2": [2], "c3": [3]},
                criticality={},
            )
            write_configs(
                root,
                {
                    "a.qvmconf": "system a\nram 0x100000,1G\nload /a\ncpu cluster c01 sched 20\n",
                    "b.qvmconf": "system b\nram 0x100000,1G\nload /a\ncpu cluster c01 sched 10\n",
                },
            )
            system = build_system([root / "a.qvmconf", root / "b.qvmconf"], host, root=root)
            self.assertIn("QVM004", rule_ids(lint(system)))
            result = write_fixed(system, root / "out")
            fixed = build_system(result.files, host, root=root)
            self.assertNotIn("QVM004", rule_ids(lint(fixed)))
            by_name = {vm.name: vm for vm in fixed.vms}
            self.assertEqual(by_name["a"].vcpus[0].pcpus(host), {0, 1})
            self.assertEqual(by_name["b"].vcpus[0].pcpus(host), {2})

    def test_mixed_read_only_write_backing_file_is_fixed_and_preserves_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={"safe": "safety", "best": "best-effort"},
                devices={
                    "/dev/a": {"type": "block"},
                    "/dev/b": {"type": "block"},
                },
            )
            write_configs(
                root,
                {
                    "a_safe.qvmconf": (
                        "system safe\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 20\n"
                        "vdev virtio-blk\n    hostdev /dev/a\n    name d1\n"
                    ),
                    "z_best.qvmconf": (
                        "system best\nram 0x100000,1G\nload /a\ncpu cluster c1 sched 10\n"
                        "vdev virtio-blk\n    hostdev </dev/a\n    name d2\n"
                    ),
                },
            )
            system = build_system(
                [root / "a_safe.qvmconf", root / "z_best.qvmconf"], host, root=root
            )
            self.assertIn("QVM028", rule_ids(lint(system)))
            result = write_fixed(system, root / "out")
            self.assertIn("hostdev </dev/b", result.patched_files["z_best.qvmconf"])
            fixed = build_system(result.files, host, root=root)
            self.assertNotIn("QVM028", rule_ids(lint(fixed)))

    def test_floating_and_default_cpu_vcpus_do_not_exhaust_or_corrupt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={
                    "safe_float": "safety",
                    "safe_pin": "safety",
                    "best": "best-effort",
                },
            )
            write_configs(
                root,
                {
                    "a_safe_float.qvmconf": "system safe_float\nram 0x100000,1G\nload /a\ncpu\n",
                    "b_safe_pin.qvmconf": "system safe_pin\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 20\n",
                    "c_best.qvmconf": "system best\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 10\n",
                },
            )
            system = build_system(
                [
                    root / "a_safe_float.qvmconf",
                    root / "b_safe_pin.qvmconf",
                    root / "c_best.qvmconf",
                ],
                host,
                root=root,
            )
            result = write_fixed(system, root / "out")
            self.assertEqual(result.diagnostics, [])
            self.assertTrue(result.applied)
            self.assertEqual(
                result.patched_files["a_safe_float.qvmconf"],
                "system safe_float\nram 0x100000,1G\nload /a\ncpu\n",
            )
            fixed = build_system(result.files, host, root=root)
            by_name = {vm.name: vm for vm in fixed.vms}
            self.assertNotIn(0, by_name["best"].vcpus[0].pcpus(host))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(root, criticality={"safe": "safety", "best": "best-effort"})
            write_configs(
                root,
                {
                    "s.qvmconf": "system safe\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 10\n",
                    "b.qvmconf": "system best\nram 0x100000,1G\nload /a\ncpu sched 20\n",
                },
            )
            system = build_system([root / "s.qvmconf", root / "b.qvmconf"], host, root=root)
            self.assertIn("QVM004", rule_ids(lint(system)))
            result = write_fixed(system, root / "out")
            best_text = result.patched_files["b.qvmconf"]
            self.assertIn("    cluster c1", best_text)
            fixed = build_system(result.files, host, root=root)
            self.assertNotIn("QVM004", rule_ids(lint(fixed)))
            self.assertNotIn("QVM027", rule_ids(lint(fixed)))

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(root, criticality={"safe": "safety", "best": "best-effort"})
            configs = {
                "s.qvmconf": "system safe\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 20\n",
                "b.qvmconf": "system best\nram 0x100000,1G\nload /a\n",
            }
            write_configs(root, configs)
            system = build_system([root / "s.qvmconf", root / "b.qvmconf"], host, root=root)
            result = write_fixed(system, root / "out")
            self.assertEqual(result.applied, [])
            self.assertEqual(result.patched_files["b.qvmconf"], configs["b.qvmconf"])
            self.assertNotIn("cluster", result.patched_files["b.qvmconf"])

    def test_affinity_replacements_handle_multi_token_shadowing_and_backslashes(self) -> None:
        self.assertEqual(
            _replace_affinity("cpu runmask 0, 1 sched 12 # hi", "runmask 2"),
            "cpu runmask 2 sched 12 # hi",
        )
        self.assertEqual(
            _replace_affinity("cpu cluster a b sched 12", "cluster foo\\1"),
            "cpu cluster foo\\1 sched 12",
        )
        self.assertEqual(
            _replace_hostdev_value(
                "vdev virtio-blk hostdev /dev/hd0 name disk-b # keep", "/dev/hd1"
            ),
            "vdev virtio-blk hostdev /dev/hd1 name disk-b # keep",
        )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={"safe": "safety", "best": "best-effort"},
            )
            write_configs(
                root,
                {
                    "s.qvmconf": "system safe\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 20\n",
                    "b.qvmconf": (
                        "system best\nram 0x100000,1G\nload /a\n"
                        "cpu cluster c0 sched 10\n    cluster c1\n"
                    ),
                },
            )
            system = build_system([root / "s.qvmconf", root / "b.qvmconf"], host, root=root)
            result = write_fixed(system, root / "out")
            text = result.patched_files["b.qvmconf"]
            self.assertNotIn("cluster c0", text)
            self.assertEqual(text.count("cluster "), 1)
            fixed = build_system(result.files, host, root=root)
            self.assertNotIn("QVM004", rule_ids(lint(fixed)))
            self.assertNotIn("QVM022", rule_ids(lint(fixed)))
            by_name = {vm.name: vm for vm in fixed.vms}
            self.assertEqual(by_name["best"].vcpus[0].pcpus(host), {1})

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={"safe": "safety", "best": "best-effort"},
            )
            write_configs(
                root,
                {
                    "s.qvmconf": "system safe\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 20\n",
                    "b.qvmconf": "system best\nram 0x100000,1G\nload /a\ncpu runmask 0, 1 sched 10\n",
                },
            )
            system = build_system([root / "s.qvmconf", root / "b.qvmconf"], host, root=root)
            result = write_fixed(system, root / "out")
            text = result.patched_files["b.qvmconf"]
            self.assertNotIn("runmask 0, 1", text)
            fixed = build_system(result.files, host, root=root)
            self.assertNotIn("QVM004", rule_ids(lint(fixed)))

    def test_aps_reprioritize_avoids_new_same_partition_error_and_handles_high_priorities(self) -> None:
        aps = {
            "safety_aps": {"budget_percent": 70},
            "ivi_aps": {"budget_percent": 30},
        }
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={"safe": "safety", "best": "best-effort"},
                aps_partitions=aps,
            )
            write_configs(
                root,
                {
                    "s.qvmconf": (
                        "system safe\nram 0x100000,1G\nload /a\n"
                        "cpu cluster c0 sched 10 partition ivi_aps\n"
                    ),
                    "b.qvmconf": "system best\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 12\n",
                },
            )
            system = build_system([root / "s.qvmconf", root / "b.qvmconf"], host, root=root)
            result = write_fixed(system, root / "out", strategy="reprioritize")
            fixed = build_system(result.files, host, root=root)
            findings = lint(fixed)
            self.assertFalse(
                [f for f in findings if f.rule_id == "QVM030" and f.severity == "error"]
            )
            by_name = {vm.name: vm for vm in fixed.vms}
            self.assertEqual(by_name["safe"].vcpus[0].partition, "safety_aps")
            self.assertEqual(by_name["best"].vcpus[0].partition, "ivi_aps")
            self.assertGreater(
                by_name["safe"].vcpus[0].priority, by_name["best"].vcpus[0].priority
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={"safe": "safety", "best": "best-effort"},
            )
            write_configs(
                root,
                {
                    "s.qvmconf": "system safe\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 70\n",
                    "b.qvmconf": "system best\nram 0x100000,1G\nload /a\ncpu cluster c0\n",
                },
            )
            system = build_system([root / "s.qvmconf", root / "b.qvmconf"], host, root=root)
            result = write_fixed(system, root / "out", strategy="reprioritize")
            fixed = build_system(result.files, host, root=root)
            by_name = {vm.name: vm for vm in fixed.vms}
            self.assertEqual(by_name["safe"].vcpus[0].priority, 70)
            self.assertIsNotNone(by_name["best"].vcpus[0].priority)
            self.assertLess(by_name["best"].vcpus[0].priority, 70)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={"safe": "safety", "best": "best-effort"},
            )
            write_configs(
                root,
                {
                    "s.qvmconf": "system safe\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 12\n",
                    "b.qvmconf": "system best\nram 0x100000,1G\nload /a\ncpu cluster c0\n",
                },
            )
            system = build_system([root / "s.qvmconf", root / "b.qvmconf"], host, root=root)
            result = write_fixed(system, root / "out", strategy="reprioritize")
            fixed = build_system(result.files, host, root=root)
            by_name = {vm.name: vm for vm in fixed.vms}
            self.assertEqual(by_name["safe"].vcpus[0].priority, 12)
            self.assertIsNotNone(by_name["best"].vcpus[0].priority)
            self.assertLess(by_name["best"].vcpus[0].priority, 12)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={"safe": "safety", "best": "best-effort"},
            )
            write_configs(
                root,
                {
                    "s.qvmconf": "system safe\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 70\n",
                    "b.qvmconf": "system best\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 80\n",
                },
            )
            system = build_system([root / "s.qvmconf", root / "b.qvmconf"], host, root=root)
            result = write_fixed(system, root / "out", strategy="reprioritize")
            fixed = build_system(result.files, host, root=root)
            by_name = {vm.name: vm for vm in fixed.vms}
            self.assertGreater(by_name["safe"].vcpus[0].priority, 80)
            self.assertLessEqual(by_name["safe"].vcpus[0].priority, 255)
            self.assertLess(
                by_name["best"].vcpus[0].priority, by_name["safe"].vcpus[0].priority
            )

    def test_ram_trim_reduces_best_effort_before_safety(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                pcpus=2,
                memory_bytes=4 * 1024**3,
                reserve_bytes=0,
                clusters={"c0": [0], "c1": [1]},
                criticality={"safe": "safety", "best": "best-effort"},
            )
            write_configs(
                root,
                {
                    "s.qvmconf": "system safe\nram 3G\nload /a\ncpu cluster c0 sched 20\n",
                    "b.qvmconf": "system best\nram 2G\nload /a\ncpu cluster c1 sched 10\n",
                },
            )
            system = build_system([root / "s.qvmconf", root / "b.qvmconf"], host, root=root)
            self.assertIn("QVM008", rule_ids(lint(system)))
            result = write_fixed(system, root / "out")
            fixed = build_system(result.files, host, root=root)
            by_name = {vm.name: vm for vm in fixed.vms}
            self.assertEqual(by_name["safe"].ram_bytes, 3 * 1024**3)
            self.assertEqual(by_name["best"].ram_bytes, 1 * 1024**3)
            self.assertNotIn("QVM008", rule_ids(lint(fixed)))

    def test_inline_suppressions_are_respected_by_fixer(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={"safe": "safety", "best": "best-effort"},
            )
            configs = {
                "s.qvmconf": "system safe\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 20\n",
                "b.qvmconf": (
                    "system best\nram 0x100000,1G\nload /a\n"
                    "cpu cluster c0 sched 10 # qvm-guard: ignore QVM004 -- accepted\n"
                ),
            }
            write_configs(root, configs)
            system = build_system([root / "s.qvmconf", root / "b.qvmconf"], host, root=root)
            self.assertNotIn("QVM004", active_rule_ids(system))
            result = write_fixed(system, root / "out")
            self.assertEqual(result.applied, [])
            self.assertEqual(result.patched_files["b.qvmconf"], configs["b.qvmconf"])

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                criticality={"safe": "safety", "best": "best-effort"},
                devices={
                    "/dev/a": {"type": "block"},
                    "/dev/b": {"type": "block"},
                },
            )
            configs = {
                "s.qvmconf": (
                    "system safe\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 20\n"
                    "vdev virtio-blk\n    hostdev /dev/a\n    name d1\n"
                ),
                "b.qvmconf": (
                    "system best\nram 0x100000,1G\nload /a\ncpu cluster c1 sched 10\n"
                    "vdev virtio-blk\n"
                    "    hostdev /dev/a # qvm-guard: ignore QVM028 -- accepted\n"
                    "    name d2\n"
                ),
            }
            write_configs(root, configs)
            system = build_system([root / "s.qvmconf", root / "b.qvmconf"], host, root=root)
            self.assertNotIn("QVM028", active_rule_ids(system))
            result = write_fixed(system, root / "out")
            self.assertEqual(result.applied, [])
            self.assertEqual(result.patched_files["b.qvmconf"], configs["b.qvmconf"])


class OutputAndDiagnosticsAuditTests(unittest.TestCase):
    def test_output_collisions_get_unique_names_and_eval_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(root)
            write_configs(
                root,
                {
                    "a/first.qvmconf": "system vm/1\nram 0x100000,1G\nload /a\n",
                    "b/second.qvmconf": "system vm-1\nram 0x100000,1G\nload /a\n",
                },
            )
            system = build_system(
                [root / "a" / "first.qvmconf", root / "b" / "second.qvmconf"],
                host,
                root=root,
            )
            result = write_fixed(system, root / "out")
            self.assertEqual(len(result.files), 2)
            self.assertEqual(len({path.name for path in result.files}), 2)
            systems = {
                path.read_text(encoding="utf-8").splitlines()[0]
                for path in (root / "out").glob("*.qvmconf")
            }
            self.assertEqual(systems, {"system vm/1", "system vm-1"})

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(root)
            write_configs(
                root,
                {
                    "a/site.qvmconf": (
                        "system a1\nram 0x100000,1G\nload /a\n"
                        "system a2\nram 0x200000,1G\nload /a\n"
                    ),
                    "b/site.qvmconf": (
                        "system b1\nram 0x100000,1G\nload /a\n"
                        "system b2\nram 0x200000,1G\nload /a\n"
                    ),
                },
            )
            system = build_system(
                [root / "a" / "site.qvmconf", root / "b" / "site.qvmconf"],
                host,
                root=root,
            )
            result = write_fixed(system, root / "out")
            names = sorted(path.name for path in (root / "out").glob("*.qvmconf"))
            self.assertEqual(len(names), 2)
            self.assertEqual(len(set(names)), 2)
            self.assertEqual(len({path.resolve() for path in result.files}), 2)

    def test_output_directory_equal_to_source_directory_requires_in_place(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(root)
            source = root / "only.qvmconf"
            source.write_text("system only\nload /a\nram 0x100000,1G\n", encoding="utf-8")
            system = build_system([source], host, root=root)
            with self.assertRaises(ValueError) as caught:
                write_fixed(system, root)
            self.assertIn("in-place", str(caught.exception).lower())
            self.assertEqual(sorted(p.name for p in root.glob("*.qvmconf")), ["only.qvmconf"])

            result = write_fixed(system, root, in_place=True)
            self.assertEqual(sorted(p.name for p in root.glob("*.qvmconf")), ["only.qvmconf"])
            self.assertEqual(
                source.read_text(encoding="utf-8"),
                "system only\nram 0x100000,1G\nload /a\n",
            )
            self.assertEqual(len(result.files), 1)
            self.assertEqual(result.files[0].resolve(), source.resolve())

    def test_diagnostics_are_separate_from_applied_and_caller_is_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            host = make_host(
                root,
                pcpus=2,
                clusters={"c0": [0], "c1": [1]},
                criticality={"safe": "safety", "best": "best-effort"},
            )
            write_configs(
                root,
                {
                    "s.qvmconf": (
                        "system safe\nram 0x100000,1G\nload /a\n"
                        "cpu cluster c0 sched 20\ncpu cluster c1 sched 20\n"
                    ),
                    "b.qvmconf": "system best\nram 0x100000,1G\nload /a\ncpu cluster c0 sched 10\n",
                },
            )
            system = build_system([root / "s.qvmconf", root / "b.qvmconf"], host, root=root)
            before_clusters = {
                vm.name: [list(vcpu.clusters) for vcpu in vm.vcpus] for vm in system.vms
            }
            result = write_fixed(system, root / "out")
            self.assertEqual(result.applied, [])
            self.assertTrue(any("Could not move" in item for item in result.diagnostics))
            self.assertEqual(result.diff_text, "")
            after_clusters = {
                vm.name: [list(vcpu.clusters) for vcpu in vm.vcpus] for vm in system.vms
            }
            self.assertEqual(before_clusters, after_clusters)
            fixes_json = json.loads((root / "out" / "fixes.json").read_text(encoding="utf-8"))
            self.assertEqual(fixes_json["applied"], [])
            self.assertTrue(any("Could not move" in item for item in fixes_json["diagnostics"]))

            diagnostics: list[str] = []
            applied = apply_fixes(system, diagnostics=diagnostics)
            self.assertEqual(applied, [])
            self.assertTrue(any("Could not move" in item for item in diagnostics))


if __name__ == "__main__":
    unittest.main()
