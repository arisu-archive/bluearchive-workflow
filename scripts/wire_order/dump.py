"""Byte-preserving DiffableCs scanner, MemoryPack member model, and getter relocator."""

from __future__ import annotations

import os, re
from dataclasses import dataclass, field
from pathlib import Path

MARKER = b"// wire-order: verified"
_COMMENT_RE = re.compile(r"'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|//[^\n]*|/\*[\s\S]*?(?:\*/|$)")
_IMAGE_RE = re.compile(r"^//\s*Image\s+\d+:\s*([^\s/]+?)(?:\.dll)?\s+-", re.MULTILINE)
_NS_RE = re.compile(r"^namespace\s+([\w.]+)", re.MULTILINE)
_TYPE_RE = re.compile(r"\b(class|struct|interface|enum)\s+([\w`]+(?:<[^>{:]*>)?)")
_TYPEDEF_RE = re.compile(r"//\s*TypeDefIndex:\s*(\d+)\s*$")
_HEX_OFF_RE = re.compile(r"//\s*0x([0-9A-Fa-f]+)\s*$")
_BACKING_RE = re.compile(r"^_(\w+)_k__BackingField$")
_MP_ATTR_RE = re.compile(r"\bMemoryPackable(?:\(([^)]*)\))?")
_MP_ORDER_RE = re.compile(r"\bMemoryPackOrder\(\s*(\d+)\s*\)")
_MP_UNION_RE = re.compile(r"\bMemoryPackUnion\(\s*\d+\s*,\s*typeof\(\s*([\w.<>]+)\s*\)\s*\)")
_B_EOL_RE = re.compile(rb"(\r?\n)$")
_FMODS = "public|private|protected|internal|static|readonly|const|volatile|new|unsafe|fixed"
_PMODS = f"{_FMODS}|virtual|override|abstract|sealed|extern"
_PROP_RE = re.compile(rf"^((?:(?:{_PMODS})\s+)*)(.+?)\s+([\w.\[\]]+)\s*\{{([^}}]*)\}}")
_FIELD_RE = re.compile(rf"^((?:(?:{_FMODS})\s+)*)(.+?)\s+(\w+)(?:\s*=[^;]*)?;$")
_MP_KINDS = {
    "": "object", "GenerateType.Object": "object", "GenerateType.VersionTolerant": "version-tolerant",
    "GenerateType.Collection": "collection", "GenerateType.NoGenerate": "no-generate",
    "GenerateType.CircularReference": "circular-reference",
}


class DumpError(Exception):
    """Error parsing DiffableCs declarations or verifying a relocation edit."""


@dataclass(slots=True)
class Decl:
    kind: str
    name: str
    mods: list[str]
    attrs: list[str]
    line: int
    start: int
    accessors: str = ""
    params: str = ""
    offset: int | None = None


@dataclass(slots=True)
class MemberDecl:
    name: str
    storage: str
    declared_in: str
    declared_key: tuple[str, str, str]
    order: int | None
    lexical_line: int
    is_readonly_prop: bool = False
    field_offset: int | None = None
    @property
    def is_getter(self) -> bool: return self.storage == "getter"
    @property
    def is_stored(self) -> bool: return self.storage in ("field", "backed")


@dataclass
class DumpType:
    assembly: str
    namespace: str
    kind: str
    raw_name: str
    name: str
    nested_name: str
    mods: list[str]
    type_def_index: int
    path: str
    attrs: list[str] = field(default_factory=list)
    decls: list[Decl] = field(default_factory=list)
    is_generic: bool = False
    @property
    def key(self) -> tuple[str, str, str]: return (self.assembly, self.namespace, self.nested_name)
    @property
    def full_name(self) -> str:
        return f"{self.namespace}.{self.nested_name}" if self.namespace else self.nested_name
    @property
    def fields(self) -> list[Decl]: return [d for d in self.decls if d.kind == "field"]
    @property
    def props(self) -> list[Decl]: return [d for d in self.decls if d.kind == "prop"]
    @property
    def methods(self) -> list[Decl]: return [d for d in self.decls if d.kind == "method"]
    @property
    def is_memorypackable(self) -> bool: return self.memorypack_kind is not None
    @property
    def is_abstract(self) -> bool: return "abstract" in self.mods or self.kind == "interface"
    @property
    def memorypack_kind(self) -> str | None:
        for attr in self.attrs:
            if m := _MP_ATTR_RE.search(attr):
                return _MP_KINDS.get((arg := (m.group(1) or "").strip()), f"unknown:{arg}")
        return None
    @property
    def is_concrete_memorypack(self) -> bool:
        return (
            self.memorypack_kind in ("object", "version-tolerant")
            and self.kind in ("class", "struct") and "abstract" not in self.mods and not self.is_generic
        )
    def union_targets(self) -> list[str]: return [t for a in self.attrs for t in _MP_UNION_RE.findall(a)]


