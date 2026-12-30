"""CLI entry point for the arisu-archive release chain."""

from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
from pathlib import Path

if __package__:
    from . import ChainError, build, data, github, publish, repos
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from release_chain import ChainError, build, data, github, publish, repos


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="release_chain",
        description="Build, publish, and update data across arisu-archive repositories.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_clone = sub.add_parser("clone", help="Shallow-clone the code repositories or bluearchive-data.")
    p_clone.add_argument("target", choices=("code", "data"))

    p_build = sub.add_parser("build", help="Generate, build, and test one or more repositories.")
    p_build.add_argument("stages", nargs="+", choices=repos.BUILD_STAGES)

    sub.add_parser("export-patches", help="Export generated-file patches for the six code repositories.")

    p_publish = sub.add_parser("publish", help="Apply patches, open/merge PRs, and wait for releases.")
    p_publish.add_argument("stages", nargs="+", choices=repos.CODE_STAGES)

    p_data = sub.add_parser("data", help="Update bluearchive-data key tools and dispatch extraction.")
    p_data.add_argument("--client-tag", required=True, help="Published go-<client> tag.")
    p_data.add_argument("--assets-dumper-sha", required=True, help="Published assets-dumper commit SHA.")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = repos.ChainConfig.from_env()
        if args.command == "clone":
            repos.clone_repos(config, args.target)
        elif args.command == "build":
            for stage in args.stages:
                build.build_stage(config, stage)
        elif args.command == "export-patches":
            build.export_patches(config)
        elif args.command == "publish":
            gh = github.GitHub()
            for stage in args.stages:
                publish.publish_stage(config, gh, stage)
        elif args.command == "data":
            gh = github.GitHub()
            data.run_data(config, gh, client_tag=args.client_tag, assets_dumper_sha=args.assets_dumper_sha)
    except ChainError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        cmd = shlex.join(str(part) for part in exc.cmd) if isinstance(exc.cmd, (list, tuple)) else str(exc.cmd)
        stderr = exc.stderr.strip() if isinstance(exc.stderr, str) and exc.stderr.strip() else ""
        detail = f": {stderr}" if stderr else ""
        print(f"::error::Command failed (exit {exc.returncode}): {cmd}{detail}", file=sys.stderr)
        return exc.returncode or 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
