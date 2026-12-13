package main

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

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
	artifactVer  string
	downloadErr  error

	dispatches  []string
	mergedPRs   []int
	watchedPush []string
	goModReads  int
	onDispatch  func(wf string) (int64, error)
	onMerge     func(pr *PR, req []string) (string, error)
	onVerifyTag func(mergeSHA string) (string, error)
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

func (f *fakeClient) Dispatch(workflow string, _ map[string]string) (int64, error) {
	f.dispatches = append(f.dispatches, workflow)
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
	if err := f.prErr[key]; err != nil {
		return nil, err
	}
	return f.prs[key], nil
}

func (f *fakeClient) FindReleasePR() (*PR, error) { return f.releasePR, nil }

func (f *fakeClient) MergePR(pr *PR, req []string) (string, error) {
	f.mergedPRs = append(f.mergedPRs, pr.Number)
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
