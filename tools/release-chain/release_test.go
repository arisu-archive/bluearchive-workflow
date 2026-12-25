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
	workflow string
	inputs   map[string]string
}

type fakeClient struct {
	files        map[string]string // "ref:path" -> content
	fileErr      map[string]error  // "ref:path" -> error
	goModReqs    map[string]map[string]string
	latestTag    string
	prs          map[string]*PR // "branch->base" -> PR
	prErr        map[string]error
	releasePR    *PR
	releaseTrees map[string]string
	branchTrees  map[string]string
	headSHA      string
	artifactVer  string
	downloadErr  error

	dispatches    []string
	dispatchCalls []dispatchCall
	prLookups     []string
	mergedPRs     []int
	mergeChecks   [][]string
	watchedPush   []string
	goModReads    int
	onDispatch    func(wf string) (int64, error)
	onMerge       func(pr *PR, req []string) (string, error)
	onVerifyTag   func(mergeSHA string) (string, error)
}

func (f *fakeClient) RawFile(ref, path string) (string, bool, error) {
	key := ref + ":" + path
	if err := f.fileErr[key]; err != nil {
		return "", false, err
	}
	v, ok := f.files[key]
	return v, ok, nil
}

func (f *fakeClient) GoModRequires(ref, path string) (map[string]string, bool, error) {
	f.goModReads++
	key := ref + ":" + path
	if err := f.fileErr[key]; err != nil {
		return nil, false, err
	}
	reqs, ok := f.goModReqs[key]
	return reqs, ok, nil
}

func (f *fakeClient) Dispatch(workflow string, inputs map[string]string) (int64, error) {
	f.dispatches = append(f.dispatches, workflow)
	f.dispatchCalls = append(f.dispatchCalls, dispatchCall{
		workflow: workflow,
		inputs:   maps.Clone(inputs),
	})
	if f.onDispatch != nil {
		return f.onDispatch(workflow)
	}
	return 1001, nil
}

func (f *fakeClient) WaitPushWorkflow(wf, sha string, required bool) error {
	f.watchedPush = append(f.watchedPush, fmt.Sprintf("%s@%s:%v", wf, sha, required))
	return nil
}

func (f *fakeClient) FindPR(branch, base string) (*PR, error) {
	key := branch + "->" + base
	f.prLookups = append(f.prLookups, key)
	if err := f.prErr[key]; err != nil {
		return nil, err
	}
	return f.prs[key], nil
}

func (f *fakeClient) FindReleasePR() (*PR, error) { return f.releasePR, nil }

func (f *fakeClient) MergePR(pr *PR, req []string) (string, error) {
	f.mergedPRs = append(f.mergedPRs, pr.Number)
	f.mergeChecks = append(f.mergeChecks, slices.Clone(req))
	if f.onMerge != nil {
		return f.onMerge(pr, req)
	}
	return strings.Repeat("a", 40), nil
}

func (f *fakeClient) LatestReleaseTag() (string, bool, error) {
	return f.latestTag, f.latestTag != "", nil
}

func (f *fakeClient) VerifyReleaseForMerge(mergeSHA string) (string, error) {
	if f.onVerifyTag != nil {
		return f.onVerifyTag(mergeSHA)
	}
	return "v1.2.0", nil
}

func (f *fakeClient) DownloadArtifact(_ int64, _ string, destDir string) error {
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
	if f.headSHA != "" {
		return f.headSHA, nil
	}
	return strings.Repeat("b", 40), nil
}

func noSleep(t *testing.T) {
	t.Helper()
	orig := sleep
	sleep = func(time.Duration) {}
	t.Cleanup(func() { sleep = orig })
}

func TestReuseMatchingLatestReleaseWithoutWrites(t *testing.T) {
	noSleep(t)
	fc := &fakeClient{
		latestTag: "v1.6.2",
		goModReqs: map[string]map[string]string{
			"v1.6.2:go.mod": {
				"github.com/arisu-archive/arona-flatbuffers":      "v0.14.0",
				"github.com/arisu-archive/arona-protos":           "v1.11.0",
				"github.com/arisu-archive/protocol-encoder-go/v2": "v2.7.0",
			},
		},
		// An unrelated pending release PR must NOT be touched when latest already matches.
		releasePR: &PR{Number: 99, HeadSHA: strings.Repeat("9", 40)},
	}

	tag, err := RunGoClient(fc, "arona", "v0.14.0", "v1.11.0", "v2.7.0")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if tag != "v1.6.2" {
		t.Fatalf("got tag %q, want v1.6.2", tag)
	}
	if len(fc.dispatches) != 0 || len(fc.mergedPRs) != 0 {
		t.Fatalf("expected zero writes, got dispatches=%v merges=%v", fc.dispatches, fc.mergedPRs)
	}
	if fc.goModReads != 1 {
		t.Fatalf("expected single go.mod read for go-client, got %d", fc.goModReads)
	}
}

func TestReadErrorOnLatestReleaseAbortsWithoutWrites(t *testing.T) {
	noSleep(t)
	fc := &fakeClient{
		latestTag: "v0.14.0",
		fileErr:   map[string]error{"v0.14.0:version.txt": errors.New("HTTP 503 Service Unavailable")},
		releasePR: &PR{Number: 42, HeadSHA: strings.Repeat("4", 40)},
	}

	_, err := RunFlatbuffers(fc, "1.87.419352", "chore/generate-schema-1.87.419352")
	if err == nil || !strings.Contains(err.Error(), "HTTP 503") {
		t.Fatalf("expected HTTP 503 error, got %v", err)
	}
	if len(fc.dispatches) != 0 || len(fc.mergedPRs) != 0 {
		t.Fatalf("must not write on read error, got dispatches=%v merges=%v", fc.dispatches, fc.mergedPRs)
	}
}

func TestWaitChecksCancelledFailsAndIgnoresNonRequired(t *testing.T) {
	noSleep(t)
	page1 := `{"check_runs":[
		{"id":10,"name":"verify","status":"completed","conclusion":"failure"},
		{"id":11,"name":"verify","status":"completed","conclusion":"success"},
		{"id":12,"name":"codecov/patch","status":"completed","conclusion":"failure"}
	]}`
	page2 := `{"check_runs":[
		{"id":13,"name":"test (3.10)","status":"completed","conclusion":"cancelled"},
		{"id":14,"name":"test (3.14)","status":"in_progress","conclusion":""}
	]}`

	gh := &GHClient{
		Repo: "arisu-archive/arona-flatbuffers",
		runGH: func(args ...string) (string, string, error) {
			return page1 + "\n" + page2, "", nil
		},
	}

	// Non-required codecov/patch failure is ignored; latest verify (id=11) passed.
	if err := gh.WaitChecks(strings.Repeat("1", 40), []string{"verify"}); err != nil {
		t.Fatalf("expected verify to pass, got %v", err)
	}
	// Cancelled required check fails immediately even while another check is still in_progress.
	err := gh.WaitChecks(strings.Repeat("1", 40), []string{"verify", "test (3.10)", "test (3.14)"})
	if err == nil || !strings.Contains(err.Error(), "cancelled") {
		t.Fatalf("expected cancelled check error, got %v", err)
	}
}

