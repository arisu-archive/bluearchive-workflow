# 🎮 Blue Archive Workflow

<div align="center">

<picture><img src="https://img.shields.io/badge/dynamic/yaml?url=https%3A%2F%2Fba.pokeguy.dev%2Fcom.nexon.bluearchive%2Fversion.txt&query=%24&prefix=v&style=for-the-badge&logo=nexon&label=Global&color=0099ff" alt="Nexon BlueArchive Latest Version" style="visibility:visible;max-width:100%;"></picture><picture><img src="https://img.shields.io/badge/dynamic/yaml?url=https%3A%2F%2Fba.pokeguy.dev%2Fcom.YostarJP.BlueArchive%2Fversion.txt&query=%24&prefix=v&style=for-the-badge&logo=googleplay&label=Yostar&color=7d3cc8" alt="Yostar BlueArchive Latest Version" style="visibility:visible;max-width:100%;"></picture>

<picture><img src="https://img.shields.io/badge/Made_with-Il2CppInspectorRedux-5cb85c?style=for-the-badge" alt="Made with Il2CppInspectorRedux" style="visibility:visible;max-width:100%;"></picture><picture><img src="https://img.shields.io/badge/Go-00ADD8?style=for-the-badge&logo=go&logoColor=white" alt="Go" style="visibility:visible;max-width:100%;"></picture><picture><img src="https://img.shields.io/badge/Python-3776AB?style=for-the-badge&logo=python&logoColor=white" alt="Python" style="visibility:visible;max-width:100%;"></picture><picture><img src="https://img.shields.io/badge/Bash-4EAA25?style=for-the-badge&logo=gnu-bash&logoColor=white" alt="Bash" style="visibility:visible;max-width:100%;"></picture>

</div>

## 🚀 Overview

Automated pipeline that downloads, decompiles, and archives Blue Archive game APKs to S3 using AWS CLI in scheduled GitHub Actions. Keep track of game updates, analyze changes, and maintain a complete historical archive without manual intervention.

### ✨ Key Features

- **🔄 Automated Monitoring**: Track game updates with configurable schedules
- **📊 Version Control**: Maintain complete history of APK versions with detailed changelogs
- **🧩 Deep Decompilation**: Extract source code, assets, and resources automatically
- **☁️ Cloud Storage**: Securely archive all artifacts to S3 with intelligent retention policies
- **📱 Multi-Region Support**: Track both Global (Nexon) and Japan (Yostar) game versions

## 📋 Prerequisites

- GitHub account with Actions enabled
- S3-compatible `bluearchive` bucket configured
- IAM credentials with appropriate permissions
- APK source endpoints (configured for Blue Archive)

## ⚙️ Setup Instructions

### 1. Repository Configuration

```bash
# Clone this repository
git clone https://github.com/arisu-archive/blue-archive-workflow.git
cd blue-archive-workflow
```

### 2. GitHub Secrets Configuration

Configure the following secrets and variable in your GitHub repository:

| Secret Name    | Description            |
|----------------|------------------------|
| `S3_ACCESS_KEY` | S3 access key (secret) |
| `S3_SECRET_KEY` | S3 secret key (secret) |
| `S3_ENDPOINT`   | S3-compatible endpoint URL (variable) |

### 3. Workflow Configuration

Reference `.github/workflows/global.yml` and `.github/workflows/japan.yml` for the full workflow.

```yaml
schedule:
  # Check every 6 hours
  - cron: '0 */6 * * *'
```

## 🔍 How It Works

1. **Scheduling**: GitHub Actions triggers the workflow on a defined schedule
2. **Version Check**: System compares latest available APK with last archived version
3. **Download**: If new version is detected, APK is downloaded from official sources
4. **Metadata Extraction**: Version info, file hashes, and timestamps are recorded
5. **Decompilation**: Advanced tools extract code, assets, and configuration files
6. **Storage**: All artifacts are organized and uploaded to S3 with proper metadata

