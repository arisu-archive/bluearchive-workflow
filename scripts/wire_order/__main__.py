"""CLI entry point for MemoryPack wire-order verification and DiffableCs relocation."""

from __future__ import annotations

import argparse, contextlib, hashlib, json, os, sys, tempfile
from pathlib import Path
from typing import Any

if __package__:
    from . import dump, guest, il2cpp, solver
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from wire_order import dump, guest, il2cpp, solver


def _sha256(path: Path) -> str:
    if not path.is_file():
        return ""
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _unlink(path: Path | str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(path)


def commit(files: dict[Path, bytes]) -> None:
    """Atomically commit one or more files: pre-stage all temps, roll back on error."""
    if not files:
        return
    ordered = sorted(files.items())
    originals = {p: (p.read_bytes() if p.exists() else None) for p, _ in ordered}
    staged: list[tuple[Path, str]] = []
    try:
        for fpath, data in ordered:
            fpath.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".wire_order_", dir=str(fpath.parent))
            staged.append((fpath, tmp))
            with os.fdopen(fd, "wb") as f:
                f.write(data)
    except Exception:
        for _, tmp in staged:
            _unlink(tmp)
        raise
    replaced: list[Path] = []
    try:
        for fpath, tmp in staged:
            os.replace(tmp, fpath)
            replaced.append(fpath)
    except Exception:
        for _, tmp in staged[len(replaced) :]:
            _unlink(tmp)
        for p in reversed(replaced):
            if (orig := originals[p]) is None:
                _unlink(p)
            else:
                try:
                    commit({p: orig})
                except OSError:
                    p.write_bytes(orig)
        raise


def build_report(
    summary: solver.VerificationSummary, *, binary_sha256: str, metadata_sha256: str,
    moved_by_key: dict[solver.Key, list[str]], extra_errors: list[str] | None = None,
) -> dict[str, Any]:
    all_errors = list(summary.errors) + list(extra_errors or ())
    types_out = [{**row, "moved": list(moved_by_key.get(key, ()))} for key, row in zip(summary.keys, summary.results)]
    report: dict[str, Any] = {
        "schema": 1,
        "inputs": {"libil2cpp.so": binary_sha256, "global-metadata.dat": metadata_sha256},
        "summary": {
            "verified": sum(1 for r in types_out if "error" not in r and r["kind"] in ("object", "version-tolerant", "unmanaged")),
            "moved": sum(1 for v in moved_by_key.values() if v),
            "skipped": sum(1 for r in types_out if "error" not in r and r["kind"] == "skipped"),
            "failed": len(all_errors),
        },
        "types": types_out,
    }
    if all_errors:
        report["errors"] = all_errors
    return report


def run_pipeline(
    dump_index: dump.DumpIndex, game: solver.Game, *, binary_sha256: str, metadata_sha256: str, report_path: Path
) -> tuple[int, dict[str, Any]]:
    summary = solver.verify_all(dump_index, game)
    extra_errors, staged_files, moved_by_key = [], {}, {}
    if not summary.errors:
        by_file: dict[Path, list[tuple[solver.Key, int, list[tuple[str, bool]], str]]] = {}
        for dkey, seq in sorted(summary.relocation_orders.items()):
            if (dt := dump_index.by_key.get(dkey)) is None:
                extra_errors.append(f"Relocation target {dkey} not found in DumpIndex")
            else:
                by_file.setdefault(Path(dt.path), []).append((dkey, dt.type_def_index, seq, dt.assembly))
        for fpath, entries in sorted(by_file.items()):
            try:
                cur, changed = fpath.read_bytes(), False
                for dkey, td_idx, seq, asm in entries:
                    new_bytes, moved = dump.relocate_type_bytes(cur, td_idx, seq, path=str(fpath), default_assembly=asm)
                    if moved:
                        cur, changed, moved_by_key[dkey] = new_bytes, True, moved
                if changed:
                    staged_files[fpath] = cur
            except (dump.DumpError, OSError) as exc:
                extra_errors.append(f"Relocation failed for {fpath}: {exc}")

    def _fail(errs: list[str], ignore_io: bool = False) -> tuple[int, dict[str, Any]]:
        rep = build_report(summary, binary_sha256=binary_sha256, metadata_sha256=metadata_sha256, moved_by_key={}, extra_errors=errs)
        with contextlib.suppress(OSError) if ignore_io else contextlib.nullcontext():
            commit({report_path: (json.dumps(rep, indent=2, ensure_ascii=False) + "\n").encode("utf-8")})
        for err in rep.get("errors", ()):
            print(f"::error::{err}", file=sys.stderr)
        return 1, rep

    if summary.errors or extra_errors:
        return _fail(extra_errors)
    report = build_report(summary, binary_sha256=binary_sha256, metadata_sha256=metadata_sha256, moved_by_key=moved_by_key)
    try:
        commit({**staged_files, report_path: (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode("utf-8")})
    except OSError as exc:
        return _fail([f"Failed to commit relocated outputs: {exc}"], ignore_io=True)
    return 0, report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="wire_order", description="Verify MemoryPack wire order via shipped libil2cpp.so.")
    for flag in ("--binary", "--metadata", "--cs", "--report"):
        p.add_argument(flag, required=True, type=Path)
    p.add_argument("--log", action="store_true")
    args = p.parse_args(argv)
    bin_sha, meta_sha = _sha256(args.binary), _sha256(args.metadata)
    try:
        dump_index = dump.load_dump_tree(args.cs)
        with il2cpp.Il2CppGame(args.binary, args.metadata, log=args.log) as game:
            game.register_union_map(dump_index.union_map())
            game.initialize_dynamic_unions(dump_index.types)
            rc, report = run_pipeline(dump_index, game, binary_sha256=bin_sha, metadata_sha256=meta_sha, report_path=args.report)
    except (guest.GuestError, dump.DumpError, OSError, KeyError) as exc:
        rep = build_report(solver.VerificationSummary([], [], {}, [str(exc)]), binary_sha256=bin_sha, metadata_sha256=meta_sha, moved_by_key={})
        with contextlib.suppress(OSError):
            commit({args.report: (json.dumps(rep, indent=2, ensure_ascii=False) + "\n").encode("utf-8")})
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    s = report["summary"]
    print(f"wire_order: verified={s['verified']} moved={s['moved']} skipped={s['skipped']} failed={s['failed']}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
