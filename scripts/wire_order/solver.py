"""Pure MemoryPack wire-order verifier (slot probe) operating on an abstract Game."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Any

from .dump import DumpIndex, DumpType, MemberDecl, own_members, raw_instance_fields

Key = tuple[str, str, str]
Game = Any
_VT_TAG = {135: (1, "B"), 133: (2, "<H"), 130: (4, "<i")}


class ManagedError(Exception):
    """Managed C# exception raised by Game.deserialize / Game.serialize."""
class Mismatch(Exception):
    """Internal verification failure converted into a failed report entry."""


@dataclass
class VerificationSummary:
    results: list[dict[str, Any]]
    keys: list[Key]
    relocation_orders: dict[Key, list[tuple[str, bool]]]
    errors: list[str]


def encode_varint(n: int) -> bytes:
    """Encode a non-negative 32-bit length using MemoryPack's VarIntCodes format."""
    if n < 0 or n > 0x7FFFFFFF: raise ValueError(f"VarInt length out of int32 range: {n}")
    if n <= 127: return bytes([n])
    if n <= 255: return bytes([135, n])
    return (bytes([133]) + struct.pack("<H", n)) if n <= 65535 else (bytes([130]) + struct.pack("<i", n))


def _vt_slices(whole: bytes, count: int, by_order: dict[int, MemberDecl]) -> list[tuple[int, bytes]]:
    if not whole or whole[0] != count:
        raise Mismatch(f"VersionTolerant Serialize header {whole[0] if whole else None} != expected {count}")
    pos, lens = 1, []
    for i in range(count):
        if pos >= len(whole): raise Mismatch(f"VersionTolerant truncated VarInt length at order {i}")
        tag = whole[pos]
        if tag < 128: ln, pos = tag, pos + 1
        elif (spec := _VT_TAG.get(tag)) and pos + 1 + spec[0] <= len(whole):
            ln, pos = struct.unpack_from(spec[1], whole, pos + 1)[0], pos + 1 + spec[0]
        else: raise Mismatch(f"VersionTolerant invalid VarInt code {tag} at order {i}")
        if ln < 0 or (i not in by_order and ln != 0):
            raise Mismatch(f"VersionTolerant invalid slot/hole length {ln} at order {i}")
        lens.append(ln)
    if pos + sum(lens) != len(whole):
        raise Mismatch(f"VersionTolerant payload length mismatch: {pos + sum(lens)} != {len(whole)}")
    out = []
    for i, ln in enumerate(lens):
        if i in by_order: out.append((i, whole[pos : pos + ln]))
        pos += ln
    return out


def _row(dt: DumpType, kind: str, *, members=None, write_check="skipped", notes=None, error=None) -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": dt.full_name, "assembly": dt.assembly, "kind": kind,
        "members": members or [], "moved": [], "write_check": write_check, "notes": notes or [],
    }
    if error is not None: out["error"] = error
    return out
def _mem(m: MemberDecl, evidence: str, storage: str | None = None) -> dict[str, str]:
    return {"name": m.name, "declared_in": m.declared_in, "storage": storage or m.storage, "evidence": evidence}
def _disc(game: Game, mt: Any) -> list[bytes]:
    d0, p = game.default_bytes(mt), game.nondefault_bytes(mt)
    return [p] if p is not None and p != d0 else []
def _deser_exact(game: Game, rt: Any, wire: bytes, label: str) -> Any:
    try: obj, consumed = game.deserialize(rt, wire)
    except ManagedError as exc: raise Mismatch(f"{label} failed: {exc}") from exc
    if consumed != len(wire): raise Mismatch(f"{label} consumed {consumed}/{len(wire)} bytes")
    return obj
def _try_snap(game: Game, rt: Any, wire: bytes, stored_names: list[str]) -> dict[str, Any] | None:
    try: obj, consumed = game.deserialize(rt, wire)
    except ManagedError: return None
    return game.snapshot(rt, obj, stored_names) if consumed == len(wire) else None


def collect_hierarchy_members(rt: Any, dump_index: DumpIndex, game: Game) -> tuple[list[MemberDecl], list[DumpType]]:
    chain_types, raw, seen, dedup = [], [], set(), []
    for key in game.base_chain(rt):
        if (dt := dump_index.get_type(key)) is not None:
            chain_types.append(dt)
            s, g = own_members(dt)
            raw.extend(s + g)
    for m in reversed(raw):
        if m.name not in seen:
            seen.add(m.name)
            dedup.append(m)
    dedup.reverse()
    return dedup, chain_types