func TestOrphanBranchStopsStage(t *testing.T) {
	noSleep(t)
	fc := &fakeClient{
		latestTag: "v0.13.0",
		files: map[string]string{
			"v0.13.0:version.txt": "1.86.0",
			"master:version.txt":  "1.86.0",
		},
		prErr: map[string]error{
			"chore/generate-schema-1.87.0->master": errors.New("orphan branch chore/generate-schema-1.87.0 exists without an open PR"),
		},
	}

	_, err := RunFlatbuffers(fc, "1.87.0", "chore/generate-schema-1.87.0")
	if err == nil || !strings.Contains(err.Error(), "orphan branch") {
		t.Fatalf("expected orphan branch error, got %v", err)
	}
	if len(fc.mergedPRs) != 0 {
		t.Fatalf("expected no merges after orphan branch error, got %v", fc.mergedPRs)
	}
}

func TestRunDataTreeCheckAndValidation(t *testing.T) {
	noSleep(t)
	const (
		ver      = "1.87.419352"
		resVer   = "1.87.419352-r123"
		sameTree = "1111111111111111111111111111111111111111"
		diffTree = "2222222222222222222222222222222222222222"
	)

	t.Run("assets already merged with matching tree merges version PR", func(t *testing.T) {
		fc := &fakeClient{
			files: map[string]string{
				"master:key-tools/arona.txt": "v1.6.2\n",
				"master:global.txt":          "1.86.0-r100\n",
			},
			artifactVer:  resVer,
			releaseTrees: map[string]string{"global-" + resVer: sameTree},
			branchTrees:  map[string]string{"global": sameTree},
			prs: map[string]*PR{
				"chore/bump-global-version-" + resVer + "->master": {Number: 55, HeadSHA: strings.Repeat("5", 40)},
			},
		}
		fc.onMerge = func(pr *PR, req []string) (string, error) {
			if len(req) != 0 {
				t.Errorf("data PR #%d should not require CI checks, got %v", pr.Number, req)
			}
			if pr.Number == 55 {
				fc.files["master:global.txt"] = resVer + "\n"
			}
			return strings.Repeat("c", 40), nil
		}

		if err := RunData(fc, "arona", "global", ver, "v1.6.2", strings.Repeat("d", 40), t.TempDir()); err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if len(fc.mergedPRs) != 1 || fc.mergedPRs[0] != 55 {
			t.Fatalf("expected version PR #55 merged, got %v", fc.mergedPRs)
		}
	})

	t.Run("mismatched tree aborts before merging version PR", func(t *testing.T) {
		fc := &fakeClient{
			files: map[string]string{
				"master:key-tools/arona.txt": "v1.6.2\n",
				"master:global.txt":          "1.86.0-r100\n",
			},
			artifactVer:  resVer,
			releaseTrees: map[string]string{"global-" + resVer: sameTree},
			branchTrees:  map[string]string{"global": diffTree},
			prs: map[string]*PR{
				"chore/bump-global-version-" + resVer + "->master": {Number: 55, HeadSHA: strings.Repeat("5", 40)},
			},
		}

		err := RunData(fc, "arona", "global", ver, "v1.6.2", strings.Repeat("d", 40), t.TempDir())
		if err == nil || !strings.Contains(err.Error(), "does not match release") {
			t.Fatalf("expected tree mismatch error, got %v", err)
		}
		if len(fc.mergedPRs) != 0 {
			t.Fatalf("must not merge version PR on tree mismatch, merged=%v", fc.mergedPRs)
		}
	})

	t.Run("wrong patch prefix fails before PR lookup", func(t *testing.T) {
		fc := &fakeClient{
			files:       map[string]string{"master:key-tools/arona.txt": "v1.6.2\n"},
			artifactVer: "1.86.0-r999",
		}
		err := RunData(fc, "arona", "global", ver, "v1.6.2", strings.Repeat("d", 40), t.TempDir())
		if err == nil || !strings.Contains(err.Error(), "invalid resource version") {
			t.Fatalf("expected invalid resource version error, got %v", err)
		}
	})

	t.Run("merged version PR with stale patch for same APK fails final readback", func(t *testing.T) {
		fc := &fakeClient{
			files: map[string]string{
				"master:key-tools/arona.txt": "v1.6.2\n",
				"master:global.txt":          ver + "-r100\n",
			},
			artifactVer:  resVer,
			releaseTrees: map[string]string{"global-" + resVer: sameTree},
			branchTrees:  map[string]string{"global": sameTree},
			prs: map[string]*PR{
				"chore/bump-global-version-" + resVer + "->master": {Number: 56, HeadSHA: strings.Repeat("6", 40)},
			},
		}

		err := RunData(fc, "arona", "global", ver, "v1.6.2", strings.Repeat("d", 40), t.TempDir())
		if err == nil || !strings.Contains(err.Error(), "master:global.txt") {
			t.Fatalf("expected master:global.txt mismatch error, got %v", err)
		}
		if len(fc.mergedPRs) != 1 || fc.mergedPRs[0] != 56 {
			t.Fatalf("expected version PR #56 merged before readback check, got %v", fc.mergedPRs)
		}
	})

	t.Run("failed download preserves existing tempDir/res files and ignores stale version.txt", func(t *testing.T) {
		tmp := t.TempDir()
		existingDir := filepath.Join(tmp, "res")
		if err := os.MkdirAll(existingDir, 0o755); err != nil {
			t.Fatal(err)
		}
		unrelated := filepath.Join(existingDir, "unrelated.txt")
		staleVer := filepath.Join(existingDir, "version.txt")
		if err := os.WriteFile(unrelated, []byte("keep-me"), 0o600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(staleVer, []byte(resVer+"\n"), 0o600); err != nil {
			t.Fatal(err)
		}

		fc := &fakeClient{
			files:       map[string]string{"master:key-tools/arona.txt": "v1.6.2\n"},
			downloadErr: errors.New("artifact download failed"),
			prs: map[string]*PR{
				"chore/bump-global-version-" + resVer + "->master": {Number: 57, HeadSHA: strings.Repeat("7", 40)},
			},
		}

		err := RunData(fc, "arona", "global", ver, "v1.6.2", strings.Repeat("d", 40), tmp)
		if err == nil || !strings.Contains(err.Error(), "artifact download failed") {
			t.Fatalf("expected download error, got %v", err)
		}
		if got, err := os.ReadFile(unrelated); err != nil || string(got) != "keep-me" {
			t.Fatalf("pre-existing unrelated.txt was modified or removed: content=%q err=%v", got, err)
		}
		if got, err := os.ReadFile(staleVer); err != nil || trimLine(string(got)) != resVer {
			t.Fatalf("pre-existing version.txt was modified or removed: content=%q err=%v", got, err)
		}
		if len(fc.mergedPRs) != 0 {
			t.Fatalf("must not proceed using stale version.txt, merged=%v", fc.mergedPRs)
		}
	})
}

func TestRunBumpAndReleaseHappyPath(t *testing.T) {
	noSleep(t)
	bumpMergeSHA := strings.Repeat("a", 40)
	relMergeSHA := strings.Repeat("b", 40)

	fc := &fakeClient{
		latestTag: "v1.10.0",
		files: map[string]string{
			"v1.10.0:version.txt": "1.86.0",
			"master:version.txt":  "1.86.0",
		},
		prs: map[string]*PR{},
	}
	fc.onDispatch = func(wf string) (int64, error) {
		fc.prs["chore/generate-protos-1.87.0->master"] = &PR{Number: 10, HeadSHA: strings.Repeat("1", 40)}
		return 2001, nil
	}
	fc.onMerge = func(pr *PR, _ []string) (string, error) {
		switch pr.Number {
		case 10:
			fc.files["master:version.txt"] = "1.87.0"
			fc.goModReqs = map[string]map[string]string{
				"master:go.mod": {"github.com/arisu-archive/arona-flatbuffers": "v0.14.0"},
			}
			fc.releasePR = &PR{Number: 11, HeadSHA: strings.Repeat("2", 40)}
			return bumpMergeSHA, nil
		case 11:
			return relMergeSHA, nil
		default:
			return "", fmt.Errorf("unexpected PR #%d", pr.Number)
		}
	}
	fc.onVerifyTag = func(mergeSHA string) (string, error) {
		if mergeSHA != relMergeSHA {
			return "", fmt.Errorf("verified wrong sha %s", mergeSHA)
		}
		fc.files["v1.11.0:version.txt"] = "1.87.0"
		fc.goModReqs["v1.11.0:go.mod"] = map[string]string{
			"github.com/arisu-archive/arona-flatbuffers": "v0.14.0",
		}
		return "v1.11.0", nil
	}

	tag, err := RunProtos(fc, "arona", "1.87.0", "v0.14.0", "chore/generate-protos-1.87.0")
	if err != nil {
		t.Fatalf("unexpected error: %v", err)
	}
	if tag != "v1.11.0" {
		t.Fatalf("got tag %q, want v1.11.0", tag)
	}
	if len(fc.mergedPRs) != 2 || fc.mergedPRs[0] != 10 || fc.mergedPRs[1] != 11 {
		t.Fatalf("expected merges [10 11], got %v", fc.mergedPRs)
	}
	wantPush := []string{
		"release-please.yml@" + bumpMergeSHA + ":true",
		"release-please.yml@" + relMergeSHA + ":true",
	}
	if !slices.Equal(fc.watchedPush, wantPush) {
		t.Fatalf("watchedPush=%v, want %v", fc.watchedPush, wantPush)
	}
}

func TestRunBumpAndReleaseRejectsMismatchedReleasedTag(t *testing.T) {
	noSleep(t)
	relMergeSHA := strings.Repeat("c", 40)
	fc := &fakeClient{
		latestTag: "v1.10.0",
		files: map[string]string{
			"v1.10.0:version.txt": "1.86.0",
			"master:version.txt":  "1.87.0",
			"v1.11.0:version.txt": "1.87.0",
		},
		goModReqs: map[string]map[string]string{
			"master:go.mod":  {"github.com/arisu-archive/arona-flatbuffers": "v0.14.0"},
			"v1.11.0:go.mod": {"github.com/arisu-archive/arona-flatbuffers": "v0.13.0"},
		},
		releasePR: &PR{Number: 12, HeadSHA: strings.Repeat("2", 40)},
		onMerge:   func(*PR, []string) (string, error) { return relMergeSHA, nil },
		onVerifyTag: func(string) (string, error) {
			return "v1.11.0", nil
		},
	}

	_, err := RunProtos(fc, "arona", "1.87.0", "v0.14.0", "chore/generate-protos-1.87.0")
	if err == nil || !strings.Contains(err.Error(), "does not satisfy target check") {
		t.Fatalf("expected released tag content mismatch error, got %v", err)
	}
}

func TestParseGoModRequires(t *testing.T) {
	sample := "module github.com/arisu-archive/go-arona\r\n\r\n" +
		"go 1.25.0\r\n\r\n" +
		"require github.com/arisu-archive/arona-flatbuffers v0.14.0\r\n\r\n" +
		"require (\r\n" +
		"\tgithub.com/arisu-archive/arona-protos v1.11.0\r\n" +
		"\tgithub.com/arisu-archive/protocol-encoder-go/v2 v2.7.0 // indirect\r\n" +
		")\r\n"

	reqs, err := ParseGoModRequires(sample)
	if err != nil {
		t.Fatalf("ParseGoModRequires failed: %v", err)
	}
	want := map[string]string{
		"github.com/arisu-archive/arona-flatbuffers":      "v0.14.0",
		"github.com/arisu-archive/arona-protos":           "v1.11.0",
		"github.com/arisu-archive/protocol-encoder-go/v2": "v2.7.0",
	}
	for mod, ver := range want {
		if reqs[mod] != ver {
			t.Errorf("module %s: got %q, want %q", mod, reqs[mod], ver)
		}
	}
}

func TestGHClientFindPROrphanAndMissing(t *testing.T) {
	noSleep(t)
	newGH := func(branchErr error, branchStderr string) *GHClient {
		return &GHClient{
			Repo: "arisu-archive/test",
			runGH: func(args ...string) (string, string, error) {
				if args[0] == "pr" {
					return "[]", "", nil
				}
				return "", branchStderr, branchErr
			},
		}
	}

	if _, err := newGH(nil, "").FindPR("chore/orphan", "master"); err == nil || !strings.Contains(err.Error(), "orphan branch") {
		t.Fatalf("expected orphan branch error, got %v", err)
	}
	pr, err := newGH(errors.New("exit 1"), "gh: Not Found (HTTP 404)").FindPR("chore/absent", "master")
	if err != nil || pr != nil {
		t.Fatalf("expected (nil, nil) on 404 branch, got (%v, %v)", pr, err)
	}
}

func TestGHClientVerifyReleasePeelsAnnotatedTagWithRetry(t *testing.T) {
	noSleep(t)
	mergeSHA := strings.Repeat("e", 40)
	tagObjSHA := strings.Repeat("f", 40)
	tagAttempts := 0

	gh := &GHClient{
		Repo: "arisu-archive/test",
		runGH: func(args ...string) (string, string, error) {
			ep := args[1]
			switch {
			case strings.Contains(ep, "contents/.release-please-manifest.json"):
				return `{"." : "1.2.3"}`, "", nil
			case strings.Contains(ep, "releases/tags/v1.2.3"):
				return `{"tag_name":"v1.2.3"}`, "", nil
			case strings.Contains(ep, "git/ref/tags/v1.2.3"):
				return fmt.Sprintf(`{"object":{"type":"tag","sha":%q}}`, tagObjSHA), "", nil
			case strings.Contains(ep, "git/tags/"+tagObjSHA):
				tagAttempts++
				if tagAttempts == 1 {
					return "", "gh: Not Found (HTTP 404)", errors.New("exit 1")
				}
				return fmt.Sprintf(`{"object":{"sha":%q}}`, mergeSHA), "", nil
			default:
				return "", "", fmt.Errorf("unexpected endpoint %s", ep)
			}
		},
	}

	tag, err := gh.VerifyReleaseForMerge(mergeSHA)
	if err != nil || tag != "v1.2.3" || tagAttempts != 2 {
		t.Fatalf("got (%q, %v) attempts=%d, want (v1.2.3, nil) attempts=2", tag, err, tagAttempts)
	}
}

func TestRunDAOBothClientsHappyPath(t *testing.T) {
	noSleep(t)
	cases := []struct {
		name       string
		client     string
		oldVer     string
		newVer     string
		oldFB      string
		newFB      string
		branch     string
		oldRelease string
		newRelease string
	}{
		{
			name:       "plana JP",
			client:     "plana",
			oldVer:     "1.74.470000",
			newVer:     "1.75.479435",
			oldFB:      "v0.19.0",
			newFB:      "v0.20.0",
			branch:     "feat/generate-dao-1.75.479435",
			oldRelease: "v1.1.0",
			newRelease: "v1.2.3",
		},
		{
			name:       "arona Global",
			client:     "arona",
			oldVer:     "1.95.480000",
			newVer:     "1.96.484093",
			oldFB:      "v0.14.0",
			newFB:      "v0.15.0",
			branch:     "chore/generate-dao-1.96.484093",
			oldRelease: "v2.2.0",
			newRelease: "v2.3.4",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fbMod := "github.com/arisu-archive/" + tc.client + "-flatbuffers"
			bumpMergeSHA := strings.Repeat("a", 40)
			relMergeSHA := strings.Repeat("b", 40)

			fc := &fakeClient{
				latestTag: tc.oldRelease,
				files: map[string]string{
					tc.oldRelease + ":version.txt": tc.oldVer,
					"master:version.txt":           tc.oldVer,
				},
				goModReqs: map[string]map[string]string{
					tc.oldRelease + ":go.mod": {fbMod: tc.oldFB},
					"master:go.mod":           {fbMod: tc.oldFB},
				},
				prs: map[string]*PR{},
			}
			fc.onDispatch = func(wf string) (int64, error) {
				fc.prs[tc.branch+"->master"] = &PR{Number: 20, HeadSHA: strings.Repeat("1", 40)}
				return 3001, nil
			}
			fc.onMerge = func(pr *PR, _ []string) (string, error) {
				switch pr.Number {
				case 20:
					fc.files["master:version.txt"] = tc.newVer
					fc.goModReqs["master:go.mod"] = map[string]string{fbMod: tc.newFB}
					fc.releasePR = &PR{Number: 21, HeadSHA: strings.Repeat("2", 40)}
					return bumpMergeSHA, nil
				case 21:
					return relMergeSHA, nil
				default:
					return "", fmt.Errorf("unexpected PR #%d", pr.Number)
				}
			}
			fc.onVerifyTag = func(mergeSHA string) (string, error) {
				if mergeSHA != relMergeSHA {
					return "", fmt.Errorf("verified wrong sha %s", mergeSHA)
				}
				fc.files[tc.newRelease+":version.txt"] = tc.newVer
				fc.goModReqs[tc.newRelease+":go.mod"] = map[string]string{fbMod: tc.newFB}
				return tc.newRelease, nil
			}

			tag, err := RunDAO(fc, tc.client, tc.newVer, tc.newFB, tc.branch)
			if err != nil {
				t.Fatalf("RunDAO failed: %v", err)
			}
			if tag != tc.newRelease {
				t.Fatalf("got tag %q, want %q", tag, tc.newRelease)
			}
			if len(fc.dispatchCalls) != 1 || fc.dispatchCalls[0].workflow != "generate.yml" {
				t.Fatalf("unexpected dispatches: %+v", fc.dispatchCalls)
			}
			wantInputs := map[string]string{"version": tc.newVer, "flatbuffers_version": tc.newFB}
			if !maps.Equal(fc.dispatchCalls[0].inputs, wantInputs) {
				t.Fatalf("dispatch inputs=%v, want %v", fc.dispatchCalls[0].inputs, wantInputs)
			}
			wantPRLookup := []string{tc.branch + "->master"}
			if !slices.Equal(fc.prLookups, wantPRLookup) {
				t.Fatalf("prLookups=%v, want %v", fc.prLookups, wantPRLookup)
			}
			if !slices.Equal(fc.mergedPRs, []int{20, 21}) {
				t.Fatalf("mergedPRs=%v, want [20 21]", fc.mergedPRs)
			}
			for i, checks := range fc.mergeChecks {
				if !slices.Equal(checks, []string{"verify"}) {
					t.Fatalf("mergeChecks[%d]=%v, want [verify]", i, checks)
				}
			}
			wantPush := []string{
				"release-please.yml@" + bumpMergeSHA + ":true",
				"release-please.yml@" + relMergeSHA + ":true",
			}
			if !slices.Equal(fc.watchedPush, wantPush) {
				t.Fatalf("watchedPush=%v, want %v", fc.watchedPush, wantPush)
			}
		})
	}
}

