package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

var (
	sleep       = time.Sleep
	hex40Re     = regexp.MustCompile(`^[0-9a-f]{40}$`)
	semverRe    = regexp.MustCompile(`^[0-9]+\.[0-9]+\.[0-9]+$`)
	semverTagRe = regexp.MustCompile(`^v[0-9]+\.[0-9]+\.[0-9]+$`)
)

// PR identifies an open pull request by number and exact head commit SHA.
type PR struct {
	Number  int
	HeadSHA string
}

// Client abstracts GitHub operations for a single target repository.
type Client interface {
	RawFile(ref, path string) (content string, found bool, err error)
	GoModRequires(ref, path string) (reqs map[string]string, found bool, err error)
	Dispatch(workflow string, inputs map[string]string) (runID int64, err error)
	WatchRun(runID int64) error
	WaitPushWorkflow(workflow, sha string, required bool) error
	FindPR(branch, base string) (*PR, error)
	FindReleasePR() (*PR, error)
	WaitChecks(sha string, required []string) error
	MergePR(pr *PR, required []string) (mergeSHA string, err error)
	LatestReleaseTag() (tag string, found bool, err error)
	VerifyReleaseForMerge(mergeSHA string) (tag string, err error)
	DownloadArtifact(runID int64, name, destDir string) error
	ReleaseTargetTreeSHA(tag string) (string, error)
	BranchTreeSHA(branch string) (string, error)
	HeadSHA(branch string) (string, error)
}

type checkRun struct {
	ID         int64  `json:"id"`
	Name       string `json:"name"`
	Status     string `json:"status"`
	Conclusion string `json:"conclusion"`
}

type ghAPIError struct {
	stderr string
	err    error
}

func (e *ghAPIError) Error() string {
	return fmt.Sprintf("%v (%s)", e.err, strings.TrimSpace(e.stderr))
}

func (e *ghAPIError) Unwrap() error { return e.err }

func isNotFound(err error) bool {
	var ae *ghAPIError
	return errors.As(err, &ae) && strings.Contains(ae.stderr, "HTTP 404")
}

// GHClient executes GitHub operations against a single repository via the gh CLI.
type GHClient struct {
	Repo  string // "owner/repo"
	runGH func(args ...string) (stdout, stderr string, err error)
}

func NewGHClient(repo string) *GHClient {
	if !strings.Contains(repo, "/") {
		repo = "arisu-archive/" + repo
	}
	return &GHClient{Repo: repo, runGH: execGH}
}

func execGH(args ...string) (string, string, error) {
	var stdout, stderr bytes.Buffer
	cmd := exec.Command("gh", args...)
	cmd.Stdout = &stdout
	cmd.Stderr = &stderr
	err := cmd.Run()
	return stdout.String(), stderr.String(), err
}

func (c *GHClient) gh(args ...string) (string, error) {
	out, stderr, err := c.runGH(args...)
	if err != nil {
		return "", &ghAPIError{stderr: stderr, err: err}
	}
	return out, nil
}

func (c *GHClient) ghJSON(dst any, args ...string) error {
	out, err := c.gh(args...)
	if err != nil {
		return err
	}
	return json.Unmarshal([]byte(out), dst)
}

func escapePath(p string) string {
	parts := strings.Split(p, "/")
	for i, part := range parts {
		parts[i] = url.PathEscape(part)
	}
	return strings.Join(parts, "/")
}

func (c *GHClient) RawFile(ref, path string) (string, bool, error) {
	endpoint := fmt.Sprintf("repos/%s/contents/%s?ref=%s", c.Repo, escapePath(path), url.QueryEscape(ref))
	out, err := c.gh("api", endpoint, "-H", "Accept: application/vnd.github.raw")
	if err == nil {
		return out, true, nil
	}
	if isNotFound(err) {
		return "", false, nil
	}
	return "", false, fmt.Errorf("read %s@%s: %w", path, ref, err)
}