def has_attr(attrs: list[str], name: str) -> bool: return any(re.search(rf"\b{re.escape(name)}\b", a) for a in attrs)
def parse_explicit_order(attrs: list[str]) -> int | None:
    return next((int(m.group(1)) for a in attrs if (m := _MP_ORDER_RE.search(a))), None)


def _arity_name(raw_name: str) -> tuple[str, bool]:
    if "<" not in raw_name or not raw_name.endswith(">"): return raw_name, False
    base, params = raw_name.split("<", 1)
    depth, arity = 0, 1
    for ch in params[:-1]:
        depth += (ch == "<") - (ch == ">")
        arity += ch == "," and depth == 0
    return f"{base}`{arity}", True


def _parse_decl(code: str, raw_line: str, attrs: list[str], line_idx: int, start_ln: int) -> Decl | None:
    if "(" not in code.split("{", 1)[0] and (m := _PROP_RE.match(code)):
        return Decl("prop", m.group(3), m.group(1).split(), list(attrs), line_idx, start_ln, accessors=m.group(4))
    if "(" not in code and "{" not in code and (m := _FIELD_RE.match(code)):
        off = int(om.group(1), 16) if (om := _HEX_OFF_RE.search(raw_line)) else None
        return Decl("field", m.group(3), m.group(1).split(), list(attrs), line_idx, start_ln, offset=off)
    if "(" in code and ")" in code and (code.endswith(";") or "where " in code):
        paren = code.index("(")
        if len(toks := code[:paren].strip().split()) >= 2:
            params = code[paren + 1 : code.rfind(")")].strip()
            return Decl("method", toks[-1], toks[:-1], list(attrs), line_idx, start_ln, params=params)
    return None


def parse_cs_bytes(data: bytes, path: str = "<memory>", default_assembly: str = "") -> list[DumpType]:
    """Parse all type declarations from a DiffableCs C# file."""
    text = data.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    assembly = m.group(1) if (m := _IMAGE_RE.search(text)) else default_assembly
    namespace = m.group(1) if (m := _NS_RE.search(text)) else ""
    clean = _COMMENT_RE.sub(lambda m: m.group(0) if m.group(0)[0] in "\"'" else "\n" * m.group(0).count("\n"), text)
    out, stack, attrs, attr_start = [], [], [], None
    for idx, (raw_line, clean_line) in enumerate(zip(text.split("\n"), clean.split("\n"))):
        code = clean_line.strip()
        if not code or code == "{": continue
        ind = len(raw_line) - len(raw_line.lstrip("\t"))
        while stack and ind <= stack[-1][0]: stack.pop()
        if code.startswith("[") and code.endswith("]"):
            attr_start = idx if attr_start is None else attr_start
            attrs.append(code)
            continue
        if not code.startswith("}"):
            if td_m := _TYPEDEF_RE.search(raw_line):
                if tm := _TYPE_RE.search(code):
                    arity, is_gen = _arity_name(tm.group(2))
                    nested = ".".join([e[1].name for e in stack] + [arity])
                    dt = DumpType(
                        assembly, namespace, tm.group(1), tm.group(2), arity, nested,
                        code[: tm.start()].split(), int(td_m.group(1)), path, list(attrs),
                        is_generic=is_gen or any(e[1].is_generic for e in stack),
                    )
                    out.append(dt)
                    stack.append((ind, dt))
            elif stack and ind == stack[-1][0] + 1 and stack[-1][1].kind != "enum":
                start_ln = idx if attr_start is None else attr_start
                if decl := _parse_decl(code, raw_line, attrs, idx, start_ln):
                    stack[-1][1].decls.append(decl)
        attrs, attr_start = [], None
    return out


