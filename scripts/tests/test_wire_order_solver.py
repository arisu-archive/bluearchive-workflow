"""Table-driven offline tests for the pure slot-probe solver against independent FakeGame."""

from __future__ import annotations

import unittest

from scripts.tests.fake_game import FakeGame, FakeTypeSpec as T, SlotSpec as S, cs_doc, make_index
from scripts.wire_order.__main__ import build_report
from scripts.wire_order.solver import verify_all

K = lambda name: ("Sample", "Demo", name)
G = lambda name, kind, **kw: S(name, kind, is_getter=True, **kw)


def _cls(
    name: str, td: int, *lines: str,
    kind: str = "class", attr: str = "GenerateType.Object", mods: str = "public", base: str = "",
) -> str:
    mp = f"\t[MemoryPackable({attr})]\n" if attr else ""
    hdr = f"\t{mods} {kind} {name}{f' : {base}' if base else ''} // TypeDefIndex: {td}\n"
    body = "".join(f"\t\t{ln}\n" for ln in lines)
    return f"{mp}{hdr}\t{{\n{body}\t}}\n"


def _bk(name: str, ty: str, off: str, *, ro: bool = False) -> tuple[str, ...]:
    ro_s = "readonly " if ro else ""
    setter = "" if ro else " [CompilerGenerated] set;"
    return (
        "[CompilerGenerated]", f"private {ro_s}{ty} _{name}_k__BackingField; // {off}",
        f"public {ty} {name} {{ [CompilerGenerated] get;{setter} }}",
    )


