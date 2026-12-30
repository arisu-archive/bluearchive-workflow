"""Offline integration tests for scripts/release-chain.sh."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "release-chain.sh"
ORG = "arisu-archive"

FAKE_GH = r'''
import json, os, subprocess, sys, urllib.parse
from pathlib import Path

STATE = Path(os.environ["FAKE_GH_STATE"])
GIT_ENV = {**os.environ, "GIT_AUTHOR_NAME": "b", "GIT_AUTHOR_EMAIL": "b@e", "GIT_COMMITTER_NAME": "b", "GIT_COMMITTER_EMAIL": "b@e"}
git = lambda d, *a: subprocess.run(["git", f"--git-dir={d}", *a], capture_output=True, text=True, check=True, env=GIT_ENV).stdout.strip()
git_ok = lambda d, *a: subprocess.run(["git", f"--git-dir={d}", *a], capture_output=True, check=False).returncode == 0

def emit(obj, jq_expr=None):
    txt = json.dumps(obj)
    if jq_expr:
        txt = subprocess.run(["jq", "-r", jq_expr], input=txt, capture_output=True, text=True, check=True).stdout
    sys.stdout.write(txt + ("" if txt.endswith("\n") else "\n"))

def fail(code, msg="error"):
    sys.stderr.write(f"gh: {msg} (HTTP {code})\n")
    sys.exit(1)

def main():
    args, st = sys.argv[1:], json.loads(STATE.read_text(encoding="utf-8"))
    if args[:2] == ["run", "download"]:
        dest = Path(args[args.index("-D") + 1]); dest.mkdir(parents=True, exist_ok=True)
        (dest / "version.txt").write_text(st["artifact_ver"], encoding="utf-8"); return

    method, ep, fields, jq_expr, i = "GET", "", {}, None, 1
    while i < len(args):
        a = args[i]
        if a == "-X": method, i = args[i + 1].upper(), i + 2
        elif a in ("-f", "-F"): k, _, v = args[i + 1].partition("="); fields[k] = v; i += 2
        elif a == "--jq": jq_expr, i = args[i + 1], i + 2
        elif a.startswith("-"): i += 1
        else: ep, i = ep or a, i + 1

    u = urllib.parse.urlsplit(ep)
    path, q = u.path.lstrip("/"), urllib.parse.parse_qs(u.query)
    st["log"].append({"m": method, "p": path})
    parts = path.split("/")
    repo, rest = f"{parts[1]}/{parts[2]}", parts[3:]
    r, bare = st["repos"][repo], st["repos"][repo].get("bare")
    save = lambda: STATE.write_text(json.dumps(st), encoding="utf-8")

    if method == "GET" and rest == ["releases", "latest"]:
        save()
        if not r.get("latest"): fail(404, "Not Found")
        emit({"tag_name": r["latest"]}, jq_expr)
    elif method == "GET" and rest[:2] == ["releases", "tags"]:
        save(); emit({"target_commitish": r["rel_commit"]}, jq_expr)
    elif method == "GET" and rest[:1] == ["compare"]:
        save(); base, _, head = urllib.parse.unquote(rest[1]).partition("...")
        b, h = git(bare, "rev-parse", base), git(bare, "rev-parse", head)
        emit({"status": "identical" if b == h else ("behind" if git_ok(bare, "merge-base", "--is-ancestor", h, b) else "diverged")}, jq_expr)
    elif method == "GET" and rest == ["pulls"]:
        save()
        if r.get("fail_head") and r["fail_head"] in q.get("head", [""])[0]: fail(503, "Service Unavailable")
        prs = [p for p in r.get("pulls", [])
               if p["state"] == q.get("state", ["open"])[0]
               and (not q.get("base") or p["base"]["ref"] == q["base"][0])
               and (not q.get("head") or f"{p['head']['repo']['full_name'].split('/')[0]}:{p['head']['ref']}" == q["head"][0])]
        emit(prs, jq_expr)
    elif method == "POST" and rest == ["pulls"]:
        sha, num = git(bare, "rev-parse", f"refs/heads/{fields['head']}"), r.get("next_pr", 20)
        r["next_pr"] = num + 1
        pr = {"number": num, "state": "open", "labels": [],
              "head": {"ref": fields["head"], "sha": sha, "repo": {"full_name": repo}}, "base": {"ref": fields["base"]}}
        if r.pop("retry_405_once", False): pr["retry_405"] = 1
        r.setdefault("pulls", []).append(pr); save(); emit(pr, jq_expr)
    elif method == "POST" and rest[-1:] == ["labels"]:
        save(); emit([], jq_expr)
    elif method == "PUT" and rest[-1:] == ["merge"]:
        num, sha = int(rest[1]), fields["sha"]
        pr = next(p for p in r["pulls"] if p["number"] == num)
        if pr.get("retry_405", 0) > 0:
            pr["retry_405"] -= 1; save(); fail(405, "Pull Request is not mergeable")
        if pr.get("move_once"):
            pr["head"]["sha"] = pr.pop("move_once"); save(); fail(409, "Head branch was modified")
        if sha != pr["head"]["sha"]: save(); fail(409, "sha mismatch")
        if bare and git_ok(bare, "cat-file", "-e", sha):
            base = pr["base"]["ref"]
            msha = git(bare, "commit-tree", git(bare, "rev-parse", f"{sha}^{{tree}}"), "-p", git(bare, "rev-parse", f"refs/heads/{base}"), "-m", "m")
            git(bare, "update-ref", f"refs/heads/{base}", msha)
        else:
            msha = "a" * 39 + str(num % 10)
        pr["state"], pr["merged_at"], pr["merge_commit_sha"] = "closed", "2026-12-30T03:00:00Z", msha
        r.setdefault("merged", []).append(num)
        if r.get("make_rel") and not pr["head"]["ref"].startswith("release-please--"):
            cfg = r.pop("make_rel")
            tree = git(bare, "rev-parse", f"{msha}^{{tree}}")
            s1, s2 = git(bare, "commit-tree", tree, "-p", msha, "-m", "r1"), git(bare, "commit-tree", tree, "-p", msha, "-m", "r2")
            git(bare, "update-ref", f"refs/heads/{cfg['branch']}", s2)
            r["pulls"].append({"number": cfg["num"], "state": "open", "labels": [{"name": "autorelease: pending"}],
                "head": {"ref": cfg["branch"], "sha": s1, "repo": {"full_name": repo}}, "base": {"ref": "master"},
                "pub_tag": cfg["tag"], "move_once": s2})
        if pr.get("pub_tag"):
            git(bare, "tag", "-f", pr["pub_tag"], msha); r["latest"] = pr["pub_tag"]
        save(); emit({"merged": True, "sha": msha}, jq_expr)
    elif method == "POST" and rest[-1:] == ["dispatches"]:
        r.setdefault("dispatches", []).append(rest[2]); save(); emit({"workflow_run_id": 777}, jq_expr)
    elif method == "GET" and rest[:2] == ["actions", "runs"]:
        i = r.get("polls", 0); r["polls"] = i + 1; save()
        if i < 2: fail(404, "Not Found")
        emit({"status": "completed", "conclusion": "success"}, jq_expr)
    elif method == "GET" and rest[:1] == ["commits"]:
        save(); emit({"sha": r["commits"][rest[1]]}, jq_expr)
    elif method == "GET" and rest[:2] == ["git", "commits"]:
        save(); emit({"tree": {"sha": r["trees"][rest[2]]}}, jq_expr)
    else: save(); fail(404, path)

main()
'''


def _git(cwd: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True).stdout.strip()


def _mkrepo(root: Path, name: str, files: dict[str, str], tag: str | None = None) -> tuple[Path, Path, str]:
    bare, seed, clone = root / f"{name}.git", root / f"{name}-seed", root / "repos" / name
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare", "-b", "master")
    _git(root, "clone", str(bare), str(seed))
    _git(seed, "checkout", "-b", "master")
    for k, v in files.items():
        (seed / k).parent.mkdir(parents=True, exist_ok=True)
        (seed / k).write_text(v, encoding="utf-8")
    _git(seed, "add", "-A"); _git(seed, "commit", "-m", "init"); _git(seed, "push", "-u", "origin", "master")
    sha = _git(seed, "rev-parse", "HEAD")
    if tag:
        _git(bare, "tag", tag, sha)
    clone.parent.mkdir(parents=True, exist_ok=True)
    _git(root, "clone", "--depth", "1", "--branch", "master", str(bare), str(clone))
    return bare, clone, sha


def _run(root: Path, state: dict, args: list[str], **extra: str) -> tuple[subprocess.CompletedProcess[str], dict]:
    bdir = root / "_bin"
    bdir.mkdir(exist_ok=True)
    gh = bdir / "gh"
    gh.write_text(f"#!{sys.executable}\n" + FAKE_GH, encoding="utf-8")
    gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
    sf = root / "state.json"
    sf.write_text(json.dumps(state), encoding="utf-8")
    env = {**os.environ, "PATH": f"{bdir}{os.pathsep}{os.environ['PATH']}", "FAKE_GH_STATE": str(sf),
           "CHAIN_ROOT": str(root / "repos"), "STATE_DIR": str(root / "st"), "POLL_INTERVAL": "0",
           "PACKAGE": "com.nexon.bluearchive", "CLIENT": "arona", "REGION": "global", "VER": "1.96.484093",
           "PUBLISH": "true", "RESUME": "false", "PYTHONDONTWRITEBYTECODE": "1", **extra}
    res = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, check=False)
    return res, json.loads(sf.read_text(encoding="utf-8"))


class ReleaseChainTests(unittest.TestCase):
    def test_release_pr_selection_preserves_newer_master_and_dry_run_control(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, clone, base = _mkrepo(root, "flatbuffers", {
                ".gitignore": ".venv/\n", "go.mod": "module github.com/arisu-archive/arona-flatbuffers\n\ngo 1.25.0\n",
                "go/a.go": "package flatdata\nconst V = 1\n", "version.txt": "1.95.0",
            }, tag="v0.14.0")
            up = root / "up"
            _git(root, "clone", "--branch", "master", str(bare), str(up))
            (up / "go" / "handwritten_test.go").write_text("package flatdata\n", encoding="utf-8")
            _git(up, "add", "-A"); _git(up, "commit", "-m", "keep"); _git(up, "push", "origin", "master")
            old_rel = _git(bare, "commit-tree", _git(bare, "rev-parse", f"{base}^{{tree}}"), "-p", base, "-m", "old")
            (clone / "go" / "a.go").write_text("package flatdata\nconst V = 2\n", encoding="utf-8")
            (clone / "version.txt").write_text("1.96.484093", encoding="utf-8")
            (clone / "go.mod").write_text("module github.com/arisu-archive/arona-flatbuffers\n\ngo 1.25.0\nreplace x => /tmp/x\n", encoding="utf-8")
            (clone / "uv.lock").write_text("lock\n", encoding="utf-8")
            (clone / ".venv").mkdir(); (clone / ".venv" / "x").write_text("v", encoding="utf-8")

            def mk() -> dict:
                return {"log": [], "repos": {f"{ORG}/arona-flatbuffers": {
                    "bare": str(bare), "latest": "v0.14.0", "retry_405_once": True,
                    "pulls": [{"number": 10, "state": "open", "labels": [{"name": "autorelease: pending"}],
                               "head": {"ref": "release-please--old", "sha": old_rel, "repo": {"full_name": f"{ORG}/arona-flatbuffers"}},
                               "base": {"ref": "master"}, "pub_tag": "v0.14.1"}],
                    "make_rel": {"branch": "release-please--branches--master", "num": 11, "tag": "v0.15.0"},
                }}}

            res, st = _run(root, mk(), ["publish", "flatbuffers"], PUBLISH="false")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual([e for e in st["log"] if e["m"] in ("POST", "PUT", "DELETE")], [])

            res, st = _run(root, mk(), ["publish", "flatbuffers"], PUBLISH="true")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("arona-flatbuffers v0.15.0 (PR #20)", res.stdout)
            self.assertEqual(st["repos"][f"{ORG}/arona-flatbuffers"]["merged"], [20, 11])
            self.assertEqual((root / "st" / "tag-flatbuffers").read_text().strip(), "v0.15.0")
            self.assertNotIn("replace ", _git(bare, "show", "master:go.mod"))
            tree_files = _git(bare, "ls-tree", "-r", "--name-only", "master")
            self.assertIn("handwritten_test.go", tree_files)
            self.assertNotIn("uv.lock", tree_files)
            self.assertNotIn(".venv/x", tree_files)

    def test_resume_merged_unreleased_update_and_released_control(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, clone, _ = _mkrepo(root, "flatbuffers", {
                "go.mod": "module github.com/arisu-archive/arona-flatbuffers\n\ngo 1.25.0\n", "version.txt": "1.95.0",
            }, tag="v0.14.0")
            up = root / "up"
            _git(root, "clone", "--branch", "master", str(bare), str(up))
            (up / "version.txt").write_text("1.96.484093", encoding="utf-8")
            _git(up, "add", "-A"); _git(up, "commit", "-m", "merged"); _git(up, "push", "origin", "master")
            msha = _git(up, "rev-parse", "HEAD")
            _git(clone, "fetch", "origin", "master"); _git(clone, "reset", "--hard", "FETCH_HEAD")
            rel_sha = _git(bare, "commit-tree", _git(bare, "rev-parse", f"{msha}^{{tree}}"), "-p", msha, "-m", "rel")
            closed_pr = {"number": 20, "state": "closed", "merged_at": "2026-12-30T02:00:00Z", "merge_commit_sha": msha,
                         "head": {"ref": "chore/generate-schema-1.96.484093", "sha": msha, "repo": {"full_name": f"{ORG}/arona-flatbuffers"}},
                         "base": {"ref": "master"}}
            open_rp = {"number": 21, "state": "open", "labels": [{"name": "autorelease: pending"}],
                       "head": {"ref": "release-please--branches--master", "sha": rel_sha, "repo": {"full_name": f"{ORG}/arona-flatbuffers"}},
                       "base": {"ref": "master"}, "pub_tag": "v0.15.0"}

            res, st = _run(root, {"log": [], "repos": {f"{ORG}/arona-flatbuffers": {"bare": str(bare), "latest": "v0.14.0", "pulls": [closed_pr, open_rp]}}}, ["publish", "flatbuffers"])
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual([e for e in st["log"] if e["m"] == "POST" and e["p"].endswith("/pulls")], [])
            self.assertEqual(st["repos"][f"{ORG}/arona-flatbuffers"]["merged"], [21])
            self.assertEqual((root / "st" / "tag-flatbuffers").read_text().strip(), "v0.15.0")

            rp99 = {**open_rp, "number": 99, "pub_tag": "v0.16.0"}
            res, st = _run(root, {"log": [], "repos": {f"{ORG}/arona-flatbuffers": {"bare": str(bare), "latest": "v0.15.0", "pulls": [closed_pr, rp99]}}}, ["publish", "flatbuffers"])
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("arona-flatbuffers v0.15.0 (nothing to release)", res.stdout)
            self.assertEqual(st["repos"][f"{ORG}/arona-flatbuffers"].get("merged", []), [])

    def test_data_404_tree_gate_503_failure_and_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, _, _ = _mkrepo(root, "data", {
                "key-tools/arona.txt": "v2.0.0\n", "key-tools/plana.txt": "v2.0.2\n", "japan.txt": "1.76.490871-r99",
                ".github/workflows/custom.yml": "on: workflow_dispatch\njobs:\n  u:\n    with:\n      server: global\n",
                ".github/workflows/jp.yml": "on: workflow_dispatch\njobs:\n  u:\n    with:\n      server: japan\n",
            })
            (root / "st").mkdir(exist_ok=True)
            (root / "st" / "tag-client").write_text("v2.0.1\n", encoding="utf-8")
            (root / "st" / "sha-assets-dumper").write_text("5" * 40 + "\n", encoding="utf-8")

            def mk(match: bool, fail_ver: bool = False) -> dict:
                c1, c2 = "1" * 40, "2" * 40
                return {"log": [], "artifact_ver": "1.96.484093-1823\n", "repos": {f"{ORG}/bluearchive-data": {
                    "bare": str(bare), "next_pr": 60, "rel_commit": c2, "commits": {"global": c1},
                    "trees": {c1: "a" * 40, c2: "a" * 40 if match else "b" * 40}, "retry_405_once": True,
                    "fail_head": "bump-global-version-" if fail_ver else "",
                    "pulls": [{"number": 50, "state": "open", "labels": [],
                               "head": {"ref": "chore/bump-global-version-1.96.484093-1823", "sha": c1, "repo": {"full_name": f"{ORG}/bluearchive-data"}},
                               "base": {"ref": "master"}}],
                }}}

            res, st = _run(root, mk(False), ["data"])
            r = st["repos"][f"{ORG}/bluearchive-data"]
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("::error::", res.stderr)
            self.assertIn("https://github.com/arisu-archive/bluearchive-data/actions/runs/777", res.stdout)
            self.assertEqual(r["dispatches"], ["custom.yml"])
            self.assertEqual(r["polls"], 3)
            self.assertNotIn(50, r.get("merged", []))

            res, st = _run(root, mk(True, fail_ver=True), ["data"])
            self.assertNotEqual(res.returncode, 0)
            self.assertNotIn(50, st["repos"][f"{ORG}/bluearchive-data"].get("merged", []))

            res, st = _run(root, mk(True), ["data"])
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn(50, st["repos"][f"{ORG}/bluearchive-data"]["merged"])
            self.assertEqual(_git(bare, "show", "master:key-tools/arona.txt"), "v2.0.1")

            (root / "st" / "tag-client").write_text("v2.0.3\n", encoding="utf-8")
            res, st = _run(root, mk(True), ["data"], PACKAGE="com.YostarJP.BlueArchive", CLIENT="plana", REGION="japan", VER="1.76.490871", RESUME="true")
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(st["repos"][f"{ORG}/bluearchive-data"].get("dispatches", []), [])
            self.assertEqual(_git(bare, "show", "master:key-tools/plana.txt"), "v2.0.3")


if __name__ == "__main__":
    unittest.main()
