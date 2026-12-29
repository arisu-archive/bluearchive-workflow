"""Public il2cpp_* C API wrapper and Game implementation for MemoryPack verification."""

from __future__ import annotations

import re
import struct
from functools import cache
from pathlib import Path
from typing import Any, Iterable

from .guest import Guest, GuestError
from .solver import ManagedError

OBJ_HEADER_SIZE = 16
FIELD_ATTR_STATIC = 0x10
_BACKING_RT_RE = re.compile(r"^<(\w+)>k__BackingField$")
_RAW_SEEDS = {
    "System.Boolean": b"\x01",
    "System.Single": struct.pack("<f", 1.5),
    "System.Double": struct.pack("<d", 1.5),
    "System.DateTime": struct.pack("<Q", 2),
}


class Il2CppGame:
    """Drives the real IL2CPP runtime inside Unicorn via public exported C APIs."""

    def __init__(self, so_path: str | Path, metadata_path: str | Path, *, log: bool = False) -> None:
        self.guest = Guest(so_path, metadata_path, log=log)
        self._a = self.guest.api
        self._exc, self._al = self.guest.malloc(8), self.guest.malloc(8)
        self._union_subtypes: dict[tuple[str, str, str], list[tuple[str, str, str]]] = {}
        self.logs: list[str] = []
        for fn_name in ("resolve_type", "_all_fields", "_null_bytes", "default_bytes", "nondefault_bytes"):
            setattr(self, fn_name, cache(getattr(self, fn_name)))

        self._a("set_data_dir", "/data")
        self._a("init", "IL2CPP Root Domain")
        domain = self._a("domain_get")
        self._a("thread_attach", domain)
        self._a("gc_disable")
        count_ptr = self.guest.malloc(8)
        asms_ptr = self._a("domain_get_assemblies", domain, count_ptr)
        self.images: dict[str, int] = {}
        for i in range(self.guest.r64(count_ptr)):
            img = self._a("assembly_get_image", self.guest.r64(asms_ptr + 8 * i))
            self.images[self._cstr("image_get_name", img)] = img
        self.array_hdr = self._a("array_object_header_size") & 0xFFFFFFFF
        self._register_logger_icalls()
        self._resolve_memorypack_methods()

    def close(self) -> None: self.guest.close()
    def __enter__(self) -> Il2CppGame: return self
    def __exit__(self, *_exc) -> None: self.close()

    def _register_logger_icalls(self) -> None:
        def _icall_log(*args: int) -> int:
            msg_ptr = args[2] if len(args) > 2 else 0
            try:
                n, buf = self.guest.r32(msg_ptr + 16), msg_ptr + 20
                if not (0 < n < 4096):
                    n, buf = self.guest.r32(msg_ptr + 8), self.guest.r64(msg_ptr)
                if 0 < n < 4096:
                    self.logs.append(self.guest.rd(buf, 2 * min(n, 300)).decode("utf-16le", "replace"))
            except Exception:
                self.logs.append("?")
            return 0

        trap = self.guest.alloc_trap("icall_unity_log", _icall_log)
        for name in ("Internal_Log", "Internal_Log_Injected", "Internal_LogException", "Internal_LogException_Injected"):
            self._a("add_internal_call", f"UnityEngine.DebugLogHandler::{name}", trap)

    def _resolve_memorypack_methods(self) -> None:
        mp = self.resolve_type("MemoryPack", "MemoryPack", "MemoryPackSerializer")
        methods = list(self._methods(mp))
        self._m_serialize = next(
            m for m, nm, ps in methods if nm == "Serialize" and len(ps) == 3 and ps[0] == "System.Type" and ps[1] == "System.Object"
        )
        self._m_deserialize_ref = next(
            m for m, nm, ps in methods
            if nm == "Deserialize" and len(ps) == 4 and ps[0] == "System.Type"
            and ps[1].startswith("System.ReadOnlySpan") and "System.Object" in ps[2]
        )

    def _iter_api(self, api_name: str, cls: int) -> Iterable[int]:
        it = self.guest.malloc(8)
        self.guest.w64(it, 0)
        while item := self._a(api_name, cls, it):
            yield item

    def _cstr(self, api_name: str, ptr: int) -> str:
        return self.guest.cs(self._a(api_name, ptr)).decode("utf-8")

    def _type_name(self, cls: int) -> str:
        return self._cstr("type_get_name", self._a("class_get_type", cls))

    def _methods(self, cls: int) -> Iterable[tuple[int, str, list[str]]]:
        for m in self._iter_api("class_get_methods", cls):
            pc = self._a("method_get_param_count", m) & 0xFFFFFFFF
            yield m, self._cstr("method_get_name", m), [self._cstr("type_get_name", self._a("method_get_param", m, i)) for i in range(pc)]

    def _image_for(self, assembly: str) -> int:
        for cand in (assembly, assembly if assembly.endswith(".dll") else f"{assembly}.dll"):
            if cand in self.images:
                return self.images[cand]
        raise KeyError(f"assembly image not found: {assembly}")

    def _class_identity(self, cls: int) -> tuple[str, str, str]:
        img_name = self._cstr("image_get_name", self._a("class_get_image", cls))
        asm = img_name[:-4] if img_name.endswith(".dll") else img_name
        parts, cur = [self._cstr("class_get_name", cls)], cls
        while decl := self._a("class_get_declaring_type", cur):
            cur = decl
            parts.insert(0, self._cstr("class_get_name", cur))
        return asm, self._cstr("class_get_namespace", cur), ".".join(parts)

    def resolve_type(self, assembly: str, namespace: str, nested_name: str) -> int:
        parts = nested_name.split(".")
        cls = self._a("class_from_name", self._image_for(assembly), namespace, parts[0])
        if not cls:
            raise KeyError(f"type not found in runtime: {assembly}/{namespace}/{nested_name}")
        for part in parts[1:]:
            cls = next((x for x in self._iter_api("class_get_nested_types", cls) if self._cstr("class_get_name", x) == part), 0)
            if not cls:
                raise KeyError(f"nested type not found in runtime: {assembly}/{namespace}/{nested_name}")
        return cls

    def register_union_map(self, union_map: dict[tuple[str, str, str], list[tuple[str, str, str]]]) -> None:
        self._union_subtypes = dict(union_map)
        self.nondefault_bytes.cache_clear()

    def initialize_dynamic_unions(self, dump_types: list[Any]) -> list[str]:
        """Invoke unique BeforeSplashScreen registrar in assemblies declaring [NoGenerate] bases."""
        nogenerate = {t.key for t in dump_types if t.memorypack_kind == "no-generate"}
        if not nogenerate:
            return []
        for t in dump_types:
            if not t.is_concrete_memorypack:
                continue
            try:
                hits = set(self.base_chain(self.resolve_type(*t.key))) & nogenerate
            except KeyError:
                continue
            for ng in hits:
                self._union_subtypes.setdefault(ng, []).append(t.key)
        self.nondefault_bytes.cache_clear()

        invoked: list[str] = []
        for asm in sorted({k[0] for k in nogenerate}):
            cands = [
                (t, m)
                for t in dump_types if t.assembly == asm
                for m in t.methods
                if "static" in m.mods and not m.params.strip()
                and any("RuntimeInitializeOnLoadMethod" in a and "BeforeSplashScreen" in a for a in m.attrs)
            ]
            if not cands:
                continue
            if len(cands) > 1:
                raise GuestError(f"Ambiguous dynamic union registrar in assembly {asm}: {', '.join(f'{t.full_name}.{m.name}' for t, m in cands)}")
            t, m = cands[0]
            method_ptr = self._a("class_get_method_from_name", self.resolve_type(*t.key), m.name, 0)
            if not method_ptr:
                raise GuestError(f"Could not resolve registrar method {t.full_name}.{m.name}")
            self.invoke(method_ptr, 0, [])
            invoked.append(f"{t.assembly}/{t.full_name}.{m.name}")
        return invoked

    def invoke(self, method: int, this_ptr: int, args: list[int]) -> int:
        buf = self.guest.malloc(8 * max(len(args), 1))
        for i, v in enumerate(args):
            self.guest.w64(buf + 8 * i, v)
        self.guest.w64(self._exc, 0)
        res = self._a("runtime_invoke", method, this_ptr, buf, self._exc)
        if exc := self.guest.r64(self._exc):
            msg_buf = self.guest.malloc(2048)
            self._a("format_exception", exc, msg_buf, 2048)
            raise ManagedError(self.guest.cs(msg_buf).decode("utf-8", "replace")[:400])
        return res

    def base_chain(self, rt_type: int) -> list[tuple[str, str, str]]:
        chain, cur = [], rt_type
        while cur:
            chain.append(self._class_identity(cur))
            cur = self._a("class_get_parent", cur)
        chain.reverse()
        return chain

    def is_value_type(self, rt_type: int) -> bool: return bool(self._a("class_is_valuetype", rt_type) & 0xFF)
    def is_raw_struct(self, rt_type: int) -> bool: return self.is_value_type(rt_type) and not (self._a("class_has_references", rt_type) & 0xFF)
    def value_size(self, rt_type: int) -> int: return self._a("class_value_size", rt_type, self._al) & 0xFFFFFFFF

    def _all_fields(self, rt_type: int) -> dict[str, tuple[int, int]]:
        chain, cur = [], rt_type
        while cur:
            chain.append(cur)
            cur = self._a("class_get_parent", cur)
        out: dict[str, tuple[int, int]] = {}
        for cls in reversed(chain):
            for f in self._iter_api("class_get_fields", cls):
                if not (self._a("field_get_flags", f) & FIELD_ATTR_STATIC):
                    out[self._cstr("field_get_name", f)] = (
                        self._a("field_get_offset", f) & 0xFFFFFFFF,
                        self._a("class_from_type", self._a("field_get_type", f)),
                    )
        return out

    def _resolve_field(self, rt_type: int, member_name: str) -> tuple[int, int]:
        fields = self._all_fields(rt_type)
        for cand in (f"<{member_name}>k__BackingField", member_name):
            if cand in fields:
                return fields[cand]
        raise KeyError(f"runtime field not found for member {member_name} on {self._class_identity(rt_type)}")

    def instance_fields(self, rt_type: int) -> list[tuple[str, int]]:
        return [(_BACKING_RT_RE.sub(r"\1", raw), off) for raw, (off, _) in self._all_fields(rt_type).items()]

    def _resolve_getter(self, rt_type: int, prop_name: str) -> int:
        cur = rt_type
        while cur:
            if (prop := self._a("class_get_property_from_name", cur, prop_name)) and (getter := self._a("property_get_get_method", prop)):
                return getter
            cur = self._a("class_get_parent", cur)
        raise KeyError(f"runtime getter not found for property {prop_name} on {self._class_identity(rt_type)}")

    def member_type(self, rt_type: int, member_name: str, is_getter: bool) -> int:
        if not is_getter:
            return self._resolve_field(rt_type, member_name)[1]
        return self._a("class_from_type", self._a("method_get_return_type", self._resolve_getter(rt_type, member_name)))

    def serialize(self, rt_type: int, obj_ptr: int) -> bytes:
        ref_type = self._a("type_get_object", self._a("class_get_type", rt_type))
        arr = self.invoke(self._m_serialize, 0, [ref_type, obj_ptr, 0])
        return self.guest.rd(arr + self.array_hdr, self._a("array_length", arr) & 0xFFFFFFFF)

    def deserialize(self, rt_type: int, data: bytes) -> tuple[int, int]:
        buf = self.guest.malloc(max(len(data), 1) + 64)
        if data:
            self.guest.wr(buf, data)
        span, ref_slot = self.guest.malloc(16), self.guest.malloc(8)
        self.guest.wr(span, struct.pack("<QII", buf, len(data), 0))
        self.guest.w64(ref_slot, 0)
        ref_type = self._a("type_get_object", self._a("class_get_type", rt_type))
        ret_boxed = self.invoke(self._m_deserialize_ref, 0, [ref_type, span, ref_slot, 0])
        return self.guest.r64(ref_slot), self.guest.r32(self._a("object_unbox", ret_boxed))

    def _encode_value(self, cls: int, obj_ptr: int) -> bytes:
        return self.guest.rd(obj_ptr + OBJ_HEADER_SIZE, self.value_size(cls)) if self.is_raw_struct(cls) else self.serialize(cls, obj_ptr)

    def _null_bytes(self, cls: int) -> bytes:
        try:
            return self.serialize(cls, 0)
        except ManagedError:
            return b"\xff"

    def default_bytes(self, cls: int) -> bytes:
        if not self.is_value_type(cls):
            return self._null_bytes(cls)
        return bytes(self.value_size(cls)) if self.is_raw_struct(cls) else self.serialize(cls, self._a("object_new", cls))

    def _build_candidates(self, cls: int, depth: int = 0) -> Iterable[int]:
        tname = self._type_name(cls)
        if self.is_value_type(cls):
            obj = self._a("object_new", cls)
            if self.is_raw_struct(cls):
                self.guest.wr(obj + OBJ_HEADER_SIZE, _RAW_SEEDS.get(tname, b"\x01" * self.value_size(cls)))
                yield obj
                return
            hit = False
            for off, fcls in self._all_fields(cls).values():
                if self.is_value_type(fcls) or depth < 3:
                    for sub in self._build_candidates(fcls, depth + 1):
                        if self.is_value_type(fcls):
                            self.guest.wr(obj + off, self.guest.rd(sub + OBJ_HEADER_SIZE, self.value_size(fcls)))
                        else:
                            self.guest.w64(obj + off, sub)
                        hit = True
                        break
            if hit:
                yield obj
            return

        if tname == "System.String":
            yield self._a("string_new", "x")
            return
        if tname.endswith("[]"):
            yield self._a("array_new", self._a("class_get_element_class", cls), 0)
            return
        if (self._a("class_is_abstract", cls) & 0xFF) or (self._a("class_is_interface", cls) & 0xFF):
            for sub_id in self._union_subtypes.get(self._class_identity(cls), ()):
                try:
                    sub_cls = self.resolve_type(*sub_id)
                except KeyError:
                    continue
                if not (self._a("class_is_abstract", sub_cls) & 0xFF):
                    yield self._a("object_new", sub_cls)
            return

        ctor = self._a("class_get_method_from_name", cls, ".ctor", 0)
        obj = self._a("object_new", cls)
        if tname.startswith("System.") and ctor:
            try:
                self.invoke(ctor, obj, [])
            except ManagedError:
                pass
        yield obj
        if ctor and not tname.startswith("System."):
            obj2 = self._a("object_new", cls)
            try:
                self.invoke(ctor, obj2, [])
                yield obj2
            except ManagedError:
                pass

    def nondefault_bytes(self, cls: int) -> bytes | None:
        for cand in self._build_candidates(cls):
            try:
                return self._encode_value(cls, cand) if cand else self._null_bytes(cls)
            except ManagedError:
                continue
        return None

    def distinct_bytes(self, cls: int, base_payload: bytes, slot_index: int) -> bytes:
        tname = self._type_name(cls)
        if self.is_raw_struct(cls) and self.value_size(cls) >= 4 and not tname.startswith("System.Nullable"):
            return bytes([2 + (slot_index % 100)]) * len(base_payload)
        return self.serialize(cls, self._a("string_new", f"s{slot_index}")) if tname == "System.String" else base_payload

    def snapshot(self, rt_type: int, obj_ptr: int, stored_names: list[str]) -> dict[str, Any]:
        snap: dict[str, Any] = {}
        for name in stored_names:
            try:
                snap[name] = self.serialize_member(rt_type, obj_ptr, name, False)
            except ManagedError:
                off, fcls = self._resolve_field(rt_type, name)
                snap[name] = (
                    self.guest.rd(obj_ptr + off, self.value_size(fcls))
                    if self.is_value_type(fcls) else ("ptr", bool(self.guest.r64(obj_ptr + off)))
                )
        return snap

    def serialize_member(self, rt_type: int, obj_ptr: int, member_name: str, is_getter: bool) -> bytes:
        if not is_getter:
            off, fcls = self._resolve_field(rt_type, member_name)
            if self.is_raw_struct(fcls):
                return self.guest.rd(obj_ptr + off, self.value_size(fcls))
            val = self._a("value_box", fcls, obj_ptr + off) if self.is_value_type(fcls) else self.guest.r64(obj_ptr + off)
            return self._encode_value(fcls, val) if val else self._null_bytes(fcls)
        getter = self._resolve_getter(rt_type, member_name)
        ret_cls = self._a("class_from_type", self._a("method_get_return_type", getter))
        val = self.invoke(getter, self._a("object_unbox", obj_ptr) if self.is_value_type(rt_type) else obj_ptr, [])
        return self._encode_value(ret_cls, val) if val else self._null_bytes(ret_cls)

    def new_raw_instance(self, rt_type: int, raw_bytes: bytes) -> int:
        obj = self._a("object_new", rt_type)
        self.guest.wr(obj + OBJ_HEADER_SIZE, raw_bytes)
        return obj

    def read_raw_bytes(self, rt_type: int, obj_ptr: int) -> bytes:
        return self.guest.rd(obj_ptr + OBJ_HEADER_SIZE, self.value_size(rt_type))

    def poke_and_serialize(self, rt_type: int, obj_ptr: int, member_name: str) -> tuple[bytes, bool]:
        off, fcls = self._resolve_field(rt_type, member_name)
        if not self.is_raw_struct(fcls):
            return b"", False
        old = self.guest.rd(obj_ptr + off, self.value_size(fcls))
        self.guest.wr(obj_ptr + off, bytes((1 - b) if b < 2 else (b ^ 1) for b in old))
        try:
            return self.serialize(rt_type, obj_ptr), True
        finally:
            self.guest.wr(obj_ptr + off, old)
