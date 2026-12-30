"""Code generation, compilation, tests, and patch export for the six code repositories."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

from . import repos, run, run_bytes
from .repos import ChainConfig

UNFLATD = "github.com/arisu-archive/arona-unflatd@latest"
BA_TOGO = "github.com/arisu-archive/bluearchive-togo/cmd/ba-togo@latest"
ENUMER = "github.com/dmarkham/enumer@latest"


def go_module(repo_dir: Path) -> str:
    return run("go", "list", "-m", cwd=repo_dir, capture=True).strip()


def _local_deps(config: ChainConfig, stage: str) -> list[Path]:
    return [config.repo_path(dep) for dep in repos.REPOS[stage].build_deps]


def use_local_code(repo_dir: Path, dep_dirs: list[Path]) -> None:
    """Point go.mod at local checkouts of unreleased upstream repositories."""
    for dep_dir in dep_dirs:
        module_path = go_module(dep_dir)
        run("go", "mod", "edit", "-replace", f"{module_path}={dep_dir.resolve()}", cwd=repo_dir)
    run("go", "mod", "tidy", cwd=repo_dir)


def ensure_decompiled_cs(config: ChainConfig) -> Path:
    cs_dir = config.state_dir / "cs" / "DiffableCs" / "BlueArchive"
    if not cs_dir.is_dir():
        config.state_dir.mkdir(parents=True, exist_ok=True)
        run("unzip", "-oq", config.game_dir / "decompiled.zip", "DiffableCs/BlueArchive/**", "-d", config.state_dir / "cs")
    return cs_dir


def unflatd(cwd: Path, cs_dir: Path, out_dir: str, namespace: str) -> None:
    run("go", "run", UNFLATD, "d", "-i", cs_dir, "-o", out_dir, "-n", namespace, cwd=cwd)


def enumer(cwd: Path, type_name: str, file_path: str) -> None:
    run("go", "run", ENUMER, f"-type={type_name}", f"-trimprefix={type_name}_", file_path, cwd=cwd)


def lint_fix(cwd: Path, cache_dir: Path) -> None:
    run(
        "golangci-lint", "run", "--disable", "gomoddirectives", "--fix", "--allow-parallel-runners", "./...",
        cwd=cwd, env={"GOLANGCI_LINT_CACHE": str(cache_dir)},
    )


def build_unicorn(config: ChainConfig) -> None:
    run("task", "unicorn:build", cwd=config.repo_path("encoder"))


def build_flatbuffers(config: ChainConfig) -> None:
    fb = config.repo_path("flatbuffers")
    cs_dir = ensure_decompiled_cs(config)

    for rel in (".schema", "go", "python"):
        target = fb / rel
        if target.exists():
            shutil.rmtree(target)

    unflatd(fb, cs_dir, "./.schema/flatdata", "FlatData")
    unflatd(fb, cs_dir, "./.schema/excel", "MX.Data.Excel")
    run("./.scripts/compile.sh", cwd=fb)
    run("./.scripts/process_flatbuffers.sh", cwd=fb)
    (fb / "version.txt").write_text(config.version, encoding="utf-8")
    run("go", "build", "./...", cwd=fb)
    run("go", "vet", "./...", cwd=fb)
    run(sys.executable, "-m", "compileall", "-q", "./python", cwd=fb)
    run("uv", "run", "python", "-B", "-m", "unittest", "discover", "-s", "tests/python", cwd=fb)


def build_protos(config: ChainConfig) -> None:
    protos = config.repo_path("protos")
    fb = config.repo_path("flatbuffers")
    cs_dir = ensure_decompiled_cs(config)
    protos_mod = go_module(protos)
    fb_mod = go_module(fb)

    run(
        "go", "run", BA_TOGO, "convert", "-i", cs_dir, "-o", "protos",
        "-n", "MX.NetworkProtocol", "-m", protos_mod,
        "--map", f"FlatData={fb_mod}/go/flatdata", "--omit-empty", "--omit-zero",
        cwd=protos,
    )
    (protos / "version.txt").write_text(config.version, encoding="utf-8")
    use_local_code(protos, _local_deps(config, "protos"))
    enumer(protos, "Protocol", "./protos/Protocol.go")
    enumer(protos, "WebAPIErrorCode", "./protos/WebAPIErrorCode.go")
    run("go", "mod", "tidy", cwd=protos)
    lint_fix(protos, config.state_dir / "lint-protos")
    run("go", "build", "./...", cwd=protos)
    run("go", "vet", "./...", cwd=protos)


def build_dao(config: ChainConfig) -> None:
    dao = config.repo_path("dao")
    run(
        "./scripts/generate.sh", config.package, config.version,
        cwd=dao, env={"DECOMPILED_ZIP": str(config.game_dir / "decompiled.zip"), "SKIP_LINT": "1"},
    )
    use_local_code(dao, _local_deps(config, "dao"))
    lint_fix(dao, config.state_dir / "lint-dao")
    run("go", "build", "./...", cwd=dao)
    run("go", "vet", "./...", cwd=dao)
    run("go", "test", "-race", "./...", cwd=dao)


def build_encoder(config: ChainConfig) -> None:
    encoder = config.repo_path("encoder")
    deps = _local_deps(config, "encoder")

    lib_dir = encoder / "libraries" / config.package
    lib_dir.mkdir(parents=True, exist_ok=True)
    (lib_dir / "version.txt").write_text(f"{config.version}\n", encoding="utf-8")
    offset = "".join((config.game_dir / "offset.txt").read_text(encoding="utf-8").split())
    (lib_dir / "offset.txt").write_text(f"{offset}\n", encoding="utf-8")

    binary_link = lib_dir / "libil2cpp.so"
    if binary_link.exists() or binary_link.is_symlink():
        binary_link.unlink()
    binary_link.symlink_to(config.game_dir / "libil2cpp.so")

    use_local_code(encoder, deps)
    use_local_code(encoder / "tools", deps)
    run("task", "CMAKE=:", f"generate:{config.client}", "test:tools", cwd=encoder)
    run(
        "go", "test", f"./pkg/encoder/{config.client}", "-count=1",
        cwd=encoder, env={"GOTOOLCHAIN": "local", "GOWORK": "off", "GOFLAGS": "-mod=readonly"},
    )


def build_client(config: ChainConfig) -> None:
    client = config.repo_path("client")
    use_local_code(client, _local_deps(config, "client"))
    run("go", "build", "./...", cwd=client, env={"GOFLAGS": "-mod=readonly"})
    run("go", "test", "-count=1", "./...", cwd=client, env={"GOFLAGS": "-mod=readonly"})


def build_assets_dumper(config: ChainConfig) -> None:
    dumper = config.repo_path("assets-dumper")
    use_local_code(dumper, _local_deps(config, "assets-dumper"))
    run("task", "build", "test", cwd=dumper)


BUILDERS = {
    "unicorn": build_unicorn,
    "flatbuffers": build_flatbuffers,
    "protos": build_protos,
    "dao": build_dao,
    "encoder": build_encoder,
    "client": build_client,
    "assets-dumper": build_assets_dumper,
}


def build_stage(config: ChainConfig, stage: str) -> None:
    config.state_dir.mkdir(parents=True, exist_ok=True)
    BUILDERS[stage](config)


def export_patches(config: ChainConfig, stages: tuple[str, ...] = repos.CODE_STAGES) -> None:
    """Write generated-file patches for the code repositories, excluding dependency locks."""
    config.patches_dir.mkdir(parents=True, exist_ok=True)
    for stage in stages:
        repo_dir = config.repo_path(stage)
        run("git", "add", "-A", cwd=repo_dir)
        patch = run_bytes("git", "diff", "--cached", "--binary", "HEAD", "--", ".", *repos.PATCH_EXCLUDES, cwd=repo_dir)
        config.patch_path(stage).write_bytes(patch)
