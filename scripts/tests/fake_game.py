"""Independent FakeGame runtime and C# fixture builders for offline wire_order tests."""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from scripts.wire_order.dump import DumpIndex, parse_cs_bytes
from scripts.wire_order.solver import ManagedError

_VARINT_W = {
    0x87: (1, False), 0x86: (1, True), 0x85: (2, False), 0x84: (2, True),
    0x83: (4, False), 0x82: (4, True), 0x81: (8, False), 0x80: (8, True),
}


def indep_encode_varint(n: int) -> bytes:
    """Independent MemoryPack VarInt encoder (not imported from solver.py)."""
    if n < 0x80: return bytes((n,))
    if n < 0x100: return bytes((0x87, n))
    if n < 0x10000: return b"\x85" + n.to_bytes(2, "little")
    return b"\x82" + n.to_bytes(4, "little", signed=True)


def indep_decode_varint(buf: bytes, pos: int = 0) -> tuple[int, int]:
    """Independent MemoryPack VarInt decoder (not imported from solver.py)."""
    if pos >= len(buf): raise ManagedError("truncated VarInt")
    tag = buf[pos]
    if tag < 0x80 or tag >= 0x88: return (tag if tag < 0x80 else tag - 256), pos + 1
    if tag not in _VARINT_W: raise ManagedError(f"bad VarInt tag {tag:#x}")
    w, signed = _VARINT_W[tag]
    if pos + 1 + w > len(buf): raise ManagedError("truncated VarInt payload")
    return int.from_bytes(buf[pos + 1 : pos + 1 + w], "little", signed=signed), pos + 1 + w


def _enc(kind: str, val: Any) -> bytes:
    if kind == "bool": return b"\x01" if val else b"\x00"
    if kind in ("int", "long"): return struct.pack("<i" if kind == "int" else "<q", int(val))
    if kind in ("string", "bigstr"):
        return struct.pack("<i", -1) if val is None else struct.pack("<i", len(raw := str(val).encode("utf-8"))) + raw
    if kind == "list_empty": return struct.pack("<i", -1 if val is None else 0)
    if kind == "unbuildable": return b"\xff" if val is None else b"\x01\x02"
    if kind == "bigraw48": return bytes(val) if isinstance(val, (bytes, bytearray)) else bytes(48)
    raise ValueError(f"unknown kind: {kind}")


def _dec(kind: str, buf: bytes, pos: int) -> tuple[Any, int]:
    if kind == "bool":
        if pos + 1 > len(buf): raise ManagedError("truncated bool")
        return bool(buf[pos]), pos + 1
    if kind in ("int", "long"):
        sz, fmt = (4, "<i") if kind == "int" else (8, "<q")
        if pos + sz > len(buf): raise ManagedError(f"truncated {kind}")
        return struct.unpack_from(fmt, buf, pos)[0], pos + sz
    if kind in ("string", "bigstr"):
        if pos + 4 > len(buf): raise ManagedError("truncated string len")
        if (ln := struct.unpack_from("<i", buf, pos)[0]) == -1: return None, pos + 4
        if ln < 0 or pos + 4 + ln > len(buf): raise ManagedError("invalid string len")
        return buf[pos + 4 : pos + 4 + ln].decode("utf-8"), pos + 4 + ln
    if kind == "list_empty":
        if pos + 4 > len(buf): raise ManagedError("truncated list len")
        if (ln := struct.unpack_from("<i", buf, pos)[0]) in (-1, 0): return (None if ln == -1 else []), pos + 4
        raise ManagedError("unsupported non-empty list")
    if kind == "unbuildable":
        if pos + 1 > len(buf) or buf[pos] != 0xFF: raise ManagedError("unbuildable payload rejected")
        return None, pos + 1
    if kind == "bigraw48":
        if pos + 48 > len(buf): raise ManagedError("insufficient buffer: need 48 bytes")
        return buf[pos : pos + 48], pos + 48
    raise ValueError(f"unknown kind: {kind}")


def _def_val(kind: str) -> Any: return False if kind == "bool" else (0 if kind in ("int", "long") else None)


