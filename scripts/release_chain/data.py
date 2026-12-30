"""Update bluearchive-data key tools, dispatch extraction, and merge data PRs."""

from __future__ import annotations

import re
import tempfile
import time
from pathlib import Path

from . import ChainError, repos, run
from .github import GitHub
from .publish import fresh_worktree, open_and_merge_pr
from .repos import ChainConfig, PRMetadata


def _key_tool_pr(client: str, go_tag: str) -> PRMetadata:
    return PRMetadata(
        branch=f"chore/bump-{client}-key-tool-{go_tag}",
        title=f"chore(deps): bump {client} key tool to {go_tag}",
        body="",
        labels=(),
    )


def _assets_branch(region: str, resource_version: str) -> str:
    return f"chore/bump-{region}-assets-{resource_version}"


def _version_branch(region: str, resource_version: str) -> str:
    return f"chore/bump-{region}-version-{resource_version}"


def find_data_workflow(worktree_dir: Path, region: str) -> str:
    """Locate the unique workflow filename in bluearchive-data serving region."""
    pattern = re.compile(rf"^ +server: {re.escape(region)}$", re.MULTILINE)
    workflows_dir = worktree_dir / ".github" / "workflows"
    matches = [
        path.name
        for path in sorted(workflows_dir.glob("*.yml"))
        if pattern.search(path.read_text(encoding="utf-8"))
    ]
    if len(matches) != 1:
        raise ChainError(f"Expected 1 workflow for server {region!r} in {workflows_dir}, found {len(matches)}: {matches}")
    return matches[0]


def merge_open_pr(github: GitHub, repo: str, head_branch: str, base: str) -> bool:
    pr = github.find_open_pr(repo, head_branch, base)
    if pr is None:
        return False
    github.merge_pr(repo, pr.number, pr.head_sha)
    return True


def run_data(
    config: ChainConfig,
    github: GitHub,
    *,
    client_tag: str,
    assets_dumper_sha: str,
) -> None:
    config.state_dir.mkdir(parents=True, exist_ok=True)
    go_tag = client_tag.strip()
    ad_sha = assets_dumper_sha.strip()

    repo = repos.DATA_REPO
    worktree_dir = config.state_dir / "wt-data"
    fresh_worktree(config.repo_path("data"), worktree_dir)

    key_tool_file = worktree_dir / "key-tools" / f"{config.client}.txt"
    current_tag = key_tool_file.read_text(encoding="utf-8").strip() if key_tool_file.is_file() else ""
    if config.publish and current_tag != go_tag:
        key_tool_file.parent.mkdir(parents=True, exist_ok=True)
        key_tool_file.write_text(f"{go_tag}\n", encoding="utf-8")
        run("git", "add", "--", f"key-tools/{config.client}.txt", cwd=worktree_dir)
        open_and_merge_pr(
            github, repo, worktree_dir,
            meta=_key_tool_pr(config.client, go_tag), poll_interval=config.poll_interval,
        )

    region_file = worktree_dir / f"{config.region}.txt"
    if config.resume and region_file.is_file():
        published = region_file.read_text(encoding="utf-8").strip()
        if published.startswith(f"{config.version}-"):
            print(f"bluearchive-data already published {published}; skipping extraction.", flush=True)
            return

    workflow_file = find_data_workflow(worktree_dir, config.region)
    if not config.publish:
        print(f"bluearchive-data dry-run (workflow {workflow_file})", flush=True)
        return

    run_id = github.dispatch_workflow(
        repo, workflow_file, ref="master",
        inputs={"expected_client_version": config.version, "assets_dumper_version": ad_sha},
    )
    run_url = f"https://github.com/{repo}/actions/runs/{run_id}"

    while True:
        run_state = github.get_workflow_run(repo, run_id)
        if run_state is not None:
            status, conclusion = run_state
            if status == "completed":
                if conclusion != "success":
                    raise ChainError(f"Data run {run_url} concluded {conclusion}")
                break
        time.sleep(config.poll_interval)

    with tempfile.TemporaryDirectory(prefix="data-res-", dir=config.state_dir) as tmp_dir:
        res_dir = Path(tmp_dir)
        github.download_run_artifact(repo, run_id, "release-chain-result", res_dir)
        res_ver = (res_dir / "version.txt").read_text(encoding="utf-8").strip()

    if not res_ver.startswith(f"{config.version}-"):
        raise ChainError(f"Unexpected resource version {res_ver!r} for {config.version}")

    if not merge_open_pr(github, repo, _assets_branch(config.region, res_ver), config.region):
        release_tag = f"{config.region}-{res_ver}"
        rel_tree = github.release_tree_sha(repo, release_tag)
        reg_tree = github.branch_tree_sha(repo, config.region)
        if not rel_tree or rel_tree != reg_tree:
            raise ChainError(f"Branch {config.region} tree ({reg_tree}) != release {release_tag} tree ({rel_tree})")

    merge_open_pr(github, repo, _version_branch(config.region, res_ver), "master")