// ParseGoModRequires parses require directives from go.mod content via `go mod edit -json`.
func ParseGoModRequires(content string) (map[string]string, error) {
	dir, err := os.MkdirTemp("", "release-chain-gomod-*")
	if err != nil {
		return nil, err
	}
	defer os.RemoveAll(dir)

	modPath := filepath.Join(dir, "go.mod")
	if err := os.WriteFile(modPath, []byte(content), 0o600); err != nil {
		return nil, err
	}

	var stdout, stderr bytes.Buffer
	cmd := exec.Command("go", "mod", "edit", "-json", modPath)
	cmd.Env = append(os.Environ(), "GOTOOLCHAIN=local")
	cmd.Stdout, cmd.Stderr = &stdout, &stderr
	if err := cmd.Run(); err != nil {
		return nil, fmt.Errorf("go mod edit -json: %w (%s)", err, strings.TrimSpace(stderr.String()))
	}

	var parsed struct {
		Require []struct {
			Path    string `json:"Path"`
			Version string `json:"Version"`
		} `json:"Require"`
	}
	if err := json.Unmarshal(stdout.Bytes(), &parsed); err != nil {
		return nil, err
	}
	reqs := make(map[string]string, len(parsed.Require))
	for _, r := range parsed.Require {
		reqs[r.Path] = r.Version
	}
	return reqs, nil
}

func (c *GHClient) GoModRequires(ref, path string) (map[string]string, bool, error) {
	content, found, err := c.RawFile(ref, path)
	if err != nil || !found {
		return nil, found, err
	}
	reqs, err := ParseGoModRequires(content)
	if err != nil {
		return nil, true, fmt.Errorf("parse %s@%s: %w", path, ref, err)
	}
	return reqs, true, nil
}

func (c *GHClient) WatchRun(runID int64) error {
	if runID <= 0 {
		return fmt.Errorf("invalid workflow run id: %d", runID)
	}
	endpoint := fmt.Sprintf("repos/%s/actions/runs/%d", c.Repo, runID)
	var lastErr error
	for attempt := 1; attempt <= 10; attempt++ {
		if _, err := c.gh("api", endpoint); err == nil {
			cmd := exec.Command("gh", "run", "watch", strconv.FormatInt(runID, 10), "--repo", c.Repo, "--exit-status")
			cmd.Stdout, cmd.Stderr = os.Stdout, os.Stderr
			if err := cmd.Run(); err != nil {
				return fmt.Errorf("workflow run %d failed: %w", runID, err)
			}
			return nil
		} else if !isNotFound(err) {
			return fmt.Errorf("fetch run %d: %w", runID, err)
		} else {
			lastErr = err
		}
		if attempt < 10 {
			sleep(3 * time.Second)
		}
	}
	return fmt.Errorf("run %d not visible after 10 attempts: %w", runID, lastErr)
}