def _verify_raw_struct(dt: DumpType, rt: Any, game: Game) -> dict[str, Any]:
    fields, rt_fields = raw_instance_fields(dt), game.instance_fields(rt)
    declared, rt_names = [f.name for f in fields], [nm for nm, _ in rt_fields]
    if declared != rt_names: raise Mismatch(f"unmanaged struct fields mismatch: declared={declared}, runtime={rt_names}")
    if (offsets := [off for _, off in rt_fields]) != sorted(offsets):
        raise Mismatch(f"unmanaged struct field offsets not ascending: {offsets}")
    raw_bytes = bytes((i % 251) + 1 for i in range(game.value_size(rt)))
    try: written = game.serialize(rt, game.new_raw_instance(rt, raw_bytes))
    except ManagedError as exc: raise Mismatch(f"unmanaged struct Serialize failed: {exc}") from exc
    if written != raw_bytes: raise Mismatch(f"unmanaged struct Serialize mismatch ({len(written)} vs {len(raw_bytes)})")
    if game.read_raw_bytes(rt, _deser_exact(game, rt, raw_bytes, "unmanaged Deserialize")) != raw_bytes:
        raise Mismatch("unmanaged struct Deserialize roundtrip bytes mismatch")
    return _row(dt, "unmanaged", members=[_mem(f, "received", "raw") for f in fields], write_check="equal")


def _verify_version_tolerant(dt: DumpType, rt: Any, members: list[MemberDecl], game: Game) -> dict[str, Any]:
    if any(m.order is None for m in members): raise Mismatch("VersionTolerant type has member(s) without [MemoryPackOrder]")
    orders = [int(m.order or 0) for m in members]
    if len(set(orders)) != len(orders): raise Mismatch(f"VersionTolerant duplicate [MemoryPackOrder] values: {orders}")
    ordered = sorted(members, key=lambda m: int(m.order or 0))
    stored_names = [m.name for m in ordered if m.is_stored]
    m_types = {m.name: game.member_type(rt, m.name, m.is_getter) for m in ordered}
    base_obj = _deser_exact(game, rt, b"\x00", "VersionTolerant header=0")
    base_snap = game.snapshot(rt, base_obj, stored_names)
    unbuildable, verified, notes = [], [], []
    for m in ordered:
        k, mt = int(m.order or 0), m_types[m.name]
        d0, disc = game.default_bytes(mt), _disc(game, mt)
        vt_wire = lambda p, idx=k: bytes([idx + 1]) + bytes(idx) + encode_varint(len(p)) + p
        if m.is_getter:
            obj = _deser_exact(game, rt, vt_wire(d0), f"VersionTolerant getter {m.name}@{k}")
            if game.snapshot(rt, obj, stored_names) != base_snap:
                raise Mismatch(f"VersionTolerant getter {m.name}@{k} mutated stored fields")
            verified.append(_mem(m, "explicit"))
            continue
        matched = False
        for p in disc + [d0]:
            if (snap := _try_snap(game, rt, vt_wire(p), stored_names)) is None: continue
            if (changed := [nm for nm in stored_names if snap[nm] != base_snap[nm]]) == [m.name]:
                matched = True
                break
            if changed: raise Mismatch(f"VersionTolerant order {k} expected {m.name} to change, got {changed}")
        if matched: verified.append(_mem(m, "explicit"))
        elif not disc:
            unbuildable.append(m)
            _deser_exact(game, rt, vt_wire(d0), f"VersionTolerant unbuildable {m.name}@{k}")
            verified.append(_mem(m, "elimination"))
            notes.append(f"unbuildable member placed by elimination: {m.name}")
        else: raise Mismatch(f"VersionTolerant member {m.name} at order {k} failed probe")
    if len(unbuildable) > 1:
        raise Mismatch(f"VersionTolerant has multiple unbuildable stored members: {[m.name for m in unbuildable]}")
    write_status, whole = "equal", None
    try: whole = game.serialize(rt, base_obj)
    except ManagedError as exc: notes.append(write_status := f"threw: {str(exc)[:120]}")
    if whole is not None:
        by_order = {int(m.order or 0): m for m in ordered}
        slices = _vt_slices(whole, (max(orders) + 1) if ordered else 0, by_order)
        try:
            for idx, actual in slices:
                m = by_order[idx]
                if actual != game.serialize_member(rt, base_obj, m.name, m.is_getter):
                    raise Mismatch(f"VersionTolerant write mismatch at order {idx} ({m.name})")
        except ManagedError as exc:
            notes.append(write_status := f"threw: {str(exc)[:120]}")
    return _row(dt, "version-tolerant", members=verified, write_check=write_status, notes=notes)