func TestSameAPKVersionPropagatesThroughDAOAndAssetsDumper(t *testing.T) {
	noSleep(t)
	cases := []struct {
		name           string
		client         string
		sameAPKVer     string
		oldFB          string
		correctedFB    string
		oldDAO         string
		newDAO         string
		daoBranch      string
		dumperPRBranch string
	}{
		{
			name:           "plana same APK version corrected flatbuffers",
			client:         "plana",
			sameAPKVer:     "1.75.479435",
			oldFB:          "v0.20.0",
			correctedFB:    "v0.20.1",
			oldDAO:         "v1.3.0",
			newDAO:         "v1.3.1",
			daoBranch:      "feat/generate-dao-1.75.479435",
			dumperPRBranch: "chore/bump-plana-deps-v0.20.1-v1.3.1",
		},
		{
			name:           "arona same APK version corrected flatbuffers",
			client:         "arona",
			sameAPKVer:     "1.96.484093",
			oldFB:          "v0.15.0",
			correctedFB:    "v0.15.1",
			oldDAO:         "v1.4.0",
			newDAO:         "v1.4.1",
			daoBranch:      "chore/generate-dao-1.96.484093",
			dumperPRBranch: "chore/bump-arona-deps-v0.15.1-v1.4.1",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fbMod := "github.com/arisu-archive/" + tc.client + "-flatbuffers"
			daoMod := "github.com/arisu-archive/" + tc.client + "-dao"

			daoBumpSHA := strings.Repeat("a", 40)
			daoRelSHA := strings.Repeat("b", 40)
			daoClient := &fakeClient{
				latestTag: tc.oldDAO,
				files: map[string]string{
					tc.oldDAO + ":version.txt": tc.sameAPKVer,
					"master:version.txt":       tc.sameAPKVer,
				},
				goModReqs: map[string]map[string]string{
					tc.oldDAO + ":go.mod": {fbMod: tc.oldFB},
					"master:go.mod":       {fbMod: tc.oldFB},
				},
				prs: map[string]*PR{},
			}
			daoClient.onDispatch = func(wf string) (int64, error) {
				daoClient.prs[tc.daoBranch+"->master"] = &PR{Number: 30, HeadSHA: strings.Repeat("3", 40)}
				return 4001, nil
			}
			daoClient.onMerge = func(pr *PR, _ []string) (string, error) {
				if pr.Number == 30 {
					daoClient.goModReqs["master:go.mod"] = map[string]string{fbMod: tc.correctedFB}
					daoClient.releasePR = &PR{Number: 31, HeadSHA: strings.Repeat("4", 40)}
					return daoBumpSHA, nil
				}
				return daoRelSHA, nil
			}
			daoClient.onVerifyTag = func(mergeSHA string) (string, error) {
				daoClient.files[tc.newDAO+":version.txt"] = tc.sameAPKVer
				daoClient.goModReqs[tc.newDAO+":go.mod"] = map[string]string{fbMod: tc.correctedFB}
				return tc.newDAO, nil
			}

			releasedDAO, err := RunDAO(daoClient, tc.client, tc.sameAPKVer, tc.correctedFB, tc.daoBranch)
			if err != nil {
				t.Fatalf("RunDAO failed: %v", err)
			}
			if releasedDAO != tc.newDAO {
				t.Fatalf("got releasedDAO %q, want %q", releasedDAO, tc.newDAO)
			}

			dumperMergeSHA := strings.Repeat("d", 40)
			dumperClient := &fakeClient{
				goModReqs: map[string]map[string]string{
					"master:go.mod": {fbMod: tc.oldFB, daoMod: tc.oldDAO},
				},
				prs: map[string]*PR{},
			}
			dumperClient.onDispatch = func(wf string) (int64, error) {
				dumperClient.prs[tc.dumperPRBranch+"->master"] = &PR{Number: 40, HeadSHA: strings.Repeat("5", 40)}
				return 5001, nil
			}
			dumperClient.onMerge = func(pr *PR, _ []string) (string, error) {
				dumperClient.goModReqs[dumperMergeSHA+":go.mod"] = map[string]string{
					fbMod:  tc.correctedFB,
					daoMod: releasedDAO,
				}
				return dumperMergeSHA, nil
			}

			gotSHA, err := RunAssetsDumper(dumperClient, tc.client, tc.correctedFB, releasedDAO)
			if err != nil {
				t.Fatalf("RunAssetsDumper failed: %v", err)
			}
			if gotSHA != dumperMergeSHA {
				t.Fatalf("got sha %q, want %q", gotSHA, dumperMergeSHA)
			}
			wantInputs := map[string]string{
				"region":              tc.client,
				"flatbuffers_version": tc.correctedFB,
				"dao_version":         releasedDAO,
			}
			if len(dumperClient.dispatchCalls) != 1 || dumperClient.dispatchCalls[0].workflow != "bump.yml" || !maps.Equal(dumperClient.dispatchCalls[0].inputs, wantInputs) {
				t.Fatalf("unexpected dumper dispatch: %+v", dumperClient.dispatchCalls)
			}
			if !slices.Equal(dumperClient.prLookups, []string{tc.dumperPRBranch + "->master"}) {
				t.Fatalf("prLookups=%v, want [%s->master]", dumperClient.prLookups, tc.dumperPRBranch)
			}
		})
	}
}