def own_members(dt: DumpType) -> tuple[list[MemberDecl], list[MemberDecl]]:
    props_by_name, stored, getters, used = {p.name: p for p in dt.props}, [], [], set()
    _keep = lambda ms, ats: not has_attr(ats, "MemoryPackIgnore") and ("public" in ms or has_attr(ats, "MemoryPackInclude"))
    _mk = lambda nm, st, o, ln, ro, off=None: MemberDecl(nm, st, dt.full_name, dt.key, o, ln, ro, off)
    for f in dt.fields:
        if "static" in f.mods or "const" in f.mods: continue
        if bm := _BACKING_RE.match(f.name):
            used.add(bm.group(1))
            p = props_by_name.get(bm.group(1))
            if p and "get;" in p.accessors and "override" not in p.mods and _keep(p.mods, p.attrs + f.attrs):
                ord_v = po if (po := parse_explicit_order(p.attrs)) is not None else parse_explicit_order(f.attrs)
                stored.append(_mk(p.name, "backed", ord_v, f.line, "set;" not in p.accessors, f.offset))
        elif _keep(f.mods, f.attrs):
            stored.append(_mk(f.name, "field", parse_explicit_order(f.attrs), f.line, "readonly" in f.mods, f.offset))
    for p in dt.props:
        skip = p.name in used or "static" in p.mods or "override" in p.mods or "[" in p.name or "." in p.name
        if not skip and "get;" in p.accessors and _keep(p.mods, p.attrs):
            getters.append(_mk(p.name, "getter", parse_explicit_order(p.attrs), p.line, True))
    return stored, getters


def raw_instance_fields(dt: DumpType) -> list[MemberDecl]:
    out = []
    for f in dt.fields:
        if "static" not in f.mods and "const" not in f.mods:
            nm = bm.group(1) if (bm := _BACKING_RE.match(f.name)) else f.name
            out.append(MemberDecl(nm, "raw", dt.full_name, dt.key, None, f.line, "readonly" in f.mods, f.offset))
    return out


def own_lexical_order(dt: DumpType) -> list[str]:
    stored, getters = own_members(dt)
    return [m.name for m in sorted(stored + getters, key=lambda m: m.lexical_line)]


@dataclass
class DumpIndex:
    root: Path
    types: list[DumpType]
    by_key: dict[tuple[str, str, str], DumpType]
    files_by_stem: dict[tuple[str, str], list[Path]] = field(default_factory=dict)

    def get_type(self, key: tuple[str, str, str]) -> DumpType | None:
        if (dt := self.by_key.get(key)) is not None: return dt
        asm, _ns, nested = key
        stem = nested.split(".", 1)[0].split("`", 1)[0].lower()
        for fpath in self.files_by_stem.pop((asm, stem), ()):
            for parsed in parse_cs_bytes(fpath.read_bytes(), path=str(fpath), default_assembly=asm):
                if parsed.key not in self.by_key:
                    self.by_key[parsed.key] = parsed
                    self.types.append(parsed)
        return self.by_key.get(key)

    def union_map(self) -> dict[tuple[str, str, str], list[tuple[str, str, str]]]:
        by_full, by_ns, by_nm = {}, {}, {}
        for t in self.types:
            by_full.setdefault(t.full_name, []).append(t)
            by_ns.setdefault((t.namespace, t.nested_name), []).append(t)
            by_nm.setdefault(t.nested_name, []).append(t)
        result: dict[tuple[str, str, str], list[tuple[str, str, str]]] = {}
        for t in self.types:
            resolved = []
            for raw in t.union_targets():
                ns_hit = by_ns.get((t.namespace, raw)) if t.namespace else None
                if matches := (by_full.get(raw) or by_nm.get(raw) or ns_hit):
                    same = [c for c in matches if c.assembly == t.assembly]
                    resolved.append((same[0] if same else matches[0]).key)
            if resolved: result[t.key] = resolved
        return result


def load_dump_tree(cs_root: str | Path) -> DumpIndex:
    root = Path(cs_root)
    if not root.is_dir(): raise DumpError(f"DiffableCs directory not found: {root}")
    types, by_key, files_by_stem, mp_lines = [], {}, {}, 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        rel = Path(dirpath).relative_to(root)
        asm = rel.parts[0] if rel.parts else ""
        for fname in sorted(filenames):
            if not fname.endswith(".cs"): continue
            fpath = Path(dirpath) / fname
            raw = fpath.read_bytes()
            if b"MemoryPack" not in raw and b"RuntimeInitializeOnLoadMethod" not in raw and "[" not in fname:
                files_by_stem.setdefault((asm, fname[:-3].split("[", 1)[0].lower()), []).append(fpath)
                continue
            mp_lines += sum(
                ln.strip() == b"[MemoryPackable]" or ln.strip().startswith(b"[MemoryPackable(") for ln in raw.splitlines()
            )
            for dt in parse_cs_bytes(raw, path=str(fpath), default_assembly=asm):
                if dt.key in by_key:
                    raise DumpError(f"Duplicate type identity {dt.key} in {dt.path} and {by_key[dt.key].path}")
                by_key[dt.key] = dt
                types.append(dt)
    if (parsed_mp := sum(1 for t in types if t.is_memorypackable)) != mp_lines or parsed_mp == 0:
        raise DumpError(f"Parsed {parsed_mp} [MemoryPackable] types vs {mp_lines} attribute lines under {root}")
    return DumpIndex(root, types, by_key, files_by_stem)


