"""Offline tests for byte-preserving DiffableCs parsing, relocation, and transactional commit."""

from __future__ import annotations

import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

from scripts.tests.fake_game import FakeGame, FakeTypeSpec, SlotSpec
from scripts.wire_order.__main__ import run_pipeline
from scripts.wire_order.dump import (
    MARKER, DumpError, load_dump_tree, own_lexical_order, own_members, parse_cs_bytes, relocate_type_bytes,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _move_cs(name: str, td: int, *, body: str | None = None) -> bytes:
    inner = body or (
        "\t\t// Fields\n\t\tpublic string Path; // 0x10\n"
        "\t\t// Properties\n\t\tpublic string Alias { get; } // 0x100-0x110 \n"
    )
    return (
        f"\xef\xbb\xbf// Image 0: Sample.dll - Assembly: Sample, Version=0.0.0.0\n"
        f"namespace Demo\n{{\n\t[MemoryPackable(GenerateType.Object)]\n"
        f"\tpublic class {name} // TypeDefIndex: {td}\n\t{{\n{inner}\t}}\n}}\n"
    ).encode("utf-8")


def _alias_spec() -> FakeTypeSpec:
    return FakeTypeSpec([SlotSpec("Alias", "string", is_getter=True, copy_of="Path"), SlotSpec("Path", "string")])


class TestDumpParserAndRelocation(unittest.TestCase):
    def test_parse_open_generic_char_literal_empty_tree_and_cli_help(self) -> None:
        src = (
            b"// Image 1: SampleAsm.dll - Assembly: SampleAsm, Version=0.0.0.0\n"
            b"namespace SampleNs\n{\n\tpublic abstract class BoxBase<T> // TypeDefIndex: 100\n\t{\n"
            b"\t\t[CompilerGenerated]\n\t\tprivate T _val_k__BackingField;\n"
            b"\t\t[MemoryPackInclude]\n\t\tpublic T val { [CompilerGenerated] get; [CompilerGenerated] set; }\n"
            b"\t\t[MemoryPackIgnore]\n\t\tpublic string DebugText { get; }\n\t}\n}\n"
        )
        t = parse_cs_bytes(src, path="BoxBase[T].cs")[0]
        self.assertEqual((t.assembly, t.name, t.is_generic), ("SampleAsm", "BoxBase`1", True))
        stored, getters = own_members(t)
        self.assertEqual(([m.name for m in stored], stored[0].field_offset, getters), (["val"], None, []))

        # Regression: char literal '"' must not open a multiline string eating Count; 'A' is control
        for label, ch in (("double_quote_char", "'\"'"), ("ascii_char_control", "'A'")):
            with self.subTest(char_case=label):
                body = (
                    f"\t\tpublic const char DefaultQuote = {ch};\n"
                    "\t\tpublic int Count; // 0x10\n"
                    '\t\t[Tooltip("example")]\n'
                    "\t\tpublic bool Flag { get; } // 0x100-0x110\n"
                )
                raw = _move_cs("Quoted", 101, body=body)
                dt = parse_cs_bytes(raw, path=f"{label}.cs")[0]
                st, gt = own_members(dt)
                self.assertEqual(([m.name for m in st], [m.name for m in gt]), (["Count"], ["Flag"]))
                self.assertEqual(dt.props[0].attrs, ['[Tooltip("example")]'])
                new_b, moved = relocate_type_bytes(raw, 101, [("Flag", True), ("Count", False)], path=f"{label}.cs")
                self.assertEqual(moved, ["Flag"])
                self.assertEqual(own_lexical_order(parse_cs_bytes(new_b, path=f"{label}.cs")[0]), ["Flag", "Count"])

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DumpError):
                load_dump_tree(Path(tmp))

        cmd = [sys.executable, "-B", str(REPO_ROOT / "scripts" / "wire_order"), "--help"]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        self.assertEqual((proc.returncode, proc.stderr.strip()), (0, ""))
        self.assertIn("--binary", proc.stdout)

    def test_relocation_cases_preserve_format_attributes_and_idempotency(self) -> None:
        cases = [
            (
                "bom_mixed_crlf_multi_attr",
                55,
                (
                    b"\xef\xbb\xbf/*\r\n * Header\r\n */\r\n\r\nusing MemoryPack;\n"
                    b"// Image 0: Sample.dll - Assembly: Sample, Version=0.0.0.0\nnamespace Demo\n{\n"
                    b"\t[MemoryPackable(GenerateType.Object)]\n\tpublic struct Rule // TypeDefIndex: 55\n\t{\n"
                    b'\t\t[Tooltip("criteria")]\n\t\tpublic int Criteria; // 0x00\n'
                    b"\t\tpublic string Param; // 0x08\n\t\n"
                    b"\t\t[JsonIgnore]\n\t\t[CustomTag(1)]\n\t\tpublic bool IsValid { get; } // 0x1000-0x1010 \n"
                    b"\t\t[JsonIgnore]\n\t\tpublic bool IsTrailing { get; } // 0x1010-0x1020 \n\t}\n}\n"
                ),
                [("IsValid", True), ("Criteria", False), ("Param", False), ("IsTrailing", True)],
                ["IsValid"],
                {"IsValid": ["[JsonIgnore]", "[CustomTag(1)]"], "IsTrailing": ["[JsonIgnore]"]},
            ),
            (
                "forward_move_too_early", 70,
                _move_cs("UiSet", 70, body=(
                    "\t\tpublic string UIPath { get; } // 0x100-0x110\n"
                    "\t\tpublic string PrefabPath; // 0x10\n\t\tpublic int Data; // 0x18\n"
                )),
                [("PrefabPath", False), ("Data", False), ("UIPath", True)], ["UIPath"], {"UIPath": []},
            ),
            (
                "blank_line_and_line_comment_in_attr",
                72,
                _move_cs(
                    "Rule", 72,
                    body=(
                        '\t\t[Tooltip("c")]\n\t\tpublic int Criteria; // 0x00\n\t\n'
                        "\t\t[JsonIgnore]\n\t\n\t\t// keep\n\t\tpublic bool IsValid { get; } // 0x100-0x110 \n"
                        "\t\t[JsonIgnore]\n\t\tpublic bool Trailing { get; } // 0x110-0x120 \n"
                    ),
                ),
                [("IsValid", True), ("Criteria", False), ("Trailing", True)],
                ["IsValid"],
                {"IsValid": ["[JsonIgnore]"], "Trailing": ["[JsonIgnore]"]},
            ),
            (
                "multiline_block_comment_in_attr",
                73,
                _move_cs(
                    "Rule", 73,
                    body=(
                        '\t\t[Tooltip("c")]\n\t\tpublic int Criteria; // 0x00\n\t\n'
                        "\t\t[JsonIgnore]\n\t\t/*\n\t\t   indented inside comment\n\t\t   no leading star\n\t\t*/\n"
                        "\t\tpublic bool IsValid { get; } // 0x100-0x110 \n"
                        "\t\t[JsonIgnore]\n\t\tpublic bool Trailing { get; } // 0x110-0x120 \n"
                    ),
                ),
                [("IsValid", True), ("Criteria", False), ("Trailing", True)],
                ["IsValid"],
                {"IsValid": ["[JsonIgnore]"], "Trailing": ["[JsonIgnore]"]},
            ),
        ]
        for label, td, raw, order, exp_moved, exp_prop_attrs in cases:
            with self.subTest(case=label):
                new_bytes, moved = relocate_type_bytes(raw, td, order, path=f"{label}.cs")
                self.assertEqual(moved, exp_moved)
                self.assertEqual(new_bytes.startswith(b"\xef\xbb\xbf"), raw.startswith(b"\xef\xbb\xbf"))
                self.assertEqual(new_bytes.count(b"\r\n"), raw.count(b"\r\n"))
                self.assertEqual(new_bytes.count(MARKER), len(exp_moved))
                reparsed = parse_cs_bytes(new_bytes, path=f"{label}.cs")[0]
                self.assertEqual(own_lexical_order(reparsed), [n for n, _ in order])
                self.assertEqual({p.name: p.attrs for p in reparsed.props}, exp_prop_attrs)
                self.assertEqual(relocate_type_bytes(new_bytes, td, order, path=f"{label}.cs"), (new_bytes, []))

    def test_backing_field_anchor_nested_isolation_and_zero_edit_mismatch(self) -> None:
        raw = (
            b"\xef\xbb\xbf// Image 0: Sample.dll - Assembly: Sample, Version=0.0.0.0\nnamespace Demo\n{\n"
            b"\t[MemoryPackable(GenerateType.Object)]\n\tpublic class Outer // TypeDefIndex: 200\n\t{\n"
            b"\t\tpublic string Id; // 0x10\n\t\t[CompilerGenerated]\n"
            b"\t\tprivate int _Count_k__BackingField; // 0x18\n"
            b"\t\tpublic bool IsDone { get; } // 0x2000-0x2010 \n"
            b"\t\tpublic int Count { [CompilerGenerated] get; [CompilerGenerated] private set; } // 0x2010-0x2020\n"
            b"\t\t[MemoryPackable(GenerateType.Object)]\n\t\tpublic class Inner // TypeDefIndex: 201\n\t\t{\n"
            b"\t\t\tpublic int Count; // 0x10\n\t\t\tpublic bool IsDone { get; } // 0x3000-0x3010 \n\t\t}\n\t}\n}\n"
        )
        new_bytes, moved = relocate_type_bytes(raw, 200, [("Id", False), ("IsDone", True), ("Count", False)], path="Outer.cs")
        self.assertEqual(moved, ["IsDone"])
        expected_snip = b"public bool IsDone { get; } // 0x2000-0x2010 // wire-order: verified\n\t\t[CompilerGenerated]\n"
        self.assertIn(expected_snip, new_bytes)
        by_td = {t.type_def_index: t for t in parse_cs_bytes(new_bytes, path="Outer.cs")}
        orders = (own_lexical_order(by_td[200]), own_lexical_order(by_td[201]))
        self.assertEqual(orders, (["Id", "IsDone", "Count"], ["Count", "IsDone"]))

        bad = _move_cs("TwoFields", 71, body="\t\tpublic int A; // 0x10\n\t\tpublic int B; // 0x14\n")
        with self.assertRaises(DumpError):
            relocate_type_bytes(bad, 71, [("B", False), ("A", False)], path="TwoFields.cs")

    def test_transactional_failure_modes_leave_originals_untouched_and_zero_moved(self) -> None:
        orig_first, orig_second = _move_cs("First", 1), _move_cs("Second", 2)
        unsup = (
            b"\xef\xbb\xbf// Image 0: Sample.dll - Assembly: Sample, Version=0.0.0.0\nnamespace Demo\n{\n"
            b"\t[MemoryPackable(GenerateType.CircularReference)]\n\tpublic class Bad // TypeDefIndex: 2\n\t{\n"
            b"\t\tpublic int X; // 0x10\n\t}\n}\n"
        )

        def _prep(tmp: str, b1: bytes, b2: bytes, n2: str = "Second.cs") -> tuple[Path, Path, Path, Path]:
            root = Path(tmp) / "DiffableCs" / "Sample"
            root.mkdir(parents=True)
            p1, p2, rep = root / "First.cs", root / n2, Path(tmp) / "wire-order.json"
            p1.write_bytes(b1)
            p2.write_bytes(b2)
            return root, p1, p2, rep

        with self.subTest(mode="verify_error"), tempfile.TemporaryDirectory() as tmp:
            _, p1, p2, rep = _prep(tmp, orig_first, unsup, "Bad.cs")
            idx = load_dump_tree(Path(tmp) / "DiffableCs")
            game = FakeGame({("Sample", "Demo", "First"): _alias_spec()})
            rc, report = run_pipeline(idx, game, binary_sha256="a", metadata_sha256="b", report_path=rep)
            self.assertEqual((rc, report["summary"]["moved"], p1.read_bytes(), p2.read_bytes()), (1, 0, orig_first, unsup))
            self.assertGreater(json.loads(rep.read_text(encoding="utf-8"))["summary"]["failed"], 0)
            self.assertEqual(list(Path(tmp).rglob(".wire_order_*")), [])

        with self.subTest(mode="vanished_file"), tempfile.TemporaryDirectory() as tmp:
            _, p1, p2, rep = _prep(tmp, orig_first, _move_cs("Second", 2, body="\t\tpublic int A; // 0x10\n"))
            idx = load_dump_tree(Path(tmp) / "DiffableCs")
            p2.unlink()
            specs = {
                ("Sample", "Demo", "First"): _alias_spec(),
                ("Sample", "Demo", "Second"): FakeTypeSpec([SlotSpec("A", "int")]),
            }
            rc, report = run_pipeline(idx, FakeGame(specs), binary_sha256="a", metadata_sha256="b", report_path=rep)
            self.assertEqual((rc, report["summary"]["moved"], p1.read_bytes()), (1, 0, orig_first))
            self.assertTrue(all(t["moved"] == [] for t in report["types"]))
            self.assertEqual(list(Path(tmp).rglob(".wire_order_*")), [])

        with self.subTest(mode="readonly_dir"), tempfile.TemporaryDirectory() as tmp:
            dir_a, dir_b = Path(tmp) / "DiffableCs" / "Sample" / "A", Path(tmp) / "DiffableCs" / "Sample" / "B"
            rep = Path(tmp) / "wire-order.json"
            dir_a.mkdir(parents=True)
            dir_b.mkdir(parents=True)
            pa, pb = dir_a / "First.cs", dir_b / "Second.cs"
            pa.write_bytes(orig_first)
            pb.write_bytes(orig_second)
            idx = load_dump_tree(Path(tmp) / "DiffableCs")
            game = FakeGame({("Sample", "Demo", "First"): _alias_spec(), ("Sample", "Demo", "Second"): _alias_spec()})
            os.chmod(dir_b, 0o555)
            try:
                rc, report = run_pipeline(idx, game, binary_sha256="a", metadata_sha256="b", report_path=rep)
            finally:
                os.chmod(dir_b, 0o755)
            got = (rc, report["summary"]["moved"], pa.read_bytes(), pb.read_bytes())
            self.assertEqual(got, (1, 0, orig_first, orig_second))
            self.assertEqual([p.name for p in dir_a.iterdir()], ["First.cs"])
            self.assertEqual(list(Path(tmp).rglob(".wire_order_*")), [])

        for target_kind in ("second_cs", "report"):
            with self.subTest(mode=f"replace_fail_{target_kind}"), tempfile.TemporaryDirectory() as tmp:
                root, pa, pb, rep = _prep(tmp, orig_first, orig_second)
                idx = load_dump_tree(Path(tmp) / "DiffableCs")
                game = FakeGame({("Sample", "Demo", "First"): _alias_spec(), ("Sample", "Demo", "Second"): _alias_spec()})
                real_replace, state = os.replace, {"cs_n": 0, "rep_hit": False}

                def flaky(src: str, dst: Path | str) -> None:
                    if target_kind == "second_cs" and str(dst).endswith(".cs"):
                        state["cs_n"] += 1
                        if state["cs_n"] == 2: raise PermissionError("sim 2nd cs fail")
                    elif target_kind == "report" and Path(dst) == rep and not state["rep_hit"]:
                        state["rep_hit"] = True
                        raise PermissionError("sim report fail")
                    real_replace(src, dst)

                with mock.patch("os.replace", side_effect=flaky):
                    rc, report = run_pipeline(idx, game, binary_sha256="a", metadata_sha256="b", report_path=rep)
                got = (rc, report["summary"]["moved"], pa.read_bytes(), pb.read_bytes())
                self.assertEqual(got, (1, 0, orig_first, orig_second))
                self.assertEqual(sorted(p.name for p in root.iterdir()), ["First.cs", "Second.cs"])
                self.assertEqual(list(Path(tmp).rglob(".wire_order_*")), [])
                self.assertEqual(json.loads(rep.read_text(encoding="utf-8"))["summary"]["moved"], 0)


if __name__ == "__main__":
    unittest.main()
