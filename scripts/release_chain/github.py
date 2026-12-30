"""GitHub REST and Actions wrapper backed exclusively by the gh CLI."""

from __future__ import annotations

import json
import re
import subprocess
import time
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any

HTTP_STATUS_RE = re.compile(r"HTTP (\d{3})\b")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


@dataclass(frozen=True)
class PullRequest:
    number: int
    head_ref: str
    head_sha: str
    base_ref: str
    labels: tuple[str, ...] = ()


def _http_status(exc: subprocess.CalledProcessError) -> int | None:
    stderr = exc.stderr if isinstance(exc.stderr, str) else ""
    match = HTTP_STATUS_RE.search(stderr)
    return int(match.group(1)) if match else None


def _parse_pr(raw: dict[str, Any]) -> PullRequest:
    labels = tuple(label["name"] for label in raw.get("labels", ()) if "name" in label)
    return PullRequest(
        number=int(raw["number"]),
        head_ref=raw["head"]["ref"],
        head_sha=raw["head"]["sha"],
        base_ref=raw["base"]["ref"],
        labels=labels,
    )


class GitHub:
    """Typed wrapper over gh api / gh run calls for the release chain."""

    def _gh(self, *args: str | Path, input_text: str | None = None) -> str:
        cmd = ["gh", *(str(arg) for arg in args)]
        completed = subprocess.run(cmd, input=input_text, capture_output=True, text=True, check=True)
        return completed.stdout

    def _api_json(self, *args: str, input_text: str | None = None) -> Any:
        return json.loads(self._gh("api", *args, input_text=input_text))

    def _api_json_or_404(self, *args: str) -> Any | None:
        try:
            return self._api_json(*args)
        except subprocess.CalledProcessError as exc:
            if _http_status(exc) == 404:
                return None
            raise

    def _api_paginated(self, endpoint: str) -> list[dict[str, Any]]:
        pages = self._api_json("--paginate", "--slurp", endpoint)
        return [item for page in pages for item in page]

    def latest_release_tag(self, repo: str) -> str | None:
        data = self._api_json_or_404(f"repos/{repo}/releases/latest")
        return (data.get("tag_name") or None) if data is not None else None

    def contains(self, repo: str, base: str, commit: str) -> bool:
        encoded_base = urllib.parse.quote(base, safe="")
        encoded_commit = urllib.parse.quote(commit, safe="")
        data = self._api_json(f"repos/{repo}/compare/{encoded_base}...{encoded_commit}")
        return data["status"] in ("identical", "behind")

    def find_open_pr(self, repo: str, head_branch: str, base: str) -> PullRequest | None:
        owner = repo.split("/", 1)[0]
        query = urllib.parse.urlencode({"state": "open", "base": base, "head": f"{owner}:{head_branch}", "per_page": "100"})
        pulls = self._api_paginated(f"repos/{repo}/pulls?{query}")
        return _parse_pr(pulls[0]) if pulls else None

    def latest_merged_pr_sha(self, repo: str, head_branch: str, base: str) -> str | None:
        owner = repo.split("/", 1)[0]
        query = urllib.parse.urlencode({"state": "closed", "base": base, "head": f"{owner}:{head_branch}", "per_page": "100"})
        pulls = self._api_paginated(f"repos/{repo}/pulls?{query}")
        merged = [pr for pr in pulls if pr.get("merged_at") is not None]
        if not merged:
            return None
        merged.sort(key=lambda pr: (pr["merged_at"], pr["number"]))
        return merged[-1].get("merge_commit_sha") or None

    def pending_release_prs(self, repo: str, base: str = "master") -> list[PullRequest]:
        query = urllib.parse.urlencode({"state": "open", "base": base, "per_page": "100"})
        pulls = self._api_paginated(f"repos/{repo}/pulls?{query}")
        result: list[PullRequest] = []
        for raw in pulls:
            pr = _parse_pr(raw)
            if not pr.head_ref.startswith("release-please--"):
                continue
            if "autorelease: pending" not in pr.labels or "autorelease: tagged" in pr.labels:
                continue
            result.append(pr)
        return result

    def create_pr(self, repo: str, *, title: str, body: str, head: str, base: str) -> int:
        data = self._api_json(
            "-X", "POST", f"repos/{repo}/pulls",
            "-f", f"title={title}", "-f", f"body={body}", "-f", f"head={head}", "-f", f"base={base}",
        )
        number = int(data["number"])
        print(f"Opened PR https://github.com/{repo}/pull/{number}", flush=True)
        return number

    def add_labels(self, repo: str, pr_number: int, labels: tuple[str, ...]) -> None:
        if not labels:
            return
        payload = json.dumps({"labels": list(labels)})
        self._api_json("-X", "POST", f"repos/{repo}/issues/{pr_number}/labels", "--input", "-", input_text=payload)

    def merge_pr(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        *,
        retry_405: bool = False,
        poll_interval: float = 3.0,
    ) -> str:
        """Squash-merge a PR at head_sha, retrying HTTP 405 while GitHub computes mergeability."""
        retries_left = 10 if retry_405 else 0
        while True:
            try:
                data = self._api_json(
                    "-X", "PUT", f"repos/{repo}/pulls/{pr_number}/merge",
                    "-f", f"sha={head_sha}", "-f", "merge_method=squash",
                )
                print(f"Merged PR https://github.com/{repo}/pull/{pr_number}", flush=True)
                return str(data["sha"])
            except subprocess.CalledProcessError as exc:
                if retries_left > 0 and _http_status(exc) == 405:
                    retries_left -= 1
                    time.sleep(poll_interval)
                    continue
                raise

    def try_merge_release_pr(self, repo: str, pr_number: int, head_sha: str) -> None:
        """Attempt to squash-merge a Release Please PR, ignoring 405/409/422 when its head moved."""
        try:
            self._api_json(
                "-X", "PUT", f"repos/{repo}/pulls/{pr_number}/merge",
                "-f", f"sha={head_sha}", "-f", "merge_method=squash",
            )
            print(f"Merged release PR https://github.com/{repo}/pull/{pr_number}", flush=True)
        except subprocess.CalledProcessError as exc:
            if _http_status(exc) in (405, 409, 422):
                return
            raise

    def dispatch_workflow(self, repo: str, workflow_file: str, ref: str, inputs: dict[str, str]) -> int:
        args = [
            "-X", "POST", f"repos/{repo}/actions/workflows/{workflow_file}/dispatches",
            "-f", f"ref={ref}", "-F", "return_run_details=true",
        ]
        for key, value in inputs.items():
            args.extend(["-f", f"inputs[{key}]={value}"])
        data = self._api_json(*args)
        run_id = int(data["workflow_run_id"])
        print(f"Dispatched workflow https://github.com/{repo}/actions/runs/{run_id}", flush=True)
        return run_id

    def get_workflow_run(self, repo: str, run_id: int) -> tuple[str, str | None] | None:
        data = self._api_json_or_404(f"repos/{repo}/actions/runs/{run_id}")
        if data is None:
            return None
        return str(data["status"]), data.get("conclusion")

    def download_run_artifact(self, repo: str, run_id: int, artifact_name: str, dest: Path) -> None:
        self._gh("run", "download", str(run_id), "--repo", repo, "-n", artifact_name, "-D", dest)

    def release_tree_sha(self, repo: str, tag: str) -> str:
        encoded_tag = urllib.parse.quote(tag, safe="")
        release = self._api_json(f"repos/{repo}/releases/tags/{encoded_tag}")
        target = str(release["target_commitish"])
        if not COMMIT_SHA_RE.fullmatch(target):
            encoded_target = urllib.parse.quote(target, safe="")
            target = str(self._api_json(f"repos/{repo}/commits/{encoded_target}")["sha"])
        commit = self._api_json(f"repos/{repo}/git/commits/{target}")
        return str(commit["tree"]["sha"])

    def branch_tree_sha(self, repo: str, branch: str) -> str:
        encoded_branch = urllib.parse.quote(branch, safe="")
        sha = str(self._api_json(f"repos/{repo}/commits/{encoded_branch}")["sha"])
        commit = self._api_json(f"repos/{repo}/git/commits/{sha}")
        return str(commit["tree"]["sha"])