class Probe:
    """Slot-probe verifier for GenerateType.Object types."""

    def __init__(self, dt: DumpType, rt: Any, members: list[MemberDecl], chain: list[DumpType], game: Game) -> None:
        explicit = [m.order is not None for m in members]
        self.has_explicit = any(explicit)
        if self.has_explicit and not all(explicit):
            raise Mismatch("Object type mixes explicit [MemoryPackOrder] and implicit members")
        if self.has_explicit:
            orders = [int(m.order or 0) for m in members]
            if sorted(orders) != list(range(len(members))):
                raise Mismatch(f"Object [MemoryPackOrder] values must be contiguous 0..N-1, got {orders}")
            members = sorted(members, key=lambda m: int(m.order or 0))
        self.dt, self.rt_type, self.members, self.game = dt, rt, members, game
        self.stored, self.getters = [m for m in members if m.is_stored], [m for m in members if m.is_getter]
        self.stored_names = [m.name for m in self.stored]
        self.m_types = {m.name: game.member_type(rt, m.name, m.is_getter) for m in members}
        self.chain_order = {ct.key: idx for idx, ct in enumerate(chain)}
        self.prop_pos = {(ct.key, p.name): idx for ct in chain for idx, p in enumerate(ct.props)}
        self.placed, self.evidence, self.notes = [], [], []
        self.discarded, self.eliminated, self.unobs_accepted = [], set(), {}
        self.body, self.full, self.initial_snap = b"", b"", {}

    def _pt_key(self, m: MemberDecl) -> tuple[int, int]:
        return (self.chain_order.get(m.declared_key, 10**9), self.prop_pos.get((m.declared_key, m.name), 10**9))
    def _ev(self, default: str) -> str: return "explicit" if self.has_explicit else default
    def _accepts_unobs(self, k: int, cand: MemberDecl, base_snap: dict[str, Any]) -> bool:
        mt = self.m_types[cand.name]
        probes = [self.game.default_bytes(mt)] + _disc(self.game, mt)[:1]
        return all(_try_snap(self.game, self.rt_type, bytes([k]) + self.body + p, self.stored_names) == base_snap for p in probes)

    def find_slots(self) -> None:
        g, rt = self.game, self.rt_type
        if len(unb := [m for m in self.stored if not _disc(g, self.m_types[m.name])]) > 1:
            raise Mismatch(f"multiple unbuildable stored members: {[m.name for m in unb]}")
        base_snap = g.snapshot(rt, _deser_exact(g, rt, b"\x00", "header=0"), self.stored_names)
        self.initial_snap = dict(base_snap)
        left_stored, left_getters = list(self.stored), list(self.getters)
        for k in range(1, len(self.members) + 1):
            slot, hit = k - 1, None
            for m in left_stored:
                mt = self.m_types[m.name]
                for p in _disc(g, mt) + [g.default_bytes(mt)]:
                    if (snap := _try_snap(g, rt, bytes([k]) + self.body + p, self.stored_names)) is None: continue
                    changed = [nm for nm in self.stored_names if snap[nm] != base_snap[nm]]
                    if len(changed) > 1: raise Mismatch(f"slot {slot} mutated multiple stored fields: {changed}")
                    if len(changed) == 1:
                        if (target := next((z for z in left_stored if z.name == changed[0]), None)) is None:
                            raise Mismatch(f"slot {slot} mutated already-assigned field {changed[0]}")
                        hit = (target, p)
                        break
                if hit is not None: break
            if hit is not None:
                m, payload = hit
                mt = self.m_types[m.name]
                self.placed.append(m)
                self.evidence.append(self._ev("received"))
                left_stored.remove(m)
                self.body += g.default_bytes(mt)
                self.full += g.distinct_bytes(mt, payload, slot)
            else:
                unb_left = [m for m in left_stored if not _disc(g, self.m_types[m.name])]
                ro_left = [m for m in left_stored if m.is_readonly_prop and m not in unb_left]
                cands = (
                    [m for m in self.members if m in left_getters or m in ro_left or m in unb_left]
                    if self.has_explicit else sorted(left_getters + ro_left, key=self._pt_key) + unb_left
                )
                pool = list(cands) + [self.placed[s] for s in sorted(set(self.discarded) | self.eliminated)]
                accepted_all = {c.name for c in pool if self._accepts_unobs(k, c, base_snap)}
                if not (accepted := [c for c in cands if c.name in accepted_all]):
                    st_n, gt_n = [m.name for m in left_stored], [m.name for m in left_getters]
                    raise Mismatch(f"stuck at slot {slot}: stored={st_n}, getters={gt_n}")
                self.unobs_accepted[slot] = accepted_all
                chosen = accepted[0]
                mt = self.m_types[chosen.name]
                d0, disc = g.default_bytes(mt), _disc(g, mt)
                self.placed.append(chosen)
                self.body += d0
                if chosen in unb_left:
                    self.evidence.append(self._ev("elimination"))
                    self.eliminated.add(slot)
                    left_stored.remove(chosen)
                    self.full += d0
                else:
                    self.evidence.append(self._ev("property-table"))
                    self.discarded.append(slot)
                    (left_getters if chosen in left_getters else left_stored).remove(chosen)
                    self.full += g.distinct_bytes(mt, disc[0] if disc else d0, slot)
            adv = _deser_exact(g, rt, bytes([k]) + self.body, f"baseline advance@{slot}")
            base_snap = g.snapshot(rt, adv, self.stored_names)
        n = len(self.members)
        try: g.deserialize(rt, bytes([n + 1]) + self.body + b"\x00" * 16)
        except ManagedError as exc:
            low = str(exc).lower()
            if not any(tok in low for tok in ("property count", "member count", "invalidpropertycount")):
                raise Mismatch(f"header N+1 ({n + 1}) did not raise property-count rejection: {str(exc)[:140]}") from exc
        else: raise Mismatch(f"header N+1 ({n + 1}) was accepted; model is missing at least one member")

    def confirm_writes(self) -> str:
        g, rt, n = self.game, self.rt_type, len(self.members)
        placed, disc = self.placed, self.discarded
        full_obj = _deser_exact(g, rt, bytes([n]) + self.full, f"full {n}-slot Deserialize")
        final_snap = g.snapshot(rt, full_obj, self.stored_names)
        unobs_set = set(disc) | self.eliminated
        unset = [
            m.name for i, m in enumerate(placed)
            if m.is_stored and i not in unobs_set and final_snap[m.name] == self.initial_snap[m.name]
        ]
        if unset: raise Mismatch(f"full {n}-slot read left stored fields unchanged: {unset}")
        write_status, write_ok, whole, parts = "equal", False, b"", []
        try:
            whole = g.serialize(rt, full_obj)
            parts = [g.serialize_member(rt, full_obj, m.name, m.is_getter) for m in placed]
            write_ok = True
        except ManagedError as exc:
            self.notes.append(write_status := f"threw: {str(exc)[:120]}")
        if self.eliminated and disc: self._resolve_unbuildable_slots(write_ok, whole, parts)
        disc_set = set(self.discarded)
        if write_ok:
            if whole != (expected := bytes([n]) + b"".join(parts)):
                raise Mismatch(f"write-side mismatch: got {len(whole)} bytes, expected {len(expected)}")
            offsets, cur = [], 1
            for p in parts: offsets.append((cur, cur := cur + len(p)))
            for idx in self.discarded:
                if not (m := placed[idx]).is_stored: continue
                w2, poked = g.poke_and_serialize(rt, full_obj, m.name)
                if not poked:
                    if len(self.discarded) > 1:
                        raise Mismatch(f"ambiguous discarded slot placement: cannot poke stored member {m.name}")
                    self.evidence[idx] = self._ev("elimination")
                    continue
                shared = min(len(whole), len(w2))
                diffs = [j for j in range(shared) if whole[j] != w2[j]] or ([shared] if len(whole) != len(w2) else [])
                lo, hi = offsets[idx]
                if not diffs or not (lo <= diffs[0] < hi):
                    raise Mismatch(f"poke check failed for {m.name}@{idx}: expected [{lo},{hi}), got {diffs[:3]}")
                self.evidence[idx] = self._ev("poke")
            ties: set[int] = set()
            for i in range(n - 1):
                both_g = i in disc_set and (i + 1) in disc_set and placed[i].is_getter and placed[i + 1].is_getter
                if both_g and parts[i] + parts[i + 1] == parts[i + 1] + parts[i]:
                    ties.update((i, i + 1))
                    n1, n2 = placed[i].name, placed[i + 1].name
                    self.notes.append(f"adjacent equal-byte getters ordered by property-table: {n1}, {n2}")
            for idx in self.discarded:
                if placed[idx].is_getter and not self.has_explicit:
                    self.evidence[idx] = "property-table" if idx in ties else "write"
        else:
            ds = [placed[i].name for i in self.discarded if placed[i].is_stored]
            if ds and len(self.discarded) > 1:
                raise Mismatch(f"Serialize threw with multiple discarded slots and unpoked stored: {ds}")
            non_adj = any(self.discarded[j + 1] != self.discarded[j] + 1 for j in range(len(self.discarded) - 1))
            if len(self.discarded) > 1 and non_adj:
                for i in self.discarded:
                    nm_i, mt_i = placed[i].name, self.m_types[placed[i].name]
                    others = [placed[o].name for o in self.discarded if o != i and self.m_types[placed[o].name] == mt_i]
                    if others: raise Mismatch(f"Serialize threw leaving multiple valid gap placements for {nm_i} and {others}")
        got = [m.name for m in placed] if self.has_explicit else [m.name for m in placed if m.is_stored]
        exp = [m.name for m in self.members] if self.has_explicit else [m.name for m in self.stored]
        if got != exp:
            lbl = "explicit [MemoryPackOrder] mismatch" if self.has_explicit else "stored members out of expected order"
            raise Mismatch(f"{lbl}: verified={got}, expected={exp}")
        return write_status

    def _resolve_unbuildable_slots(self, write_ok: bool, whole: bytes, parts: list[bytes]) -> None:
        n, u_idx = len(self.members), next(iter(self.eliminated))
        u_mem, unobs = self.placed[u_idx], sorted(set(self.discarded) | self.eliminated)
        order_pos = {m.name: i for i, m in enumerate(self.members)}
        key_fn = (lambda m: order_pos[m.name]) if self.has_explicit else self._pt_key
        others = sorted([self.placed[s] for s in unobs if s != u_idx], key=key_fn)
        part_by = {self.placed[i].name: parts[i] for i in range(n)} if write_ok else {}
        ev_by = {self.placed[i].name: self.evidence[i] for i in range(n)}
        compat = []
        for t_idx in unobs:
            rem = [s for s in unobs if s != t_idx]
            ok_u = u_mem.name in self.unobs_accepted.get(t_idx, set())
            ok_o = all(om.name in self.unobs_accepted.get(s, set()) for s, om in zip(rem, others))
            if ok_u and ok_o: compat.append((t_idx, {t_idx: u_mem, **dict(zip(rem, others))}))
        if not compat: raise Mismatch(f"no valid unobserved slot placement for unbuildable stored member {u_mem.name}")
        if len(compat) > 1:
            if not write_ok:
                raise Mismatch(f"Serialize threw leaving unresolved alternative slots {[t for t, _ in compat]} for {u_mem.name}")
            matched = []
            for t_idx, assign in compat:
                cand_wire = bytes([n]) + b"".join(part_by[assign[i].name] if i in assign else parts[i] for i in range(n))
                if cand_wire == whole: matched.append((t_idx, assign))
            if len(matched) != 1:
                raise Mismatch(f"unresolved alternative slots {[t for t, _ in matched]} for {u_mem.name}")
            compat = matched
        win_idx, win_assign = compat[0]
        for s, mem in win_assign.items():
            self.placed[s], self.evidence[s] = mem, ev_by[mem.name]
            if write_ok: parts[s] = part_by[mem.name]
        self.eliminated, self.discarded = {win_idx}, [s for s in unobs if s != win_idx]

    def run(self) -> tuple[dict[str, Any], list[tuple[Key, str, bool]]]:
        self.find_slots()
        write_status = self.confirm_writes()
        mems = [_mem(self.placed[i], self.evidence[i]) for i in range(len(self.placed))]
        proj = [(m.declared_key, m.name, m.is_getter) for m in self.placed] if not self.has_explicit else []
        return _row(self.dt, "object", members=mems, write_check=write_status, notes=self.notes), proj


