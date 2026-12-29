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

When `global.yml` or `japan.yml` uploads a new game version, it calls `.github/workflows/release-chain.yml` to propagate the release across `arisu-archive` repositories. On scheduled runs for an already-published Japan version, `japan.yml` also calls `release-chain.yml` with `resume: true`:

1. `<client>-flatbuffers` (`arona` for Global, `plana` for Japan) generates schemas and publishes a release tag.
2. In parallel after FlatBuffers:
   - `<client>-protos` -> `protocol-encoder-go` -> `go-<client>` generates protos, updates encoder tables, and publishes the Go client tag.
   - `<client>-dao` (`arona-dao` / `plana-dao`) generates DAO bindings and publishes a release tag. Next, `assets-dumper` runs its dependency bump workflow (updating to `@latest`), merges `chore/bump-flatbuffers` if a PR is opened, and passes the resulting commit SHA (or `master` SHA when unchanged) downstream.
3. `bluearchive-data` pins the Go client key tool (`key-tools/<client>.txt`), extracts region assets with the updated `assets-dumper` commit SHA, and merges the assets PR (into `<region>`) followed by the version PR (into `master`).

Stage coordination is implemented in the Go CLI under `tools/release-chain/`, which uses `go.yaml.in/yaml/v4` to parse target workflow definitions and is verified with `go vet` and `go test -race` in `.github/workflows/test-scripts.yml`. Instead of hardcoding downstream workflow filenames, display names, or CI job names, each stage reads the target repository's `master` `.github/workflows` files and active GitHub Actions workflows:

- **Workflow discovery & tracking**: Dispatch targets are matched uniquely from active `master` workflows by accepted `workflow_dispatch` inputs (plus `with.server` to separate Japan and Global in `bluearchive-data`, and `repository_dispatch.types` containing `bump-flatbuffers` for `assets-dumper`) and tracked via the returned `workflow_run_id`. Code-repository PRs wait for all applicable `pull_request` workflows on the PR head SHA before squash-merging with that SHA (`bluearchive-data` pure-data PRs have no CI checks). Tagged repositories follow the `googleapis/release-please-action` push workflow on `master`, merge the pending release PR, and return the published release tag for that merge commit.
- **Re-runs & recovery**: Each upstream workflow decides whether changes exist; the CLI does not read `go.mod`, `version.txt`, generated tables, or `.release-please-manifest.json` to gate upgrades. When a dispatch produces no open update PR, tagged stages compare the branch's latest merged PR against the latest published release via GitHub's compare API—resuming Release Please if that merge is not yet released, or reusing the latest tag without touching unrelated pending release PRs. In `bluearchive-data`, if no assets PR is open, the stage confirms the region branch tree matches the region release tree before merging the version PR. API or CI failures stop the job so you can fix the issue and use GitHub Actions **Re-run failed jobs**.
- **Scheduled Japan resume**: A scheduled `japan.yml` resume (`resume: true`) runs the upstream stages and passes `resume: true` only to `data`. Once that APK version is already published in `bluearchive-data` (`japan.txt`), `data` skips asset extraction while still checking or updating `key-tools/plana.txt`, leaving later patches to `bluearchive-data`.
- **Manual dispatch**: Run **Release Chain** (`release-chain.yml`) via `workflow_dispatch` with `package` (`com.nexon.bluearchive` or `com.YostarJP.BlueArchive`) and `game_version`.
- **Skip downstream chain**: Set `skip_chain: true` when manually dispatching `global.yml` or `japan.yml` to upload APK artifacts without triggering downstream updates.

### One-Time GitHub App Setup

1. Create a GitHub App under `arisu-archive` with `actions: write`, `checks: read`, `contents: write`, `issues: write`, `pull-requests: write`, and `statuses: read`, and install it on all 12 chain repositories (`arona-dao`, `arona-flatbuffers`, `arona-protos`, `assets-dumper`, `bluearchive-data`, `bluearchive-workflow`, `go-arona`, `go-plana`, `plana-dao`, `plana-flatbuffers`, `plana-protos`, and `protocol-encoder-go`).
2. Add the App client ID as repository/org variable `RELEASE_CHAIN_APP_CLIENT_ID` and its PEM key as secret `RELEASE_CHAIN_APP_PRIVATE_KEY`.
3. Run the **Release Chain Doctor** workflow (`release-chain-doctor.yml`) to verify the installation matches all 12 repositories.

## 📁 Repository Structure

```
├── .github/
│   ├── actions/
│   │   ├── apk_inspector/
│   │   │   └── action.yml       # Action definition
│   ├── workflows/
│   │   ├── global.yml           # Global workflow
│   │   ├── japan.yml            # Japan workflow
│   │   └── release-chain.yml    # Downstream release chain workflow
├── scripts/
│   ├── download.sh              # APK downloader
│   ├── extract-version.sh       # Version extractor
│   ├── decompile.sh             # Decompilation utilities
│   ├── upload.sh                # S3 upload handler
│   └── dump_config.py           # Config file analyzer
├── tools/
│   └── release-chain/           # Go CLI for release-chain stages
├── LICENSE                      # MIT License
└── README.md                    # This file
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
