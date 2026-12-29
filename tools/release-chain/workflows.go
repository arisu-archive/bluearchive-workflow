package main

import (
	"fmt"
	"path"
	"slices"
	"strings"

	"go.yaml.in/yaml/v4"
)

// WorkflowFile holds a workflow YAML file fetched from a pinned commit.
type WorkflowFile struct {
	Path    string
	Content string
}

// ActionsWorkflow mirrors an entry from GET /repos/{owner}/{repo}/actions/workflows.
type ActionsWorkflow struct {
	ID    int64  `json:"id"`
	Name  string `json:"name"`
	Path  string `json:"path"`
	State string `json:"state"`
}

// DispatchInputDecl describes one declared workflow_dispatch input.
type DispatchInputDecl struct {
	Name       string
	Required   bool
	HasDefault bool
}

// PullRequestTrigger describes a workflow's pull_request trigger filters.
type PullRequestTrigger struct {
	Enabled        bool
	Branches       []string
	BranchesIgnore []string
	Paths          []string
	PathsIgnore    []string
	Types          []string
}

// PushTrigger describes a workflow's push trigger filters.
type PushTrigger struct {
	Enabled        bool
	Branches       []string
	BranchesIgnore []string
	Tags           []string
	TagsIgnore     []string
}

// JobDecl holds minimal static metadata extracted from a workflow job.
type JobDecl struct {
	Uses                 string
	WithServer           string
	HasReleasePleaseStep bool
}

// ParsedWorkflow holds static trigger and job metadata extracted from a workflow YAML.
type ParsedWorkflow struct {
	Name                    string
	HasWorkflowDispatch     bool
	DispatchInputs          map[string]DispatchInputDecl
	RepositoryDispatchTypes []string
	PullRequest             PullRequestTrigger
	Push                    PushTrigger
	Jobs                    []JobDecl
}

// DiscoveredWorkflow binds a parsed workflow declaration to its active Actions API registration.
type DiscoveredWorkflow struct {
	ID       int64
	Path     string
	Name     string
	State    string
	Required bool
	Decl     ParsedWorkflow
}

// WorkflowCatalog holds all workflow declarations discovered at a pinned commit.
type WorkflowCatalog struct {
	Repo      string
	CommitSHA string
	Workflows []DiscoveredWorkflow
	byPath    map[string]int
}

// DispatchRequest selects a unique active workflow_dispatch entry.
type DispatchRequest struct {
	Stage                  string
	Inputs                 map[string]string
	Server                 string
	RepositoryDispatchType string
}

type stringList []string

func (s *stringList) UnmarshalYAML(n *yaml.Node) error {
	if n == nil || n.Kind == 0 || n.Tag == "!!null" {
		*s = nil
		return nil
	}
	var one string
	if err := n.Decode(&one); err == nil {
		if one = strings.TrimSpace(one); one != "" {
			*s = []string{one}
		}
		return nil
	}
	var list []string
	if err := n.Decode(&list); err != nil {
		return err
	}
	out := make([]string, 0, len(list))
	for _, item := range list {
		if item = strings.TrimSpace(item); item != "" {
			out = append(out, item)
		}
	}
	*s = out
	return nil
}

type workflowOn struct {
	HasWorkflowDispatch     bool
	DispatchInputs          map[string]DispatchInputDecl
	RepositoryDispatchTypes []string
	PullRequest             PullRequestTrigger
	Push                    PushTrigger
}