func TestRunDAOIdempotentWhenLatestMatches(t *testing.T) {
	noSleep(t)
	for _, tc := range []struct {
		client, ver, fbTag, branch, tag string
	}{
		{"plana", "1.75.479435", "v0.20.0", "feat/generate-dao-1.75.479435", "v1.2.0"},
		{"arona", "1.96.484093", "v0.15.0", "chore/generate-dao-1.96.484093", "v1.5.0"},
	} {
		t.Run(tc.client, func(t *testing.T) {
			fbMod := "github.com/arisu-archive/" + tc.client + "-flatbuffers"
			fc := &fakeClient{
				latestTag: tc.tag,
				files:     map[string]string{tc.tag + ":version.txt": tc.ver + "\n"},
				goModReqs: map[string]map[string]string{tc.tag + ":go.mod": {fbMod: tc.fbTag}},
				releasePR: &PR{Number: 99, HeadSHA: strings.Repeat("9", 40)},
			}
			got, err := RunDAO(fc, tc.client, tc.ver, tc.fbTag, tc.branch)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if got != tc.tag {
				t.Fatalf("got %q, want %q", got, tc.tag)
			}
			if len(fc.dispatches) != 0 || len(fc.mergedPRs) != 0 {
				t.Fatalf("expected zero writes, got dispatches=%v merges=%v", fc.dispatches, fc.mergedPRs)
			}
		})
	}
}

