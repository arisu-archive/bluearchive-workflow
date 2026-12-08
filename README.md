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
| `RELEASE_CHAIN_APP_PRIVATE_KEY` | Private key of the release-chain GitHub App (secret, see [Release Chain](#-release-chain)) |
| `RELEASE_CHAIN_APP_CLIENT_ID`   | Client ID of the release-chain GitHub App (variable) |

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
7. **Release Chain**: A newly published version is carried through the downstream repositories (below)

## 🔗 Release Chain

When `global.yml` or `japan.yml` publishes a new game version (its `inspect-apk` job ends with `skip == 'false'`), the `release-chain` job calls [`.github/workflows/release-chain.yml`](.github/workflows/release-chain.yml). It carries that exact version through the downstream repositories of `arisu-archive` with no manual step:

```
plan ─▶ flatbuffers ─┬─▶ protos ─▶ go-client ─┐
                     ├─▶ encoder ─────────────┼─▶ data
                     └─▶ assets-dumper ───────┘
```

`<c>` is `arona` for Global (`com.nexon.bluearchive`) and `plana` for JP (`com.YostarJP.BlueArchive`).

| Step | Repository | Done when |
|---|---|---|
| flatbuffers | `<c>-flatbuffers` | `version.txt` at the release tag is the game version |
| protos | `<c>-protos` | `go.mod` at the release tag requires the flatbuffers tag |
| go-client | `go-<c>` | `go.mod` at the release tag requires the flatbuffers and protos tags |
| encoder | `protocol-encoder-go` | `pkg/encoder/<c>/table_gen.go` at the release tag carries `// tablegen-version: <game version>` |
| assets-dumper | `assets-dumper` | `go.mod` on `master` requires the flatbuffers tag (no release; the commit is used) |
| data | `bluearchive-data` | `key-tools/<c>.txt` is the go-client tag, and `global.txt`/`japan.txt` on `master` is the new resource version |

Each step job:

1. Checks its "done when" condition first. When it already holds, the step reports `changed=false` and touches nothing.
2. Otherwise looks up the step's PR by its fixed branch name. A merged PR is used as is; an open one is gated; only when there is none does it dispatch the repository's workflow on `master` with exact versions (never `latest`).
3. Gates the PR on its current head commit: every required check must succeed and nothing may fail, be cancelled, time out or wait for approval. It then squash-merges with `--match-head-commit`, so a head that CI never saw is never merged.
4. Waits for the release-please release that contains the merge commit, gating and merging the release PR the same way, and checks the condition at the new tag.

The data step first bumps the key tool pin, then runs the region's data workflow with the exact client version and assets-dumper commit, and merges the data PR (into `global`/`japan`) before the version PR (into `master`).

The chain only dispatches workflows, merges the PRs those workflows open and reads releases. It never closes, edits, approves or pushes to a PR and never changes repository settings. On any failure the job prints an `::error` annotation naming the step, the repository and a link, and leaves the PR as it is. Each job's summary shows its version and whether it changed anything.

### GitHub App setup (once)

The chain authenticates as a GitHub App, minting a token for one repository at a time.

1. Create the App at `https://github.com/organizations/arisu-archive/settings/apps/new`:
   - name of your choice (e.g. `arisu-release-chain`), homepage `https://github.com/arisu-archive/bluearchive-workflow`
   - Webhook: untick **Active**
   - Repository permissions: Actions **Read and write**, Checks **Read-only**, Commit statuses **Read-only**, Contents **Read and write**, Issues **Read and write**, Metadata **Read-only**, Pull requests **Read and write**; everything else **No access** (Workflows and Administration included); no organization or account permissions; no events
   - Where can this App be installed: **Only on this account**
2. Copy the **Client ID**, then **Generate a private key** (a `.pem` file).
3. **Install App** → `arisu-archive` → **Only select repositories**: `bluearchive-workflow`, `arona-flatbuffers`, `plana-flatbuffers`, `arona-protos`, `plana-protos`, `go-arona`, `go-plana`, `protocol-encoder-go`, `assets-dumper`, `bluearchive-data`.
4. Organization **Settings → Secrets and variables → Actions**: add the secret `RELEASE_CHAIN_APP_PRIVATE_KEY` (the whole `.pem`) and the variable `RELEASE_CHAIN_APP_CLIENT_ID` (the Client ID), each with repository access to the same 10 repositories. If organization secrets cannot reach them, add the same two names to each repository.
5. Keep the `.pem` in a password manager and delete the download.
6. Run **Actions → Release Chain Doctor**. It succeeds when the App can reach exactly those 10 repositories.

### Running the chain by hand

**Actions → Release Chain → Run workflow**, then pick the `package` and enter the `game_version` (for example `1.96.484093`). From a terminal:

```bash
gh workflow run release-chain.yml -R arisu-archive/bluearchive-workflow \
  -f package=com.nexon.bluearchive -f game_version=1.96.484093
```

### Skipping the chain

Manual runs of **Update Global Version** and **Update Japan Version** have a **skip_chain** checkbox. Tick it to re-process an APK without starting the chain. Scheduled runs start the chain whenever they publish a new version.

### Resuming after a failure

1. Open the failed run and read the job's annotation: it names the step, the repository and the PR, run or file to look at.
2. Fix the cause where it is (for example the failing check in the downstream PR).
3. Click **Re-run failed jobs**. Finished steps find their condition already met and pass; a step whose PR exists picks that PR up instead of dispatching again.

Every wait (a dispatched run, a PR's checks, a release) gives up after 50 minutes because the App token lives 60 minutes; such a timeout also resumes with **Re-run failed jobs**.

### Turning it off

Remove the `release-chain` job from `global.yml` and `japan.yml` (or revert the change that added it) by PR. If the App key may have leaked, suspend the App installation or rotate its private key; every chain job then fails at its first token.

## 📁 Repository Structure

```
├── .github/
│   ├── actions/
│   │   ├── apk_inspector/
│   │   │   └── action.yml       # Action definition
│   │   └── chain-*/             # Release-chain operations (check, run, gate-and-merge, ...)
│   ├── workflows/
│   │   ├── global.yml           # Global workflow
│   │   ├── japan.yml            # Japan workflow
│   │   ├── release-chain.yml    # Release chain coordinator
│   │   └── release-chain-doctor.yml # Release-chain App access check
├── scripts/
│   ├── download.sh              # APK downloader
│   ├── extract-version.sh       # Version extractor
│   ├── decompile.sh             # Decompilation utilities
│   ├── upload.sh                # S3 upload handler
│   └── dump_config.py           # Config file analyzer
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