## 🔗 Release Chain

When `global.yml` or `japan.yml` uploads a new game version to S3, it caches `decompiled.zip`, `libil2cpp.so`, and `offset.txt` for the workflow run and calls `.github/workflows/release-chain.yml` to propagate updates across `arisu-archive` repositories. On scheduled runs for an already-published Japan version, `japan.yml` also calls `release-chain.yml` with `resume: true`.

The entire chain runs inside a single job in `.github/workflows/release-chain.yml` (using step-level `background`, `wait`, and `wait-all`) orchestrated by `scripts/release-chain.sh`:

1. **Build and test first (without write credentials)**:
   - Restores the cached game files (`decompiled.zip`, `libil2cpp.so`, `offset.txt`) or downloads and caches them once from `ba.pokeguy.dev`, then shallow-clones the six code repositories (`<client>-flatbuffers`, `<client>-protos`, `<client>-dao`, `protocol-encoder-go` with its `unicorn` submodule, `go-<client>`, and `assets-dumper`) plus `bluearchive-data`.
   - Builds Unicorn in the background alongside `<client>-flatbuffers` (including its `tests/python` suite via `uv`), then builds and tests `<client>-dao` -> `assets-dumper` in parallel with `<client>-protos` -> `protocol-encoder-go` -> `go-<client>`.
   - Unreleased upstream modules are wired locally via `go mod edit -replace` and `go mod tidy` so every downstream repository compiles and runs its tests against the exact generated output.
   - If any repository fails to generate, compile, or pass tests, the job stops before `wait-all`—no GitHub App token is minted and no pushes, PRs, merges, or dispatches occur.
2. **Publish in dependency order (after `wait-all`)**:
   - Mints a GitHub App token scoped to the six code repositories and `bluearchive-data` (skipped when `publish: false`).
   - Publishes `<client>-flatbuffers`, then in parallel `<client>-protos` -> `protocol-encoder-go` -> `go-<client>` and `<client>-dao` -> `assets-dumper`.
   - For each repository, `scripts/release-chain.sh` applies the diff of the generated paths (without `go.mod` and `go.sum`) onto a clean Git worktree of the latest `master`, pins just-released upstream tags with `go get` and `go mod tidy` (`assets-dumper` updates only the modules for the active region), and releases only when a staged diff exists.
   - Update PRs are squash-merged at their exact head SHA without waiting for PR CI (PR and `master` CI still run normally on each repository without blocking the release). For tagged repositories, the script polls GitHub REST endpoints every 3 seconds until either the latest release contains the merge commit or an open `autorelease: pending` release PR on `master` contains it—ignoring older unrelated pending release PRs and retrying if the PR head moves. `assets-dumper` has no GitHub Releases and passes its resulting commit SHA downstream.
3. **Update `bluearchive-data`**:
   - Writes `key-tools/<client>.txt` in a clean worktree of `bluearchive-data` and opens/merges that PR through the same path when changed.
   - Finds the unique workflow file containing `server: <region>` in `.github/workflows/*.yml`, dispatches it once by filename with `return_run_details=true`, and polls that run ID (continuing on transient HTTP 404 responses without re-dispatching).
   - Merges the assets PR into `<region>` (or confirms the `<region>` branch tree matches the `<region>-<version>` release tree before proceeding) and then merges the version PR into `master`.

