package main

import (
	"fmt"
	"slices"
	"strings"
	"testing"
)

type repoWorkflowFixture struct {
	repo          string
	files         []WorkflowFile
	actions       []ActionsWorkflow
	dispatches    []dispatchExpectation
	wantPRIDs     []int64 // nil means data repo (no PR CI resolution)
	wantReleaseID int64   // 0 means no push Release Please workflow expected
}

type dispatchExpectation struct {
	stage                  string
	inputs                 map[string]string
	server                 string
	repositoryDispatchType string
	wantID                 int64
}

func makeAllRepoFixtures(renamed bool) []repoWorkflowFixture {
	wfPath := func(orig, alt string) string {
		if renamed {
			return ".github/workflows/" + alt
		}
		return ".github/workflows/" + orig
	}
	wfName := func(orig, alt string) string {
		if renamed {
			return alt
		}
		return orig
	}
	jobID := func(orig, alt string) string {
		if renamed {
			return alt
		}
		return orig
	}
	idShift := func(id int64) int64 {
		if renamed {
			return id + 700000000
		}
		return id
	}

	fbFixture := func(repo string, genID, goID, pyID, relID int64) repoWorkflowFixture {
		genID, goID, pyID, relID = idShift(genID), idShift(goID), idShift(pyID), idShift(relID)
		genPath := wfPath("generate-schema.yml", "pipeline-entry-a.yml")
		goPath := wfPath("go.yml", "check-lang-1.yml")
		pyPath := wfPath("python.yml", "check-lang-2.yml")
		relPath := wfPath("release.yml", "publish-tag.yml")
		pyMatrix := `["3.10", "3.14"]`
		if renamed {
			pyMatrix = `["3.11", "3.13", "3.15"]`
		}
		return repoWorkflowFixture{
			repo: "arisu-archive/" + repo,
			files: []WorkflowFile{
				{
					Path: genPath,
					Content: fmt.Sprintf(`name: %s
on:
  workflow_dispatch:
    inputs:
      version:
        type: string
        required: false
        default: ""
      force_update:
        type: boolean
        required: false
jobs:
  %s:
    runs-on: ubuntu-latest
    steps: []
`, wfName("Generate Schema", "Renamed Entry A"), jobID("determine-version", "step-zero")),
				},
				{
					Path: goPath,
					Content: fmt.Sprintf(`name: %s
on:
  pull_request:
  push:
    branches: [master]
jobs:
  %s:
    runs-on: ubuntu-latest
    steps: []
`, wfName("Go Package", "Renamed Check 1"), jobID("verify", "check-go-renamed")),
				},
				{
					Path: pyPath,
					Content: fmt.Sprintf(`name: %s
on:
  pull_request:
  push:
    branches: [master]
jobs:
  %s:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        python-version: %s
    steps: []
`, wfName("Python Package", "Renamed Check 2"), jobID("test", "check-py-renamed"), pyMatrix),
				},
				{
					Path: relPath,
					Content: fmt.Sprintf(`name: %s
on:
  push:
    branches: [master]
jobs:
  %s:
    runs-on: ubuntu-latest
    steps:
      - uses: googleapis/release-please-action@45996ed1f6d02564a971a2fa1b5860e934307cf7
`, wfName("Release Please", "Renamed Tagging"), jobID("release_please", "rp-job")),
				},
			},
			actions: []ActionsWorkflow{
				{ID: genID, Path: genPath, State: "active"},
				{ID: goID, Path: goPath, State: "active"},
				{ID: pyID, Path: pyPath, State: "active"},
				{ID: relID, Path: relPath, State: "active"},
				{ID: 999999, Path: "dynamic/dependabot/update-graph", State: "active"},
			},
			dispatches: []dispatchExpectation{
				{stage: "flatbuffers", inputs: map[string]string{"version": "1.76.488433"}, wantID: genID},
			},
			wantPRIDs:     []int64{goID, pyID},
			wantReleaseID: relID,
		}
	}

	protosOrDAOFixture := func(repo, stage string, genID, bumpOnlyID, ciID, relID int64) repoWorkflowFixture {
		genID, bumpOnlyID, ciID, relID = idShift(genID), idShift(bumpOnlyID), idShift(ciID), idShift(relID)
		genPath := wfPath("generate.yml", "entry-full.yml")
		bumpPath := wfPath("bump-flatbuffers.yml", "entry-deps-only.yml")
		ciPath := wfPath("ci.yml", "pr-suite.yml")
		relPath := wfPath("release-please.yml", "tagger.yml")
		return repoWorkflowFixture{
			repo: "arisu-archive/" + repo,
			files: []WorkflowFile{
				{
					Path: genPath,
					Content: fmt.Sprintf(`name: %s
on:
  schedule:
    - cron: "0 */2 * * *"
  workflow_dispatch:
    inputs:
      force_update:
        type: boolean
        required: false
      version:
        type: string
        required: false
        default: ""
      flatbuffers_version:
        type: string
        required: false
        default: ""
jobs:
  %s:
    runs-on: ubuntu-latest
    steps: []
`, wfName("Generate", "Renamed Full"), jobID("determine-version", "job-a")),
				},
				{
					Path: bumpPath,
					Content: fmt.Sprintf(`name: %s
on:
  workflow_dispatch:
    inputs:
      flatbuffers_version:
        type: string
        required: true
jobs:
  %s:
    runs-on: ubuntu-latest
    steps: []
`, wfName("Bump FlatBuffers", "Renamed Deps Only"), jobID("bump", "job-b")),
				},
				{
					Path: ciPath,
					Content: fmt.Sprintf(`name: %s
on:
  pull_request:
  push:
    branches: [master]
jobs:
  %s:
    runs-on: ubuntu-latest
    steps: []
`, wfName("CI", "Renamed PR Suite"), jobID("verify", "job-ci")),
				},
				{
					Path: relPath,
					Content: fmt.Sprintf(`name: %s
on:
  push:
    branches: [master]
jobs:
  %s:
    runs-on: ubuntu-latest
    steps:
      - uses: googleapis/release-please-action@v4
`, wfName("Release Please", "Renamed Tagger"), jobID("release-please", "job-rp")),
				},
			},
			actions: []ActionsWorkflow{
				{ID: genID, Path: genPath, State: "active"},
				{ID: bumpOnlyID, Path: bumpPath, State: "active"},
				{ID: ciID, Path: ciPath, State: "active"},
				{ID: relID, Path: relPath, State: "active"},
			},
			dispatches: []dispatchExpectation{
				{stage: stage, inputs: map[string]string{"version": "1.76.488433", "flatbuffers_version": "v0.21.0"}, wantID: genID},
			},
			wantPRIDs:     []int64{ciID},
			wantReleaseID: relID,
		}
	}

	encBump := wfPath("bump.yml", "enc-dispatch.yml")
	encTest := wfPath("test.yml", "enc-ci.yml")
	encRel := wfPath("release-please.yml", "enc-rel.yml")

	goClientFixture := func(repo string, includeBundle bool, bumpID, ciID, relID int64) repoWorkflowFixture {
		bumpID, ciID, relID = idShift(bumpID), idShift(ciID), idShift(relID)
		bumpPath := wfPath("bump-deps.yml", "deps-entry.yml")
		ciPath := wfPath("ci.yml", "client-ci.yml")
		relPath := wfPath("release-please.yml", "client-rp.yml")
		files := []WorkflowFile{
			{
				Path: bumpPath,
				Content: fmt.Sprintf(`name: %s
on:
  workflow_dispatch:
    inputs:
      flatbuffers_version: { type: string, required: true }
      protos_version: { type: string, required: true }
      encoder_version: { type: string, required: true }
jobs:
  %s:
    runs-on: ubuntu-latest
    steps: []
`, wfName("Bump Deps", "Renamed Deps"), jobID("bump-deps", "job-deps")),
			},
			{
				Path: ciPath,
				Content: fmt.Sprintf(`name: %s
on:
  push:
    branches: [master]
  pull_request:
jobs:
  %s:
    runs-on: ubuntu-latest
    steps: []
`, wfName("CI", "Renamed Client CI"), jobID("checks", "matrix-checks")),
			},
			{
				Path: relPath,
				Content: fmt.Sprintf(`name: %s
on:
  push:
    branches: [master]
jobs:
  %s:
    runs-on: ubuntu-latest
    steps:
      - uses: googleapis/release-please-action@5c625bfb5d1ff62eadeeb3772007f7f66fdcf071
`, wfName("Release Please", "Renamed Client RP"), jobID("release-please", "rp")),
			},
		}
		acts := []ActionsWorkflow{
			{ID: bumpID, Path: bumpPath, State: "active"},
			{ID: ciID, Path: ciPath, State: "active"},
			{ID: relID, Path: relPath, State: "active"},
		}
		if includeBundle {
			bundlePath := wfPath("bundle-version.yml", "extra-bundle.yml")
			files = append(files, WorkflowFile{
				Path: bundlePath,
				Content: `name: Bundle Version
on:
  workflow_dispatch:
    inputs:
      force_update: { type: boolean, required: false }
jobs:
  update:
    runs-on: ubuntu-latest
    steps: []
`,
			})
			acts = append(acts, ActionsWorkflow{ID: bumpID + 1000, Path: bundlePath, State: "active"})
		}
		return repoWorkflowFixture{
			repo:    "arisu-archive/" + repo,
			files:   files,
			actions: acts,
			dispatches: []dispatchExpectation{
				{
					stage: "go-client",
					inputs: map[string]string{
						"flatbuffers_version": "v0.21.0",
						"protos_version":      "v1.11.0",
						"encoder_version":     "v2.8.0",
					},
					wantID: bumpID,
				},
			},
			wantPRIDs:     []int64{ciID},
			wantReleaseID: relID,
		}
	}

	adBump := wfPath("bump.yml", "zz-dumper-entry.yml")
	adCI := wfPath("ci.yml", "mm-dumper-checks.yml")
	adRel := wfPath("release-please.yml", "aa-dumper-manual-rp.yml")
	adBumpID, adCIID, adRelID := idShift(264066091), idShift(148406344), idShift(148406999)
	adFiles := []WorkflowFile{
		{
			Path: adBump,
			Content: fmt.Sprintf(`name: %s
on:
  repository_dispatch:
    types: [bump-flatbuffers]
  workflow_dispatch:
jobs:
  %s:
    runs-on: ubuntu-latest
    steps: []
`, wfName("Bump Dependencies", "Renamed Dumper Bump"), jobID("bump", "dumper-job")),
		},
		{
			Path: adCI,
			Content: fmt.Sprintf(`name: %s
on:
  push:
    branches: [master, develop]
  pull_request:
    branches: [master, develop]
jobs:
  %s:
    runs-on: ubuntu-latest
    steps: []
`, wfName("CI", "Renamed Dumper CI"), jobID("checks", "os-matrix")),
		},
		{
			Path: adRel,
			Content: fmt.Sprintf(`name: %s
on:
  workflow_dispatch:
jobs:
  %s:
    runs-on: ubuntu-latest
    steps:
      - uses: googleapis/release-please-action@5c625bfb5d1ff62eadeeb3772007f7f66fdcf071
`, wfName("Release Please", "Renamed Dumper Manual RP"), jobID("release", "manual-rp")),
		},
	}
	adActions := []ActionsWorkflow{
		{ID: adBumpID, Path: adBump, State: "active"},
		{ID: adCIID, Path: adCI, State: "active"},
		{ID: adRelID, Path: adRel, State: "active"},
	}
	if renamed {
		// Reverse order so the zero-input release-please workflow appears first.
		slices.Reverse(adFiles)
		slices.Reverse(adActions)
	}

	dataKT := wfPath("bump-key-tool.yml", "kt-entry.yml")
	dataJP := wfPath("japan.yml", "region-a.yml")
	dataGL := wfPath("global.yml", "region-b.yml")
	dataShared := wfPath("update-server.yml", "shared-runner.yml")
	dataCI := wfPath("ci.yml", "repo-lint.yml")
	dataKTID, dataGLID, dataJPID := idShift(451678866), idShift(151369850), idShift(161017624)

	return []repoWorkflowFixture{
		fbFixture("arona-flatbuffers", 340721153, 341590665, 341355101, 340721154),
		fbFixture("plana-flatbuffers", 341379368, 341590744, 341408600, 341379370),
		protosOrDAOFixture("arona-protos", "protos", 200919384, 200919999, 445454888, 340721102),
		protosOrDAOFixture("plana-protos", "protos", 201734002, 201734999, 445444909, 341447386),
		protosOrDAOFixture("arona-dao", "dao", 456340804, 456340999, 456242502, 456340805),
		protosOrDAOFixture("plana-dao", "dao", 456340910, 456340998, 456242462, 456340915),
		{
			repo: "arisu-archive/protocol-encoder-go",
			files: []WorkflowFile{
				{
					Path: encBump,
					Content: fmt.Sprintf(`name: %s
on:
  workflow_dispatch:
    inputs:
      go_package: { type: choice, default: all, options: [all, arona, plana] }
      version: { type: string, required: false, default: "" }
      protos_version: { type: string, required: false, default: "" }
jobs:
  %s:
    runs-on: ubuntu-latest
    steps: []
`, wfName("Bump", "Renamed Enc Bump"), jobID("update", "enc-job")),
				},
				{
					Path: encTest,
					Content: fmt.Sprintf(`name: %s
on:
  pull_request:
  push:
    branches: [master]
jobs:
  %s:
    runs-on: ubuntu-latest
    steps: []
`, wfName("Test", "Renamed Enc Test"), jobID("runtime", "rt-renamed")),
				},
				{
					Path: encRel,
					Content: fmt.Sprintf(`name: %s
on:
  push:
    branches: [master]
jobs:
  %s:
    runs-on: ubuntu-latest
    steps:
      - uses: googleapis/release-please-action@5c625bfb5d1ff62eadeeb3772007f7f66fdcf071
`, wfName("Release Please", "Renamed Enc RP"), jobID("release-please", "rp")),
				},
			},
			actions: []ActionsWorkflow{
				{ID: idShift(197518135), Path: encBump, State: "active"},
				{ID: idShift(341766224), Path: encTest, State: "active"},
				{ID: idShift(340679530), Path: encRel, State: "active"},
			},
			dispatches: []dispatchExpectation{
				{
					stage: "encoder",
					inputs: map[string]string{
						"go_package":     "plana",
						"version":        "1.76.488433",
						"protos_version": "v1.11.0",
					},
					wantID: idShift(197518135),
				},
			},
			wantPRIDs:     []int64{idShift(341766224)},
			wantReleaseID: idShift(340679530),
		},
		goClientFixture("go-arona", false, 451678730, 342330682, 315151958),
		goClientFixture("go-plana", true, 451678761, 342330346, 342330090),
		{
			repo:    "arisu-archive/assets-dumper",
			files:   adFiles,
			actions: adActions,
			dispatches: []dispatchExpectation{
				{
					stage:                  "assets-dumper",
					repositoryDispatchType: "bump-flatbuffers",
					wantID:                 adBumpID,
				},
			},
			wantPRIDs:     []int64{adCIID},
			wantReleaseID: 0,
		},
		{
			repo: "arisu-archive/bluearchive-data",
			files: []WorkflowFile{
				{
					Path: dataKT,
					Content: fmt.Sprintf(`name: %s
on:
  workflow_dispatch:
    inputs:
      key_tool: { type: choice, required: true, options: [arona, plana] }
      version: { type: string, required: true }
jobs:
  %s:
    runs-on: ubuntu-latest
    steps: []
`, wfName("Bump Key Tool", "Renamed Key Tool"), jobID("bump", "kt-job")),
				},
				{
					Path: dataGL,
					Content: fmt.Sprintf(`name: %s
on:
  workflow_dispatch:
    inputs:
      force_update: { type: boolean, required: false, default: false }
      expected_client_version: { type: string, required: false, default: "" }
      assets_dumper_version: { type: string, required: false, default: latest }
jobs:
  %s:
    uses: ./%s
    with:
      server: global
`, wfName("Global", "Renamed Region B"), jobID("update", "call-b"), dataShared),
				},
				{
					Path: dataJP,
					Content: fmt.Sprintf(`name: %s
on:
  workflow_dispatch:
    inputs:
      force_update: { type: boolean, required: false, default: false }
      expected_client_version: { type: string, required: false, default: "" }
      assets_dumper_version: { type: string, required: false, default: latest }
jobs:
  %s:
    uses: ./%s
    with:
      server: japan
`, wfName("Japan", "Renamed Region A"), jobID("update", "call-a"), dataShared),
				},
				{
					Path: dataShared,
					Content: `name: Shared
on:
  workflow_call:
    inputs:
      server: { type: string, required: true }
jobs:
  run:
    runs-on: ubuntu-latest
    steps: []
`,
				},
				{
					Path: dataCI,
					Content: `name: Repo CI
on:
  pull_request:
    paths: [".github/**", "scripts/**", "renovate.json"]
jobs:
  validate:
    runs-on: ubuntu-latest
    steps: []
`,
				},
			},
			actions: []ActionsWorkflow{
				{ID: dataKTID, Path: dataKT, State: "active"},
				{ID: dataGLID, Path: dataGL, State: "active"},
				{ID: dataJPID, Path: dataJP, State: "active"},
				{ID: idShift(161017999), Path: dataShared, State: "active"},
				{ID: idShift(161017998), Path: dataCI, State: "active"},
			},
			dispatches: []dispatchExpectation{
				{
					stage:  "data-key-tool",
					inputs: map[string]string{"key_tool": "plana", "version": "v1.5.7"},
					wantID: dataKTID,
				},
				{
					stage:  "data-japan",
					inputs: map[string]string{"expected_client_version": "1.76.488433", "assets_dumper_version": strings.Repeat("7", 40)},
					server: "japan",
					wantID: dataJPID,
				},
				{
					stage:  "data-global",
					inputs: map[string]string{"expected_client_version": "1.96.484093", "assets_dumper_version": strings.Repeat("8", 40)},
					server: "global",
					wantID: dataGLID,
				},
			},
			wantPRIDs:     nil,
			wantReleaseID: 0,
		},
	}
}

