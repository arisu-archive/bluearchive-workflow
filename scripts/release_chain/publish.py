"""Apply exported patches onto clean worktrees, merge PRs, and wait for releases."""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import time
from pathlib import Path

from . import ChainError, repos, run
from .build import go_module
from .github import GitHub
from .repos import ChainConfig, PRMetadata


def fresh_worktree(repo_dir: Path, worktree_dir: Path) -> None:
    """Create a detached worktree at the latest origin/master commit."""
    run("git", "fetch", "origin", "master", cwd=repo_dir)
    if worktree_dir.exists():
        shutil.rmtree(worktree_dir)
    run("git", "worktree", "prune", cwd=repo_dir)
    run("git", "worktree", "add", "--detach", worktree_dir, "FETCH_HEAD", cwd=repo_dir)


def apply_patch_if_needed(worktree_dir: Path, patch_file: Path) -> None:
    """Apply patch_file unless master already contains its exact changes."""
    if patch_file.exists() and patch_file.stat().st_size == 0:
        return

    reverse_check = subprocess.run(
        ["git", "apply", "--reverse", "--check", str(patch_file)],
        cwd=worktree_dir, capture_output=True, text=True,
    )
    if reverse_check.returncode == 0:
        print(f"Patch {patch_file.name} is already present on master; skipping.", flush=True)
        return

    run("git", "apply", "--index", patch_file, cwd=worktree_dir)


def _git_push_env() -> dict[str, str] | None:
    """Pass GitHub App auth via GIT_CONFIG_* env so credentials never appear in argv or logs."""
    token = os.environ.get("GH_TOKEN", "")
    if not token:
        return None
    basic = base64.b64encode(f"x-access-token:{token}".encode("utf-8")).decode("ascii")
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
    }


def open_and_merge_pr(
    github: GitHub,
    repo: str,
    worktree_dir: Path,
    *,
    meta: PRMetadata,
    poll_interval: float,
) -> tuple[int, str]:
    """Commit staged changes, force-push branch, open or reuse PR, and squash-merge it."""
    run(
        "git", "-c", f"user.name={repos.BOT_NAME}", "-c", f"user.email={repos.BOT_EMAIL}",
        "commit", "-m", meta.title, cwd=worktree_dir,
    )
    head_sha = run("git", "rev-parse", "HEAD", cwd=worktree_dir, capture=True).strip()
    run("git", "push", "--force", "origin", f"HEAD:refs/heads/{meta.branch}", cwd=worktree_dir, env=_git_push_env())

    existing = github.find_open_pr(repo, meta.branch, "master")
    if existing is not None:
        pr_number = existing.number
    else:
        pr_number = github.create_pr(repo, title=meta.title, body=meta.body, head=meta.branch, base="master")
    github.add_labels(repo, pr_number, meta.labels)
    merge_sha = github.merge_pr(repo, pr_number, head_sha, retry_405=True, poll_interval=poll_interval)
    return pr_number, merge_sha


def wait_for_release(github: GitHub, repo: str, commit: str, poll_interval: float) -> str:
    """Return the tag that contains commit, merging the matching Release Please PR when ready."""
    while True:
        tag = github.latest_release_tag(repo)
        if tag and github.contains(repo, tag, commit):
            return tag
        for pr in github.pending_release_prs(repo):
            if github.contains(repo, pr.head_sha, commit):
                github.try_merge_release_pr(repo, pr.number, pr.head_sha)
                break
        time.sleep(poll_interval)


def _has_staged_changes(worktree_dir: Path) -> bool:
    check = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=worktree_dir)
    if check.returncode == 0:
        return False
    if check.returncode == 1:
        return True
    raise ChainError(f"git diff --cached --quiet failed with exit {check.returncode} in {worktree_dir}")


def _read_dep_tags(config: ChainConfig, deps: tuple[str, ...]) -> dict[str, str]:
    tags: dict[str, str] = {}
    for dep in deps:
        state_path = config.state_file(dep)
        if not state_path.is_file():
            raise ChainError(f"Missing dependency output for {dep}: {state_path}")
        tags[dep] = state_path.read_text(encoding="utf-8").strip()
    return tags


def publish_stage(config: ChainConfig, github: GitHub, stage: str) -> str:
    spec = repos.REPOS[stage]
    config.state_dir.mkdir(parents=True, exist_ok=True)
    repo = repos.repo_full_name(stage, config.client)
    src_dir = config.repo_path(stage)
    worktree_dir = config.state_dir / f"wt-{stage}"
    patch_file = config.patch_path(stage)

    dep_tags = _read_dep_tags(config, spec.publish_deps)
    meta = repos.pr_metadata(stage, config, dep_tags)
    dep_specs = [f"{go_module(config.repo_path(dep))}@{dep_tags[dep]}" for dep in spec.publish_deps]

    fresh_worktree(src_dir, worktree_dir)
    apply_patch_if_needed(worktree_dir, patch_file)

    skip_go_get = any(tag == "dry-run" for tag in dep_tags.values())
    for rel_dir in spec.go_dirs:
        go_dir = worktree_dir if rel_dir == "." else worktree_dir / rel_dir
        if dep_specs and not skip_go_get:
            run("go", "get", *dep_specs, cwd=go_dir)
        run("go", "mod", "tidy", cwd=go_dir)

    run("git", "add", "-A", cwd=worktree_dir)
    head_sha = run("git", "rev-parse", "HEAD", cwd=worktree_dir, capture=True).strip()

    merge_sha = ""
    note = "nothing to release"
    if _has_staged_changes(worktree_dir):
        if config.publish:
            pr_number, merge_sha = open_and_merge_pr(
                github, repo, worktree_dir, meta=meta, poll_interval=config.poll_interval,
            )
            note = f"PR #{pr_number}"
        else:
            run("git", "diff", "--cached", "--stat", cwd=worktree_dir)
            note = "dry-run"

    if not spec.has_releases:
        result = merge_sha or head_sha
    elif merge_sha:
        result = wait_for_release(github, repo, merge_sha, config.poll_interval)
    else:
        latest = github.latest_release_tag(repo)
        if config.publish:
            merged_sha = github.latest_merged_pr_sha(repo, meta.branch, "master")
            if merged_sha and not (latest and github.contains(repo, latest, merged_sha)):
                result = wait_for_release(github, repo, merged_sha, config.poll_interval)
                note = "resumed release"
            else:
                if not latest:
                    raise ChainError(f"No release exists for {repo} and no update PR was opened")
                result = latest
        else:
            result = latest or "dry-run"

    config.state_file(stage).write_text(f"{result}\n", encoding="utf-8")
    short_name = repo.split("/", 1)[1]
    print(f"{short_name} {result} ({note})", flush=True)
    return result