def verify_all(dump_index: DumpIndex, game: Game) -> VerificationSummary:
    """Verify every [MemoryPackable] type in dump_index against game."""
    entries, errors, base_projs, concrete_subs = [], [], {}, {}
    mp_types = sorted((t for t in dump_index.types if t.is_memorypackable), key=lambda t: (t.assembly, t.full_name))

    def _fail(dt: DumpType, kind: str, msg: str, notes: list[str] | None = None) -> None:
        entries.append((dt.key, _row(dt, kind, notes=notes, error=msg)))
        errors.append(f"{dt.assembly}/{dt.full_name}: {msg}")

    for dt in mp_types:
        mk = dt.memorypack_kind
        if mk in ("collection", "no-generate"):
            entries.append((dt.key, _row(dt, "skipped", notes=[f"GenerateType={mk}"])))
            continue
        if mk not in ("object", "version-tolerant"):
            _fail(dt, "object", f"Unsupported MemoryPack GenerateType: {mk}")
            continue
        if dt.is_abstract: continue
        if dt.is_generic:
            _fail(dt, mk, f"Concrete generic [MemoryPackable] type is unsupported: {dt.raw_name}")
            continue
        try: rt = game.resolve_type(*dt.key)
        except KeyError as exc:
            _fail(dt, mk, f"type missing from runtime: {exc}")
            continue
        kind = "unmanaged" if game.is_raw_struct(rt) else mk
        try:
            if kind == "unmanaged": row, proj = _verify_raw_struct(dt, rt, game), []
            else:
                members, chain_types = collect_hierarchy_members(rt, dump_index, game)
                if mk == "version-tolerant": row, proj = _verify_version_tolerant(dt, rt, members, game), []
                else: row, proj = Probe(dt, rt, members, chain_types, game).run()
                chain_keys = game.base_chain(rt)
                for bk in chain_keys:
                    if bk != dt.key: concrete_subs.setdefault(bk, []).append(dt.full_name)
                if proj:
                    by_decl: dict[Key, list[tuple[str, bool]]] = {}
                    for dk, nm, is_g in proj: by_decl.setdefault(dk, []).append((nm, is_g))
                    if [(nm, is_g) for _, nm, is_g in proj] != [pair for bk in chain_keys for pair in by_decl.get(bk, ())]:
                        raise Mismatch("runtime wire order interleaves base and derived members")
                    for dk, seq in by_decl.items():
                        base_projs.setdefault(dk, {}).setdefault(tuple(seq), []).append(dt.full_name)
            entries.append((dt.key, row))
        except Mismatch as exc: _fail(dt, kind, str(exc))

    for dt in mp_types:
        if not dt.is_abstract or dt.memorypack_kind not in ("object", "version-tolerant"): continue
        witnesses, projs = sorted(concrete_subs.get(dt.key, ())), base_projs.get(dt.key, {})
        if len(projs) > 1:
            detail = "; ".join(f"{[n for n, _ in seq]} (via {w[:3]})" for seq, w in projs.items())
            msg = f"concrete subclasses disagree on abstract base order: {detail}"
            _fail(dt, "abstract", msg, [f"witnesses={len(witnesses)}"])
            continue
        stored, getters = own_members(dt)
        if not witnesses:
            if getters: _fail(dt, "abstract", f"uninstantiated abstract type declares getter(s): {[g.name for g in getters]}")
            else: entries.append((dt.key, _row(dt, "abstract", notes=["no concrete subclasses"])))
            continue
        by_name = {m.name: m for m in stored + getters}
        mems = []
        for nm, is_g in (next(iter(projs)) if projs else ()):
            st = by_name[nm].storage if nm in by_name else ("getter" if is_g else "field")
            mems.append({"name": nm, "declared_in": dt.full_name, "storage": st, "evidence": "received"})
        note = f"verified via {len(witnesses)} concrete subclass(es)"
        entries.append((dt.key, _row(dt, "abstract", members=mems, write_check="derived", notes=[note])))

    relocation_orders: dict[Key, list[tuple[str, bool]]] = {}
    for dk, projs in base_projs.items():
        if len(projs) > 1:
            dt = dump_index.by_key.get(dk)
            msg = f"{dt.assembly}/{dt.full_name}" if dt else str(dk)
            msg += ": subclasses disagree on declared member order"
            if not any(msg in e for e in errors): errors.append(msg)
        else: relocation_orders[dk] = list(next(iter(projs)))
    entries.sort(key=lambda pair: (pair[1]["assembly"], pair[1]["type"]))
    return VerificationSummary([r for _, r in entries], [k for k, _ in entries], relocation_orders, errors)