func TestRunDAONegativeControls(t *testing.T) {
	noSleep(t)

	t.Run("missing or invalid inputs fail before any client call", func(t *testing.T) {
		badCases := []struct {
			name, client, ver, fbTag, branch string
		}{
			{"empty fbTag", "plana", "1.75.479435", "", "feat/generate-dao-1.75.479435"},
			{"non-semver fbTag", "arona", "1.96.484093", "latest", "chore/generate-dao-1.96.484093"},
			{"empty version", "plana", "", "v0.20.0", "feat/generate-dao-1.75.479435"},
			{"empty branch", "arona", "1.96.484093", "v0.15.0", ""},
			{"invalid client", "unknown", "1.75.479435", "v0.20.0", "feat/generate-dao-1.75.479435"},
		}
		for _, tc := range badCases {
			t.Run(tc.name, func(t *testing.T) {
				fc := &fakeClient{}
				if _, err := RunDAO(fc, tc.client, tc.ver, tc.fbTag, tc.branch); err == nil {
					t.Fatalf("expected error for %s", tc.name)
				}
				if len(fc.dispatches) != 0 || len(fc.mergedPRs) != 0 || fc.goModReads != 0 {
					t.Fatalf("expected zero client activity, got dispatches=%v merges=%v reads=%d", fc.dispatches, fc.mergedPRs, fc.goModReads)
				}
			})
		}
	})

	t.Run("unreleased repo never infers planned v1.0.0 tag", func(t *testing.T) {
		fc := &fakeClient{
			latestTag: "",
			files:     map[string]string{"master:version.txt": "1.75.479435"},
			goModReqs: map[string]map[string]string{
				"master:go.mod": {"github.com/arisu-archive/plana-flatbuffers": "v0.20.0"},
			},
			releasePR: nil,
		}
		if _, err := RunDAO(fc, "plana", "1.75.479435", "v0.20.0", "feat/generate-dao-1.75.479435"); err == nil || !strings.Contains(err.Error(), "no release PR found") {
			t.Fatalf("expected missing release error, got %v", err)
		}
	})

	t.Run("released tag with stale flatbuffers rejected", func(t *testing.T) {
		relMergeSHA := strings.Repeat("e", 40)
		fc := &fakeClient{
			latestTag: "v1.0.0",
			files: map[string]string{
				"v1.0.0:version.txt": "1.74.0",
				"master:version.txt": "1.75.479435",
				"v1.1.0:version.txt": "1.75.479435",
			},
			goModReqs: map[string]map[string]string{
				"master:go.mod": {"github.com/arisu-archive/plana-flatbuffers": "v0.20.0"},
				"v1.1.0:go.mod": {"github.com/arisu-archive/plana-flatbuffers": "v0.19.0"},
			},
			releasePR:   &PR{Number: 15, HeadSHA: strings.Repeat("2", 40)},
			onMerge:     func(*PR, []string) (string, error) { return relMergeSHA, nil },
			onVerifyTag: func(string) (string, error) { return "v1.1.0", nil },
		}
		if _, err := RunDAO(fc, "plana", "1.75.479435", "v0.20.0", "feat/generate-dao-1.75.479435"); err == nil || !strings.Contains(err.Error(), "does not satisfy target check") {
			t.Fatalf("expected target mismatch error, got %v", err)
		}
	})

	t.Run("orphan branch stops DAO stage", func(t *testing.T) {
		fc := &fakeClient{
			latestTag: "v1.0.0",
			files:     map[string]string{"v1.0.0:version.txt": "1.95.0", "master:version.txt": "1.95.0"},
			prErr: map[string]error{
				"chore/generate-dao-1.96.484093->master": errors.New("orphan branch chore/generate-dao-1.96.484093 exists without an open PR"),
			},
		}
		if _, err := RunDAO(fc, "arona", "1.96.484093", "v0.15.0", "chore/generate-dao-1.96.484093"); err == nil || !strings.Contains(err.Error(), "orphan branch") {
			t.Fatalf("expected orphan branch error, got %v", err)
		}
		if len(fc.mergedPRs) != 0 {
			t.Fatalf("expected zero merges, got %v", fc.mergedPRs)
		}
	})

	t.Run("failed verify check aborts before release PR", func(t *testing.T) {
		fc := &fakeClient{
			latestTag: "v1.0.0",
			files:     map[string]string{"v1.0.0:version.txt": "1.95.0", "master:version.txt": "1.95.0"},
			prs:       map[string]*PR{},
			releasePR: &PR{Number: 99, HeadSHA: strings.Repeat("9", 40)},
		}
		fc.onDispatch = func(string) (int64, error) {
			fc.prs["chore/generate-dao-1.96.484093->master"] = &PR{Number: 16, HeadSHA: strings.Repeat("6", 40)}
			return 6001, nil
		}
		fc.onMerge = func(pr *PR, req []string) (string, error) {
			if !slices.Equal(req, []string{"verify"}) {
				t.Errorf("unexpected required checks %v", req)
			}
			return "", errors.New(`required check "verify" concluded failure`)
		}
		if _, err := RunDAO(fc, "arona", "1.96.484093", "v0.15.0", "chore/generate-dao-1.96.484093"); err == nil || !strings.Contains(err.Error(), "verify") {
			t.Fatalf("expected verify failure error, got %v", err)
		}
		if !slices.Equal(fc.mergedPRs, []int{16}) {
			t.Fatalf("must stop after failed generate PR merge, merged=%v", fc.mergedPRs)
		}
	})
}