func (o *workflowOn) UnmarshalYAML(n *yaml.Node) error {
	if n == nil || n.Kind == 0 || n.Tag == "!!null" {
		return nil
	}
	var list stringList
	if err := n.Decode(&list); err == nil {
		for _, ev := range list {
			switch ev {
			case "workflow_dispatch":
				o.HasWorkflowDispatch = true
				if o.DispatchInputs == nil {
					o.DispatchInputs = map[string]DispatchInputDecl{}
				}
			case "pull_request":
				o.PullRequest.Enabled = true
			case "push":
				o.Push.Enabled = true
			}
		}
		return nil
	}

	var events map[string]yaml.Node
	if err := n.Decode(&events); err != nil {
		return err
	}
	if ev, ok := events["workflow_dispatch"]; ok {
		o.HasWorkflowDispatch = true
		o.DispatchInputs = map[string]DispatchInputDecl{}
		if ev.Kind != 0 && ev.Tag != "!!null" {
			var wd struct {
				Inputs map[string]struct {
					Required bool `yaml:"required"`
					Default  any  `yaml:"default"`
				} `yaml:"inputs"`
			}
			if err := ev.Decode(&wd); err != nil {
				return err
			}
			for name, in := range wd.Inputs {
				o.DispatchInputs[name] = DispatchInputDecl{
					Name:       name,
					Required:   in.Required,
					HasDefault: in.Default != nil,
				}
			}
		}
	}
	if ev, ok := events["repository_dispatch"]; ok && ev.Kind != 0 && ev.Tag != "!!null" {
		var rd struct {
			Types stringList `yaml:"types"`
		}
		if err := ev.Decode(&rd); err != nil {
			return err
		}
		o.RepositoryDispatchTypes = rd.Types
	}
	if ev, ok := events["pull_request"]; ok {
		o.PullRequest.Enabled = true
		if ev.Kind != 0 && ev.Tag != "!!null" {
			var pr struct {
				Branches       stringList `yaml:"branches"`
				BranchesIgnore stringList `yaml:"branches-ignore"`
				Paths          stringList `yaml:"paths"`
				PathsIgnore    stringList `yaml:"paths-ignore"`
				Types          stringList `yaml:"types"`
			}
			if err := ev.Decode(&pr); err != nil {
				return err
			}
			o.PullRequest.Branches = pr.Branches
			o.PullRequest.BranchesIgnore = pr.BranchesIgnore
			o.PullRequest.Paths = pr.Paths
			o.PullRequest.PathsIgnore = pr.PathsIgnore
			o.PullRequest.Types = pr.Types
		}
	}
	if ev, ok := events["push"]; ok {
		o.Push.Enabled = true
		if ev.Kind != 0 && ev.Tag != "!!null" {
			var push struct {
				Branches       stringList `yaml:"branches"`
				BranchesIgnore stringList `yaml:"branches-ignore"`
				Tags           stringList `yaml:"tags"`
				TagsIgnore     stringList `yaml:"tags-ignore"`
			}
			if err := ev.Decode(&push); err != nil {
				return err
			}
			o.Push.Branches = push.Branches
			o.Push.BranchesIgnore = push.BranchesIgnore
			o.Push.Tags = push.Tags
			o.Push.TagsIgnore = push.TagsIgnore
		}
	}
	return nil
}

type rawWorkflow struct {
	Name string                `yaml:"name"`
	On   workflowOn            `yaml:"on"`
	Jobs map[string]rawJobDecl `yaml:"jobs"`
}

type rawJobDecl struct {
	Uses  string         `yaml:"uses"`
	With  map[string]any `yaml:"with"`
	Steps []struct {
		Uses string `yaml:"uses"`
	} `yaml:"steps"`
}

func normalizeWorkflowPath(p string) string {
	p = strings.TrimSpace(p)
	p = strings.TrimPrefix(p, "./")
	p = strings.TrimPrefix(p, "/")
	return path.Clean(p)
}

func isReleasePleaseAction(uses string) bool {
	action, ref, ok := strings.Cut(strings.TrimSpace(uses), "@")
	return ok && strings.TrimSpace(ref) != "" && strings.EqualFold(strings.TrimSpace(action), "googleapis/release-please-action")
}

// ParseWorkflowYAML extracts triggers and minimal job metadata from a GitHub Actions workflow YAML.
func ParseWorkflowYAML(content string) (ParsedWorkflow, error) {
	if strings.TrimSpace(content) == "" {
		return ParsedWorkflow{}, fmt.Errorf("empty workflow YAML")
	}
	var raw rawWorkflow
	if err := yaml.Unmarshal([]byte(content), &raw); err != nil {
		return ParsedWorkflow{}, fmt.Errorf("decode workflow YAML: %w", err)
	}

	jobs := make([]JobDecl, 0, len(raw.Jobs))
	for _, j := range raw.Jobs {
		jd := JobDecl{Uses: strings.TrimSpace(j.Uses)}
		if s, ok := j.With["server"].(string); ok {
			s = strings.TrimSpace(s)
			if s != "" && !strings.Contains(s, "${{") {
				jd.WithServer = s
			}
		}
		for _, step := range j.Steps {
			if isReleasePleaseAction(step.Uses) {
				jd.HasReleasePleaseStep = true
				break
			}
		}
		jobs = append(jobs, jd)
	}

	return ParsedWorkflow{
		Name:                    strings.TrimSpace(raw.Name),
		HasWorkflowDispatch:     raw.On.HasWorkflowDispatch,
		DispatchInputs:          raw.On.DispatchInputs,
		RepositoryDispatchTypes: raw.On.RepositoryDispatchTypes,
		PullRequest:             raw.On.PullRequest,
		Push:                    raw.On.Push,
		Jobs:                    jobs,
	}, nil
}