@dataclass
class SlotSpec:
    name: str
    kind: str
    is_getter: bool = False
    is_readonly_discard: bool = False
    order: int | None = None
    copy_of: str | None = None
    fixed_getter_val: Any = None
    pokeable: bool = True
    wrong_poke_slot: bool = False
    vt_reject_sample: bool = False


@dataclass
class FakeTypeSpec:
    slots: list[SlotSpec] = field(default_factory=list)
    bases: list[tuple[str, str, str]] = field(default_factory=list)
    is_value_type: bool = False
    is_raw: bool = False
    raw_size: int = 0
    raw_offsets: dict[str, int] = field(default_factory=dict)
    raw_corrupt_serialize: bool = False
    raw_corrupt_deserialize: bool = False
    version_tolerant: bool = False
    serialize_throws: str | None = None
    member_serialize_throws: set[str] = field(default_factory=set)
    accept_extra_member_count: bool = False
    ctor_defaults: dict[str, Any] = field(default_factory=dict)
    vt_bad_hole_len: int = 0
    vt_bad_header_count: int | None = None


_NONDEF = {
    "unbuildable": None, "bigraw48": b"\x01" * 48, "bool": _enc("bool", True),
    "int": _enc("int", 11), "long": _enc("long", 101), "string": _enc("string", "x"),
    "bigstr": _enc("bigstr", "A" * 300), "list_empty": _enc("list_empty", []),
}