func TestWorkflowCatalogResolvesAll13DispatchesOriginalAndRenamed(t *testing.T) {
	for _, renamed := range []bool{false, true} {
		mode := "original"
		if renamed {
			mode = "renamed-files-names-jobs-ids"
		}
		t.Run(mode, func(t *testing.T) {
			totalDispatches := 0
			for _, fx := range makeAllRepoFixtures(renamed) {
				cat, err := BuildWorkflowCatalog(fx.repo, strings.Repeat("a", 40), fx.files, fx.actions)
				if err != nil {
					t.Fatalf("%s: BuildWorkflowCatalog failed: %v", fx.repo, err)
				}
				for _, d := range fx.dispatches {
					totalDispatches++
					got, err := cat.ResolveDispatch(DispatchRequest{
						Stage:                  d.stage,
						Inputs:                 d.inputs,
						Server:                 d.server,
						RepositoryDispatchType: d.repositoryDispatchType,
					})
					if err != nil {
						t.Fatalf("%s (%s): ResolveDispatch failed: %v", fx.repo, d.stage, err)
					}
					if got.ID != d.wantID {
						t.Fatalf("%s (%s): got dispatch ID %d, want %d", fx.repo, d.stage, got.ID, d.wantID)
					}
				}
				if fx.wantPRIDs != nil {
					gotPR, err := cat.ResolvePRWorkflows("test", "master")
					if err != nil {
						t.Fatalf("%s: ResolvePRWorkflows failed: %v", fx.repo, err)
					}
					gotIDs := make([]int64, len(gotPR))
					for i, w := range gotPR {
						gotIDs[i] = w.ID
					}
					wantSorted := slices.Clone(fx.wantPRIDs)
					slices.Sort(gotIDs)
					slices.Sort(wantSorted)
					if !slices.Equal(gotIDs, wantSorted) {
						t.Fatalf("%s: got PR workflow IDs %v, want %v", fx.repo, gotIDs, wantSorted)
					}
				}
				gotRel, err := cat.ResolveReleasePleaseWorkflow("test", "master")
				if fx.wantReleaseID == 0 {
					if err == nil {
						t.Fatalf("%s: expected no push Release Please workflow, got %+v", fx.repo, gotRel)
					}
				} else {
					if err != nil {
						t.Fatalf("%s: ResolveReleasePleaseWorkflow failed: %v", fx.repo, err)
					}
					if gotRel.ID != fx.wantReleaseID {
						t.Fatalf("%s: got Release Please ID %d, want %d", fx.repo, gotRel.ID, fx.wantReleaseID)
					}
				}
			}
			if totalDispatches != 13 {
				t.Fatalf("checked %d dispatch entries, want 13", totalDispatches)
			}
		})
	}
}