func TestRunAssetsDumperBothClientsAndCombinations(t *testing.T) {
	noSleep(t)
	cases := []struct {
		name           string
		client         string
		masterFB       string
		masterDAO      string
		targetFB       string
		targetDAO      string
		expectedBranch string
	}{
		{
			name:           "plana both upgraded",
			client:         "plana",
			masterFB:       "v0.19.0",
			masterDAO:      "v1.0.0",
			targetFB:       "v0.20.0",
			targetDAO:      "v1.1.0",
			expectedBranch: "chore/bump-plana-deps-v0.20.0-v1.1.0",
		},
		{
			name:           "plana same flatbuffers new dao cannot be suppressed",
			client:         "plana",
			masterFB:       "v0.20.0",
			masterDAO:      "v1.0.0",
			targetFB:       "v0.20.0",
			targetDAO:      "v1.1.0",
			expectedBranch: "chore/bump-plana-deps-v0.20.0-v1.1.0",
		},
		{
			name:           "plana new flatbuffers same dao",
			client:         "plana",
			masterFB:       "v0.19.0",
			masterDAO:      "v1.1.0",
			targetFB:       "v0.20.0",
			targetDAO:      "v1.1.0",
			expectedBranch: "chore/bump-plana-deps-v0.20.0-v1.1.0",
		},
		{
			name:           "arona both upgraded",
			client:         "arona",
			masterFB:       "v0.14.0",
			masterDAO:      "v1.2.0",
			targetFB:       "v0.15.0",
			targetDAO:      "v1.3.0",
			expectedBranch: "chore/bump-arona-deps-v0.15.0-v1.3.0",
		},
		{
			name:           "arona same flatbuffers new dao cannot be suppressed",
			client:         "arona",
			masterFB:       "v0.15.0",
			masterDAO:      "v1.2.0",
			targetFB:       "v0.15.0",
			targetDAO:      "v1.3.0",
			expectedBranch: "chore/bump-arona-deps-v0.15.0-v1.3.0",
		},
		{
			name:           "arona new flatbuffers same dao",
			client:         "arona",
			masterFB:       "v0.14.0",
			masterDAO:      "v1.3.0",
			targetFB:       "v0.15.0",
			targetDAO:      "v1.3.0",
			expectedBranch: "chore/bump-arona-deps-v0.15.0-v1.3.0",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fbMod := "github.com/arisu-archive/" + tc.client + "-flatbuffers"
			daoMod := "github.com/arisu-archive/" + tc.client + "-dao"
			mergeSHA := strings.Repeat("c", 40)

			fc := &fakeClient{
				goModReqs: map[string]map[string]string{
					"master:go.mod": {fbMod: tc.masterFB, daoMod: tc.masterDAO},
				},
				prs: map[string]*PR{},
			}
			fc.onDispatch = func(wf string) (int64, error) {
				fc.prs[tc.expectedBranch+"->master"] = &PR{Number: 70, HeadSHA: strings.Repeat("7", 40)}
				return 7001, nil
			}
			fc.onMerge = func(pr *PR, _ []string) (string, error) {
				fc.goModReqs[mergeSHA+":go.mod"] = map[string]string{
					fbMod:  tc.targetFB,
					daoMod: tc.targetDAO,
				}
				return mergeSHA, nil
			}

			gotSHA, err := RunAssetsDumper(fc, tc.client, tc.targetFB, tc.targetDAO)
			if err != nil {
				t.Fatalf("RunAssetsDumper failed: %v", err)
			}
			if gotSHA != mergeSHA {
				t.Fatalf("got sha %q, want %q", gotSHA, mergeSHA)
			}
			if len(fc.dispatchCalls) != 1 || fc.dispatchCalls[0].workflow != "bump.yml" {
				t.Fatalf("unexpected dispatches: %+v", fc.dispatchCalls)
			}
			wantInputs := map[string]string{
				"region":              tc.client,
				"flatbuffers_version": tc.targetFB,
				"dao_version":         tc.targetDAO,
			}
			if !maps.Equal(fc.dispatchCalls[0].inputs, wantInputs) {
				t.Fatalf("dispatch inputs=%v, want %v", fc.dispatchCalls[0].inputs, wantInputs)
			}
			if !slices.Equal(fc.prLookups, []string{tc.expectedBranch + "->master"}) {
				t.Fatalf("prLookups=%v, want [%s->master]", fc.prLookups, tc.expectedBranch)
			}
			if !slices.Equal(fc.mergedPRs, []int{70}) {
				t.Fatalf("mergedPRs=%v, want [70]", fc.mergedPRs)
			}
			wantChecks := []string{"Run Tests", "Code Quality"}
			if len(fc.mergeChecks) != 1 || !slices.Equal(fc.mergeChecks[0], wantChecks) {
				t.Fatalf("mergeChecks=%v, want [%v]", fc.mergeChecks, wantChecks)
			}
		})
	}
}

