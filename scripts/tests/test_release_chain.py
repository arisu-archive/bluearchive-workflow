"""Offline integration tests for scripts/release_chain using real Git repos and a fake GitHub client."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from dataclasses import dataclass, field
from pathlib import Path

from scripts.release_chain import ChainError, build, data, publish, repos
from scripts.release_chain.github import PullRequest

ORG = repos.ORG
WORKFLOW_FILE = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "release-chain.yml"


def _runner_refs_outside_steps(workflow_text: str) -> list[str]:
    """Return any '${{ runner.* }}' lines that appear outside a job's steps block."""
    bad: list[str] = []
    in_steps = False
    for line in workflow_text.splitlines():
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if not stripped or stripped.startswith("#"):
            continue
        if indent <= 4 and stripped.startswith("steps:"):
            in_steps = True
        elif indent <= 4 and not stripped.startswith("-"):
            in_steps = False
        if not in_steps and "${{" in line and "runner." in line:
            bad.append(line.strip())
    return bad

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _bare_git(bare: Path, *args: str) -> str:
    return subprocess.run(
        ["git", f"--git-dir={bare}", *args],
        env=GIT_ENV,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _bare_git_ok(bare: Path, *args: str) -> bool:
    return (
        subprocess.run(
            ["git", f"--git-dir={bare}", *args],
            env=GIT_ENV,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _mkrepo(
    root: Path,
    name: str,
    files: dict[str, str],
    tag: str | None = None,
) -> tuple[Path, Path, str]:
    bare = root / f"{name}.git"
    seed = root / f"{name}-seed"
    clone = root / "repos" / name
    bare.mkdir(parents=True)
    _git(bare, "init", "--bare", "-b", "master")
    _git(root, "clone", str(bare), str(seed))
    _git(seed, "checkout", "-b", "master")
    for rel, content in files.items():
        path = seed / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-m", "init")
    _git(seed, "push", "-u", "origin", "master")
    sha = _git(seed, "rev-parse", "HEAD")
    if tag:
        _bare_git(bare, "tag", tag, sha)
    clone.parent.mkdir(parents=True, exist_ok=True)
    _git(root, "clone", "--depth", "1", "--branch", "master", str(bare), str(clone))
    return bare, clone, sha


def _reclone(root: Path, bare: Path, name: str) -> Path:
    clone = root / "repos" / name
    if clone.exists():
        shutil.rmtree(clone)
    _git(root, "clone", "--depth", "1", "--branch", "master", str(bare), str(clone))
    return clone


def _config(
    root: Path,
    *,
    package: str = "com.nexon.bluearchive",
    version: str = "1.96.484093",
    publish_flag: bool = True,
    resume: bool = False,
) -> repos.ChainConfig:
    client, region = repos.PACKAGES[package]
    return repos.ChainConfig(
        package=package,
        version=version,
        client=client,
        region=region,
        chain_root=root / "repos",
        game_dir=root,
        state_dir=root / "state",
        patches_dir=root / "patches",
        publish=publish_flag,
        resume=resume,
        poll_interval=0.0,
    )


@dataclass
class FakePR:
    number: int
    head_ref: str
    head_sha: str
    base_ref: str
    state: str = "open"
    labels: list[str] = field(default_factory=list)
    merged_at: str | None = None
    merge_commit_sha: str | None = None
    retry_405: int = 0
    move_once: str | None = None
    pub_tag: str | None = None

    def to_pr(self) -> PullRequest:
        return PullRequest(
            number=self.number,
            head_ref=self.head_ref,
            head_sha=self.head_sha,
            base_ref=self.base_ref,
            labels=tuple(self.labels),
        )


@dataclass
class FakeRepoState:
    bare: Path
    latest: str | None = None
    next_pr: int = 20
    pulls: list[FakePR] = field(default_factory=list)
    merged: list[int] = field(default_factory=list)
    created: list[int] = field(default_factory=list)
    retry_405_once: bool = False
    make_rel: dict[str, object] | None = None
    fail_head: str = ""
    rel_commit: str = ""
    commits: dict[str, str] = field(default_factory=dict)
    trees: dict[str, str] = field(default_factory=dict)
    dispatches: list[str] = field(default_factory=list)
    polls: int = 0
    artifact_ver: str = ""


class FakeGitHub:
    """In-memory test double matching scripts.release_chain.github.GitHub."""

    def __init__(self, repo_states: dict[str, FakeRepoState]) -> None:
        self.repos = repo_states
        self.writes: list[tuple[str, str]] = []

    def latest_release_tag(self, repo: str) -> str | None:
        return self.repos[repo].latest

    def contains(self, repo: str, base: str, commit: str) -> bool:
        bare = self.repos[repo].bare
        base_sha = _bare_git(bare, "rev-parse", base)
        commit_sha = _bare_git(bare, "rev-parse", commit)
        if base_sha == commit_sha:
            return True
        return _bare_git_ok(bare, "merge-base", "--is-ancestor", commit_sha, base_sha)

    def find_open_pr(self, repo: str, head_branch: str, base: str) -> PullRequest | None:
        st = self.repos[repo]
        if st.fail_head and st.fail_head in head_branch:
            raise subprocess.CalledProcessError(
                1,
                ["gh", "api", f"repos/{repo}/pulls"],
                stderr="gh: Service Unavailable (HTTP 503)\n",
            )
        for pr in st.pulls:
            if pr.state == "open" and pr.head_ref == head_branch and pr.base_ref == base:
                return pr.to_pr()
        return None

    def latest_merged_pr_sha(self, repo: str, head_branch: str, base: str) -> str | None:
        merged = [
            pr
            for pr in self.repos[repo].pulls
            if pr.state == "closed"
            and pr.merged_at is not None
            and pr.head_ref == head_branch
            and pr.base_ref == base
        ]
        if not merged:
            return None
        merged.sort(key=lambda pr: (pr.merged_at or "", pr.number))
        return merged[-1].merge_commit_sha

    def pending_release_prs(self, repo: str, base: str = "master") -> list[PullRequest]:
        result: list[PullRequest] = []
        for pr in self.repos[repo].pulls:
            if pr.state != "open" or pr.base_ref != base:
                continue
            if not pr.head_ref.startswith("release-please--"):
                continue
            if "autorelease: pending" not in pr.labels or "autorelease: tagged" in pr.labels:
                continue
            result.append(pr.to_pr())
        return result

    def create_pr(self, repo: str, *, title: str, body: str, head: str, base: str) -> int:
        self.writes.append(("create_pr", repo))
        st = self.repos[repo]
        sha = _bare_git(st.bare, "rev-parse", f"refs/heads/{head}")
        num = st.next_pr
        st.next_pr += 1
        pr = FakePR(
            number=num,
            head_ref=head,
            head_sha=sha,
            base_ref=base,
            retry_405=1 if st.retry_405_once else 0,
        )
        st.retry_405_once = False
        st.pulls.append(pr)
        st.created.append(num)
        return num

    def add_labels(self, repo: str, pr_number: int, labels: tuple[str, ...]) -> None:
        if not labels:
            return
        self.writes.append(("add_labels", repo))
        pr = next(p for p in self.repos[repo].pulls if p.number == pr_number)
        for label in labels:
            if label not in pr.labels:
                pr.labels.append(label)

    def _squash_merge(self, repo: str, pr: FakePR, head_sha: str) -> str:
        st = self.repos[repo]
        if head_sha != pr.head_sha:
            raise subprocess.CalledProcessError(
                1,
                ["gh", "api", "-X", "PUT", f"repos/{repo}/pulls/{pr.number}/merge"],
                stderr="gh: Head branch was modified (HTTP 409)\n",
            )
        if _bare_git_ok(st.bare, "cat-file", "-e", head_sha):
            tree = _bare_git(st.bare, "rev-parse", f"{head_sha}^{{tree}}")
            parent = _bare_git(st.bare, "rev-parse", f"refs/heads/{pr.base_ref}")
            merge_sha = _bare_git(st.bare, "commit-tree", tree, "-p", parent, "-m", "squash")
            _bare_git(st.bare, "update-ref", f"refs/heads/{pr.base_ref}", merge_sha)
        else:
            merge_sha = "a" * 39 + str(pr.number % 10)

        pr.state = "closed"
        pr.merged_at = "2026-12-30T03:00:00Z"
        pr.merge_commit_sha = merge_sha
        st.merged.append(pr.number)

        if st.make_rel and not pr.head_ref.startswith("release-please--"):
            cfg = st.make_rel
            st.make_rel = None
            tree = _bare_git(st.bare, "rev-parse", f"{merge_sha}^{{tree}}")
            s1 = _bare_git(st.bare, "commit-tree", tree, "-p", merge_sha, "-m", "r1")
            s2 = _bare_git(st.bare, "commit-tree", tree, "-p", merge_sha, "-m", "r2")
            _bare_git(st.bare, "update-ref", f"refs/heads/{cfg['branch']}", s2)
            st.pulls.append(
                FakePR(
                    number=int(cfg["num"]),
                    head_ref=str(cfg["branch"]),
                    head_sha=s1,
                    base_ref="master",
                    labels=["autorelease: pending"],
                    move_once=s2,
                    pub_tag=str(cfg["tag"]),
                )
            )
        if pr.pub_tag:
            _bare_git(st.bare, "tag", "-f", pr.pub_tag, merge_sha)
            st.latest = pr.pub_tag
        return merge_sha

    def merge_pr(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        *,
        retry_405: bool = False,
        poll_interval: float = 3.0,
    ) -> str:
        self.writes.append(("merge_pr", repo))
        pr = next(p for p in self.repos[repo].pulls if p.number == pr_number)
        retries_left = 10 if retry_405 else 0
        while True:
            if pr.retry_405 > 0:
                pr.retry_405 -= 1
                if retries_left > 0:
                    retries_left -= 1
                    continue
                raise subprocess.CalledProcessError(
                    1,
                    ["gh", "api", "-X", "PUT", f"repos/{repo}/pulls/{pr_number}/merge"],
                    stderr="gh: Pull Request is not mergeable (HTTP 405)\n",
                )
            return self._squash_merge(repo, pr, head_sha)

    def try_merge_release_pr(self, repo: str, pr_number: int, head_sha: str) -> None:
        self.writes.append(("try_merge_release_pr", repo))
        pr = next(p for p in self.repos[repo].pulls if p.number == pr_number)
        if pr.move_once is not None:
            pr.head_sha = pr.move_once
            pr.move_once = None
            return
        if head_sha != pr.head_sha:
            return
        self._squash_merge(repo, pr, head_sha)

    def dispatch_workflow(
        self,
        repo: str,
        workflow_file: str,
        ref: str,
        inputs: dict[str, str],
    ) -> int:
        self.writes.append(("dispatch_workflow", repo))
        self.repos[repo].dispatches.append(workflow_file)
        return 777

    def get_workflow_run(self, repo: str, run_id: int) -> tuple[str, str | None] | None:
        st = self.repos[repo]
        poll_index = st.polls
        st.polls += 1
        if poll_index < 2:
            return None
        return ("completed", "success")

    def download_run_artifact(
        self,
        repo: str,
        run_id: int,
        artifact_name: str,
        dest: Path,
    ) -> None:
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "version.txt").write_text(self.repos[repo].artifact_ver, encoding="utf-8")

    def release_tree_sha(self, repo: str, tag: str) -> str:
        st = self.repos[repo]
        return st.trees[st.rel_commit]

    def branch_tree_sha(self, repo: str, branch: str) -> str:
        st = self.repos[repo]
        return st.trees[st.commits[branch]]


class ReleaseChainTests(unittest.TestCase):
    def test_release_pr_selection_preserves_newer_master_and_dry_run_control(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, clone, base = _mkrepo(
                root,
                "flatbuffers",
                {
                    ".gitignore": ".venv/\n",
                    "go.mod": "module github.com/arisu-archive/arona-flatbuffers\n\ngo 1.25.0\n",
                    "go/a.go": "package flatdata\nconst V = 1\n",
                    "version.txt": "1.95.0",
                },
                tag="v0.14.0",
            )
            upstream = root / "upstream"
            _git(root, "clone", "--branch", "master", str(bare), str(upstream))
            (upstream / "go" / "handwritten_test.go").write_text("package flatdata\n", encoding="utf-8")
            _git(upstream, "add", "-A")
            _git(upstream, "commit", "-m", "handwritten")
            _git(upstream, "push", "origin", "master")
            master_before = _bare_git(bare, "rev-parse", "refs/heads/master")

            old_rel = _bare_git(
                bare,
                "commit-tree",
                _bare_git(bare, "rev-parse", f"{base}^{{tree}}"),
                "-p",
                base,
                "-m",
                "old release",
            )

            (clone / "go" / "a.go").write_text("package flatdata\nconst V = 2\n", encoding="utf-8")
            (clone / "version.txt").write_text("1.96.484093", encoding="utf-8")
            (clone / "go.mod").write_text(
                "module github.com/arisu-archive/arona-flatbuffers\n\ngo 1.25.0\nreplace x => /tmp/x\n",
                encoding="utf-8",
            )
            (clone / "uv.lock").write_text("lock\n", encoding="utf-8")
            (clone / ".venv").mkdir()
            (clone / ".venv" / "x").write_text("v", encoding="utf-8")

            build.export_patches(_config(root), stages=("flatbuffers",))
            _reclone(root, bare, "flatbuffers")

            repo = f"{ORG}/arona-flatbuffers"

            def make_gh() -> FakeGitHub:
                return FakeGitHub(
                    {
                        repo: FakeRepoState(
                            bare=bare,
                            latest="v0.14.0",
                            retry_405_once=True,
                            pulls=[
                                FakePR(
                                    number=10,
                                    head_ref="release-please--old",
                                    head_sha=old_rel,
                                    base_ref="master",
                                    labels=["autorelease: pending"],
                                    pub_tag="v0.14.1",
                                )
                            ],
                            make_rel={
                                "branch": "release-please--branches--master",
                                "num": 11,
                                "tag": "v0.15.0",
                            },
                        )
                    }
                )

            gh_dry = make_gh()
            dry_tag = publish.publish_stage(_config(root, publish_flag=False), gh_dry, "flatbuffers")
            self.assertEqual(dry_tag, "v0.14.0")
            self.assertEqual(gh_dry.writes, [])
            self.assertEqual(_bare_git(bare, "rev-parse", "refs/heads/master"), master_before)

            gh_live = make_gh()
            tag = publish.publish_stage(_config(root, publish_flag=True), gh_live, "flatbuffers")
            self.assertEqual(tag, "v0.15.0")
            self.assertEqual(gh_live.repos[repo].merged, [20, 11])
            self.assertEqual((root / "state" / "tag-flatbuffers").read_text().strip(), "v0.15.0")
            self.assertNotIn("replace ", _bare_git(bare, "show", "master:go.mod"))
            tree_files = _bare_git(bare, "ls-tree", "-r", "--name-only", "master")
            self.assertIn("go/handwritten_test.go", tree_files)
            self.assertNotIn("uv.lock", tree_files)
            self.assertNotIn(".venv/x", tree_files)

            # Regression: runner.* context is invalid in workflow/job-level env blocks.
            self.assertEqual(_runner_refs_outside_steps(WORKFLOW_FILE.read_text(encoding="utf-8")), [])
            self.assertTrue(
                _runner_refs_outside_steps("jobs:\n  p:\n    env:\n      S: ${{ runner.temp }}/s\n    steps:\n      - run: echo ok\n")
            )

    def test_rerun_publish_with_same_patch_resumes_unreleased_skips_released_and_rejects_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, clone, _ = _mkrepo(
                root,
                "flatbuffers",
                {
                    "go.mod": "module github.com/arisu-archive/arona-flatbuffers\n\ngo 1.25.0\n",
                    "go/a.go": "package flatdata\nconst V = 1\n",
                    "version.txt": "1.95.0",
                },
                tag="v0.14.0",
            )
            (clone / "go" / "a.go").write_text("package flatdata\nconst V = 2\n", encoding="utf-8")
            (clone / "version.txt").write_text("1.96.484093", encoding="utf-8")
            build.export_patches(_config(root), stages=("flatbuffers",))
            self.assertGreater((root / "patches" / "flatbuffers.patch").stat().st_size, 0)

            upstream = root / "upstream"
            _git(root, "clone", "--branch", "master", str(bare), str(upstream))
            (upstream / "go" / "a.go").write_text("package flatdata\nconst V = 2\n", encoding="utf-8")
            (upstream / "version.txt").write_text("1.96.484093", encoding="utf-8")
            _git(upstream, "add", "-A")
            _git(upstream, "commit", "-m", "merged previously")
            _git(upstream, "push", "origin", "master")
            merged_sha = _git(upstream, "rev-parse", "HEAD")

            _reclone(root, bare, "flatbuffers")
            rel_sha = _bare_git(
                bare,
                "commit-tree",
                _bare_git(bare, "rev-parse", f"{merged_sha}^{{tree}}"),
                "-p",
                merged_sha,
                "-m",
                "release please",
            )
            repo = f"{ORG}/arona-flatbuffers"
            closed_update = FakePR(
                number=20,
                head_ref="chore/generate-schema-1.96.484093",
                head_sha=merged_sha,
                base_ref="master",
                state="closed",
                merged_at="2026-12-30T02:00:00Z",
                merge_commit_sha=merged_sha,
            )
            open_rp = FakePR(
                number=21,
                head_ref="release-please--branches--master",
                head_sha=rel_sha,
                base_ref="master",
                labels=["autorelease: pending"],
                pub_tag="v0.15.0",
            )

            # Re-run with the same non-empty patch: already merged, not yet released -> finishes release without a new PR.
            gh_resume = FakeGitHub(
                {repo: FakeRepoState(bare=bare, latest="v0.14.0", pulls=[closed_update, open_rp])}
            )
            tag = publish.publish_stage(_config(root), gh_resume, "flatbuffers")
            self.assertEqual(tag, "v0.15.0")
            self.assertEqual(gh_resume.repos[repo].created, [])
            self.assertEqual(gh_resume.repos[repo].merged, [21])
            self.assertEqual((root / "state" / "tag-flatbuffers").read_text().strip(), "v0.15.0")

            # Re-run again with the same patch after release: skips PR and ignores unrelated pending release PR #99.
            unrelated_rp = FakePR(
                number=99,
                head_ref="release-please--branches--master",
                head_sha=rel_sha,
                base_ref="master",
                labels=["autorelease: pending"],
                pub_tag="v0.16.0",
            )
            gh_done = FakeGitHub(
                {repo: FakeRepoState(bare=bare, latest="v0.15.0", pulls=[closed_update, unrelated_rp])}
            )
            tag_again = publish.publish_stage(_config(root), gh_done, "flatbuffers")
            self.assertEqual(tag_again, "v0.15.0")
            self.assertEqual(gh_done.repos[repo].created, [])
            self.assertEqual(gh_done.repos[repo].merged, [])

            # Control: a real conflict on master must fail instead of being treated as already applied.
            _git(upstream, "pull", "--ff-only", "origin", "master")
            (upstream / "go" / "a.go").write_text("package flatdata\nconst V = 999\n", encoding="utf-8")
            _git(upstream, "add", "-A")
            _git(upstream, "commit", "-m", "conflicting edit")
            _git(upstream, "push", "origin", "master")
            with self.assertRaises(subprocess.CalledProcessError):
                publish.publish_stage(_config(root), gh_done, "flatbuffers")

    def test_data_404_tree_gate_503_failure_and_controls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, _, _ = _mkrepo(
                root,
                "data",
                {
                    "key-tools/arona.txt": "v2.0.0\n",
                    "key-tools/plana.txt": "v2.0.2\n",
                    "japan.txt": "1.76.490871-r99",
                    ".github/workflows/custom.yml": "on: workflow_dispatch\njobs:\n  u:\n    with:\n      server: global\n",
                    ".github/workflows/jp.yml": "on: workflow_dispatch\njobs:\n  u:\n    with:\n      server: japan\n",
                },
            )
            repo = repos.DATA_REPO
            ad_sha = "5" * 40

            def make_gh(*, trees_match: bool, fail_ver_pr: bool = False) -> FakeGitHub:
                c1, c2 = "1" * 40, "2" * 40
                return FakeGitHub(
                    {
                        repo: FakeRepoState(
                            bare=bare,
                            next_pr=60,
                            rel_commit=c2,
                            commits={"global": c1},
                            trees={c1: "a" * 40, c2: "a" * 40 if trees_match else "b" * 40},
                            retry_405_once=True,
                            fail_head="bump-global-version-" if fail_ver_pr else "",
                            artifact_ver="1.96.484093-1823\n",
                            pulls=[
                                FakePR(
                                    number=50,
                                    head_ref="chore/bump-global-version-1.96.484093-1823",
                                    head_sha=c1,
                                    base_ref="master",
                                )
                            ],
                        )
                    }
                )

            # Dry-run control: validates workflow discovery with zero writes.
            gh_dry = make_gh(trees_match=True)
            data.run_data(
                _config(root, publish_flag=False),
                gh_dry,
                client_tag="v2.0.1",
                assets_dumper_sha=ad_sha,
            )
            self.assertEqual(gh_dry.writes, [])
            self.assertEqual(_bare_git(bare, "show", "master:key-tools/arona.txt"), "v2.0.0")

            # Missing assets PR + mismatched release tree stops before merging version PR; transient 404s keep polling.
            gh_mismatch = make_gh(trees_match=False)
            with self.assertRaises(ChainError):
                data.run_data(
                    _config(root),
                    gh_mismatch,
                    client_tag="v2.0.1",
                    assets_dumper_sha=ad_sha,
                )
            self.assertEqual(gh_mismatch.repos[repo].dispatches, ["custom.yml"])
            self.assertEqual(gh_mismatch.repos[repo].polls, 3)
            self.assertNotIn(50, gh_mismatch.repos[repo].merged)

            # GitHub 503 during version PR lookup must fail instead of being treated as no PR.
            gh_503 = make_gh(trees_match=True, fail_ver_pr=True)
            with self.assertRaises(subprocess.CalledProcessError):
                data.run_data(
                    _config(root),
                    gh_503,
                    client_tag="v2.0.1",
                    assets_dumper_sha=ad_sha,
                )
            self.assertNotIn(50, gh_503.repos[repo].merged)

            # Matching trees control: merges version PR and keeps key-tool updated.
            gh_ok = make_gh(trees_match=True)
            data.run_data(
                _config(root),
                gh_ok,
                client_tag="v2.0.1",
                assets_dumper_sha=ad_sha,
            )
            self.assertIn(50, gh_ok.repos[repo].merged)
            self.assertEqual(_bare_git(bare, "show", "master:key-tools/arona.txt"), "v2.0.1")

            # Japan resume when version is already published: updates key-tool only, skips extraction dispatch.
            gh_resume = make_gh(trees_match=True)
            data.run_data(
                _config(
                    root,
                    package="com.YostarJP.BlueArchive",
                    version="1.76.490871",
                    resume=True,
                ),
                gh_resume,
                client_tag="v2.0.3",
                assets_dumper_sha=ad_sha,
            )
            self.assertEqual(gh_resume.repos[repo].dispatches, [])
            self.assertEqual(_bare_git(bare, "show", "master:key-tools/plana.txt"), "v2.0.3")


if __name__ == "__main__":
    unittest.main()