// BuildWorkflowCatalog parses workflow files from a pinned commit and joins them with active Actions workflow IDs by path.
func BuildWorkflowCatalog(repo, commitSHA string, files []WorkflowFile, actions []ActionsWorkflow) (*WorkflowCatalog, error) {
	if len(files) == 0 {
		return nil, fmt.Errorf("repo %s@%s: no workflow files found", repo, commitSHA)
	}
	activeByPath := make(map[string]map[int64]ActionsWorkflow, len(actions))
	for _, aw := range actions {
		if aw.State != "active" || aw.ID <= 0 {
			continue
		}
		norm := normalizeWorkflowPath(aw.Path)
		if norm == "" {
			continue
		}
		if activeByPath[norm] == nil {
			activeByPath[norm] = map[int64]ActionsWorkflow{}
		}
		activeByPath[norm][aw.ID] = aw
	}

	sortedFiles := slices.Clone(files)
	slices.SortFunc(sortedFiles, func(a, b WorkflowFile) int {
		return strings.Compare(normalizeWorkflowPath(a.Path), normalizeWorkflowPath(b.Path))
	})

	cat := &WorkflowCatalog{
		Repo:      repo,
		CommitSHA: commitSHA,
		Workflows: make([]DiscoveredWorkflow, 0, len(sortedFiles)),
		byPath:    make(map[string]int, len(sortedFiles)),
	}
	for _, f := range sortedFiles {
		norm := normalizeWorkflowPath(f.Path)
		if _, dup := cat.byPath[norm]; dup {
			return nil, fmt.Errorf("repo %s@%s: duplicate workflow file path %s", repo, commitSHA, norm)
		}
		parsed, err := ParseWorkflowYAML(f.Content)
		if err != nil {
			return nil, fmt.Errorf("repo %s@%s: parse %s: %w", repo, commitSHA, norm, err)
		}
		dw := DiscoveredWorkflow{
			Path: norm,
			Name: parsed.Name,
			Decl: parsed,
		}
		if byID := activeByPath[norm]; len(byID) > 1 {
			ids := make([]int64, 0, len(byID))
			for id := range byID {
				ids = append(ids, id)
			}
			slices.Sort(ids)
			return nil, fmt.Errorf("repo %s@%s: ambiguous active GitHub Actions workflows for %s (ids=%v)", repo, commitSHA, norm, ids)
		} else if len(byID) == 1 {
			for _, aw := range byID {
				dw.ID = aw.ID
				dw.State = aw.State
				if dw.Name == "" {
					dw.Name = aw.Name
				}
			}
		}
		cat.byPath[norm] = len(cat.Workflows)
		cat.Workflows = append(cat.Workflows, dw)
	}
	return cat, nil
}

func (w DiscoveredWorkflow) isActive() bool {
	return w.State == "active" && w.ID > 0
}

func dispatchInputsMatch(w DiscoveredWorkflow, inputs map[string]string) bool {
	for k := range inputs {
		if _, ok := w.Decl.DispatchInputs[k]; !ok {
			return false
		}
	}
	for name, decl := range w.Decl.DispatchInputs {
		if decl.Required && !decl.HasDefault {
			if _, ok := inputs[name]; !ok {
				return false
			}
		}
	}
	return true
}

func workflowServer(w DiscoveredWorkflow) (string, bool) {
	var found string
	for _, j := range w.Decl.Jobs {
		if j.Uses == "" || j.WithServer == "" {
			continue
		}
		if found != "" && found != j.WithServer {
			return "", false
		}
		found = j.WithServer
	}
	return found, found != ""
}

// ResolveDispatch finds the unique active workflow_dispatch workflow matching req.
func (c *WorkflowCatalog) ResolveDispatch(req DispatchRequest) (DiscoveredWorkflow, error) {
	var matches []DiscoveredWorkflow
	for _, w := range c.Workflows {
		if !w.isActive() || !w.Decl.HasWorkflowDispatch {
			continue
		}
		if !dispatchInputsMatch(w, req.Inputs) {
			continue
		}
		if req.RepositoryDispatchType != "" && !slices.Contains(w.Decl.RepositoryDispatchTypes, req.RepositoryDispatchType) {
			continue
		}
		if req.Server != "" {
			srv, ok := workflowServer(w)
			if !ok || srv != req.Server {
				continue
			}
		}
		matches = append(matches, w)
	}

	if len(matches) == 0 {
		return DiscoveredWorkflow{}, fmt.Errorf("repo %s stage %s: no active workflow_dispatch entry matches request", c.Repo, req.Stage)
	}
	if len(matches) > 1 {
		paths := make([]string, len(matches))
		for i, m := range matches {
			paths[i] = fmt.Sprintf("%s(id=%d)", m.Path, m.ID)
		}
		return DiscoveredWorkflow{}, fmt.Errorf("repo %s stage %s: ambiguous workflow_dispatch entries: %s", c.Repo, req.Stage, strings.Join(paths, ", "))
	}
	return matches[0], nil
}