class TestSlotProbeSolver(unittest.TestCase):
    def test_positive_cases(self) -> None:
        vt = "GenerateType.VersionTolerant"
        cs = cs_doc(
            _cls("Gauge", 10, "public string PrefabPath; // 0x10", "public int Limit; // 0x18",
                 "public string UIPath { get; }", "public IEnumerable<int> DataParams { get; }",
                 "public IEnumerable<int> DecoParams { get; }")
            + _cls("Wave", 11, "public string Id; // 0x10", "[CompilerGenerated]",
                   "private int _Total_k__BackingField; // 0x18", "public bool IsLast { get; }",
                   "public int Total { [CompilerGenerated] get; [CompilerGenerated] private set; }")
            + _cls("SortRule", 12, "public int Criteria; // 0x00", "public string Param; // 0x08",
                   "public bool IsValid { get; }", kind="struct")
            + _cls("Area", 13, *_bk("H", "int", "0x10"), *_bk("FA", "bool", "0x14", ro=True),
                   *_bk("FB", "bool", "0x15", ro=True))
            + _cls("ThrowDB", 14, "public int Id; // 0x10", "public int Computed { get; }")
            + _cls("FirstUnb", 15, "public Opaque Head; // 0x10", "public int Tail; // 0x18")
            + _cls("MidUnb", 16, "public int A; // 0x10", "public Opaque Mid; // 0x18", "public int B; // 0x20")
            + _cls("PreInit", 17, "public bool Enabled; // 0x10", "public string Tag; // 0x18")
            + _cls("ExplicitObj", 20, "[MemoryPackOrder(1)]", "public string Second; // 0x10",
                   "[MemoryPackOrder(0)]", "public int First; // 0x18")
            + _cls("SparseVT", 21, "[MemoryPackOrder(0)]", "public int Id; // 0x10",
                   "[MemoryPackOrder(3)]", "public bool Flag { get; }",
                   "[MemoryPackOrder(5)]", "public Opaque Unb; // 0x14",
                   "[MemoryPackOrder(10)]", "public string BigText; // 0x18", attr=vt)
            + _cls("ThrowVT", 23, "[MemoryPackOrder(0)]", "public int Id; // 0x10",
                   "[MemoryPackOrder(1)]", "public bool G { get; }", attr=vt)
            + _cls("ThrowVTG", 24, "[MemoryPackOrder(0)]", "public int Id; // 0x10",
                   "[MemoryPackOrder(1)]", "public bool G { get; }", attr=vt)
            + _cls("RawId", 22, "private int uniqueId; // 0x00", "public int kind; // 0x04",
                   "public bool IsValid { get; }", kind="struct")
            + _cls("BaseCmd", 30, "public string Id; // 0x10", "public bool Ready { get; }", mods="public abstract")
            + _cls("ChildA", 31, "public int A; // 0x18", base="BaseCmd")
            + _cls("ChildB", 32, "public int B; // 0x18", base="BaseCmd")
            + _cls("EmptyAbs", 33, "public int X; // 0x10", mods="public abstract")
            + _cls("SkipCol", 34, attr="GenerateType.Collection")
            + _cls("SkipNG", 35, attr="GenerateType.NoGenerate")
        )
        base_k = K("BaseCmd")
        game = FakeGame({
            K("Gauge"): T([G("UIPath", "string", copy_of="PrefabPath"), S("PrefabPath", "string"), S("Limit", "int"),
                           G("DataParams", "list_empty", fixed_getter_val=[]),
                           G("DecoParams", "list_empty", fixed_getter_val=[])]),
            K("Wave"): T([S("Id", "string"), G("IsLast", "bool", fixed_getter_val=False), S("Total", "int")]),
            K("SortRule"): T([G("IsValid", "bool", fixed_getter_val=True), S("Criteria", "int"), S("Param", "string")],
                             is_value_type=True),
            K("Area"): T([S("H", "int"), S("FA", "bool", is_readonly_discard=True),
                          S("FB", "bool", is_readonly_discard=True)]),
            K("ThrowDB"): T([S("Id", "int"), G("Computed", "int")], serialize_throws="NullRef"),
            K("FirstUnb"): T([S("Head", "unbuildable"), S("Tail", "int")]),
            K("MidUnb"): T([S("A", "int"), S("Mid", "unbuildable"), S("B", "int")]),
            K("PreInit"): T([S("Enabled", "bool"), S("Tag", "string")], ctor_defaults={"Enabled": True, "Tag": "x"}),
            K("ExplicitObj"): T([S("First", "int", order=0), S("Second", "string", order=1)]),
            K("SparseVT"): T([S("Id", "int", order=0), G("Flag", "bool", order=3, fixed_getter_val=True),
                              S("Unb", "unbuildable", order=5), S("BigText", "bigstr", order=10)],
                             version_tolerant=True),
            K("ThrowVT"): T([S("Id", "int", order=0), G("G", "bool", order=1)],
                            version_tolerant=True, serialize_throws="NullRef"),
            K("ThrowVTG"): T([S("Id", "int", order=0), G("G", "bool", order=1, fixed_getter_val=True)],
                             version_tolerant=True, member_serialize_throws={"G"}),
            K("RawId"): T(is_value_type=True, is_raw=True, raw_size=8, raw_offsets={"uniqueId": 0, "kind": 4}),
            K("ChildA"): T([G("Ready", "bool", fixed_getter_val=True), S("Id", "string"), S("A", "int")], bases=[base_k]),
            K("ChildB"): T([G("Ready", "bool", fixed_getter_val=True), S("Id", "string"), S("B", "int")], bases=[base_k]),
        })
        summary = verify_all(make_index(cs), game)
        self.assertEqual(summary.errors, [])
        by_t = {r["type"]: r for r in summary.results}
        names = lambda tn: [m["name"] for m in by_t[tn]["members"]]
        evid = lambda tn: [(m["name"], m["evidence"]) for m in by_t[tn]["members"]]
        self.assertEqual(names("Demo.Gauge"), ["UIPath", "PrefabPath", "Limit", "DataParams", "DecoParams"])
        self.assertEqual(dict(evid("Demo.Gauge"))["DataParams"], "property-table")
        self.assertEqual(names("Demo.Wave"), ["Id", "IsLast", "Total"])
        self.assertEqual(names("Demo.SortRule"), ["IsValid", "Criteria", "Param"])
        self.assertEqual([e for _, e in evid("Demo.Area")], ["received", "poke", "poke"])
        self.assertTrue(by_t["Demo.ThrowDB"]["write_check"].startswith("threw:"))
        self.assertTrue(by_t["Demo.ThrowVT"]["write_check"].startswith("threw:"))
        self.assertTrue(by_t["Demo.ThrowVTG"]["write_check"].startswith("threw:"))
        self.assertEqual(evid("Demo.FirstUnb"), [("Head", "elimination"), ("Tail", "received")])
        self.assertEqual(evid("Demo.MidUnb"), [("A", "received"), ("Mid", "elimination"), ("B", "received")])
        self.assertNotIn(K("ExplicitObj"), summary.relocation_orders)
        self.assertEqual(by_t["Demo.SparseVT"]["kind"], "version-tolerant")
        self.assertEqual((names("Demo.RawId"), by_t["Demo.RawId"]["kind"]), (["uniqueId", "kind"], "unmanaged"))
        self.assertEqual(summary.relocation_orders[base_k], [("Ready", True), ("Id", False)])
        self.assertEqual((by_t["Demo.SkipCol"]["kind"], by_t["Demo.SkipNG"]["kind"]), ("skipped", "skipped"))

    def test_unbuildable_with_adjacent_indistinguishable_getters_preserves_order(self) -> None:
        class NoListCand(FakeGame):
            def nondefault_bytes(self, mt: str) -> bytes | None:
                return None if mt == "list_empty" else super().nondefault_bytes(mt)

        cs = cs_doc(_cls(
            "Rec", 62, "public IEnumerable<int> Head; // 0x10", "public bool Tail; // 0x18",
            "public IEnumerable<int> D1 { get; }", "public IEnumerable<int> D2 { get; }",
        ))
        slots = [
            S("Head", "list_empty"), G("D1", "list_empty", fixed_getter_val=[]),
            G("D2", "list_empty", fixed_getter_val=[]), S("Tail", "bool"),
        ]
        summary = verify_all(make_index(cs), NoListCand({K("Rec"): T(slots)}))
        self.assertEqual(summary.errors, [])
        got = [(m["name"], m["evidence"]) for m in summary.results[0]["members"]]
        self.assertEqual(got, [("Head", "elimination"), ("D1", "property-table"), ("D2", "property-table"), ("Tail", "received")])

    def test_negative_cases_fail_closed(self) -> None:
        base_k, plain_k, vt, ab = K("BaseCmd"), K("PlainBase"), "GenerateType.VersionTolerant", "public abstract"
        base_cs = _cls("BaseCmd", 43, "public string Id; // 0x10", "public bool Ready { get; }", mods=ab)
        plain_cs = _cls("PlainBase", 70, "public string Id; // 0x10", "public bool Ready { get; }", attr="", mods=ab)
        sub = lambda n, td, f, b: _cls(n, td, f"public int {f}; // 0x18", base=b)
        cases = [
            ("swapped_stored_fields", _cls("Sw", 40, "public int First; // 0x10", "public int Second; // 0x14"),
             {K("Sw"): T([S("Second", "int"), S("First", "int")])}, "out of expected order"),
            ("n_plus_1_accepted_missing_field", _cls("MF", 41, "public int First; // 0x10"),
             {K("MF"): T([S("First", "int")], accept_extra_member_count=True)}, "N+1"),
            ("n_plus_1_accepted_missing_getter", _cls("MG", 42, "public int First; // 0x10"),
             {K("MG"): T([S("First", "int"), G("Hidden", "bool")])}, "N+1"),
            ("n_plus_1_truncation_not_count_error", _cls("MT", 51, "public int Id; // 0x10"),
             {K("MT"): T([S("Id", "int"), S("BigTail", "bigraw48")], serialize_throws="boom")}, "property-count rejection"),
            ("explicit_order_swaps_field_and_getter",
             _cls("SE", 52, "[MemoryPackOrder(0)]", "public int Sort; // 0x00",
                  "[MemoryPackOrder(1)]", "public bool IsValid { get; }", kind="struct"),
             {K("SE"): T([G("IsValid", "bool", fixed_getter_val=True), S("Sort", "int")], is_value_type=True)},
             "explicit [MemoryPackOrder] mismatch"),
            ("vt_bad_hole_length",
             _cls("VTH", 53, "[MemoryPackOrder(0)]", "public int A; // 0x10",
                  "[MemoryPackOrder(2)]", "public int B; // 0x14", attr=vt),
             {K("VTH"): T([S("A", "int", order=0), S("B", "int", order=2)], version_tolerant=True, vt_bad_hole_len=2)},
             "invalid slot/hole length"),
            ("vt_bad_header_masked_by_throwing_getter",
             _cls("VTM", 64, "[MemoryPackOrder(0)]", "public int Id; // 0x10",
                  "[MemoryPackOrder(1)]", "public bool G { get; }", attr=vt),
             {K("VTM"): T([S("Id", "int", order=0), G("G", "bool", order=1, fixed_getter_val=True)],
                          version_tolerant=True, vt_bad_header_count=3, member_serialize_throws={"G"})},
             "header 3 != expected 2"),
            ("vt_bad_hole_masked_by_throwing_getter",
             _cls("VTHG", 65, "[MemoryPackOrder(0)]", "public int A; // 0x10",
                  "[MemoryPackOrder(2)]", "public bool G { get; }", attr=vt),
             {K("VTHG"): T([S("A", "int", order=0), G("G", "bool", order=2, fixed_getter_val=True)],
                           version_tolerant=True, vt_bad_hole_len=2, member_serialize_throws={"G"})},
             "invalid slot/hole length"),
            ("vt_getter_rejects_sample", _cls("VTG", 54, "[MemoryPackOrder(0)]", "public bool G { get; }", attr=vt),
             {K("VTG"): T([G("G", "bool", order=0, vt_reject_sample=True)], version_tolerant=True)}, "failed"),
            ("vt_two_unbuildable",
             _cls("VT2", 55, "[MemoryPackOrder(0)]", "public Opaque A; // 0x10",
                  "[MemoryPackOrder(1)]", "public Opaque B; // 0x18", attr=vt),
             {K("VT2"): T([S("A", "unbuildable", order=0), S("B", "unbuildable", order=1)], version_tolerant=True)},
             "multiple unbuildable"),
            ("raw_struct_missing_field", _cls("R1", 56, "public float W; // 0x00", kind="struct"),
             {K("R1"): T(is_value_type=True, is_raw=True, raw_size=8, raw_offsets={"W": 0, "H": 4})}, "H"),
            ("raw_struct_bad_offsets",
             _cls("R2", 57, "public int A; // 0x04", "public int B; // 0x00", kind="struct"),
             {K("R2"): T(is_value_type=True, is_raw=True, raw_size=8, raw_offsets={"A": 4, "B": 0})}, "not ascending"),
            ("raw_struct_corrupt_serialize", _cls("R3", 58, "public int A; // 0x00", kind="struct"),
             {K("R3"): T(is_value_type=True, is_raw=True, raw_size=4, raw_offsets={"A": 0}, raw_corrupt_serialize=True)},
             "Serialize mismatch"),
            ("raw_struct_corrupt_deserialize", _cls("R4", 59, "public int A; // 0x00", kind="struct"),
             {K("R4"): T(is_value_type=True, is_raw=True, raw_size=4, raw_offsets={"A": 0}, raw_corrupt_deserialize=True)},
             "roundtrip"),
            ("poke_wrong_slot", _cls("PW", 60, "public int A; // 0x10", *_bk("F", "bool", "0x14", ro=True)),
             {K("PW"): T([S("A", "int"), S("F", "bool", is_readonly_discard=True, wrong_poke_slot=True)])}, "poke check failed"),
            ("unpokeable_readonly_ambiguous",
             _cls("AR", 47, "[CompilerGenerated]", "private readonly string _Tag_k__BackingField; // 0x10",
                  "public int Mid; // 0x18", "public string Tag { [CompilerGenerated] get; }", "public string Alias { get; }"),
             {K("AR"): T([S("Tag", "string", is_readonly_discard=True, pokeable=False), S("Mid", "int"), G("Alias", "string")])},
             "ambiguous discarded slot"),
            ("two_unbuildable_object", _cls("U2", 61, "public Opaque A; // 0x10", "public Opaque B; // 0x18"),
             {K("U2"): T([S("A", "unbuildable"), S("B", "unbuildable")])}, "multiple unbuildable"),
            ("unresolved_unbuildable_getter_swap",
             _cls("AU", 62, "public Opaque Head; // 0x10", "public int Tail; // 0x18", "public Opaque Alias { get; }"),
             {K("AU"): T([S("Head", "unbuildable"), G("Alias", "unbuildable"), S("Tail", "int")])}, "unresolved alternative"),
            ("serialize_throws_ambiguous_non_adjacent_getters",
             _cls("AG", 46, "public int Mid; // 0x10", "public bool G1 { get; }", "public bool G2 { get; }"),
             {K("AG"): T([G("G1", "bool"), S("Mid", "int"), G("G2", "bool")], serialize_throws="boom")}, "multiple valid gap"),
            ("abstract_base_conflict", base_cs + sub("CA", 44, "A", "BaseCmd") + sub("CB", 45, "B", "BaseCmd"),
             {K("CA"): T([G("Ready", "bool", fixed_getter_val=True), S("Id", "string"), S("A", "int")], bases=[base_k]),
              K("CB"): T([S("Id", "string"), G("Ready", "bool", fixed_getter_val=True), S("B", "int")], bases=[base_k])},
             "disagree"),
            ("non_memorypack_base_conflict_updates_failed_count",
             plain_cs + sub("PA", 71, "A", "PlainBase") + sub("PB", 72, "B", "PlainBase"),
             {K("PA"): T([G("Ready", "bool", fixed_getter_val=True), S("Id", "string"), S("A", "int")], bases=[plain_k]),
              K("PB"): T([S("Id", "string"), G("Ready", "bool", fixed_getter_val=True), S("B", "int")], bases=[plain_k])},
             "disagree"),
            ("interleaved_base_and_derived", base_cs + sub("IC", 61, "B", "BaseCmd"),
             {K("IC"): T([S("Id", "string"), S("B", "int"), G("Ready", "bool", fixed_getter_val=True)], bases=[base_k])},
             "interleaves base and derived"),
            ("uninstantiated_abstract_with_getter", _cls("UA", 63, "public bool Ready { get; }", mods="public abstract"),
             {}, "uninstantiated abstract"),
        ]
        for label, body, specs, needle in cases:
            with self.subTest(case=label):
                summary = verify_all(make_index(cs_doc(body)), FakeGame(specs))
                self.assertTrue(summary.errors, msg=f"{label} unexpectedly passed")
                self.assertTrue(any(needle in e for e in summary.errors), msg=f"{label}: {summary.errors}")
                rep = build_report(summary, binary_sha256="a", metadata_sha256="b", moved_by_key={})
                self.assertEqual(rep["summary"]["failed"], len(summary.errors))


if __name__ == "__main__":
    unittest.main()