class FakeGame:
    """Independent fake Game runtime whose wire behavior is declared per test."""

    def __init__(self, specs: dict[tuple[str, str, str], FakeTypeSpec]) -> None: self.specs = specs

    def resolve_type(self, asm: str, ns: str, nested: str) -> tuple[str, str, str]:
        if (key := (asm, ns, nested)) not in self.specs: raise KeyError(key)
        return key

    def base_chain(self, rt: tuple[str, str, str]) -> list[tuple[str, str, str]]:
        return list(self.specs[rt].bases) + [rt]
    def is_raw_struct(self, rt: tuple[str, str, str]) -> bool: return self.specs[rt].is_raw
    def value_size(self, rt: tuple[str, str, str]) -> int: return self.specs[rt].raw_size
    def instance_fields(self, rt: tuple[str, str, str]) -> list[tuple[str, int]]:
        return list(self.specs[rt].raw_offsets.items())
    def member_type(self, rt: tuple[str, str, str], nm: str, _g: bool) -> str:
        return next(s.kind for s in self.specs[rt].slots if s.name == nm)
    def default_bytes(self, mt: str) -> bytes: return _enc(mt, _def_val(mt))
    def nondefault_bytes(self, mt: str) -> bytes | None: return _NONDEF[mt]
    def new_raw_instance(self, _rt: tuple[str, str, str], raw: bytes) -> bytearray: return bytearray(raw)
    def read_raw_bytes(self, _rt: tuple[str, str, str], obj: bytearray) -> bytes: return bytes(obj)
    def snapshot(self, _rt: tuple[str, str, str], obj: dict[str, Any], names: list[str]) -> dict[str, Any]:
        return {nm: obj.get(nm) for nm in names}
    def distinct_bytes(self, mt: str, base_payload: bytes, idx: int) -> bytes:
        return _enc("int", 100 + idx) if mt == "int" else (_enc("string", f"s{idx}") if mt == "string" else base_payload)

    def deserialize(self, rt: tuple[str, str, str], data: bytes) -> tuple[Any, int]:
        spec = self.specs[rt]
        if spec.is_raw:
            if len(data) < spec.raw_size: raise ManagedError("truncated raw struct")
            raw = bytearray(data[: spec.raw_size])
            if spec.raw_corrupt_deserialize and raw: raw[0] ^= 0xFF
            return raw, spec.raw_size
        if not data: raise ManagedError("empty buffer")
        count, obj = data[0], {s.name: _def_val(s.kind) for s in spec.slots if not s.is_getter}
        obj.update(spec.ctor_defaults)
        if spec.version_tolerant:
            pos, lens = 1, []
            for _ in range(count):
                ln, pos = indep_decode_varint(data, pos)
                lens.append(ln)
            by_order = {int(s.order or 0): s for s in spec.slots}
            for idx, ln in enumerate(lens):
                if pos + ln > len(data): raise ManagedError("truncated VT slot")
                chunk, pos = data[pos : pos + ln], pos + ln
                if ln == 0 or (slot := by_order.get(idx)) is None: continue
                if slot.vt_reject_sample: raise ManagedError(f"VT sample rejected for {slot.name}")
                val, used = _dec(slot.kind, chunk, 0)
                if used != ln: raise ManagedError("VT slot length mismatch")
                if not slot.is_getter and not slot.is_readonly_discard: obj[slot.name] = val
            return obj, pos
        if count > len(spec.slots) and not spec.accept_extra_member_count:
            raise ManagedError(f"property count {count} > {len(spec.slots)}")
        pos = 1
        for s in spec.slots[: min(count, len(spec.slots))]:
            val, pos = _dec(s.kind, data, pos)
            if not s.is_getter and not s.is_readonly_discard: obj[s.name] = val
        return obj, pos + (1 if count > len(spec.slots) else 0)

    def _ser_slot(self, s: SlotSpec, obj: dict[str, Any]) -> bytes:
        val = (obj[s.copy_of] if s.copy_of is not None else s.fixed_getter_val) if s.is_getter else obj[s.name]
        return _enc(s.kind, val)

    def serialize_member(self, rt: tuple[str, str, str], obj: dict[str, Any], nm: str, _g: bool) -> bytes:
        spec = self.specs[rt]
        if spec.serialize_throws: raise ManagedError(spec.serialize_throws)
        if nm in spec.member_serialize_throws: raise ManagedError(f"member {nm} getter threw")
        return self._ser_slot(next(x for x in spec.slots if x.name == nm), obj)

    def serialize(self, rt: tuple[str, str, str], obj: Any) -> bytes:
        spec = self.specs[rt]
        if spec.serialize_throws: raise ManagedError(spec.serialize_throws)
        if spec.is_raw: return bytes(obj)[::-1] if spec.raw_corrupt_serialize else bytes(obj)
        if spec.version_tolerant:
            by_order = {int(s.order or 0): s for s in spec.slots}
            count = (max(by_order) + 1) if by_order else 0
            hdr = count if spec.vt_bad_header_count is None else spec.vt_bad_header_count
            parts = [
                self._ser_slot(by_order[i], obj) if i in by_order else bytes(spec.vt_bad_hole_len)
                for i in range(hdr)
            ]
            return bytes([hdr]) + b"".join(indep_encode_varint(len(p)) for p in parts) + b"".join(parts)
        return bytes([len(spec.slots)]) + b"".join(self.serialize_member(rt, obj, s.name, s.is_getter) for s in spec.slots)

    def poke_and_serialize(self, rt: tuple[str, str, str], obj: dict[str, Any], nm: str) -> tuple[bytes, bool]:
        s = next(x for x in self.specs[rt].slots if x.name == nm)
        if not s.pokeable or s.kind not in ("bool", "int", "long"): return b"", False
        if s.wrong_poke_slot:
            base = bytearray(self.serialize(rt, obj))
            base[1] ^= 0xFF
            return bytes(base), True
        old = obj[nm]
        obj[nm] = (not bool(old)) if s.kind == "bool" else (int(old) ^ 1)
        try: return self.serialize(rt, obj), True
        finally: obj[nm] = old


def cs_doc(body: str, *, asm: str = "Sample", ns: str = "Demo") -> bytes:
    return f"// Image 0: {asm}.dll - Assembly: {asm}, Version=0.0.0.0\nnamespace {ns}\n{{\n{body}}}\n".encode("utf-8")


def make_index(*cs_sources: bytes) -> DumpIndex:
    types, by_key = [], {}
    for i, src in enumerate(cs_sources):
        for dt in parse_cs_bytes(src, path=f"mem_{i}.cs"):
            types.append(dt)
            by_key[dt.key] = dt
    return DumpIndex(root=Path("."), types=types, by_key=by_key)