func isRequiredPRWorkflow(w DiscoveredWorkflow, baseBranch string) bool {
	trig := w.Decl.PullRequest
	if len(trig.Paths) > 0 || len(trig.PathsIgnore) > 0 || len(trig.BranchesIgnore) > 0 {
		return false
	}
	if len(trig.Types) > 0 && (!slices.Contains(trig.Types, "opened") || !slices.Contains(trig.Types, "synchronize")) {
		return false
	}
	if len(trig.Branches) == 0 {
		return true
	}
	for _, b := range trig.Branches {
		if strings.HasPrefix(b, "!") {
			return false
		}
	}
	return slices.Contains(trig.Branches, baseBranch)
}

// ResolvePRWorkflows returns all active pull_request workflows, marking unconditional baseBranch
// workflows as Required while keeping conditional workflows so any returned run is still honored.
func (c *WorkflowCatalog) ResolvePRWorkflows(stage, baseBranch string) ([]DiscoveredWorkflow, error) {
	var matched []DiscoveredWorkflow
	for _, w := range c.Workflows {
		if !w.isActive() || !w.Decl.PullRequest.Enabled {
			continue
		}
		w.Required = isRequiredPRWorkflow(w, baseBranch)
		matched = append(matched, w)
	}
	if len(matched) == 0 {
		return nil, fmt.Errorf("repo %s stage %s: no active pull_request workflows found for base %q", c.Repo, stage, baseBranch)
	}
	slices.SortFunc(matched, func(a, b DiscoveredWorkflow) int {
		if cmp := strings.Compare(a.Path, b.Path); cmp != 0 {
			return cmp
		}
		if a.ID < b.ID {
			return -1
		}
		if a.ID > b.ID {
			return 1
		}
		return 0
	})
	return matched, nil
}

func (c *WorkflowCatalog) workflowUsesReleasePlease(w DiscoveredWorkflow, visited map[string]bool) bool {
	if visited[w.Path] {
		return false
	}
	visited[w.Path] = true
	for _, j := range w.Decl.Jobs {
		if j.HasReleasePleaseStep {
			return true
		}
		if strings.HasPrefix(j.Uses, "./.github/workflows/") {
			if idx, ok := c.byPath[normalizeWorkflowPath(j.Uses)]; ok {
				if c.workflowUsesReleasePlease(c.Workflows[idx], visited) {
					return true
				}
			}
		}
	}
	return false
}

// ResolveReleasePleaseWorkflow returns the unique active push-to-branch workflow invoking googleapis/release-please-action.
func (c *WorkflowCatalog) ResolveReleasePleaseWorkflow(stage, branch string) (DiscoveredWorkflow, error) {
	var matches []DiscoveredWorkflow
	for _, w := range c.Workflows {
		if !w.isActive() || !w.Decl.Push.Enabled {
			continue
		}
		trig := w.Decl.Push
		if len(trig.Branches) == 0 && len(trig.BranchesIgnore) == 0 && (len(trig.Tags) > 0 || len(trig.TagsIgnore) > 0) {
			continue
		}
		if len(trig.Branches) > 0 && !slices.Contains(trig.Branches, branch) {
			continue
		}
		if slices.Contains(trig.BranchesIgnore, branch) {
			continue
		}
		if !c.workflowUsesReleasePlease(w, map[string]bool{}) {
			continue
		}
		matches = append(matches, w)
	}
	if len(matches) == 0 {
		return DiscoveredWorkflow{}, fmt.Errorf("repo %s stage %s: no push-to-%s release-please workflow found", c.Repo, stage, branch)
	}
	if len(matches) > 1 {
		paths := make([]string, len(matches))
		for i, m := range matches {
			paths[i] = fmt.Sprintf("%s(id=%d)", m.Path, m.ID)
		}
		return DiscoveredWorkflow{}, fmt.Errorf("repo %s stage %s: ambiguous push-to-%s release-please workflows: %s", c.Repo, stage, branch, strings.Join(paths, ", "))
	}
	return matches[0], nil
}
