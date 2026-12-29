package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os/exec"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

var (
	sleep             = time.Sleep
	runGH             = execGH
	hex40Re           = regexp.MustCompile(`^[0-9a-f]{40}$`)
	watchRunMaxPolls  = 720
	waitChecksMaxPoll = 240
)

// PR identifies an open pull request by number, exact head commit SHA, and branches.
type PR struct {
	Number  int
	HeadSHA string
	HeadRef string
	BaseRef string
}

// Client abstracts GitHub operations for a single target repository.
type Client interface {
	RawFile(ref, path string) (content string, found bool, err error)
	LoadWorkflowCatalog() (*WorkflowCatalog, error)
	Dispatch(workflowID int64, stage string, inputs map[string]string) (runID int64, err error)
	WaitPushWorkflow(workflow DiscoveredWorkflow, stage, sha string, required bool) error
	FindPR(branch, base string) (*PR, error)
	FindMergedPR(branch, base string) (mergeSHA string, found bool, err error)
	FindReleasePR() (*PR, error)
	MergeCodePR(pr *PR, stage string, expected []DiscoveredWorkflow) (mergeSHA string, err error)
	MergeDataPR(pr *PR, stage string) (mergeSHA string, err error)
	LatestReleaseTag() (tag string, found bool, err error)
	IsCommitIncluded(baseRef, headSHA string) (bool, error)
	FindReleaseTagForCommit(mergeSHA string) (tag string, err error)
	DownloadArtifact(runID int64, name, destDir string) error
	ReleaseTargetTreeSHA(tag string) (string, error)
	BranchTreeSHA(branch string) (string, error)
	HeadSHA(branch string) (string, error)
}

type repoRef struct {
	FullName string `json:"full_name"`
	URL      string `json:"url"`
}

func (r *repoRef) matchesRepo(fullName string) bool {
	if r == nil {
		return false
	}
	if r.FullName != "" {
		return strings.EqualFold(r.FullName, fullName)
	}
	if r.URL != "" {
		return strings.HasSuffix(strings.ToLower(strings.TrimRight(r.URL, "/")), strings.ToLower("/repos/"+fullName))
	}
	return false
}

type prBranchRef struct {
	Ref  string   `json:"ref"`
	SHA  string   `json:"sha"`
	Repo *repoRef `json:"repo"`
}

type restLabel struct {
	Name string `json:"name"`
}

type restPR struct {
	Number         int         `json:"number"`
	State          string      `json:"state"`
	Draft          bool        `json:"draft"`
	MergedAt       *time.Time  `json:"merged_at"`
	MergeCommitSHA string      `json:"merge_commit_sha"`
	Head           prBranchRef `json:"head"`
	Base           prBranchRef `json:"base"`
	Labels         []restLabel `json:"labels"`
}

func (p restPR) toPR() PR {
	return PR{
		Number:  p.Number,
		HeadSHA: p.Head.SHA,
		HeadRef: p.Head.Ref,
		BaseRef: p.Base.Ref,
	}
}

type runPullRef struct {
	Number int         `json:"number"`
	Head   prBranchRef `json:"head"`
	Base   prBranchRef `json:"base"`
}

type workflowRun struct {
	ID             int64        `json:"id"`
	WorkflowID     int64        `json:"workflow_id"`
	Event          string       `json:"event"`
	Status         string       `json:"status"`
	Conclusion     string       `json:"conclusion"`
	HTMLURL        string       `json:"html_url"`
	RunNumber      int64        `json:"run_number"`
	RunAttempt     int          `json:"run_attempt"`
	HeadBranch     string       `json:"head_branch"`
	HeadSHA        string       `json:"head_sha"`
	HeadRepository *repoRef     `json:"head_repository"`
	PullRequests   []runPullRef `json:"pull_requests"`
}

type ghAPIError struct {
	stderr string
	err    error
}

func (e *ghAPIError) Error() string {
	msg := strings.TrimSpace(e.stderr)
	if msg == "" {
		return e.err.Error()
	}
	return fmt.Sprintf("%v (%s)", e.err, msg)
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
	return &GHClient{Repo: repo, runGH: runGH}
}