func TestRunAssetsDumperIdempotentWhenBothMatch(t *testing.T) {
	noSleep(t)
	for _, tc := range []struct {
		client, fbTag, daoTag string
	}{
		{"plana", "v0.20.0", "v1.1.0"},
		{"arona", "v0.15.0", "v1.3.0"},
	} {
		t.Run(tc.client, func(t *testing.T) {
			fbMod := "github.com/arisu-archive/" + tc.client + "-flatbuffers"
			daoMod := "github.com/arisu-archive/" + tc.client + "-dao"
			headSHA := strings.Repeat("f", 40)

			fc := &fakeClient{
				headSHA: headSHA,
				goModReqs: map[string]map[string]string{
					"master:go.mod":     {fbMod: tc.fbTag, daoMod: tc.daoTag},
					headSHA + ":go.mod": {fbMod: tc.fbTag, daoMod: tc.daoTag},
				},
			}

			gotSHA, err := RunAssetsDumper(fc, tc.client, tc.fbTag, tc.daoTag)
			if err != nil {
				t.Fatalf("unexpected error: %v", err)
			}
			if gotSHA != headSHA {
				t.Fatalf("got sha %q, want %q", gotSHA, headSHA)
			}
			if len(fc.dispatches) != 0 || len(fc.prLookups) != 0 || len(fc.mergedPRs) != 0 {
				t.Fatalf("expected zero writes, got dispatches=%v lookups=%v merges=%v", fc.dispatches, fc.prLookups, fc.mergedPRs)
			}
		})
	}
}

func TestRunAssetsDumperNegativeControls(t *testing.T) {
	noSleep(t)

	t.Run("missing or invalid inputs reject before any read or dispatch", func(t *testing.T) {
		badCases := []struct {
			name, client, fbTag, daoTag string
		}{
			{"missing daoTag", "plana", "v0.20.0", ""},
			{"missing fbTag", "arona", "", "v1.2.0"},
			{"non-semver daoTag", "plana", "v0.20.0", "latest"},
			{"non-semver fbTag", "arona", "0.15.0", "v1.2.0"},
			{"all region rejected", "all", "v0.20.0", "v1.2.0"},
			{"empty client", "", "v0.20.0", "v1.2.0"},
		}
		for _, tc := range badCases {
			t.Run(tc.name, func(t *testing.T) {
				fc := &fakeClient{}
				if _, err := RunAssetsDumper(fc, tc.client, tc.fbTag, tc.daoTag); err == nil {
					t.Fatalf("expected error for %s", tc.name)
				}
				if len(fc.dispatches) != 0 || len(fc.mergedPRs) != 0 || fc.goModReads != 0 {
					t.Fatalf("expected zero client activity, got dispatches=%v merges=%v reads=%d", fc.dispatches, fc.mergedPRs, fc.goModReads)
				}
			})
		}
	})

	t.Run("missing dao module in master go.mod triggers dispatch", func(t *testing.T) {
		mergeSHA := strings.Repeat("a", 40)
		fc := &fakeClient{
			goModReqs: map[string]map[string]string{
				"master:go.mod": {"github.com/arisu-archive/plana-flatbuffers": "v0.20.0"},
			},
			prs: map[string]*PR{},
		}
		fc.onDispatch = func(string) (int64, error) {
			fc.prs["chore/bump-plana-deps-v0.20.0-v1.1.0->master"] = &PR{Number: 80, HeadSHA: strings.Repeat("8", 40)}
			return 8001, nil
		}
		fc.onMerge = func(*PR, []string) (string, error) {
			fc.goModReqs[mergeSHA+":go.mod"] = map[string]string{
				"github.com/arisu-archive/plana-flatbuffers": "v0.20.0",
				"github.com/arisu-archive/plana-dao":         "v1.1.0",
			}
			return mergeSHA, nil
		}
		got, err := RunAssetsDumper(fc, "plana", "v0.20.0", "v1.1.0")
		if err != nil || got != mergeSHA || len(fc.dispatches) != 1 {
			t.Fatalf("got (%q, %v) dispatches=%v, want (%q, nil) dispatches=[bump.yml]", got, err, fc.dispatches, mergeSHA)
		}
	})

	t.Run("final SHA missing dao pin fails verification", func(t *testing.T) {
		mergeSHA := strings.Repeat("a", 40)
		fc := &fakeClient{
			goModReqs: map[string]map[string]string{
				"master:go.mod": {
					"github.com/arisu-archive/arona-flatbuffers": "v0.14.0",
					"github.com/arisu-archive/arona-dao":         "v1.0.0",
				},
			},
			prs: map[string]*PR{
				"chore/bump-arona-deps-v0.15.0-v1.1.0->master": {Number: 81, HeadSHA: strings.Repeat("8", 40)},
			},
		}
		fc.onMerge = func(*PR, []string) (string, error) {
			fc.goModReqs[mergeSHA+":go.mod"] = map[string]string{
				"github.com/arisu-archive/arona-flatbuffers": "v0.15.0",
				"github.com/arisu-archive/arona-dao":         "v1.0.0",
			}
			return mergeSHA, nil
		}
		if _, err := RunAssetsDumper(fc, "arona", "v0.15.0", "v1.1.0"); err == nil || !strings.Contains(err.Error(), "arona-dao v1.1.0") {
			t.Fatalf("expected dao pin verification error, got %v", err)
		}
	})

	t.Run("final SHA stale flatbuffers pin fails verification", func(t *testing.T) {
		mergeSHA := strings.Repeat("a", 40)
		fc := &fakeClient{
			goModReqs: map[string]map[string]string{
				"master:go.mod": {
					"github.com/arisu-archive/plana-flatbuffers": "v0.19.0",
					"github.com/arisu-archive/plana-dao":         "v1.0.0",
				},
			},
			prs: map[string]*PR{
				"chore/bump-plana-deps-v0.20.0-v1.1.0->master": {Number: 82, HeadSHA: strings.Repeat("8", 40)},
			},
		}
		fc.onMerge = func(*PR, []string) (string, error) {
			fc.goModReqs[mergeSHA+":go.mod"] = map[string]string{
				"github.com/arisu-archive/plana-flatbuffers": "v0.19.0",
				"github.com/arisu-archive/plana-dao":         "v1.1.0",
			}
			return mergeSHA, nil
		}
		if _, err := RunAssetsDumper(fc, "plana", "v0.20.0", "v1.1.0"); err == nil || !strings.Contains(err.Error(), "plana-flatbuffers v0.20.0") {
			t.Fatalf("expected flatbuffers pin verification error, got %v", err)
		}
	})

	t.Run("old flatbuffers-only PR branch is ignored", func(t *testing.T) {
		headSHA := strings.Repeat("b", 40)
		fc := &fakeClient{
			headSHA: headSHA,
			goModReqs: map[string]map[string]string{
				"master:go.mod": {
					"github.com/arisu-archive/plana-flatbuffers": "v0.19.0",
					"github.com/arisu-archive/plana-dao":         "v1.0.0",
				},
				headSHA + ":go.mod": {
					"github.com/arisu-archive/plana-flatbuffers": "v0.19.0",
					"github.com/arisu-archive/plana-dao":         "v1.0.0",
				},
			},
			prs: map[string]*PR{
				"chore/bump-plana-flatbuffers-v0.20.0->master": {Number: 83, HeadSHA: strings.Repeat("8", 40)},
			},
		}
		if _, err := RunAssetsDumper(fc, "plana", "v0.20.0", "v1.1.0"); err == nil {
			t.Fatalf("expected error when only old flatbuffers-only branch exists")
		}
		if len(fc.mergedPRs) != 0 {
			t.Fatalf("must not merge old flatbuffers-only PR, merged=%v", fc.mergedPRs)
		}
	})

	t.Run("failed required checks aborts merge", func(t *testing.T) {
		fc := &fakeClient{
			goModReqs: map[string]map[string]string{
				"master:go.mod": {
					"github.com/arisu-archive/arona-flatbuffers": "v0.14.0",
					"github.com/arisu-archive/arona-dao":         "v1.0.0",
				},
			},
			prs: map[string]*PR{
				"chore/bump-arona-deps-v0.15.0-v1.1.0->master": {Number: 84, HeadSHA: strings.Repeat("8", 40)},
			},
			onMerge: func(_ *PR, req []string) (string, error) {
				if !slices.Equal(req, []string{"Run Tests", "Code Quality"}) {
					t.Errorf("unexpected required checks %v", req)
				}
				return "", errors.New(`required check "Code Quality" concluded failure`)
			},
		}
		if _, err := RunAssetsDumper(fc, "arona", "v0.15.0", "v1.1.0"); err == nil || !strings.Contains(err.Error(), "Code Quality") {
			t.Fatalf("expected Code Quality failure error, got %v", err)
		}
	})

	t.Run("orphan branch aborts without merge", func(t *testing.T) {
		fc := &fakeClient{
			goModReqs: map[string]map[string]string{
				"master:go.mod": {
					"github.com/arisu-archive/plana-flatbuffers": "v0.19.0",
					"github.com/arisu-archive/plana-dao":         "v1.0.0",
				},
			},
			prErr: map[string]error{
				"chore/bump-plana-deps-v0.20.0-v1.1.0->master": errors.New("orphan branch chore/bump-plana-deps-v0.20.0-v1.1.0 exists without an open PR"),
			},
		}
		if _, err := RunAssetsDumper(fc, "plana", "v0.20.0", "v1.1.0"); err == nil || !strings.Contains(err.Error(), "orphan branch") {
			t.Fatalf("expected orphan branch error, got %v", err)
		}
		if len(fc.mergedPRs) != 0 {
			t.Fatalf("expected zero merges, got %v", fc.mergedPRs)
		}
	})

	t.Run("master go.mod read error aborts without writes", func(t *testing.T) {
		fc := &fakeClient{
			fileErr: map[string]error{"master:go.mod": errors.New("HTTP 503 Service Unavailable")},
		}
		if _, err := RunAssetsDumper(fc, "arona", "v0.15.0", "v1.1.0"); err == nil || !strings.Contains(err.Error(), "HTTP 503") {
			t.Fatalf("expected HTTP 503 error, got %v", err)
		}
		if len(fc.dispatches) != 0 || len(fc.mergedPRs) != 0 {
			t.Fatalf("expected zero writes, got dispatches=%v merges=%v", fc.dispatches, fc.mergedPRs)
		}
	})
}