- **Re-runs & recovery**: Whether a code repository needs a release is decided locally by whether regenerating against the latest `master` and upstream tags produces a staged diff. When a tagged repository has no staged diff, `scripts/release-chain.sh` checks the branch's latest merged PR against the latest published release via GitHub's compare API—finishing the Release Please PR if that merge is not yet released without opening a second update PR, or reusing the latest tag without touching unrelated pending release PRs. In `bluearchive-data`, if no assets PR is open, the stage confirms the region branch tree matches the region release tree before merging the version PR.
- **Scheduled Japan resume**: A scheduled `japan.yml` resume (`resume: true`) runs the build and publish stages and passes `resume: true` to `data`. Once that APK version is already published in `bluearchive-data` (`japan.txt`), `data` skips asset extraction while still checking or updating `key-tools/plana.txt`, leaving later patches to `bluearchive-data`.
- **Manual dispatch & dry-run**: Run **Release Chain** (`release-chain.yml`) via `workflow_dispatch` with `package` (`com.nexon.bluearchive` or `com.YostarJP.BlueArchive`), `game_version`, and optional `publish` (`true`). Setting `publish: false` walks the same build, diff, and workflow-discovery path without minting the write token or performing any writes.
- **Skip downstream chain**: Set `skip_chain: true` when manually dispatching `global.yml` or `japan.yml` to upload APK artifacts without triggering downstream updates.
- **Script verification**: `.github/workflows/test-scripts.yml` validates `scripts/release-chain.sh` with `bash -n`, `shellcheck`, and offline integration tests in `scripts/tests/test_release_chain.py`.

### One-Time GitHub App Setup

1. Create a GitHub App under `arisu-archive` with `actions: write`, `checks: read`, `contents: write`, `issues: write`, `pull-requests: write`, and `statuses: read`, and install it on all 12 chain repositories (`arona-dao`, `arona-flatbuffers`, `arona-protos`, `assets-dumper`, `bluearchive-data`, `bluearchive-workflow`, `go-arona`, `go-plana`, `plana-dao`, `plana-flatbuffers`, `plana-protos`, and `protocol-encoder-go`).
2. Add the App client ID as repository/org variable `RELEASE_CHAIN_APP_CLIENT_ID` and its PEM key as secret `RELEASE_CHAIN_APP_PRIVATE_KEY`.
3. Run the **Release Chain Doctor** workflow (`release-chain-doctor.yml`) to verify the installation matches all 12 repositories.

## 📁 Repository Structure

```
├── .github/
│   ├── actions/
│   │   └── apk_inspector/
│   │       └── action.yml        # Action definition
│   └── workflows/
│       ├── global.yml            # Global APK update workflow
│       ├── japan.yml             # Japan APK update workflow
│       ├── release-chain.yml     # Single-job downstream release chain workflow
│       ├── release-chain-doctor.yml # GitHub App installation verifier
│       └── test-scripts.yml      # Offline script and unit test CI
├── scripts/
│   ├── decompile.sh              # Decompilation, wire-order verification, and offset/key extraction
│   ├── release-chain.sh          # Build, test, publish, and data orchestration for the release chain
│   ├── dump_config.py            # Config file analyzer
│   ├── decrypt_config.py         # Config decryptor
│   ├── wire_order/               # MemoryPack wire-order verifier
│   └── tests/                    # Offline Python unit and integration tests
├── LICENSE                       # MIT License
└── README.md                     # This file
```

## 🤝 Contributing

Contributions are welcome! Here's how you can help:

1. Fork the repository
2. Create your feature branch (`git checkout -b feature/amazing-feature`)
3. Commit your changes (`git commit -m 'Add some amazing feature'`)
4. Push to the branch (`git push origin feature/amazing-feature`)
5. Open a Pull Request

## 📜 License

This project is licensed under the MIT License - see the [LICENSE](LICENSE) file for details.

## ⚠️ Disclaimer

This tool is intended for legitimate research, analysis, and monitoring purposes only. Always ensure you comply with the terms of service of any application you analyze and all relevant laws and regulations.

## 📬 Contact & Support

- Create an [Issue](https://github.com/arisu-archive/blue-archive-workflow/issues) for bug reports or feature requests
- Star ⭐ the repo if you find it useful
- Follow for updates on new features and improvements

---

<div align="center">
<strong>Built with ❤️ for the Blue Archive community</strong>
</div>
