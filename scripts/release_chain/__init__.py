"""Release chain orchestration package for arisu-archive repositories."""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

DEFAULT_GOPRIVATE = "github.com/arisu-archive"


class ChainError(RuntimeError):
    """Raised when a release chain invariant or external check fails."""


def _merged_env(extra: dict[str, str] | None) -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("GOPRIVATE", DEFAULT_GOPRIVATE)
    if extra:
        env.update(extra)
    return env


def _announce(cmd: list[str], cwd: Path | None) -> None:
    prefix = f"[{cwd.name}] " if cwd is not None else ""
    print(f"+ {prefix}{shlex.join(cmd)}", flush=True)


def run(
    *args: str | Path,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    capture: bool = False,
    input_text: str | None = None,
) -> str:
    """Print and run an external command, failing immediately on non-zero exit."""
    cmd = [str(arg) for arg in args]
    _announce(cmd, cwd)
    completed = subprocess.run(
        cmd,
        cwd=cwd,
        env=_merged_env(env),
        input=input_text,
        capture_output=capture,
        text=True,
        check=True,
    )
    return completed.stdout if capture else ""


def run_bytes(
    *args: str | Path,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> bytes:
    """Print and run an external command, returning raw stdout bytes."""
    cmd = [str(arg) for arg in args]
    _announce(cmd, cwd)
    completed = subprocess.run(
        cmd,
        cwd=cwd,
        env=_merged_env(env),
        capture_output=True,
        check=True,
    )
    return completed.stdout