func TestResumeDataLeavesReleasedVersionAlone(t *testing.T) {
	const ver = "1.76.488433"
	for name, tc := range map[string]struct {
		released   string
		dispatched int
	}{
		"not out yet": {"1.75.479435-r98_a", 1},
		"already out": {ver + "-r99_b", 0},
	} {
		t.Run(name, func(t *testing.T) {
			fc := &fakeClient{
				files:       map[string]string{"master:key-tools/plana.txt": "v1.5.7", "master:japan.txt": tc.released},
				downloadErr: errors.New("stop after dispatch"),
			}
			err := ResumeData(fc, "plana", "japan", ver, "v1.5.7", strings.Repeat("d", 40), t.TempDir())
			if len(fc.dispatches) != tc.dispatched || (err != nil) != (tc.dispatched == 1) {
				t.Fatalf("dispatches = %v, error = %v, want %d dispatched", fc.dispatches, err, tc.dispatched)
			}
		})
	}
}

func TestRunCLIMissingRequiredEnvRejectsBeforeDispatch(t *testing.T) {
	t.Run("usage lists dao stage", func(t *testing.T) {
		err := run(nil)
		if err == nil || !strings.Contains(err.Error(), "<flatbuffers|protos|dao|encoder|go-client|assets-dumper|data>") {
			t.Fatalf("unexpected usage error: %v", err)
		}
	})

	t.Run("dao missing FB_TAG", func(t *testing.T) {
		t.Setenv("TARGET_REPO", "plana-dao")
		t.Setenv("CLIENT", "plana")
		t.Setenv("VER", "1.75.479435")
		t.Setenv("FB_TAG", "")
		t.Setenv("BRANCH", "feat/generate-dao-1.75.479435")
		err := run([]string{"dao"})
		if err == nil || !strings.Contains(err.Error(), "missing required env FB_TAG") {
			t.Fatalf("expected missing FB_TAG error, got %v", err)
		}
	})

	t.Run("assets-dumper missing DAO_TAG", func(t *testing.T) {
		t.Setenv("TARGET_REPO", "assets-dumper")
		t.Setenv("CLIENT", "arona")
		t.Setenv("FB_TAG", "v0.15.0")
		t.Setenv("DAO_TAG", "")
		err := run([]string{"assets-dumper"})
		if err == nil || !strings.Contains(err.Error(), "missing required env DAO_TAG") {
			t.Fatalf("expected missing DAO_TAG error, got %v", err)
		}
	})

	t.Run("assets-dumper missing FB_TAG", func(t *testing.T) {
		t.Setenv("TARGET_REPO", "assets-dumper")
		t.Setenv("CLIENT", "plana")
		t.Setenv("FB_TAG", "")
		t.Setenv("DAO_TAG", "v1.1.0")
		err := run([]string{"assets-dumper"})
		if err == nil || !strings.Contains(err.Error(), "missing required env FB_TAG") {
			t.Fatalf("expected missing FB_TAG error, got %v", err)
		}
	})
}
