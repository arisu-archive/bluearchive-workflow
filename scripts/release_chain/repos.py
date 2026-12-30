"""Repository metadata, runtime configuration, cloning, and PR naming rules."""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import ChainError, run

ORG = "arisu-archive"
DATA_REPO_NAME = "bluearchive-data"
DATA_REPO = f"{ORG}/{DATA_REPO_NAME}"

PACKAGES: dict[str, tuple[str, str]] = {
    "com.nexon.bluearchive": ("arona", "global"),
    "com.YostarJP.BlueArchive": ("plana", "japan"),
}

PATCH_EXCLUDES: tuple[str, ...] = (":!*go.mod", ":!*go.sum", ":!uv.lock", ":!unicorn")

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"

VERSION_RE = re.compile(r"^[0-9]+(\.[0-9]+)+$")


@dataclass(frozen=True)
class Repo:
    name: str
    branch: str
    title: str
    body: str = ""
    labels: tuple[str, ...] | dict[str, tuple[str, ...]] = ()
    build_deps: tuple[str, ...] = ()
    publish_deps: tuple[str, ...] = ()
    go_dirs: tuple[str, ...] = (".",)
    has_releases: bool = True
    submodules: bool = False


@dataclass(frozen=True)
class PRMetadata:
    branch: str
    title: str
    body: str
    labels: tuple[str, ...]


REPOS: dict[str, Repo] = {
    "flatbuffers": Repo(
        name="{client}-flatbuffers",
        branch="{prefix}/generate-schema-{version}",
        title="feat(apk): generate schema for {version}",
        body="* Version: {version}",
        labels={"arona": ("needs-review",), "plana": ()},
    ),
    "protos": Repo(
        name="{client}-protos",
        branch="{prefix}/generate-protos-{version}",
        title="feat(protos): generate protos for {version}",
        body="* Version: {version}",
        labels={"arona": ("needs-review",), "plana": ("needs-review", "auto-release")},
        build_deps=("flatbuffers",),
        publish_deps=("flatbuffers",),
    ),
    "dao": Repo(
        name="{client}-dao",
        branch="{prefix}/generate-dao-{version}",
        title="feat(dao): generate battle and stage DAO models for {version}",
        body="* Version: {version}",
        labels={"arona": ("needs-review",), "plana": ("needs-review", "auto-release")},
        build_deps=("flatbuffers",),
        publish_deps=("flatbuffers",),
    ),
    "encoder": Repo(
        name="protocol-encoder-go",
        branch="feat/update-{client}-table-{version}",
        title="feat({client}): update encoder table to {version}",
        body="Generated from {package} version {version}.",
        labels=("needs-review",),
        # Local builds replace both flatbuffers and protos; published PRs bump only protos, which pulls flatbuffers.
        build_deps=("flatbuffers", "protos"),
        publish_deps=("protos",),
        go_dirs=(".", "tools"),
        submodules=True,
    ),
    "client": Repo(
        name="go-{client}",
        branch="chore/bump-deps-{flatbuffers}-{protos}-{encoder}",
        title=(
            "fix(deps): bump {client}-flatbuffers to {flatbuffers}, "
            "{client}-protos to {protos}, and protocol-encoder-go to {encoder}"
        ),
        build_deps=("flatbuffers", "protos", "encoder"),
        publish_deps=("flatbuffers", "protos", "encoder"),
    ),
    "assets-dumper": Repo(
        name="assets-dumper",
        branch="chore/bump-flatbuffers",
        title="chore(dep): bump flatbuffers and dao dependencies to latest",
        body="Bump {client}-flatbuffers to {flatbuffers} and {client}-dao to {dao}.",
        build_deps=("flatbuffers", "dao"),
        publish_deps=("flatbuffers", "dao"),
        has_releases=False,
    ),
}

CODE_STAGES: tuple[str, ...] = tuple(REPOS)
BUILD_STAGES: tuple[str, ...] = ("unicorn", *CODE_STAGES)


@dataclass(frozen=True)
class ChainConfig:
    package: str
    version: str
    client: str
    region: str
    chain_root: Path
    game_dir: Path
    state_dir: Path
    patches_dir: Path
    publish: bool = True
    resume: bool = False
    poll_interval: float = 3.0

    @classmethod
    def from_env(cls) -> ChainConfig:
        package = os.environ.get("PACKAGE", "").strip()
        version = os.environ.get("VER", "").strip()
        if package not in PACKAGES:
            raise ChainError(f"Unsupported or missing PACKAGE: {package!r}")
        if not VERSION_RE.fullmatch(version):
            raise ChainError(f"Invalid or missing VER: {version!r}")

        client, region = PACKAGES[package]
        cwd = Path.cwd()
        runner_temp = Path(os.environ.get("RUNNER_TEMP", tempfile.gettempdir()))
        return cls(
            package=package,
            version=version,
            client=client,
            region=region,
            chain_root=cwd / "repos",
            game_dir=cwd.resolve(),
            state_dir=runner_temp / "release-chain-state",
            patches_dir=cwd / "patches",
            publish=os.environ.get("PUBLISH", "true").strip().lower() == "true",
            resume=os.environ.get("RESUME", "false").strip().lower() == "true",
        )

    def repo_path(self, stage: str) -> Path:
        folder = "encoder" if stage == "unicorn" else stage
        return self.chain_root / folder

    def patch_path(self, stage: str) -> Path:
        return self.patches_dir / f"{stage}.patch"

    def state_file(self, stage: str) -> Path:
        if stage == "assets-dumper":
            return self.state_dir / "sha-assets-dumper"
        return self.state_dir / f"tag-{stage}"


def repo_name(stage: str, client: str) -> str:
    return REPOS[stage].name.format(client=client)


def repo_full_name(stage: str, client: str) -> str:
    return f"{ORG}/{repo_name(stage, client)}"


def pr_metadata(stage: str, config: ChainConfig, dep_tags: dict[str, str]) -> PRMetadata:
    spec = REPOS[stage]
    values = {
        "client": config.client,
        "package": config.package,
        "version": config.version,
        "prefix": "feat" if config.client == "plana" else "chore",
        **dep_tags,
    }
    labels = spec.labels[config.client] if isinstance(spec.labels, dict) else spec.labels
    return PRMetadata(
        branch=spec.branch.format(**values),
        title=spec.title.format(**values),
        body=spec.body.format(**values),
        labels=labels,
    )


def clone_repos(config: ChainConfig, target: str) -> list[str]:
    """Shallow-clone the code repositories or bluearchive-data and emit GITHUB_OUTPUT."""
    config.chain_root.mkdir(parents=True, exist_ok=True)
    if target == "code":
        entries = [(stage, repo_name(stage, config.client), REPOS[stage].submodules) for stage in CODE_STAGES]
    else:
        entries = [("data", DATA_REPO_NAME, False)]

    names: list[str] = []
    for stage, name, submodules in entries:
        url = f"https://github.com/{ORG}/{name}.git"
        dest = config.repo_path(stage)
        if submodules:
            run(
                "git", "clone", "--depth", "1", "--branch", "master",
                "--recurse-submodules", "--shallow-submodules", url, dest,
            )
        else:
            run("git", "clone", "--depth", "1", "--branch", "master", url, dest)
        names.append(name)

    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with Path(github_output).open("a", encoding="utf-8") as out:
            out.write("repositories<<EOF\n")
            for name in names:
                out.write(f"{name}\n")
            out.write("EOF\n")
    return names