def _member_blocks(data: bytes, td_idx: int, path: str, asm: str) -> tuple[DumpType, dict[tuple[str, bool], tuple[int, int]]]:
    dt = next((t for t in parse_cs_bytes(data, path=path, default_assembly=asm) if t.type_def_index == td_idx), None)
    if dt is None: raise DumpError(f"Could not locate // TypeDefIndex: {td_idx} in {path}")
    return dt, {(d.name, d.kind == "prop"): (d.start, d.line) for d in dt.decls if d.kind in ("field", "prop")}


def _norm_line(line: bytes, add_marker: bool = False) -> bytes:
    eol = m.group(1) if (m := _B_EOL_RE.search(line)) else b""
    body = line[: len(line) - len(eol)].rstrip(b" \t")
    if add_marker: return (body if body.endswith(MARKER) else body + b" " + MARKER) + eol
    return (body[: -(len(MARKER) + 1)].rstrip(b" \t") if body.endswith(b" " + MARKER) else body) + eol


def relocate_type_bytes(
    data: bytes, type_def_index: int, own_order: list[tuple[str, bool]],
    *, path: str = "<memory>", default_assembly: str = "",
) -> tuple[bytes, list[str]]:
    """Relocate misplaced unbacked getters of one class in raw bytes (both directions)."""
    orig_dt, blocks = _member_blocks(data, type_def_index, path, default_assembly)
    lines, moved_set = data.splitlines(keepends=True), set()

    def _move(indices: range, step: int) -> None:
        nonlocal lines, blocks
        for idx in indices:
            name, is_getter = own_order[idx]
            if not is_getter: continue
            nb_name, nb_is_g = own_order[idx + step]
            akey = (nb_name, True) if nb_is_g else (
                (nb_name, False) if (nb_name, False) in blocks else (f"_{nb_name}_k__BackingField", False)
            )
            if (name, True) not in blocks or akey not in blocks:
                raise DumpError(f"Missing {name} or anchor {akey[0]} in TypeDefIndex {type_def_index} ({path})")
            s0, s1 = blocks[(name, True)]
            dst = blocks[akey][0 if step == 1 else 1]
            if (step == 1 and s1 < dst) or (step == -1 and s0 > dst): continue
            blk = list(lines[s0 : s1 + 1])
            blk[-1] = _norm_line(blk[-1], add_marker=True)
            if step == 1: lines = lines[:dst] + blk + lines[dst:s0] + lines[s1 + 1 :]
            else: lines = lines[:s0] + lines[s1 + 1 : dst + 1] + blk + lines[dst + 1 :]
            moved_set.add(name)
            _, blocks = _member_blocks(b"".join(lines), type_def_index, path, default_assembly)

    _move(range(len(own_order) - 2, -1, -1), 1)
    _move(range(1, len(own_order)), -1)
    new_data, moved = b"".join(lines), [nm for nm, _ in own_order if nm in moved_set]
    target = _member_blocks(new_data, type_def_index, path, default_assembly)[0] if moved else orig_dt
    if (actual := own_lexical_order(target)) != (expected := [nm for nm, _ in own_order]):
        raise DumpError(f"Reparsed lexical order {actual} != verified order {expected} in {path}")
    if moved:
        old_ls, new_ls = data.splitlines(keepends=True), new_data.splitlines(keepends=True)
        if (
            data.startswith(b"\xef\xbb\xbf") != new_data.startswith(b"\xef\xbb\xbf")
            or data.count(b"\r\n") != new_data.count(b"\r\n")
            or sorted(_norm_line(l) for l in old_ls) != sorted(_norm_line(l) for l in new_ls)
            or {d.name: d.attrs for d in orig_dt.fields} != {d.name: d.attrs for d in target.fields}
            or {d.name: d.attrs for d in orig_dt.props} != {d.name: d.attrs for d in target.props}
        ):
            raise DumpError(f"Relocation invariant check failed for {path}")
        again = relocate_type_bytes(new_data, type_def_index, own_order, path=path, default_assembly=default_assembly)
        if again != (new_data, []): raise DumpError(f"Relocation is not idempotent for {path}")
    return new_data, moved