func (c *GHClient) Dispatch(workflow string, inputs map[string]string) (int64, error) {
	args := []string{
		"api", fmt.Sprintf("repos/%s/actions/workflows/%s/dispatches", c.Repo, url.PathEscape(workflow)),
		"-f", "ref=master", "-F", "return_run_details=true",
	}
	keys := make([]string, 0, len(inputs))
	for k := range inputs {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	for _, k := range keys {
		args = append(args, "-f", fmt.Sprintf("inputs[%s]=%s", k, inputs[k]))
	}

	var resp struct {
		WorkflowRunID int64 `json:"workflow_run_id"`
	}
	if err := c.ghJSON(&resp, args...); err != nil {
		return 0, fmt.Errorf("dispatch %s: %w", workflow, err)
	}
	if resp.WorkflowRunID <= 0 {
		return 0, fmt.Errorf("dispatch %s returned no workflow_run_id", workflow)
	}
	if err := c.WatchRun(resp.WorkflowRunID); err != nil {
		return 0, err
	}
	return resp.WorkflowRunID, nil
}

func (c *GHClient) WaitPushWorkflow(workflow, sha string, required bool) error {
	attempts := 1
	if required {
		attempts = 12
	}
	for attempt := 1; attempt <= attempts; attempt++ {
		var runs []struct {
			DatabaseID int64 `json:"databaseId"`
		}
		err := c.ghJSON(&runs,
			"run", "list", "--repo", c.Repo,
			"--workflow", workflow, "--commit", sha, "--event", "push",
			"--json", "databaseId",
		)
		if err != nil {
			return fmt.Errorf("list push runs for %s@%s: %w", workflow, sha, err)
		}
		if len(runs) > 0 && runs[0].DatabaseID > 0 {
			return c.WatchRun(runs[0].DatabaseID)
		}
		if attempt < attempts {
			sleep(5 * time.Second)
		}
	}
	if required {
		return fmt.Errorf("workflow %s did not start for %s", workflow, sha)
	}
	return nil
}

func (c *GHClient) FindPR(branch, base string) (*PR, error) {
	for attempt := 1; attempt <= 3; attempt++ {
		var prs []struct {
			Number            int    `json:"number"`
			HeadRefOID        string `json:"headRefOid"`
			HeadRefName       string `json:"headRefName"`
			BaseRefName       string `json:"baseRefName"`
			IsCrossRepository bool   `json:"isCrossRepository"`
		}
		err := c.ghJSON(&prs,
			"pr", "list", "--repo", c.Repo,
			"--state", "open", "--base", base, "--head", branch,
			"--json", "number,headRefOid,headRefName,baseRefName,isCrossRepository",
		)
		if err != nil {
			return nil, fmt.Errorf("list PRs for %s -> %s: %w", branch, base, err)
		}
		for _, p := range prs {
			if !p.IsCrossRepository && p.HeadRefName == branch && p.BaseRefName == base {
				return &PR{Number: p.Number, HeadSHA: p.HeadRefOID}, nil
			}
		}
		if attempt < 3 {
			sleep(3 * time.Second)
		}
	}

	_, err := c.gh("api", fmt.Sprintf("repos/%s/branches/%s", c.Repo, escapePath(branch)))
	if err == nil {
		return nil, fmt.Errorf("orphan branch %s exists without an open PR", branch)
	}
	if isNotFound(err) {
		return nil, nil
	}
	return nil, fmt.Errorf("check branch %s: %w", branch, err)
}

func (c *GHClient) FindReleasePR() (*PR, error) {
	var prs []struct {
		Number            int    `json:"number"`
		HeadRefOID        string `json:"headRefOid"`
		HeadRefName       string `json:"headRefName"`
		IsCrossRepository bool   `json:"isCrossRepository"`
		IsDraft           bool   `json:"isDraft"`
		Labels            []struct {
			Name string `json:"name"`
		} `json:"labels"`
	}
	err := c.ghJSON(&prs,
		"pr", "list", "--repo", c.Repo,
		"--state", "open", "--base", "master", "--label", "autorelease: pending",
		"--json", "number,headRefOid,headRefName,isCrossRepository,isDraft,labels",
	)
	if err != nil {
		return nil, fmt.Errorf("list release PRs: %w", err)
	}

	var matches []PR
	for _, p := range prs {
		if p.IsCrossRepository || p.IsDraft || !strings.HasPrefix(p.HeadRefName, "release-please--") {
			continue
		}
		tagged := slices.ContainsFunc(p.Labels, func(l struct {
			Name string `json:"name"`
		}) bool {
			return l.Name == "autorelease: tagged"
		})
		if !tagged {
			matches = append(matches, PR{Number: p.Number, HeadSHA: p.HeadRefOID})
		}
	}
	if len(matches) > 1 {
		return nil, fmt.Errorf("multiple pending release-please PRs found (%d)", len(matches))
	}
	if len(matches) == 1 {
		return &matches[0], nil
	}
	return nil, nil
}

func evaluateCheckRuns(runs []checkRun, required []string) (done bool, pending []string, err error) {
	latest := make(map[string]checkRun, len(required))
	for _, r := range runs {
		if cur, ok := latest[r.Name]; !ok || r.ID > cur.ID {
			latest[r.Name] = r
		}
	}
	// Fail immediately on any completed non-success required check even if others are still running.
	for _, name := range required {
		r, ok := latest[name]
		if !ok {
			pending = append(pending, name+"=missing")
			continue
		}
		if r.Status != "completed" {
			pending = append(pending, fmt.Sprintf("%s=%s", name, r.Status))
			continue
		}
		if r.Conclusion != "success" {
			conclusion := r.Conclusion
			if conclusion == "" {
				conclusion = "null"
			}
			return false, nil, fmt.Errorf("required check %q concluded %s", name, conclusion)
		}
	}
	return len(pending) == 0, pending, nil
}

func (c *GHClient) WaitChecks(sha string, required []string) error {
	if len(required) == 0 {
		return nil
	}
	endpoint := fmt.Sprintf("repos/%s/commits/%s/check-runs?per_page=100", c.Repo, url.PathEscape(sha))
	var lastPending string
	for attempt := 1; attempt <= 240; attempt++ {
		out, err := c.gh("api", "--paginate", endpoint)
		if err != nil {
			return fmt.Errorf("fetch check-runs for %s: %w", sha, err)
		}
		dec := json.NewDecoder(strings.NewReader(out))
		var runs []checkRun
		for {
			var page struct {
				CheckRuns []checkRun `json:"check_runs"`
			}
			if err := dec.Decode(&page); errors.Is(err, io.EOF) {
				break
			} else if err != nil {
				return fmt.Errorf("decode check-runs for %s: %w", sha, err)
			}
			runs = append(runs, page.CheckRuns...)
		}

		done, pending, err := evaluateCheckRuns(runs, required)
		if err != nil || done {
			return err
		}
		lastPending = strings.Join(pending, ",")
		if attempt == 1 || attempt%12 == 0 {
			fmt.Printf("Waiting for required checks on %s: %s\n", sha, lastPending)
		}
		if attempt < 240 {
			sleep(5 * time.Second)
		}
	}
	return fmt.Errorf("timed out waiting for required checks on %s: %s", sha, lastPending)
}

func (c *GHClient) MergePR(pr *PR, required []string) (string, error) {
	if pr == nil || pr.Number <= 0 || pr.HeadSHA == "" {
		return "", fmt.Errorf("invalid PR to merge: %+v", pr)
	}
	if err := c.WaitChecks(pr.HeadSHA, required); err != nil {
		return "", err
	}
	var resp struct {
		Merged bool   `json:"merged"`
		SHA    string `json:"sha"`
	}
	err := c.ghJSON(&resp,
		"api", "-X", "PUT", fmt.Sprintf("repos/%s/pulls/%d/merge", c.Repo, pr.Number),
		"-f", "sha="+pr.HeadSHA, "-f", "merge_method=squash",
	)
	if err != nil {
		return "", fmt.Errorf("merge PR #%d: %w", pr.Number, err)
	}
	if !resp.Merged || !hex40Re.MatchString(resp.SHA) {
		return "", fmt.Errorf("merge PR #%d failed: merged=%v sha=%q", pr.Number, resp.Merged, resp.SHA)
	}
	return resp.SHA, nil
}

func (c *GHClient) LatestReleaseTag() (string, bool, error) {
	var resp struct {
		TagName string `json:"tag_name"`
	}
	if err := c.ghJSON(&resp, "api", fmt.Sprintf("repos/%s/releases/latest", c.Repo)); err != nil {
		if isNotFound(err) {
			return "", false, nil
		}
		return "", false, fmt.Errorf("fetch latest release: %w", err)
	}
	if !semverTagRe.MatchString(resp.TagName) {
		return "", false, nil
	}
	return resp.TagName, true, nil
}

func (c *GHClient) VerifyReleaseForMerge(mergeSHA string) (string, error) {
	content, found, err := c.RawFile(mergeSHA, ".release-please-manifest.json")
	if err != nil {
		return "", err
	}
	if !found {
		return "", fmt.Errorf(".release-please-manifest.json not found at %s", mergeSHA)
	}
	var manifest map[string]string
	if err := json.Unmarshal([]byte(content), &manifest); err != nil {
		return "", fmt.Errorf("decode .release-please-manifest.json at %s: %w", mergeSHA, err)
	}
	ver := manifest["."]
	if !semverRe.MatchString(ver) {
		return "", fmt.Errorf("invalid manifest version at %s: %q", mergeSHA, ver)
	}
	tag := "v" + ver

	for attempt := 1; attempt <= 12; attempt++ {
		if _, err := c.gh("api", fmt.Sprintf("repos/%s/releases/tags/%s", c.Repo, url.PathEscape(tag))); err != nil {
			if !isNotFound(err) {
				return "", fmt.Errorf("fetch release %s: %w", tag, err)
			}
		} else if sha, ready, err := c.resolveTagCommit(tag); err != nil {
			return "", err
		} else if ready && sha == mergeSHA {
			return tag, nil
		}
		if attempt < 12 {
			sleep(5 * time.Second)
		}
	}
	return "", fmt.Errorf("release %s not verified for merge commit %s", tag, mergeSHA)
}

func (c *GHClient) resolveTagCommit(tag string) (sha string, ready bool, err error) {
	out, err := c.gh("api", fmt.Sprintf("repos/%s/git/ref/tags/%s", c.Repo, url.PathEscape(tag)))
	if err != nil {
		if isNotFound(err) {
			return "", false, nil
		}
		return "", false, fmt.Errorf("fetch tag ref %s: %w", tag, err)
	}
	// GitHub returns a JSON array on prefix match when the exact tag ref does not exist yet.
	if !strings.HasPrefix(strings.TrimSpace(out), "{") {
		return "", false, nil
	}
	var ref struct {
		Object struct {
			Type string `json:"type"`
			SHA  string `json:"sha"`
		} `json:"object"`
	}
	if err := json.Unmarshal([]byte(out), &ref); err != nil {
		return "", false, fmt.Errorf("decode tag ref %s: %w", tag, err)
	}
	if ref.Object.Type == "tag" && ref.Object.SHA != "" {
		var obj struct {
			Object struct {
				SHA string `json:"sha"`
			} `json:"object"`
		}
		if err := c.ghJSON(&obj, "api", fmt.Sprintf("repos/%s/git/tags/%s", c.Repo, url.PathEscape(ref.Object.SHA))); err != nil {
			if isNotFound(err) {
				return "", false, nil
			}
			return "", false, fmt.Errorf("fetch annotated tag %s: %w", tag, err)
		}
		return obj.Object.SHA, obj.Object.SHA != "", nil
	}
	return ref.Object.SHA, ref.Object.SHA != "", nil
}

func (c *GHClient) DownloadArtifact(runID int64, name, destDir string) error {
	if err := os.RemoveAll(destDir); err != nil {
		return fmt.Errorf("clean artifact dir %s: %w", destDir, err)
	}
	if _, err := c.gh("run", "download", strconv.FormatInt(runID, 10), "--repo", c.Repo, "-n", name, "-D", destDir); err != nil {
		return fmt.Errorf("download artifact %q from run %d: %w", name, runID, err)
	}
	return nil
}

func (c *GHClient) HeadSHA(branch string) (string, error) {
	var resp struct {
		SHA string `json:"sha"`
	}
	if err := c.ghJSON(&resp, "api", fmt.Sprintf("repos/%s/commits/%s", c.Repo, escapePath(branch))); err != nil {
		return "", fmt.Errorf("fetch commit %s: %w", branch, err)
	}
	if !hex40Re.MatchString(resp.SHA) {
		return "", fmt.Errorf("invalid commit sha for %s: %q", branch, resp.SHA)
	}
	return resp.SHA, nil
}

func (c *GHClient) commitTreeSHA(sha string) (string, error) {
	var resp struct {
		Tree struct {
			SHA string `json:"sha"`
		} `json:"tree"`
	}
	if err := c.ghJSON(&resp, "api", fmt.Sprintf("repos/%s/git/commits/%s", c.Repo, url.PathEscape(sha))); err != nil {
		return "", fmt.Errorf("fetch git commit %s: %w", sha, err)
	}
	if !hex40Re.MatchString(resp.Tree.SHA) {
		return "", fmt.Errorf("invalid tree sha for commit %s: %q", sha, resp.Tree.SHA)
	}
	return resp.Tree.SHA, nil
}

func (c *GHClient) ReleaseTargetTreeSHA(tag string) (string, error) {
	var resp struct {
		TargetCommitish string `json:"target_commitish"`
	}
	if err := c.ghJSON(&resp, "api", fmt.Sprintf("repos/%s/releases/tags/%s", c.Repo, url.PathEscape(tag))); err != nil {
		return "", fmt.Errorf("fetch release %s: %w", tag, err)
	}
	target := resp.TargetCommitish
	if target == "" {
		return "", fmt.Errorf("release %s missing target_commitish", tag)
	}
	if !hex40Re.MatchString(target) {
		var err error
		if target, err = c.HeadSHA(target); err != nil {
			return "", err
		}
	}
	return c.commitTreeSHA(target)
}

func (c *GHClient) BranchTreeSHA(branch string) (string, error) {
	sha, err := c.HeadSHA(branch)
	if err != nil {
		return "", err
	}
	return c.commitTreeSHA(sha)
}