func (c *GHClient) owner() string {
	owner, _, ok := strings.Cut(c.Repo, "/")
	if !ok || owner == "" {
		return "arisu-archive"
	}
	return owner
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

func decodeJSONStream[T any](out string) ([]T, error) {
	dec := json.NewDecoder(strings.NewReader(out))
	var items []T
	for {
		var page T
		if err := dec.Decode(&page); errors.Is(err, io.EOF) {
			break
		} else if err != nil {
			return nil, err
		}
		items = append(items, page)
	}
	return items, nil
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

// LoadWorkflowCatalog reads all .github/workflows YAML files from master and joins them with active Actions workflows.
func (c *GHClient) LoadWorkflowCatalog() (*WorkflowCatalog, error) {
	commitSHA, err := c.HeadSHA("master")
	if err != nil {
		return nil, fmt.Errorf("repo %s: resolve master SHA for workflow discovery: %w", c.Repo, err)
	}

	var entries []struct {
		Type string `json:"type"`
		Name string `json:"name"`
		Path string `json:"path"`
	}
	contentsEP := fmt.Sprintf("repos/%s/contents/.github/workflows?ref=%s", c.Repo, url.QueryEscape(commitSHA))
	if err := c.ghJSON(&entries, "api", contentsEP); err != nil {
		return nil, fmt.Errorf("repo %s@%s: list .github/workflows: %w", c.Repo, commitSHA, err)
	}

	var filePaths []string
	for _, e := range entries {
		if e.Type != "file" {
			continue
		}
		lower := strings.ToLower(e.Name)
		if strings.HasSuffix(lower, ".yml") || strings.HasSuffix(lower, ".yaml") {
			filePaths = append(filePaths, e.Path)
		}
	}
	slices.Sort(filePaths)
	if len(filePaths) == 0 {
		return nil, fmt.Errorf("repo %s@%s: no workflow files in .github/workflows", c.Repo, commitSHA)
	}

	files := make([]WorkflowFile, 0, len(filePaths))
	for _, p := range filePaths {
		content, found, err := c.RawFile(commitSHA, p)
		if err != nil {
			return nil, fmt.Errorf("repo %s@%s: read workflow %s: %w", c.Repo, commitSHA, p, err)
		}
		if !found {
			return nil, fmt.Errorf("repo %s@%s: workflow file %s not found", c.Repo, commitSHA, p)
		}
		files = append(files, WorkflowFile{Path: p, Content: content})
	}

	out, err := c.gh("api", "--paginate", fmt.Sprintf("repos/%s/actions/workflows?per_page=100", c.Repo))
	if err != nil {
		return nil, fmt.Errorf("repo %s: list GitHub Actions workflows: %w", c.Repo, err)
	}
	pages, err := decodeJSONStream[struct {
		Workflows []ActionsWorkflow `json:"workflows"`
	}](out)
	if err != nil {
		return nil, fmt.Errorf("repo %s: decode GitHub Actions workflows: %w", c.Repo, err)
	}
	var actions []ActionsWorkflow
	for _, p := range pages {
		actions = append(actions, p.Workflows...)
	}

	return BuildWorkflowCatalog(c.Repo, commitSHA, files, actions)
}

func (c *GHClient) runURL(runID int64, htmlURL string) string {
	if htmlURL != "" {
		return htmlURL
	}
	return fmt.Sprintf("https://github.com/%s/actions/runs/%d", c.Repo, runID)
}

// WatchRun polls a known workflow run ID while pending and requires conclusion == "success".
func (c *GHClient) WatchRun(runID int64, stage string) error {
	if runID <= 0 {
		return fmt.Errorf("repo %s stage %s: invalid workflow run id: %d", c.Repo, stage, runID)
	}
	endpoint := fmt.Sprintf("repos/%s/actions/runs/%d", c.Repo, runID)
	var lastStatus, lastURL string

	for poll := 1; poll <= watchRunMaxPolls; poll++ {
		var run workflowRun
		if err := c.ghJSON(&run, "api", endpoint); err != nil {
			return fmt.Errorf("repo %s stage %s: fetch run %d (%s): %w",
				c.Repo, stage, runID, c.runURL(runID, lastURL), err)
		}
		if run.HTMLURL != "" {
			lastURL = run.HTMLURL
		}
		lastStatus = run.Status
		if run.Status == "completed" {
			if run.Conclusion == "success" {
				return nil
			}
			conclusion := run.Conclusion
			if conclusion == "" {
				conclusion = "null"
			}
			return fmt.Errorf("repo %s stage %s: workflow run %d (%s) concluded %s",
				c.Repo, stage, runID, c.runURL(runID, lastURL), conclusion)
		}
		if poll == 1 || poll%12 == 0 {
			fmt.Printf("Waiting for %s run %d (%s): status=%s\n", c.Repo, runID, c.runURL(runID, lastURL), run.Status)
		}
		if poll < watchRunMaxPolls {
			sleep(10 * time.Second)
		}
	}
	return fmt.Errorf("repo %s stage %s: timed out waiting for workflow run %d (%s) (last status=%q)",
		c.Repo, stage, runID, c.runURL(runID, lastURL), lastStatus)
}

// Dispatch triggers a workflow_dispatch run once by numeric workflow ID and tracks the returned run ID.
func (c *GHClient) Dispatch(workflowID int64, stage string, inputs map[string]string) (int64, error) {
	if workflowID <= 0 {
		return 0, fmt.Errorf("repo %s stage %s: invalid workflow id %d", c.Repo, stage, workflowID)
	}
	args := []string{
		"api", "-X", "POST",
		fmt.Sprintf("repos/%s/actions/workflows/%d/dispatches", c.Repo, workflowID),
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
		return 0, fmt.Errorf("repo %s stage %s: dispatch workflow %d: %w", c.Repo, stage, workflowID, err)
	}
	if resp.WorkflowRunID <= 0 {
		return 0, fmt.Errorf("repo %s stage %s: dispatch workflow %d returned no workflow_run_id", c.Repo, stage, workflowID)
	}
	if err := c.WatchRun(resp.WorkflowRunID, stage); err != nil {
		return 0, err
	}
	return resp.WorkflowRunID, nil
}

func isNewerRun(a, b workflowRun) bool {
	if a.RunNumber != b.RunNumber {
		return a.RunNumber > b.RunNumber
	}
	if a.RunAttempt != b.RunAttempt {
		return a.RunAttempt > b.RunAttempt
	}
	return a.ID > b.ID
}

// WaitPushWorkflow waits for the Release Please workflow run triggered by pushing sha to master.
func (c *GHClient) WaitPushWorkflow(workflow DiscoveredWorkflow, stage, sha string, required bool) error {
	if workflow.ID <= 0 {
		return fmt.Errorf("repo %s stage %s: invalid push workflow id %d", c.Repo, stage, workflow.ID)
	}
	if !hex40Re.MatchString(sha) {
		return fmt.Errorf("repo %s stage %s: invalid push sha %q", c.Repo, stage, sha)
	}
	attempts := 1
	if required {
		attempts = 12
	}
	endpoint := fmt.Sprintf(
		"repos/%s/actions/workflows/%d/runs?event=push&branch=master&head_sha=%s&per_page=100",
		c.Repo, workflow.ID, url.QueryEscape(sha),
	)
	for attempt := 1; attempt <= attempts; attempt++ {
		out, err := c.gh("api", "--paginate", endpoint)
		if err != nil {
			return fmt.Errorf("repo %s stage %s: list push runs for workflow %s (id=%d)@%s: %w",
				c.Repo, stage, workflow.Path, workflow.ID, sha, err)
		}
		pages, err := decodeJSONStream[struct {
			WorkflowRuns []workflowRun `json:"workflow_runs"`
		}](out)
		if err != nil {
			return fmt.Errorf("repo %s stage %s: decode push runs for workflow %s (id=%d)@%s: %w",
				c.Repo, stage, workflow.Path, workflow.ID, sha, err)
		}
		var latest *workflowRun
		for _, page := range pages {
			for _, r := range page.WorkflowRuns {
				if r.WorkflowID != workflow.ID || r.Event != "push" || r.HeadBranch != "master" || r.HeadSHA != sha {
					continue
				}
				if r.HeadRepository != nil && !r.HeadRepository.matchesRepo(c.Repo) {
					continue
				}
				if latest == nil || isNewerRun(r, *latest) {
					cp := r
					latest = &cp
				}
			}
		}
		if latest != nil && latest.ID > 0 {
			return c.WatchRun(latest.ID, stage)
		}
		if attempt < attempts {
			sleep(5 * time.Second)
		}
	}
	if required {
		return fmt.Errorf("repo %s stage %s: workflow %s (id=%d) did not start for push master@%s",
			c.Repo, stage, workflow.Path, workflow.ID, sha)
	}
	return nil
}

func (c *GHClient) listPRs(endpoint string) ([]restPR, error) {
	out, err := c.gh("api", "--paginate", endpoint)
	if err != nil {
		return nil, err
	}
	pages, err := decodeJSONStream[[]restPR](out)
	if err != nil {
		return nil, err
	}
	var prs []restPR
	for _, p := range pages {
		prs = append(prs, p...)
	}
	return prs, nil
}

func (c *GHClient) FindPR(branch, base string) (*PR, error) {
	endpoint := fmt.Sprintf(
		"repos/%s/pulls?state=open&base=%s&head=%s&per_page=100",
		c.Repo, url.QueryEscape(base), url.QueryEscape(c.owner()+":"+branch),
	)
	for attempt := 1; attempt <= 3; attempt++ {
		prs, err := c.listPRs(endpoint)
		if err != nil {
			return nil, fmt.Errorf("list PRs for %s -> %s: %w", branch, base, err)
		}
		var matches []PR
		for _, p := range prs {
			if p.State != "open" || p.Draft {
				continue
			}
			if !p.Head.Repo.matchesRepo(c.Repo) || !p.Base.Repo.matchesRepo(c.Repo) {
				continue
			}
			if p.Head.Ref == branch && p.Base.Ref == base {
				matches = append(matches, p.toPR())
			}
		}
		if len(matches) > 1 {
			return nil, fmt.Errorf("multiple open PRs found for %s -> %s (%d)", branch, base, len(matches))
		}
		if len(matches) == 1 {
			return &matches[0], nil
		}
		if attempt < 3 {
			sleep(3 * time.Second)
		}
	}
	return nil, nil
}

func (c *GHClient) FindMergedPR(branch, base string) (string, bool, error) {
	endpoint := fmt.Sprintf(
		"repos/%s/pulls?state=closed&base=%s&head=%s&per_page=100",
		c.Repo, url.QueryEscape(base), url.QueryEscape(c.owner()+":"+branch),
	)
	prs, err := c.listPRs(endpoint)
	if err != nil {
		return "", false, fmt.Errorf("list closed PRs for %s -> %s: %w", branch, base, err)
	}
	var best *restPR
	for i := range prs {
		p := &prs[i]
		if p.MergedAt == nil || !hex40Re.MatchString(p.MergeCommitSHA) {
			continue
		}
		if !p.Head.Repo.matchesRepo(c.Repo) || !p.Base.Repo.matchesRepo(c.Repo) {
			continue
		}
		if p.Head.Ref != branch || p.Base.Ref != base {
			continue
		}
		if best == nil || p.MergedAt.After(*best.MergedAt) || (p.MergedAt.Equal(*best.MergedAt) && p.Number > best.Number) {
			best = p
		}
	}
	if best == nil {
		return "", false, nil
	}
	return best.MergeCommitSHA, true, nil
}

func isPendingReleasePR(p restPR, repo string) bool {
	if p.State != "open" || p.Draft {
		return false
	}
	if !p.Head.Repo.matchesRepo(repo) || !p.Base.Repo.matchesRepo(repo) {
		return false
	}
	if p.Base.Ref != "master" || !strings.HasPrefix(p.Head.Ref, "release-please--") {
		return false
	}
	hasPending, hasTagged := false, false
	for _, l := range p.Labels {
		switch l.Name {
		case "autorelease: pending":
			hasPending = true
		case "autorelease: tagged":
			hasTagged = true
		}
	}
	return hasPending && !hasTagged
}

func (c *GHClient) FindReleasePR() (*PR, error) {
	endpoint := fmt.Sprintf("repos/%s/pulls?state=open&base=master&per_page=100", c.Repo)
	prs, err := c.listPRs(endpoint)
	if err != nil {
		return nil, fmt.Errorf("list release PRs: %w", err)
	}
	var matches []PR
	for _, p := range prs {
		if isPendingReleasePR(p, c.Repo) {
			matches = append(matches, p.toPR())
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

func runPullMatchesPR(rp runPullRef, repo string, pr *PR) bool {
	if rp.Number != pr.Number {
		return false
	}
	if rp.Head.SHA != "" && rp.Head.SHA != pr.HeadSHA {
		return false
	}
	if rp.Head.Ref != "" && rp.Head.Ref != pr.HeadRef {
		return false
	}
	if rp.Base.Ref != "" && rp.Base.Ref != pr.BaseRef {
		return false
	}
	if rp.Head.Repo != nil && !rp.Head.Repo.matchesRepo(repo) {
		return false
	}
	if rp.Base.Repo != nil && !rp.Base.Repo.matchesRepo(repo) {
		return false
	}
	return true
}

func evaluatePRWorkflowRuns(repo, stage string, pr *PR, expected []DiscoveredWorkflow, runs []workflowRun) (done bool, pending []string, err error) {
	expectedByID := make(map[int64]DiscoveredWorkflow, len(expected))
	hasRequired := false
	for _, w := range expected {
		expectedByID[w.ID] = w
		if w.Required {
			hasRequired = true
		}
	}

	latestByWF := make(map[int64]workflowRun, len(expected))
	for _, r := range runs {
		if _, wanted := expectedByID[r.WorkflowID]; !wanted {
			continue
		}
		if r.Event != "pull_request" || r.HeadSHA != pr.HeadSHA || r.HeadBranch != pr.HeadRef {
			continue
		}
		if r.HeadRepository != nil && !r.HeadRepository.matchesRepo(repo) {
			continue
		}
		if len(r.PullRequests) > 0 {
			matched := false
			for _, rp := range r.PullRequests {
				if runPullMatchesPR(rp, repo, pr) {
					matched = true
					break
				}
			}
			if !matched {
				continue
			}
		}
		if cur, ok := latestByWF[r.WorkflowID]; !ok || isNewerRun(r, cur) {
			latestByWF[r.WorkflowID] = r
		}
	}

	for _, w := range expected {
		cur, ok := latestByWF[w.ID]
		if !ok {
			if w.Required {
				pending = append(pending, fmt.Sprintf("%s(id=%d)=missing", w.Path, w.ID))
			}
			continue
		}
		urlStr := cur.HTMLURL
		if urlStr == "" && cur.ID > 0 {
			urlStr = fmt.Sprintf("https://github.com/%s/actions/runs/%d", repo, cur.ID)
		}
		if cur.Status != "completed" {
			pending = append(pending, fmt.Sprintf("%s(id=%d)=%s(run=%d %s)", w.Path, w.ID, cur.Status, cur.ID, urlStr))
			continue
		}
		if cur.Conclusion != "success" {
			conclusion := cur.Conclusion
			if conclusion == "" {
				conclusion = "null"
			}
			return false, nil, fmt.Errorf("repo %s stage %s PR #%d (%s): required workflow %s (id=%d) run %d (%s) concluded %s",
				repo, stage, pr.Number, pr.HeadSHA, w.Path, w.ID, cur.ID, urlStr, conclusion)
		}
	}
	if !hasRequired && len(latestByWF) == 0 {
		pending = append(pending, "pull_request=missing")
	}
	return len(pending) == 0, pending, nil
}

func (c *GHClient) WaitPRWorkflowRuns(pr *PR, stage string, expected []DiscoveredWorkflow) error {
	if len(expected) == 0 {
		return fmt.Errorf("repo %s stage %s: no expected PR workflows provided", c.Repo, stage)
	}
	endpoint := fmt.Sprintf("repos/%s/actions/runs?event=pull_request&head_sha=%s&per_page=100", c.Repo, url.QueryEscape(pr.HeadSHA))
	var lastPending string
	for attempt := 1; attempt <= waitChecksMaxPoll; attempt++ {
		out, err := c.gh("api", "--paginate", endpoint)
		if err != nil {
			return fmt.Errorf("repo %s stage %s PR #%d (%s): fetch pull_request runs: %w", c.Repo, stage, pr.Number, pr.HeadSHA, err)
		}
		pages, err := decodeJSONStream[struct {
			WorkflowRuns []workflowRun `json:"workflow_runs"`
		}](out)
		if err != nil {
			return fmt.Errorf("repo %s stage %s PR #%d (%s): decode pull_request runs: %w", c.Repo, stage, pr.Number, pr.HeadSHA, err)
		}
		var runs []workflowRun
		for _, p := range pages {
			runs = append(runs, p.WorkflowRuns...)
		}
		done, pending, err := evaluatePRWorkflowRuns(c.Repo, stage, pr, expected, runs)
		if err != nil || done {
			return err
		}
		lastPending = strings.Join(pending, ",")
		if attempt == 1 || attempt%12 == 0 {
			fmt.Printf("Waiting for required workflows on %s PR #%d (%s): %s\n", c.Repo, pr.Number, pr.HeadSHA, lastPending)
		}
		if attempt < waitChecksMaxPoll {
			sleep(5 * time.Second)
		}
	}
	return fmt.Errorf("repo %s stage %s: timed out waiting for required workflows on PR #%d (%s): %s",
		c.Repo, stage, pr.Number, pr.HeadSHA, lastPending)
}

func (c *GHClient) mergePR(number int, headSHA, stage string) (string, error) {
	var resp struct {
		Merged bool   `json:"merged"`
		SHA    string `json:"sha"`
	}
	err := c.ghJSON(&resp,
		"api", "-X", "PUT", fmt.Sprintf("repos/%s/pulls/%d/merge", c.Repo, number),
		"-f", "sha="+headSHA, "-f", "merge_method=squash",
	)
	if err != nil {
		return "", fmt.Errorf("repo %s stage %s: merge PR #%d@%s: %w", c.Repo, stage, number, headSHA, err)
	}
	if !resp.Merged || !hex40Re.MatchString(resp.SHA) {
		return "", fmt.Errorf("repo %s stage %s: merge PR #%d@%s failed: merged=%v sha=%q", c.Repo, stage, number, headSHA, resp.Merged, resp.SHA)
	}
	return resp.SHA, nil
}

// MergeCodePR waits for all expected pull_request workflows on pr.HeadSHA and squash-merges with exact head SHA.
func (c *GHClient) MergeCodePR(pr *PR, stage string, expected []DiscoveredWorkflow) (string, error) {
	if pr == nil || pr.Number <= 0 || !hex40Re.MatchString(pr.HeadSHA) || pr.HeadRef == "" || pr.BaseRef == "" {
		return "", fmt.Errorf("repo %s stage %s: invalid PR to merge: %+v", c.Repo, stage, pr)
	}
	if err := c.WaitPRWorkflowRuns(pr, stage, expected); err != nil {
		return "", err
	}
	return c.mergePR(pr.Number, pr.HeadSHA, stage)
}

// MergeDataPR squash-merges a pure data repository PR with exact head SHA.
func (c *GHClient) MergeDataPR(pr *PR, stage string) (string, error) {
	if pr == nil || pr.Number <= 0 || !hex40Re.MatchString(pr.HeadSHA) {
		return "", fmt.Errorf("repo %s stage %s: invalid data PR to merge: %+v", c.Repo, stage, pr)
	}
	return c.mergePR(pr.Number, pr.HeadSHA, stage)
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
	if resp.TagName == "" {
		return "", false, nil
	}
	return resp.TagName, true, nil
}

// IsCommitIncluded reports whether headSHA is already contained in baseRef using GitHub's compare API.
func (c *GHClient) IsCommitIncluded(baseRef, headSHA string) (bool, error) {
	var resp struct {
		Status string `json:"status"`
	}
	endpoint := fmt.Sprintf("repos/%s/compare/%s...%s", c.Repo, url.PathEscape(baseRef), url.PathEscape(headSHA))
	if err := c.ghJSON(&resp, "api", endpoint); err != nil {
		return false, fmt.Errorf("compare %s...%s: %w", baseRef, headSHA, err)
	}
	switch resp.Status {
	case "identical", "behind":
		return true, nil
	case "ahead", "diverged":
		return false, nil
	default:
		return false, fmt.Errorf("compare %s...%s: unexpected status %q", baseRef, headSHA, resp.Status)
	}
}

// FindReleaseTagForCommit finds the published GitHub Release tag pointing to mergeSHA.
func (c *GHClient) FindReleaseTagForCommit(mergeSHA string) (string, error) {
	if !hex40Re.MatchString(mergeSHA) {
		return "", fmt.Errorf("invalid merge sha: %q", mergeSHA)
	}
	for attempt := 1; attempt <= 12; attempt++ {
		var releases []struct {
			TagName         string `json:"tag_name"`
			TargetCommitish string `json:"target_commitish"`
			Draft           bool   `json:"draft"`
		}
		if err := c.ghJSON(&releases, "api", fmt.Sprintf("repos/%s/releases?per_page=20", c.Repo)); err != nil {
			return "", fmt.Errorf("list releases: %w", err)
		}
		for _, r := range releases {
			if r.Draft || r.TagName == "" {
				continue
			}
			if r.TargetCommitish == mergeSHA {
				return r.TagName, nil
			}
			if !hex40Re.MatchString(r.TargetCommitish) {
				sha, err := c.HeadSHA(r.TagName)
				if err != nil {
					return "", err
				}
				if sha == mergeSHA {
					return r.TagName, nil
				}
			}
		}
		if attempt < 12 {
			sleep(5 * time.Second)
		}
	}
	return "", fmt.Errorf("release tag not found for merge commit %s", mergeSHA)
}

func (c *GHClient) DownloadArtifact(runID int64, name, destDir string) error {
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
