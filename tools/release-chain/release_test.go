package main

import (
	"errors"
	"fmt"
	"maps"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

type dispatchCall struct {
	workflowID int64
	stage      string
	inputs     map[string]string
}

type downloadCall struct {
	runID int64
	name  string
}

type fakeClient struct {
	catalog       *WorkflowCatalog
	catalogErr    error
	files         map[string]string // "ref:path" -> content
	latestTag     string
	latestTagErr  error
	prs           map[string]*PR    // "branch->base" -> open PR
	mergedPRsMap  map[string]string // "branch->base" -> merge SHA
	includedMap   map[string]bool   // "base...head" -> included
	releasePR     *PR
	releaseTrees  map[string]string
	branchTrees   map[string]string
	headSHA       string
	artifactVer   string
	downloadErr   error
	dispatchCalls []dispatchCall
	downloadCalls []downloadCall
	mergedPRNums  []int
	watchedPush   []string
	onDispatch    func(workflowID int64, stage string, inputs map[string]string) (int64, error)
	onMergeCode   func(pr *PR, stage string, expected []DiscoveredWorkflow) (string, error)
	onMergeData   func(pr *PR, stage string) (string, error)
	onFindTag     func(mergeSHA string) (string, error)
	onWaitPush    func(wf DiscoveredWorkflow, stage, sha string, required bool) error
}

func (f *fakeClient) effectiveHeadSHA() string {
	if f.headSHA != "" {
		return f.headSHA
	}
	return strings.Repeat("b", 40)
}

func (f *fakeClient) RawFile(ref, path string) (string, bool, error) {
	if v, ok := f.files[ref+":"+path]; ok {
		return v, true, nil
	}
	if ref == f.effectiveHeadSHA() {
		if v, ok := f.files["master:"+path]; ok {
			return v, true, nil
		}
	}
	return "", false, nil
}

func (f *fakeClient) LoadWorkflowCatalog() (*WorkflowCatalog, error) {
	if f.catalogErr != nil {
		return nil, f.catalogErr
	}
	if f.catalog != nil {
		return f.catalog, nil
	}
	return nil, errors.New("fakeClient missing catalog")
}

func (f *fakeClient) Dispatch(workflowID int64, stage string, inputs map[string]string) (int64, error) {
	f.dispatchCalls = append(f.dispatchCalls, dispatchCall{
		workflowID: workflowID,
		stage:      stage,
		inputs:     maps.Clone(inputs),
	})
	if f.onDispatch != nil {
		return f.onDispatch(workflowID, stage, inputs)
	}
	return 1001, nil
}

func (f *fakeClient) WaitPushWorkflow(wf DiscoveredWorkflow, stage, sha string, required bool) error {
	f.watchedPush = append(f.watchedPush, fmt.Sprintf("%d@%s:%v", wf.ID, sha, required))
	if f.onWaitPush != nil {
		return f.onWaitPush(wf, stage, sha, required)
	}
	return nil
}

func (f *fakeClient) FindPR(branch, base string) (*PR, error) {
	return f.prs[branch+"->"+base], nil
}

func (f *fakeClient) FindMergedPR(branch, base string) (string, bool, error) {
	sha, ok := f.mergedPRsMap[branch+"->"+base]
	return sha, ok, nil
}

func (f *fakeClient) FindReleasePR() (*PR, error) {
	return f.releasePR, nil
}

func (f *fakeClient) MergeCodePR(pr *PR, stage string, expected []DiscoveredWorkflow) (string, error) {
	f.mergedPRNums = append(f.mergedPRNums, pr.Number)
	if f.onMergeCode != nil {
		return f.onMergeCode(pr, stage, expected)
	}
	return strings.Repeat("a", 40), nil
}

func (f *fakeClient) MergeDataPR(pr *PR, stage string) (string, error) {
	f.mergedPRNums = append(f.mergedPRNums, pr.Number)
	if f.onMergeData != nil {
		return f.onMergeData(pr, stage)
	}
	return strings.Repeat("c", 40), nil
}

func (f *fakeClient) LatestReleaseTag() (string, bool, error) {
	if f.latestTagErr != nil {
		return "", false, f.latestTagErr
	}
	return f.latestTag, f.latestTag != "", nil
}

func (f *fakeClient) IsCommitIncluded(baseRef, headSHA string) (bool, error) {
	return f.includedMap[baseRef+"..."+headSHA], nil
}

func (f *fakeClient) FindReleaseTagForCommit(mergeSHA string) (string, error) {
	if f.onFindTag != nil {
		return f.onFindTag(mergeSHA)
	}
	return "v1.2.0", nil
}

func (f *fakeClient) DownloadArtifact(runID int64, name, destDir string) error {
	f.downloadCalls = append(f.downloadCalls, downloadCall{runID: runID, name: name})
	if f.downloadErr != nil {
		return f.downloadErr
	}
	return os.WriteFile(filepath.Join(destDir, "version.txt"), []byte(f.artifactVer+"\n"), 0o600)
}

func (f *fakeClient) ReleaseTargetTreeSHA(tag string) (string, error) {
	if sha, ok := f.releaseTrees[tag]; ok {
		return sha, nil
	}
	return "", fmt.Errorf("missing release %s", tag)
}

func (f *fakeClient) BranchTreeSHA(branch string) (string, error) {
	if sha, ok := f.branchTrees[branch]; ok {
		return sha, nil
	}
	return "", fmt.Errorf("missing branch %s", branch)
}

func (f *fakeClient) HeadSHA(string) (string, error) {
	return f.effectiveHeadSHA(), nil
}

func catalogForFixture(t *testing.T, repoSuffix string, renamed bool) *WorkflowCatalog {
	t.Helper()
	wantRepo := "arisu-archive/" + repoSuffix
	for _, fx := range makeAllRepoFixtures(renamed) {
		if fx.repo == wantRepo {
			cat, err := BuildWorkflowCatalog(fx.repo, strings.Repeat("f", 40), fx.files, fx.actions)
			if err != nil {
				t.Fatalf("build catalog %s: %v", wantRepo, err)
			}
			return cat
		}
	}
	t.Fatalf("fixture not found for %s", wantRepo)
	return nil
}

func noSleep(t *testing.T) {
	t.Helper()
	orig := sleep
	sleep = func(time.Duration) {}
	t.Cleanup(func() { sleep = orig })
}

func injectGH(t *testing.T, fn func(args ...string) (string, string, error)) {
	t.Helper()
	orig := runGH
	runGH = fn
	t.Cleanup(func() { runGH = orig })
}

func setPollBounds(t *testing.T, waitPolls, runPolls int) {
	t.Helper()
	origWait, origRun := waitChecksMaxPoll, watchRunMaxPolls
	waitChecksMaxPoll = waitPolls
	watchRunMaxPolls = runPolls
	t.Cleanup(func() {
		waitChecksMaxPoll = origWait
		watchRunMaxPolls = origRun
	})
}

func makeWorkflowAPIRouter(fx repoWorkflowFixture, masterSHA string) func(ep string) (string, bool) {
	var dirEntries []string
	fileByPath := map[string]string{}
	for _, f := range fx.files {
		name := filepath.Base(f.Path)
		dirEntries = append(dirEntries, fmt.Sprintf(`{"type":"file","name":%q,"path":%q}`, name, f.Path))
		fileByPath[f.Path] = f.Content
	}
	dirJSON := "[" + strings.Join(dirEntries, ",") + "]"

	var wfEntries []string
	for _, aw := range fx.actions {
		wfEntries = append(wfEntries, fmt.Sprintf(`{"id":%d,"name":%q,"path":%q,"state":%q}`, aw.ID, aw.Name, aw.Path, aw.State))
	}
	wfJSON := `{"workflows":[` + strings.Join(wfEntries, ",") + `]}`

	return func(ep string) (string, bool) {
		if ep == fmt.Sprintf("repos/%s/contents/.github/workflows?ref=%s", fx.repo, masterSHA) {
			return dirJSON, true
		}
		if ep == fmt.Sprintf("repos/%s/actions/workflows?per_page=100", fx.repo) {
			return wfJSON, true
		}
		prefix := fmt.Sprintf("repos/%s/contents/", fx.repo)
		suffix := "?ref=" + masterSHA
		if strings.HasPrefix(ep, prefix) && strings.HasSuffix(ep, suffix) {
			rel := strings.TrimSuffix(strings.TrimPrefix(ep, prefix), suffix)
			if content, ok := fileByPath[rel]; ok {
				return content, true
			}
		}
		return "", false
	}
}

func apiEndpointFromArgs(args []string) string {
	for i := 1; i < len(args); i++ {
		if args[i] == "-X" || args[i] == "-H" || args[i] == "-f" || args[i] == "-F" {
			i++
			continue
		}
		if strings.HasPrefix(args[i], "-") {
			continue
		}
		return args[i]
	}
	return ""
}

func fieldParams(args []string) map[string]string {
	params := map[string]string{}
	for i := 0; i+1 < len(args); i++ {
		if args[i] == "-f" || args[i] == "-F" {
			if k, v, ok := strings.Cut(args[i+1], "="); ok {
				params[k] = v
			}
			i++
		}
	}
	return params
}

func TestAssetsDumperDispatch(t *testing.T) {
	noSleep(t)
	setPollBounds(t, 3, 5)
	const (
		beforeSHA = "2e7fe786d0afc162baa3d3b28c7b6c68f07fe906"
		afterSHA  = "3e7fe786d0afc162baa3d3b28c7b6c68f07fe907"
		prHeadSHA = "1111111111111111111111111111111111111111"
		mergeSHA  = "2222222222222222222222222222222222222222"
	)

	// Renamed assets-dumper fixture places the zero-input release-please workflow before bump.
	adFx := makeAllRepoFixtures(true)[9]
	bumpID := adFx.dispatches[0].wantID
	ciID := adFx.wantPRIDs[0]

	t.Run("opens PR with reversed empty workflows and outputs merge sha without old inputs", func(t *testing.T) {
		router := makeWorkflowAPIRouter(adFx, beforeSHA)
		var dispatches [][]string
		var merges [][]string
		injectGH(t, func(args ...string) (string, string, error) {
			ep := apiEndpointFromArgs(args)
			if body, ok := router(ep); ok {
				return body, "", nil
			}
			switch {
			case ep == "repos/arisu-archive/assets-dumper/commits/master":
				return fmt.Sprintf(`{"sha":%q}`, beforeSHA), "", nil
			case strings.HasSuffix(ep, "/dispatches"):
				dispatches = append(dispatches, slices.Clone(args))
				return `{"workflow_run_id":7001}`, "", nil
			case ep == "repos/arisu-archive/assets-dumper/actions/runs/7001":
				return `{"id":7001,"status":"completed","conclusion":"success","html_url":"https://github.com/arisu-archive/assets-dumper/actions/runs/7001"}`, "", nil
			case ep == "repos/arisu-archive/assets-dumper/pulls?state=open&base=master&head=arisu-archive%3Achore%2Fbump-flatbuffers&per_page=100":
				return fmt.Sprintf(`[{"number":105,"state":"open","draft":false,"head":{"ref":"chore/bump-flatbuffers","sha":%q,"repo":{"full_name":"arisu-archive/assets-dumper"}},"base":{"ref":"master","repo":{"full_name":"arisu-archive/assets-dumper"}}}]`, prHeadSHA), "", nil
			case ep == "repos/arisu-archive/assets-dumper/actions/runs?event=pull_request&head_sha="+prHeadSHA+"&per_page=100":
				return fmt.Sprintf(`{"workflow_runs":[{"id":7002,"workflow_id":%d,"event":"pull_request","status":"completed","conclusion":"success","run_number":1,"run_attempt":1,"head_branch":"chore/bump-flatbuffers","head_sha":%q,"head_repository":{"full_name":"arisu-archive/assets-dumper"},"pull_requests":[{"number":105,"head":{"ref":"chore/bump-flatbuffers","sha":%q},"base":{"ref":"master"}}]}]}`, ciID, prHeadSHA, prHeadSHA), "", nil
			case ep == "repos/arisu-archive/assets-dumper/pulls/105/merge":
				merges = append(merges, slices.Clone(args))
				return fmt.Sprintf(`{"merged":true,"sha":%q}`, mergeSHA), "", nil
			default:
				return "", fmt.Sprintf("unexpected gh call: %v", args), errors.New("exit 1")
			}
		})

		outFile := filepath.Join(t.TempDir(), "github_output")
		t.Setenv("TARGET_REPO", "assets-dumper")
		t.Setenv("CLIENT", "")
		t.Setenv("FB_TAG", "")
		t.Setenv("DAO_TAG", "")
		t.Setenv("GITHUB_OUTPUT", outFile)

		if err := run([]string{"assets-dumper"}); err != nil {
			t.Fatalf("run(assets-dumper) failed: %v", err)
		}
		if len(dispatches) != 1 {
			t.Fatalf("expected 1 dispatch, got %d: %v", len(dispatches), dispatches)
		}
		dJoined := strings.Join(dispatches[0], " ")
		if !strings.Contains(dJoined, fmt.Sprintf("/workflows/%d/dispatches", bumpID)) {
			t.Fatalf("dispatched wrong workflow: %v", dispatches[0])
		}
		if strings.Contains(dJoined, "inputs[") {
			t.Fatalf("must not pass inputs to assets-dumper dispatch: %v", dispatches[0])
		}
		if len(merges) != 1 {
			t.Fatalf("expected 1 merge, got %v", merges)
		}
		mParams := fieldParams(merges[0])
		if mParams["sha"] != prHeadSHA || mParams["merge_method"] != "squash" {
			t.Fatalf("merge params = %v, want sha=%s merge_method=squash", mParams, prHeadSHA)
		}
		gotOut, err := os.ReadFile(outFile)
		if err != nil {
			t.Fatal(err)
		}
		if strings.TrimSpace(string(gotOut)) != "sha="+mergeSHA {
			t.Fatalf("GITHUB_OUTPUT = %q, want %q", strings.TrimSpace(string(gotOut)), "sha="+mergeSHA)
		}
	})

	t.Run("no changes returns post-dispatch master sha without checking go.mod or failing on leftover branch", func(t *testing.T) {
		router := makeWorkflowAPIRouter(adFx, beforeSHA)
		dispatched := false
		var merges int
		injectGH(t, func(args ...string) (string, string, error) {
			ep := apiEndpointFromArgs(args)
			if body, ok := router(ep); ok {
				return body, "", nil
			}
			switch {
			case ep == "repos/arisu-archive/assets-dumper/commits/master":
				if dispatched {
					return fmt.Sprintf(`{"sha":%q}`, afterSHA), "", nil
				}
				return fmt.Sprintf(`{"sha":%q}`, beforeSHA), "", nil
			case strings.HasSuffix(ep, "/dispatches"):
				if strings.Contains(strings.Join(args, " "), "inputs[") {
					return "", "unexpected inputs", errors.New("exit 1")
				}
				dispatched = true
				return `{"workflow_run_id":7010}`, "", nil
			case ep == "repos/arisu-archive/assets-dumper/actions/runs/7010":
				return `{"id":7010,"status":"completed","conclusion":"success"}`, "", nil
			case ep == "repos/arisu-archive/assets-dumper/pulls?state=open&base=master&head=arisu-archive%3Achore%2Fbump-flatbuffers&per_page=100":
				return `[]`, "", nil
			case strings.HasSuffix(ep, "/merge"):
				merges++
				return "", "should not merge", errors.New("exit 1")
			default:
				return "", fmt.Sprintf("unexpected gh call: %v", args), errors.New("exit 1")
			}
		})

		outFile := filepath.Join(t.TempDir(), "github_output")
		t.Setenv("TARGET_REPO", "assets-dumper")
		t.Setenv("GITHUB_OUTPUT", outFile)

		if err := run([]string{"assets-dumper"}); err != nil {
			t.Fatalf("run(assets-dumper) failed: %v", err)
		}
		if !dispatched || merges != 0 {
			t.Fatalf("dispatched=%v merges=%d, want true and 0", dispatched, merges)
		}
		gotOut, err := os.ReadFile(outFile)
		if err != nil {
			t.Fatal(err)
		}
		if strings.TrimSpace(string(gotOut)) != "sha="+afterSHA {
			t.Fatalf("GITHUB_OUTPUT = %q, want %q", strings.TrimSpace(string(gotOut)), "sha="+afterSHA)
		}
	})

	t.Run("dispatch failure stops without merging or writing sha", func(t *testing.T) {
		router := makeWorkflowAPIRouter(adFx, beforeSHA)
		var merges int
		injectGH(t, func(args ...string) (string, string, error) {
			ep := apiEndpointFromArgs(args)
			if body, ok := router(ep); ok {
				return body, "", nil
			}
			switch {
			case ep == "repos/arisu-archive/assets-dumper/commits/master":
				return fmt.Sprintf(`{"sha":%q}`, beforeSHA), "", nil
			case strings.HasSuffix(ep, "/dispatches"):
				return `{"workflow_run_id":7020}`, "", nil
			case ep == "repos/arisu-archive/assets-dumper/actions/runs/7020":
				return `{"id":7020,"status":"completed","conclusion":"failure","html_url":"https://github.com/arisu-archive/assets-dumper/actions/runs/7020"}`, "", nil
			case strings.HasSuffix(ep, "/merge"):
				merges++
				return "", "must not merge", errors.New("exit 1")
			default:
				return "", fmt.Sprintf("unexpected gh call: %v", args), errors.New("exit 1")
			}
		})

		outFile := filepath.Join(t.TempDir(), "github_output")
		t.Setenv("TARGET_REPO", "assets-dumper")
		t.Setenv("GITHUB_OUTPUT", outFile)

		err := run([]string{"assets-dumper"})
		if err == nil || !strings.Contains(err.Error(), "concluded failure") {
			t.Fatalf("expected dispatch failure error, got %v", err)
		}
		if merges != 0 {
			t.Fatalf("expected 0 merges, got %d", merges)
		}
		if _, statErr := os.Stat(outFile); !os.IsNotExist(statErr) {
			t.Fatalf("GITHUB_OUTPUT must not be written on failure")
		}
	})

	t.Run("PR CI failure stops without merging or writing sha", func(t *testing.T) {
		router := makeWorkflowAPIRouter(adFx, beforeSHA)
		var merges int
		injectGH(t, func(args ...string) (string, string, error) {
			ep := apiEndpointFromArgs(args)
			if body, ok := router(ep); ok {
				return body, "", nil
			}
			switch {
			case ep == "repos/arisu-archive/assets-dumper/commits/master":
				return fmt.Sprintf(`{"sha":%q}`, beforeSHA), "", nil
			case strings.HasSuffix(ep, "/dispatches"):
				return `{"workflow_run_id":7030}`, "", nil
			case ep == "repos/arisu-archive/assets-dumper/actions/runs/7030":
				return `{"id":7030,"status":"completed","conclusion":"success"}`, "", nil
			case ep == "repos/arisu-archive/assets-dumper/pulls?state=open&base=master&head=arisu-archive%3Achore%2Fbump-flatbuffers&per_page=100":
				return fmt.Sprintf(`[{"number":106,"state":"open","draft":false,"head":{"ref":"chore/bump-flatbuffers","sha":%q,"repo":{"full_name":"arisu-archive/assets-dumper"}},"base":{"ref":"master","repo":{"full_name":"arisu-archive/assets-dumper"}}}]`, prHeadSHA), "", nil
			case ep == "repos/arisu-archive/assets-dumper/actions/runs?event=pull_request&head_sha="+prHeadSHA+"&per_page=100":
				return fmt.Sprintf(`{"workflow_runs":[{"id":7031,"workflow_id":%d,"event":"pull_request","status":"completed","conclusion":"cancelled","html_url":"https://github.com/arisu-archive/assets-dumper/actions/runs/7031","run_number":1,"run_attempt":1,"head_branch":"chore/bump-flatbuffers","head_sha":%q,"head_repository":{"full_name":"arisu-archive/assets-dumper"},"pull_requests":[{"number":106}]}]}`, ciID, prHeadSHA), "", nil
			case strings.HasSuffix(ep, "/merge"):
				merges++
				return "", "must not merge", errors.New("exit 1")
			default:
				return "", fmt.Sprintf("unexpected gh call: %v", args), errors.New("exit 1")
			}
		})

		outFile := filepath.Join(t.TempDir(), "github_output")
		t.Setenv("TARGET_REPO", "assets-dumper")
		t.Setenv("GITHUB_OUTPUT", outFile)

		err := run([]string{"assets-dumper"})
		if err == nil || !strings.Contains(err.Error(), "cancelled") {
			t.Fatalf("expected CI cancelled error, got %v", err)
		}
		if merges != 0 {
			t.Fatalf("expected 0 merges, got %d", merges)
		}
		if _, statErr := os.Stat(outFile); !os.IsNotExist(statErr) {
			t.Fatalf("GITHUB_OUTPUT must not be written on CI failure")
		}
	})
}

func TestBumpAndReleaseFlow(t *testing.T) {
	noSleep(t)
	setPollBounds(t, 3, 5)

	t.Run("flatbuffers update waits for both PR workflows, squashes, waits on release push, and returns tag", func(t *testing.T) {
		const (
			masterSHA   = "0000000000000000000000000000000000000001"
			updateHead  = "1111111111111111111111111111111111111111"
			updateMerge = "2222222222222222222222222222222222222222"
			relHead     = "3333333333333333333333333333333333333333"
			relMerge    = "4444444444444444444444444444444444444444"
			branch      = "feat/generate-schema-1.76.490871"
		)
		fx := makeAllRepoFixtures(true)[1] // plana-flatbuffers (2 PR workflows)
		router := makeWorkflowAPIRouter(fx, masterSHA)
		dispatchID := fx.dispatches[0].wantID
		goWFID, pyWFID := fx.wantPRIDs[0], fx.wantPRIDs[1]
		rpWFID := fx.wantReleaseID

		for _, relPushConclusion := range []string{"success", "failure"} {
			t.Run("release_push_"+relPushConclusion, func(t *testing.T) {
				var calls []string
				relPushWatched := false
				gh := &GHClient{
					Repo: fx.repo,
					runGH: func(args ...string) (string, string, error) {
						ep := apiEndpointFromArgs(args)
						if body, ok := router(ep); ok {
							return body, "", nil
						}
						calls = append(calls, ep)
						switch {
						case ep == "repos/arisu-archive/plana-flatbuffers/commits/master":
							return fmt.Sprintf(`{"sha":%q}`, masterSHA), "", nil
						case ep == fmt.Sprintf("repos/arisu-archive/plana-flatbuffers/actions/workflows/%d/dispatches", dispatchID):
							p := fieldParams(args)
							if p["inputs[version]"] != "1.76.490871" || p["ref"] != "master" {
								return "", fmt.Sprintf("bad dispatch params: %v", p), errors.New("exit 1")
							}
							return `{"workflow_run_id":8001}`, "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/actions/runs/8001":
							return `{"id":8001,"status":"completed","conclusion":"success"}`, "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/pulls?state=open&base=master&head=arisu-archive%3Afeat%2Fgenerate-schema-1.76.490871&per_page=100":
							return fmt.Sprintf(`[{"number":89,"state":"open","draft":false,"head":{"ref":%q,"sha":%q,"repo":{"full_name":%q}},"base":{"ref":"master","repo":{"full_name":%q}}}]`, branch, updateHead, fx.repo, fx.repo), "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/actions/runs?event=pull_request&head_sha="+updateHead+"&per_page=100":
							return fmt.Sprintf(`{"workflow_runs":[
								{"id":8100,"workflow_id":%d,"event":"pull_request","status":"completed","conclusion":"failure","run_number":10,"run_attempt":1,"head_branch":%q,"head_sha":%q,"head_repository":{"full_name":%q},"pull_requests":[{"number":89}]},
								{"id":8101,"workflow_id":%d,"event":"pull_request","status":"completed","conclusion":"success","run_number":10,"run_attempt":2,"head_branch":%q,"head_sha":%q,"head_repository":{"full_name":%q},"pull_requests":[{"number":89}]},
								{"id":8102,"workflow_id":%d,"event":"pull_request","status":"completed","conclusion":"success","run_number":11,"run_attempt":1,"head_branch":%q,"head_sha":%q,"head_repository":{"full_name":%q},"pull_requests":[{"number":89}]},
								{"id":8103,"workflow_id":999999,"event":"pull_request","status":"completed","conclusion":"failure","run_number":12,"run_attempt":1,"head_branch":%q,"head_sha":%q,"head_repository":{"full_name":%q},"pull_requests":[{"number":89}]}
							]}`, goWFID, branch, updateHead, fx.repo, goWFID, branch, updateHead, fx.repo, pyWFID, branch, updateHead, fx.repo, branch, updateHead, fx.repo), "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/pulls/89/merge":
							p := fieldParams(args)
							if p["sha"] != updateHead || p["merge_method"] != "squash" {
								return "", fmt.Sprintf("bad merge params: %v", p), errors.New("exit 1")
							}
							return fmt.Sprintf(`{"merged":true,"sha":%q}`, updateMerge), "", nil
						case ep == fmt.Sprintf("repos/arisu-archive/plana-flatbuffers/actions/workflows/%d/runs?event=push&branch=master&head_sha=%s&per_page=100", rpWFID, updateMerge):
							return fmt.Sprintf(`{"workflow_runs":[{"id":8200,"workflow_id":%d,"event":"push","status":"completed","conclusion":"success","run_number":20,"run_attempt":1,"head_branch":"master","head_sha":%q,"head_repository":{"full_name":%q}}]}`, rpWFID, updateMerge, fx.repo), "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/actions/runs/8200":
							return `{"id":8200,"status":"completed","conclusion":"success"}`, "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/pulls?state=open&base=master&per_page=100":
							return fmt.Sprintf(`[{"number":90,"state":"open","draft":false,"head":{"ref":"release-please--branches--master","sha":%q,"repo":{"full_name":%q}},"base":{"ref":"master","repo":{"full_name":%q}},"labels":[{"name":"autorelease: pending"}]}]`, relHead, fx.repo, fx.repo), "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/actions/runs?event=pull_request&head_sha="+relHead+"&per_page=100":
							return fmt.Sprintf(`{"workflow_runs":[
								{"id":8301,"workflow_id":%d,"event":"pull_request","status":"completed","conclusion":"success","run_number":21,"run_attempt":1,"head_branch":"release-please--branches--master","head_sha":%q,"head_repository":{"full_name":%q},"pull_requests":[{"number":90}]},
								{"id":8302,"workflow_id":%d,"event":"pull_request","status":"completed","conclusion":"success","run_number":22,"run_attempt":1,"head_branch":"release-please--branches--master","head_sha":%q,"head_repository":{"full_name":%q},"pull_requests":[{"number":90}]}
							]}`, goWFID, relHead, fx.repo, pyWFID, relHead, fx.repo), "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/pulls/90/merge":
							p := fieldParams(args)
							if p["sha"] != relHead || p["merge_method"] != "squash" {
								return "", fmt.Sprintf("bad rel merge params: %v", p), errors.New("exit 1")
							}
							return fmt.Sprintf(`{"merged":true,"sha":%q}`, relMerge), "", nil
						case ep == fmt.Sprintf("repos/arisu-archive/plana-flatbuffers/actions/workflows/%d/runs?event=push&branch=master&head_sha=%s&per_page=100", rpWFID, relMerge):
							return fmt.Sprintf(`{"workflow_runs":[{"id":8400,"workflow_id":%d,"event":"push","status":"completed","conclusion":%q,"run_number":23,"run_attempt":1,"head_branch":"master","head_sha":%q,"head_repository":{"full_name":%q}}]}`, rpWFID, relPushConclusion, relMerge, fx.repo), "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/actions/runs/8400":
							relPushWatched = true
							return fmt.Sprintf(`{"id":8400,"status":"completed","conclusion":%q}`, relPushConclusion), "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/releases?per_page=20":
							if !relPushWatched {
								return "", "listed releases before waiting on release push", errors.New("exit 1")
							}
							return fmt.Sprintf(`[{"tag_name":"v0.22.0","target_commitish":%q,"draft":false},{"tag_name":"v0.21.0","target_commitish":%q,"draft":false}]`, relMerge, masterSHA), "", nil
						default:
							return "", fmt.Sprintf("unexpected gh call: %v", args), errors.New("exit 1")
						}
					},
				}

				tag, err := RunFlatbuffers(gh, "1.76.490871", branch)
				if relPushConclusion == "failure" {
					if err == nil || tag != "" || !strings.Contains(err.Error(), "concluded failure") {
						t.Fatalf("expected error and empty tag on failed release push, got (%q, %v)", tag, err)
					}
					return
				}
				if err != nil {
					t.Fatalf("RunFlatbuffers failed: %v", err)
				}
				if tag != "v0.22.0" || !relPushWatched {
					t.Fatalf("got tag=%q relPushWatched=%v, want v0.22.0 and true", tag, relPushWatched)
				}
				for _, ep := range calls {
					if strings.Contains(ep, "version.txt") || strings.Contains(ep, "go.mod") || strings.Contains(ep, "release-please-manifest") {
						t.Fatalf("unexpected file inspection call %q", ep)
					}
				}
			})
		}
	})

	t.Run("second PR workflow runs are honored across branch filters without waiting on untriggered conditional filters", func(t *testing.T) {
		const (
			masterSHA  = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
			updateHead = "1111111111111111111111111111111111111111"
			branch     = "feat/generate-schema-1.76.490871"
		)
		cases := []struct {
			name      string
			branches  string
			secondRun string // "", "success", or "failure"
			wantMerge bool
		}{
			{"literal_green", "['master']", "success", true},
			{"literal_red", "['master']", "failure", false},
			{"glob_red", "['master*']", "failure", false},
			{"optional_red", "['masters?']", "failure", false},
			{"negated_red", "['master', '!maste?']", "failure", false},
			{"untriggered_other_branch", "['develop']", "", true},
		}
		for _, tc := range cases {
			t.Run(tc.name, func(t *testing.T) {
				fx := repoWorkflowFixture{
					repo: "arisu-archive/plana-flatbuffers",
					files: []WorkflowFile{
						{Path: ".github/workflows/w.yml", Content: "name: Gen\non:\n  workflow_dispatch:\n    inputs:\n      version: {type: string}\njobs:\n  run:\n    runs-on: ubuntu-latest\n"},
						{Path: ".github/workflows/x.yml", Content: "name: Check A\non: pull_request\njobs:\n  run:\n    runs-on: ubuntu-latest\n"},
						{Path: ".github/workflows/y.yml", Content: fmt.Sprintf("name: Check B\non:\n  pull_request:\n    branches: %s\njobs:\n  run:\n    runs-on: ubuntu-latest\n", tc.branches)},
						{Path: ".github/workflows/z.yml", Content: "name: Publish\non:\n  push:\n    branches: [master]\njobs:\n  rp:\n    steps:\n      - uses: googleapis/release-please-action@v4\n"},
					},
					actions: []ActionsWorkflow{
						{ID: 1972, Path: ".github/workflows/w.yml", State: "active"},
						{ID: 1973, Path: ".github/workflows/x.yml", State: "active"},
						{ID: 1974, Path: ".github/workflows/y.yml", State: "active"},
						{ID: 1975, Path: ".github/workflows/z.yml", State: "active"},
					},
				}
				router := makeWorkflowAPIRouter(fx, masterSHA)
				merges := 0

				gh := &GHClient{
					Repo: fx.repo,
					runGH: func(args ...string) (string, string, error) {
						ep := apiEndpointFromArgs(args)
						if body, ok := router(ep); ok {
							return body, "", nil
						}
						switch {
						case ep == "repos/arisu-archive/plana-flatbuffers/commits/master":
							return fmt.Sprintf(`{"sha":%q}`, masterSHA), "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/actions/workflows/1972/dispatches":
							return `{"workflow_run_id":92001}`, "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/actions/runs/92001":
							return `{"id":92001,"status":"completed","conclusion":"success"}`, "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/pulls?state=open&base=master&head=arisu-archive%3Afeat%2Fgenerate-schema-1.76.490871&per_page=100":
							return fmt.Sprintf(`[{"number":89,"state":"open","draft":false,"head":{"ref":%q,"sha":%q,"repo":{"full_name":%q}},"base":{"ref":"master","repo":{"full_name":%q}}}]`, branch, updateHead, fx.repo, fx.repo), "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/actions/runs?event=pull_request&head_sha="+updateHead+"&per_page=100":
							runs := []string{
								fmt.Sprintf(`{"id":93973,"workflow_id":1973,"event":"pull_request","status":"completed","conclusion":"success","run_number":1,"run_attempt":1,"head_branch":%q,"head_sha":%q,"head_repository":{"full_name":%q},"pull_requests":[{"number":89}]}`, branch, updateHead, fx.repo),
							}
							if tc.secondRun != "" {
								runs = append(runs, fmt.Sprintf(`{"id":93974,"workflow_id":1974,"event":"pull_request","status":"completed","conclusion":%q,"html_url":"https://github.com/arisu-archive/plana-flatbuffers/actions/runs/93974","run_number":1,"run_attempt":1,"head_branch":%q,"head_sha":%q,"head_repository":{"full_name":%q},"pull_requests":[{"number":89}]}`, tc.secondRun, branch, updateHead, fx.repo))
							}
							return `{"workflow_runs":[` + strings.Join(runs, ",") + `]}`, "", nil
						case ep == "repos/arisu-archive/plana-flatbuffers/pulls/89/merge":
							merges++
							return "", "merge intercepted", errors.New("exit 1")
						default:
							return "", fmt.Sprintf("unexpected gh call: %v", args), errors.New("exit 1")
						}
					},
				}

				_, err := RunFlatbuffers(gh, "1.76.490871", branch)
				if tc.wantMerge {
					if merges != 1 {
						t.Fatalf("expected 1 merge attempt, got %d (err=%v)", merges, err)
					}
					return
				}
				if err == nil || !strings.Contains(err.Error(), "concluded failure") || !strings.Contains(err.Error(), "runs/93974") {
					t.Fatalf("expected second-CI failure with run URL, got %v", err)
				}
				if merges != 0 {
					t.Fatalf("expected 0 merges, got %d", merges)
				}
			})
		}
	})

	t.Run("run 404 fails immediately without retrying HTTP error", func(t *testing.T) {
		reads := 0
		gh := &GHClient{
			Repo: "arisu-archive/plana-flatbuffers",
			runGH: func(args ...string) (string, string, error) {
				reads++
				return "", "gh: Not Found (HTTP 404)", errors.New("exit 1")
			},
		}
		err := gh.WatchRun(92001, "flatbuffers")
		if err == nil || reads != 1 {
			t.Fatalf("expected immediate failure on 404 in 1 read, got reads=%d err=%v", reads, err)
		}
	})

	t.Run("resumes release when update PR is merged but not yet in latest tag (plana-dao #8 vs v1.1.0)", func(t *testing.T) {
		const (
			merge8   = "09a12e98bc56841fcd72af09252a6710cd3cef03"
			relHead  = "5555555555555555555555555555555555555555"
			relMerge = "25a777b0fae01f6cb8272b2d9d66f6407c4ccdb8"
			branch   = "feat/generate-dao-1.76.490871"
		)
		fx := makeAllRepoFixtures(true)[5] // plana-dao
		router := makeWorkflowAPIRouter(fx, merge8)
		dispatchID, ciID, rpID := fx.dispatches[0].wantID, fx.wantPRIDs[0], fx.wantReleaseID

		gh := &GHClient{
			Repo: fx.repo,
			runGH: func(args ...string) (string, string, error) {
				ep := apiEndpointFromArgs(args)
				if body, ok := router(ep); ok {
					return body, "", nil
				}
				switch {
				case ep == "repos/arisu-archive/plana-dao/commits/master":
					return fmt.Sprintf(`{"sha":%q}`, merge8), "", nil
				case ep == fmt.Sprintf("repos/arisu-archive/plana-dao/actions/workflows/%d/dispatches", dispatchID):
					p := fieldParams(args)
					if p["inputs[version]"] != "1.76.490871" || p["inputs[flatbuffers_version]"] != "v0.22.0" {
						return "", fmt.Sprintf("bad dao dispatch params: %v", p), errors.New("exit 1")
					}
					return `{"workflow_run_id":8601}`, "", nil
				case ep == "repos/arisu-archive/plana-dao/actions/runs/8601":
					return `{"id":8601,"status":"completed","conclusion":"success"}`, "", nil
				case ep == "repos/arisu-archive/plana-dao/pulls?state=open&base=master&head=arisu-archive%3Afeat%2Fgenerate-dao-1.76.490871&per_page=100":
					return `[]`, "", nil
				case ep == "repos/arisu-archive/plana-dao/releases/latest":
					return `{"tag_name":"v1.1.0"}`, "", nil
				case ep == "repos/arisu-archive/plana-dao/pulls?state=closed&base=master&head=arisu-archive%3Afeat%2Fgenerate-dao-1.76.490871&per_page=100":
					return fmt.Sprintf(`[{"number":8,"state":"closed","merged_at":"2026-12-29T17:06:51Z","merge_commit_sha":%q,"head":{"ref":%q,"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","repo":{"full_name":%q}},"base":{"ref":"master","repo":{"full_name":%q}}}]`, merge8, branch, fx.repo, fx.repo), "", nil
				case ep == "repos/arisu-archive/plana-dao/compare/v1.1.0..."+merge8:
					return `{"status":"ahead","ahead_by":1,"behind_by":0}`, "", nil
				case ep == fmt.Sprintf("repos/arisu-archive/plana-dao/actions/workflows/%d/runs?event=push&branch=master&head_sha=%s&per_page=100", rpID, merge8):
					return fmt.Sprintf(`{"workflow_runs":[{"id":8602,"workflow_id":%d,"event":"push","status":"completed","conclusion":"success","run_number":1,"run_attempt":1,"head_branch":"master","head_sha":%q,"head_repository":{"full_name":%q}}]}`, rpID, merge8, fx.repo), "", nil
				case ep == "repos/arisu-archive/plana-dao/actions/runs/8602":
					return `{"id":8602,"status":"completed","conclusion":"success"}`, "", nil
				case ep == "repos/arisu-archive/plana-dao/pulls?state=open&base=master&per_page=100":
					return fmt.Sprintf(`[{"number":9,"state":"open","draft":false,"head":{"ref":"release-please--branches--master--components--plana-dao","sha":%q,"repo":{"full_name":%q}},"base":{"ref":"master","repo":{"full_name":%q}},"labels":[{"name":"autorelease: pending"}]}]`, relHead, fx.repo, fx.repo), "", nil
				case ep == "repos/arisu-archive/plana-dao/actions/runs?event=pull_request&head_sha="+relHead+"&per_page=100":
					return fmt.Sprintf(`{"workflow_runs":[{"id":8603,"workflow_id":%d,"event":"pull_request","status":"completed","conclusion":"success","run_number":2,"run_attempt":1,"head_branch":"release-please--branches--master--components--plana-dao","head_sha":%q,"head_repository":{"full_name":%q},"pull_requests":[{"number":9}]}]}`, ciID, relHead, fx.repo), "", nil
				case ep == "repos/arisu-archive/plana-dao/pulls/9/merge":
					p := fieldParams(args)
					if p["sha"] != relHead || p["merge_method"] != "squash" {
						return "", fmt.Sprintf("bad rel merge params: %v", p), errors.New("exit 1")
					}
					return fmt.Sprintf(`{"merged":true,"sha":%q}`, relMerge), "", nil
				case ep == fmt.Sprintf("repos/arisu-archive/plana-dao/actions/workflows/%d/runs?event=push&branch=master&head_sha=%s&per_page=100", rpID, relMerge):
					return fmt.Sprintf(`{"workflow_runs":[{"id":8604,"workflow_id":%d,"event":"push","status":"completed","conclusion":"success","run_number":3,"run_attempt":1,"head_branch":"master","head_sha":%q,"head_repository":{"full_name":%q}}]}`, rpID, relMerge, fx.repo), "", nil
				case ep == "repos/arisu-archive/plana-dao/actions/runs/8604":
					return `{"id":8604,"status":"completed","conclusion":"success"}`, "", nil
				case ep == "repos/arisu-archive/plana-dao/releases?per_page=20":
					// Exercise commits endpoint tag lookup when target_commitish is a branch name.
					return `[{"tag_name":"v1.2.0","target_commitish":"master","draft":false}]`, "", nil
				case ep == "repos/arisu-archive/plana-dao/commits/v1.2.0":
					return fmt.Sprintf(`{"sha":%q}`, relMerge), "", nil
				default:
					return "", fmt.Sprintf("unexpected gh call: %v", args), errors.New("exit 1")
				}
			},
		}

		tag, err := RunDAO(gh, "1.76.490871", "v0.22.0", branch)
		if err != nil {
			t.Fatalf("RunDAO resume failed: %v", err)
		}
		if tag != "v1.2.0" {
			t.Fatalf("got tag %q, want v1.2.0", tag)
		}
	})

	t.Run("reuses tag containing merged update when no release PR exists without watching unrelated later master push", func(t *testing.T) {
		const (
			merge8         = "09a12e98bc56841fcd72af09252a6710cd3cef03"
			unrelatedLater = "9e9a3919626dcb2d2995084a0ce8fb3cb3411b20"
			branch         = "feat/generate-dao-1.76.490871"
		)
		fx := makeAllRepoFixtures(true)[5] // plana-dao
		router := makeWorkflowAPIRouter(fx, unrelatedLater)
		dispatchID, rpID := fx.dispatches[0].wantID, fx.wantReleaseID
		latestCalls := 0

		gh := &GHClient{
			Repo: fx.repo,
			runGH: func(args ...string) (string, string, error) {
				ep := apiEndpointFromArgs(args)
				if body, ok := router(ep); ok {
					return body, "", nil
				}
				switch {
				case ep == "repos/arisu-archive/plana-dao/commits/master":
					return fmt.Sprintf(`{"sha":%q}`, unrelatedLater), "", nil
				case ep == fmt.Sprintf("repos/arisu-archive/plana-dao/actions/workflows/%d/dispatches", dispatchID):
					return `{"workflow_run_id":8611}`, "", nil
				case ep == "repos/arisu-archive/plana-dao/actions/runs/8611":
					return `{"id":8611,"status":"completed","conclusion":"success"}`, "", nil
				case ep == "repos/arisu-archive/plana-dao/pulls?state=open&base=master&head=arisu-archive%3Afeat%2Fgenerate-dao-1.76.490871&per_page=100":
					return `[]`, "", nil
				case ep == "repos/arisu-archive/plana-dao/releases/latest":
					latestCalls++
					if latestCalls == 1 {
						return `{"tag_name":"v1.1.0"}`, "", nil
					}
					return `{"tag_name":"v1.2.0"}`, "", nil
				case ep == "repos/arisu-archive/plana-dao/pulls?state=closed&base=master&head=arisu-archive%3Afeat%2Fgenerate-dao-1.76.490871&per_page=100":
					return fmt.Sprintf(`[{"number":8,"state":"closed","merged_at":"2026-12-29T17:06:51Z","merge_commit_sha":%q,"head":{"ref":%q,"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","repo":{"full_name":%q}},"base":{"ref":"master","repo":{"full_name":%q}}}]`, merge8, branch, fx.repo, fx.repo), "", nil
				case ep == "repos/arisu-archive/plana-dao/compare/v1.1.0..."+merge8:
					return `{"status":"ahead"}`, "", nil
				case ep == "repos/arisu-archive/plana-dao/compare/v1.2.0..."+merge8:
					return `{"status":"behind"}`, "", nil
				case ep == fmt.Sprintf("repos/arisu-archive/plana-dao/actions/workflows/%d/runs?event=push&branch=master&head_sha=%s&per_page=100", rpID, merge8):
					return fmt.Sprintf(`{"workflow_runs":[{"id":8612,"workflow_id":%d,"event":"push","status":"completed","conclusion":"success","run_number":1,"run_attempt":1,"head_branch":"master","head_sha":%q,"head_repository":{"full_name":%q}}]}`, rpID, merge8, fx.repo), "", nil
				case ep == "repos/arisu-archive/plana-dao/actions/runs/8612":
					return `{"id":8612,"status":"completed","conclusion":"success"}`, "", nil
				case ep == "repos/arisu-archive/plana-dao/pulls?state=open&base=master&per_page=100":
					return `[]`, "", nil
				default:
					return "", fmt.Sprintf("unexpected gh call (must not watch unrelated later master push): %v", args), errors.New("exit 1")
				}
			},
		}

		tag, err := RunDAO(gh, "1.76.490871", "v0.22.0", branch)
		if err != nil {
			t.Fatalf("RunDAO failed: %v", err)
		}
		if tag != "v1.2.0" {
			t.Fatalf("got tag %q, want v1.2.0", tag)
		}
	})

	t.Run("already released update reuses latest tag without merging unrelated pending release PR (go-plana #51 in v2.0.0)", func(t *testing.T) {
		const (
			masterSHA = "d9aff19e1397604d8740b3c59724cad99ec8e003"
			pr51Merge = "fdefb1912147a7b12073eea5a9668cd13972cf19"
			branch    = "chore/bump-deps-v0.21.0-v1.11.0-v2.8.0"
		)
		fx := makeAllRepoFixtures(true)[8] // go-plana
		router := makeWorkflowAPIRouter(fx, masterSHA)
		dispatchID := fx.dispatches[0].wantID
		merges := 0

		gh := &GHClient{
			Repo: fx.repo,
			runGH: func(args ...string) (string, string, error) {
				ep := apiEndpointFromArgs(args)
				if body, ok := router(ep); ok {
					return body, "", nil
				}
				switch {
				case ep == "repos/arisu-archive/go-plana/commits/master":
					return fmt.Sprintf(`{"sha":%q}`, masterSHA), "", nil
				case ep == fmt.Sprintf("repos/arisu-archive/go-plana/actions/workflows/%d/dispatches", dispatchID):
					p := fieldParams(args)
					if p["inputs[flatbuffers_version]"] != "v0.21.0" || p["inputs[protos_version]"] != "v1.11.0" || p["inputs[encoder_version]"] != "v2.8.0" {
						return "", fmt.Sprintf("bad go-client dispatch params: %v", p), errors.New("exit 1")
					}
					return `{"workflow_run_id":8701}`, "", nil
				case ep == "repos/arisu-archive/go-plana/actions/runs/8701":
					return `{"id":8701,"status":"completed","conclusion":"success"}`, "", nil
				case ep == "repos/arisu-archive/go-plana/pulls?state=open&base=master&head=arisu-archive%3Achore%2Fbump-deps-v0.21.0-v1.11.0-v2.8.0&per_page=100":
					return `[]`, "", nil
				case ep == "repos/arisu-archive/go-plana/releases/latest":
					return `{"tag_name":"v2.0.0"}`, "", nil
				case ep == "repos/arisu-archive/go-plana/pulls?state=closed&base=master&head=arisu-archive%3Achore%2Fbump-deps-v0.21.0-v1.11.0-v2.8.0&per_page=100":
					return fmt.Sprintf(`[{"number":51,"state":"closed","merged_at":"2026-12-25T06:14:19Z","merge_commit_sha":%q,"head":{"ref":%q,"sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","repo":{"full_name":%q}},"base":{"ref":"master","repo":{"full_name":%q}}}]`, pr51Merge, branch, fx.repo, fx.repo), "", nil
				case ep == "repos/arisu-archive/go-plana/compare/v2.0.0..."+pr51Merge:
					return `{"status":"behind","ahead_by":0,"behind_by":5}`, "", nil
				case strings.HasSuffix(ep, "/merge"):
					merges++
					return "", "must not merge unrelated PR #57", errors.New("exit 1")
				default:
					return "", fmt.Sprintf("unexpected gh call: %v", args), errors.New("exit 1")
				}
			},
		}

		tag, err := RunGoClient(gh, "v0.21.0", "v1.11.0", "v2.8.0")
		if err != nil {
			t.Fatalf("RunGoClient failed: %v", err)
		}
		if tag != "v2.0.0" {
			t.Fatalf("got tag %q, want v2.0.0", tag)
		}
		if merges != 0 {
			t.Fatalf("expected 0 merges, got %d", merges)
		}
	})

	t.Run("no changes and no prior merged PR reuses latest release without touching unrelated release PR", func(t *testing.T) {
		fc := &fakeClient{
			catalog:   catalogForFixture(t, "arona-protos", true),
			latestTag: "v1.11.0",
			releasePR: &PR{Number: 99, HeadSHA: strings.Repeat("9", 40), HeadRef: "release-please--branches--master", BaseRef: "master"},
		}
		tag, err := RunProtos(fc, "1.99.0", "v0.15.0", "chore/generate-protos-1.99.0")
		if err != nil {
			t.Fatalf("RunProtos failed: %v", err)
		}
		if tag != "v1.11.0" {
			t.Fatalf("got tag %q, want v1.11.0", tag)
		}
		want := map[string]string{"version": "1.99.0", "flatbuffers_version": "v0.15.0"}
		if len(fc.dispatchCalls) != 1 || !maps.Equal(fc.dispatchCalls[0].inputs, want) || len(fc.mergedPRNums) != 0 {
			t.Fatalf("dispatches=%v merges=%v, want 1 dispatch with %v and 0 merges", fc.dispatchCalls, fc.mergedPRNums, want)
		}
	})
}

func TestStageCLIWiringAndValidation(t *testing.T) {
	noSleep(t)

	t.Run("usage and missing env checks reject before calling gh", func(t *testing.T) {
		if err := run(nil); err == nil || !strings.Contains(err.Error(), "<flatbuffers|protos|dao|encoder|go-client|assets-dumper|data>") {
			t.Fatalf("unexpected usage error: %v", err)
		}
		t.Setenv("TARGET_REPO", "plana-dao")
		t.Setenv("VER", "1.76.490871")
		t.Setenv("FB_TAG", "")
		t.Setenv("BRANCH", "feat/generate-dao-1.76.490871")
		if err := run([]string{"dao"}); err == nil || !strings.Contains(err.Error(), "missing required env FB_TAG") {
			t.Fatalf("expected missing FB_TAG error, got %v", err)
		}
	})

	t.Run("encoder passes go_package, version, and protos_version", func(t *testing.T) {
		fc := &fakeClient{
			catalog:   catalogForFixture(t, "protocol-encoder-go", true),
			latestTag: "v2.8.1",
		}
		tag, err := RunEncoder(fc, "plana", "1.76.490871", "v1.12.0")
		if err != nil {
			t.Fatalf("RunEncoder failed: %v", err)
		}
		if tag != "v2.8.1" {
			t.Fatalf("got tag %q, want v2.8.1", tag)
		}
		want := map[string]string{"go_package": "plana", "version": "1.76.490871", "protos_version": "v1.12.0"}
		if len(fc.dispatchCalls) != 1 || !maps.Equal(fc.dispatchCalls[0].inputs, want) {
			t.Fatalf("dispatch calls = %+v, want inputs %v", fc.dispatchCalls, want)
		}
	})
}

func TestDataStageAndResume(t *testing.T) {
	noSleep(t)
	const (
		ver      = "1.76.490871"
		resVer   = "1.76.490871-r123"
		sameTree = "1111111111111111111111111111111111111111"
		diffTree = "2222222222222222222222222222222222222222"
		adSHA    = "2e7fe786d0afc162baa3d3b28c7b6c68f07fe906"
	)

	t.Run("japan (via ResumeData on older version) and global dispatch exact inputs, download dispatched run artifact, and merge assets before version", func(t *testing.T) {
		for _, tc := range []struct {
			client string
			region string
			runID  int64
			resume bool
		}{
			{"plana", "japan", 4242, true},
			{"arona", "global", 4243, false},
		} {
			t.Run(tc.region, func(t *testing.T) {
				cat := catalogForFixture(t, "bluearchive-data", true)
				wantInputs := map[string]string{
					"expected_client_version": ver,
					"assets_dumper_version":   adSHA,
				}
				wantDataWF, err := cat.ResolveDispatch(DispatchRequest{
					Stage:  "data-" + tc.region,
					Inputs: wantInputs,
					Server: tc.region,
				})
				if err != nil {
					t.Fatal(err)
				}
				fc := &fakeClient{
					catalog: cat,
					files: map[string]string{
						"master:key-tools/" + tc.client + ".txt": "v2.0.0\n",
						"master:" + tc.region + ".txt":           "1.75.479435-r10\n",
					},
					artifactVer: resVer,
					prs: map[string]*PR{
						"chore/bump-" + tc.region + "-assets-" + resVer + "->" + tc.region: {Number: 101, HeadSHA: strings.Repeat("1", 40)},
						"chore/bump-" + tc.region + "-version-" + resVer + "->master":      {Number: 102, HeadSHA: strings.Repeat("2", 40)},
					},
					onDispatch: func(int64, string, map[string]string) (int64, error) {
						return tc.runID, nil
					},
				}

				if tc.resume {
					err = ResumeData(fc, tc.client, tc.region, ver, "v2.0.0", adSHA, t.TempDir())
				} else {
					err = RunData(fc, tc.client, tc.region, ver, "v2.0.0", adSHA, t.TempDir())
				}
				if err != nil {
					t.Fatalf("data stage(%s) failed: %v", tc.region, err)
				}
				if len(fc.dispatchCalls) != 1 || fc.dispatchCalls[0].workflowID != wantDataWF.ID || !maps.Equal(fc.dispatchCalls[0].inputs, wantInputs) {
					t.Fatalf("dispatchCalls = %+v, want workflow %d with %v", fc.dispatchCalls, wantDataWF.ID, wantInputs)
				}
				wantDL := []downloadCall{{runID: tc.runID, name: "release-chain-result"}}
				if !slices.Equal(fc.downloadCalls, wantDL) {
					t.Fatalf("downloadCalls = %+v, want %+v", fc.downloadCalls, wantDL)
				}
				if !slices.Equal(fc.mergedPRNums, []int{101, 102}) {
					t.Fatalf("merged PR order = %v, want [101 102] (assets before version)", fc.mergedPRNums)
				}
			})
		}
	})

	t.Run("missing assets PR requires region branch tree to match release tree before merging version PR", func(t *testing.T) {
		fcOK := &fakeClient{
			catalog:      catalogForFixture(t, "bluearchive-data", true),
			files:        map[string]string{"master:key-tools/arona.txt": "v2.0.0\n"},
			artifactVer:  resVer,
			releaseTrees: map[string]string{"global-" + resVer: sameTree},
			branchTrees:  map[string]string{"global": sameTree},
			prs: map[string]*PR{
				"chore/bump-global-version-" + resVer + "->master": {Number: 55, HeadSHA: strings.Repeat("5", 40)},
			},
		}
		if err := RunData(fcOK, "arona", "global", ver, "v2.0.0", adSHA, t.TempDir()); err != nil {
			t.Fatalf("matching tree failed: %v", err)
		}
		if !slices.Equal(fcOK.mergedPRNums, []int{55}) {
			t.Fatalf("merged = %v, want [55]", fcOK.mergedPRNums)
		}

		fcBad := &fakeClient{
			catalog:      catalogForFixture(t, "bluearchive-data", true),
			files:        map[string]string{"master:key-tools/arona.txt": "v2.0.0\n"},
			artifactVer:  resVer,
			releaseTrees: map[string]string{"global-" + resVer: sameTree},
			branchTrees:  map[string]string{"global": diffTree},
			prs: map[string]*PR{
				"chore/bump-global-version-" + resVer + "->master": {Number: 55, HeadSHA: strings.Repeat("5", 40)},
			},
		}
		err := RunData(fcBad, "arona", "global", ver, "v2.0.0", adSHA, t.TempDir())
		if err == nil || !strings.Contains(err.Error(), "does not match release") {
			t.Fatalf("expected tree mismatch error, got %v", err)
		}
		if len(fcBad.mergedPRNums) != 0 {
			t.Fatalf("must not merge version PR on tree mismatch, merged=%v", fcBad.mergedPRNums)
		}
	})

	t.Run("wrong version prefix or download failure aborts without merging", func(t *testing.T) {
		fcPrefix := &fakeClient{
			catalog:     catalogForFixture(t, "bluearchive-data", true),
			files:       map[string]string{"master:key-tools/arona.txt": "v2.0.0\n"},
			artifactVer: "1.99.0-r1",
		}
		if err := RunData(fcPrefix, "arona", "global", ver, "v2.0.0", adSHA, t.TempDir()); err == nil || !strings.Contains(err.Error(), "invalid resource version") {
			t.Fatalf("expected invalid resource version error, got %v", err)
		}

		fcDL := &fakeClient{
			catalog:     catalogForFixture(t, "bluearchive-data", true),
			files:       map[string]string{"master:key-tools/arona.txt": "v2.0.0\n"},
			downloadErr: errors.New("artifact download failed"),
			prs: map[string]*PR{
				"chore/bump-global-version-" + resVer + "->master": {Number: 57, HeadSHA: strings.Repeat("7", 40)},
			},
		}
		if err := RunData(fcDL, "arona", "global", ver, "v2.0.0", adSHA, t.TempDir()); err == nil || !strings.Contains(err.Error(), "artifact download failed") {
			t.Fatalf("expected download error, got %v", err)
		}
		if len(fcDL.mergedPRNums) != 0 {
			t.Fatalf("must not merge after failed download, merged=%v", fcDL.mergedPRNums)
		}
	})

	t.Run("japan resume skips asset extraction when already published while still updating key-tool", func(t *testing.T) {
		cat := catalogForFixture(t, "bluearchive-data", true)
		wantKTInputs := map[string]string{"key_tool": "plana", "version": "v2.0.0"}
		ktWF, err := cat.ResolveDispatch(DispatchRequest{
			Stage:  "data-key-tool",
			Inputs: wantKTInputs,
		})
		if err != nil {
			t.Fatal(err)
		}
		fc := &fakeClient{
			catalog: cat,
			files: map[string]string{
				"master:japan.txt":           ver + "-r100\n",
				"master:key-tools/plana.txt": "v1.5.7\n",
			},
			prs: map[string]*PR{},
		}
		fc.onDispatch = func(wfID int64, _ string, _ map[string]string) (int64, error) {
			if wfID == ktWF.ID {
				fc.prs["chore/bump-plana-key-tool-v2.0.0->master"] = &PR{Number: 201, HeadSHA: strings.Repeat("4", 40)}
			}
			return 3001, nil
		}

		if err := ResumeData(fc, "plana", "japan", ver, "v2.0.0", adSHA, t.TempDir()); err != nil {
			t.Fatalf("ResumeData failed: %v", err)
		}
		if len(fc.dispatchCalls) != 1 || fc.dispatchCalls[0].workflowID != ktWF.ID || !maps.Equal(fc.dispatchCalls[0].inputs, wantKTInputs) {
			t.Fatalf("expected only key-tool dispatch (%d, %v), got %+v", ktWF.ID, wantKTInputs, fc.dispatchCalls)
		}
		if !slices.Equal(fc.mergedPRNums, []int{201}) {
			t.Fatalf("expected only key-tool PR #201 merged, got %v", fc.mergedPRNums)
		}
	})

	t.Run("japan resume skips both extraction and key-tool when both are up to date", func(t *testing.T) {
		fc := &fakeClient{
			catalog: catalogForFixture(t, "bluearchive-data", true),
			files: map[string]string{
				"master:japan.txt":           ver + "-r100\n",
				"master:key-tools/plana.txt": "v2.0.0\n",
			},
		}
		if err := ResumeData(fc, "plana", "japan", ver, "v2.0.0", adSHA, t.TempDir()); err != nil {
			t.Fatalf("ResumeData failed: %v", err)
		}
		if len(fc.dispatchCalls) != 0 || len(fc.mergedPRNums) != 0 {
			t.Fatalf("expected 0 dispatches and 0 merges, got dispatches=%+v merges=%v", fc.dispatchCalls, fc.mergedPRNums)
		}
	})
}