func TestWorkflowCatalogResolutionEdges(t *testing.T) {
	sha := strings.Repeat("a", 40)

	t.Run("data regions require matching static server", func(t *testing.T) {
		dataFx := makeAllRepoFixtures(true)[10]
		cat, err := BuildWorkflowCatalog(dataFx.repo, sha, dataFx.files, dataFx.actions)
		if err != nil {
			t.Fatal(err)
		}
		inputs := map[string]string{
			"expected_client_version": "1.76.488433",
			"assets_dumper_version":   strings.Repeat("7", 40),
		}
		if _, err := cat.ResolveDispatch(DispatchRequest{Stage: "data", Inputs: inputs}); err == nil || !strings.Contains(err.Error(), "ambiguous") {
			t.Fatalf("expected ambiguity without server, got %v", err)
		}
		jp, err := cat.ResolveDispatch(DispatchRequest{Stage: "data-japan", Inputs: inputs, Server: "japan"})
		if err != nil {
			t.Fatalf("japan failed: %v", err)
		}
		gl, err := cat.ResolveDispatch(DispatchRequest{Stage: "data-global", Inputs: inputs, Server: "global"})
		if err != nil {
			t.Fatalf("global failed: %v", err)
		}
		if jp.ID == gl.ID {
			t.Fatalf("japan and global resolved to same workflow ID %d", jp.ID)
		}
		if _, err := cat.ResolveDispatch(DispatchRequest{Stage: "data-kr", Inputs: inputs, Server: "korea"}); err == nil {
			t.Fatalf("expected error for unknown server")
		}
	})

	t.Run("missing, ambiguous, disabled, and required-input checks", func(t *testing.T) {
		dupYAML := "on:\n  workflow_dispatch:\n    inputs:\n      version: { type: string }\n      optional_flag: { type: boolean, required: false }\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
		catDup, err := BuildWorkflowCatalog("arisu-archive/test", sha, []WorkflowFile{
			{Path: ".github/workflows/a.yml", Content: dupYAML},
			{Path: ".github/workflows/b.yml", Content: dupYAML},
		}, []ActionsWorkflow{
			{ID: 1, Path: ".github/workflows/a.yml", State: "active"},
			{ID: 2, Path: ".github/workflows/b.yml", State: "active"},
		})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := catDup.ResolveDispatch(DispatchRequest{Stage: "fb", Inputs: map[string]string{"version": "1.0"}}); err == nil || !strings.Contains(err.Error(), "ambiguous") {
			t.Fatalf("expected ambiguity error, got %v", err)
		}

		catDisabled, err := BuildWorkflowCatalog("arisu-archive/test", sha, []WorkflowFile{
			{Path: ".github/workflows/a.yml", Content: dupYAML},
		}, []ActionsWorkflow{
			{ID: 1, Path: ".github/workflows/a.yml", State: "disabled_manually"},
		})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := catDisabled.ResolveDispatch(DispatchRequest{Stage: "fb", Inputs: map[string]string{"version": "1.0"}}); err == nil {
			t.Fatalf("expected error for disabled workflow")
		}

		reqYAML := "on:\n  workflow_dispatch:\n    inputs:\n      version: { type: string, required: true }\n      extra: { type: string, required: true }\njobs:\n  a:\n    runs-on: ubuntu-latest\n"
		catReq, err := BuildWorkflowCatalog("arisu-archive/test", sha, []WorkflowFile{
			{Path: ".github/workflows/a.yml", Content: reqYAML},
		}, []ActionsWorkflow{
			{ID: 1, Path: ".github/workflows/a.yml", State: "active"},
		})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := catReq.ResolveDispatch(DispatchRequest{Stage: "fb", Inputs: map[string]string{"version": "1.0"}}); err == nil {
			t.Fatalf("expected error when required input without default is omitted")
		}
	})

	t.Run("PR filters and reusable release-please workflows", func(t *testing.T) {
		cat, err := BuildWorkflowCatalog("arisu-archive/go-arona", sha, []WorkflowFile{
			{Path: ".github/workflows/labeler.yml", Content: "on:\n  pull_request:\n    types: [labeled]\njobs:\n  l:\n    runs-on: ubuntu-latest\n"},
			{Path: ".github/workflows/dev-only.yml", Content: "on:\n  pull_request:\n    branches: [develop]\njobs:\n  d:\n    runs-on: ubuntu-latest\n"},
			{Path: ".github/workflows/negated.yml", Content: "on:\n  pull_request:\n    branches: ['*', '!master']\njobs:\n  n:\n    runs-on: ubuntu-latest\n"},
			{Path: ".github/workflows/ci.yml", Content: "on:\n  pull_request:\njobs:\n  c:\n    runs-on: ubuntu-latest\n"},
			{Path: ".github/workflows/ci-glob.yml", Content: "on:\n  pull_request:\n    branches: ['master*']\njobs:\n  g:\n    runs-on: ubuntu-latest\n"},
			{Path: ".github/workflows/tag-rp.yml", Content: "on:\n  push:\n    tags: ['v*']\njobs:\n  rp:\n    steps:\n      - uses: googleapis/release-please-action@v4\n"},
			{Path: ".github/workflows/shared-rp.yml", Content: "on: workflow_call\njobs:\n  rp:\n    steps:\n      - uses: googleapis/release-please-action@v4\n"},
			{Path: ".github/workflows/release.yml", Content: "on:\n  push:\n    branches: [master]\njobs:\n  call:\n    uses: ./.github/workflows/shared-rp.yml\n"},
		}, []ActionsWorkflow{
			{ID: 1, Path: ".github/workflows/labeler.yml", State: "active"},
			{ID: 2, Path: ".github/workflows/dev-only.yml", State: "active"},
			{ID: 7, Path: ".github/workflows/negated.yml", State: "active"},
			{ID: 3, Path: ".github/workflows/ci.yml", State: "active"},
			{ID: 8, Path: ".github/workflows/ci-glob.yml", State: "active"},
			{ID: 4, Path: ".github/workflows/tag-rp.yml", State: "active"},
			{ID: 5, Path: ".github/workflows/shared-rp.yml", State: "active"},
			{ID: 6, Path: ".github/workflows/release.yml", State: "active"},
		})
		if err != nil {
			t.Fatal(err)
		}
		wfs, err := cat.ResolvePRWorkflows("go-client", "master")
		if err != nil {
			t.Fatalf("ResolvePRWorkflows failed: %v", err)
		}
		var reqIDs, condIDs []int64
		for _, w := range wfs {
			if w.Required {
				reqIDs = append(reqIDs, w.ID)
			} else {
				condIDs = append(condIDs, w.ID)
			}
		}
		slices.Sort(reqIDs)
		slices.Sort(condIDs)
		if !slices.Equal(reqIDs, []int64{3}) || !slices.Equal(condIDs, []int64{1, 2, 7, 8}) {
			t.Fatalf("required=%v conditional=%v, want [3] and [1 2 7 8]", reqIDs, condIDs)
		}
		rp, err := cat.ResolveReleasePleaseWorkflow("go-client", "master")
		if err != nil || rp.ID != 6 {
			t.Fatalf("ResolveReleasePleaseWorkflow = (%+v, %v), want ID 6", rp, err)
		}
	})

	t.Run("duplicate active Actions IDs fail while repeated identical rows succeed", func(t *testing.T) {
		fx := makeAllRepoFixtures(true)[1]
		dupPath := fx.files[0].Path

		sameID := append(slices.Clone(fx.actions), ActionsWorkflow{
			ID: fx.actions[0].ID, Path: dupPath, State: "active",
		})
		if _, err := BuildWorkflowCatalog(fx.repo, sha, fx.files, sameID); err != nil {
			t.Fatalf("identical repeated row failed: %v", err)
		}

		diffID := append(slices.Clone(fx.actions), ActionsWorkflow{
			ID: fx.actions[0].ID + 1, Path: dupPath, State: "active",
		})
		if _, err := BuildWorkflowCatalog(fx.repo, sha, fx.files, diffID); err == nil || !strings.Contains(err.Error(), "ambiguous active") {
			t.Fatalf("expected ambiguous active IDs error, got %v", err)
		}
	})
}
