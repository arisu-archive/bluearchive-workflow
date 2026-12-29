package main

import (
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

var resVerRe = regexp.MustCompile(`^[0-9A-Za-z._-]+$`)

// BumpConfig configures a standard dispatch -> update-PR -> release-please-PR -> tag stage.
type BumpConfig struct {
	Stage  string
	Inputs map[string]string
	Branch string
}

func trimLine(s string) string {
	return strings.TrimRight(s, "\r\n")
}

func loadCatalogForStage(c Client, stage string) (*WorkflowCatalog, error) {
	cat, err := c.LoadWorkflowCatalog()
	if err != nil {
		return nil, fmt.Errorf("stage %s: %w", stage, err)
	}
	return cat, nil
}

// RunBumpAndRelease dispatches the stage workflow once, merges any open update PR after its
// pull_request workflows pass, and follows Release Please to return the published release tag.
// When no new update PR exists, it distinguishes an already-released update from a mid-release
// interruption using the merged update PR and GitHub's compare API, reusing the latest release
// without touching unrelated pending release PRs.
func RunBumpAndRelease(c Client, cfg BumpConfig) (string, error) {
	catalog, err := loadCatalogForStage(c, cfg.Stage)
	if err != nil {
		return "", err
	}
	dispatchWF, err := catalog.ResolveDispatch(DispatchRequest{
		Stage:  cfg.Stage,
		Inputs: cfg.Inputs,
	})
	if err != nil {
		return "", err
	}
	prWorkflows, err := catalog.ResolvePRWorkflows(cfg.Stage, "master")
	if err != nil {
		return "", err
	}
	relWorkflow, err := catalog.ResolveReleasePleaseWorkflow(cfg.Stage, "master")
	if err != nil {
		return "", err
	}

	if _, err := c.Dispatch(dispatchWF.ID, cfg.Stage, cfg.Inputs); err != nil {
		return "", err
	}

	updatePR, err := c.FindPR(cfg.Branch, "master")
	if err != nil {
		return "", err
	}

	var updateMergeSHA string
	if updatePR != nil {
		mergeSHA, err := c.MergeCodePR(updatePR, cfg.Stage, prWorkflows)
		if err != nil {
			return "", err
		}
		if err := c.WaitPushWorkflow(relWorkflow, cfg.Stage, mergeSHA, true); err != nil {
			return "", err
		}
		updateMergeSHA = mergeSHA
	} else {
		latestTag, hasLatest, err := c.LatestReleaseTag()
		if err != nil {
			return "", err
		}
		mergedSHA, hasMerged, err := c.FindMergedPR(cfg.Branch, "master")
		if err != nil {
			return "", err
		}
		if !hasMerged {
			if hasLatest {
				fmt.Printf("No update PR for %s; reusing latest release %s.\n", cfg.Stage, latestTag)
				return latestTag, nil
			}
			return "", fmt.Errorf("stage %s: no update PR found and no published release exists", cfg.Stage)
		}
		if hasLatest {
			included, err := c.IsCommitIncluded(latestTag, mergedSHA)
			if err != nil {
				return "", err
			}
			if included {
				fmt.Printf("Update %s already included in %s; reusing.\n", mergedSHA, latestTag)
				return latestTag, nil
			}
		}
		if err := c.WaitPushWorkflow(relWorkflow, cfg.Stage, mergedSHA, false); err != nil {
			return "", err
		}
		updateMergeSHA = mergedSHA
	}

	var relPR *PR
	for attempt := 1; attempt <= 3; attempt++ {
		pr, err := c.FindReleasePR()
		if err != nil {
			return "", err
		}
		if pr != nil {
			relPR = pr
			break
		}
		if attempt < 3 {
			sleep(3 * time.Second)
		}
	}

	if relPR != nil {
		relMergeSHA, err := c.MergeCodePR(relPR, cfg.Stage, prWorkflows)
		if err != nil {
			return "", err
		}
		if err := c.WaitPushWorkflow(relWorkflow, cfg.Stage, relMergeSHA, true); err != nil {
			return "", err
		}
		return c.FindReleaseTagForCommit(relMergeSHA)
	}

	latestTag, hasLatest, err := c.LatestReleaseTag()
	if err != nil {
		return "", err
	}
	if hasLatest {
		included, err := c.IsCommitIncluded(latestTag, updateMergeSHA)
		if err != nil {
			return "", err
		}
		if included {
			return latestTag, nil
		}
	}
	return "", fmt.Errorf("stage %s: no release PR found and merge %s is not included in latest release %q", cfg.Stage, updateMergeSHA, latestTag)
}

func RunFlatbuffers(c Client, ver, branch string) (string, error) {
	return RunBumpAndRelease(c, BumpConfig{
		Stage:  "flatbuffers",
		Inputs: map[string]string{"version": ver},
		Branch: branch,
	})
}

func RunProtos(c Client, ver, fbTag, branch string) (string, error) {
	return RunBumpAndRelease(c, BumpConfig{
		Stage:  "protos",
		Inputs: map[string]string{"version": ver, "flatbuffers_version": fbTag},
		Branch: branch,
	})
}

func RunDAO(c Client, ver, fbTag, branch string) (string, error) {
	return RunBumpAndRelease(c, BumpConfig{
		Stage:  "dao",
		Inputs: map[string]string{"version": ver, "flatbuffers_version": fbTag},
		Branch: branch,
	})
}

func RunEncoder(c Client, client, ver, protosTag string) (string, error) {
	return RunBumpAndRelease(c, BumpConfig{
		Stage: "encoder",
		Inputs: map[string]string{
			"go_package":     client,
			"version":        ver,
			"protos_version": protosTag,
		},
		Branch: fmt.Sprintf("feat/update-%s-table-%s", client, ver),
	})
}

func RunGoClient(c Client, fbTag, protosTag, encTag string) (string, error) {
	return RunBumpAndRelease(c, BumpConfig{
		Stage: "go-client",
		Inputs: map[string]string{
			"flatbuffers_version": fbTag,
			"protos_version":      protosTag,
			"encoder_version":     encTag,
		},
		Branch: fmt.Sprintf("chore/bump-deps-%s-%s-%s", fbTag, protosTag, encTag),
	})
}

// RunAssetsDumper identifies the bump workflow via its bump-flatbuffers repository_dispatch
// declaration, triggers it once with empty workflow_dispatch inputs, merges chore/bump-flatbuffers
// after its CI passes, or returns the post-dispatch master SHA when no PR was opened.
func RunAssetsDumper(c Client) (string, error) {
	catalog, err := loadCatalogForStage(c, "assets-dumper")
	if err != nil {
		return "", err
	}
	dispatchWF, err := catalog.ResolveDispatch(DispatchRequest{
		Stage:                  "assets-dumper",
		RepositoryDispatchType: "bump-flatbuffers",
	})
	if err != nil {
		return "", err
	}
	prWorkflows, err := catalog.ResolvePRWorkflows("assets-dumper", "master")
	if err != nil {
		return "", err
	}

	if _, err := c.Dispatch(dispatchWF.ID, "assets-dumper", nil); err != nil {
		return "", err
	}

	pr, err := c.FindPR("chore/bump-flatbuffers", "master")
	if err != nil {
		return "", err
	}
	if pr != nil {
		return c.MergeCodePR(pr, "assets-dumper", prWorkflows)
	}
	return c.HeadSHA("master")
}

// ResumeData finishes a game version whose data is not out yet. Once it is out, newer patches are
// left to the data repository's own schedule while the key-tool pin is still updated.
func ResumeData(c Client, client, region, ver, goTag, adSHA, tempDir string) error {
	content, found, err := c.RawFile("master", region+".txt")
	if err != nil {
		return err
	}
	if found && strings.HasPrefix(trimLine(content), ver+"-") {
		fmt.Printf("Data for %s is already out as %s.\n", ver, trimLine(content))
		return pinKeyTool(c, client, goTag)
	}
	return RunData(c, client, region, ver, goTag, adSHA, tempDir)
}

func pinKeyTool(c Client, client, goTag string) error {
	ktPath := fmt.Sprintf("key-tools/%s.txt", client)
	content, found, err := c.RawFile("master", ktPath)
	if err != nil {
		return err
	}
	if found && trimLine(content) == goTag {
		return nil
	}

	branch := fmt.Sprintf("chore/bump-%s-key-tool-%s", client, goTag)
	pr, err := c.FindPR(branch, "master")
	if err != nil {
		return err
	}
	if pr == nil {
		catalog, err := loadCatalogForStage(c, "data-key-tool")
		if err != nil {
			return err
		}
		inputs := map[string]string{
			"key_tool": client,
			"version":  goTag,
		}
		dispatchWF, err := catalog.ResolveDispatch(DispatchRequest{
			Stage:  "data-key-tool",
			Inputs: inputs,
		})
		if err != nil {
			return err
		}
		if _, err := c.Dispatch(dispatchWF.ID, "data-key-tool", inputs); err != nil {
			return err
		}
		pr, err = c.FindPR(branch, "master")
		if err != nil {
			return err
		}
	}
	if pr != nil {
		if _, err := c.MergeDataPR(pr, "data-key-tool"); err != nil {
			return err
		}
	}
	return nil
}

func RunData(c Client, client, region, ver, goTag, adSHA, tempDir string) error {
	if err := pinKeyTool(c, client, goTag); err != nil {
		return err
	}

	stage := "data-" + region
	catalog, err := loadCatalogForStage(c, stage)
	if err != nil {
		return err
	}
	inputs := map[string]string{
		"expected_client_version": ver,
		"assets_dumper_version":   adSHA,
	}
	dispatchWF, err := catalog.ResolveDispatch(DispatchRequest{
		Stage:  stage,
		Inputs: inputs,
		Server: region,
	})
	if err != nil {
		return err
	}
	runID, err := c.Dispatch(dispatchWF.ID, stage, inputs)
	if err != nil {
		return err
	}

	resDir, err := os.MkdirTemp(tempDir, "release-chain-*")
	if err != nil {
		return fmt.Errorf("create artifact temp dir: %w", err)
	}
	defer os.RemoveAll(resDir)
	if err := c.DownloadArtifact(runID, "release-chain-result", resDir); err != nil {
		return err
	}
	rawVer, err := os.ReadFile(filepath.Join(resDir, "version.txt"))
	if err != nil {
		return fmt.Errorf("read downloaded version.txt: %w", err)
	}
	resVer := trimLine(string(rawVer))
	if !resVerRe.MatchString(resVer) || !strings.HasPrefix(resVer, ver+"-") {
		return fmt.Errorf("invalid resource version %q for client version %q", resVer, ver)
	}

	assetsPR, err := c.FindPR(fmt.Sprintf("chore/bump-%s-assets-%s", region, resVer), region)
	if err != nil {
		return err
	}
	if assetsPR != nil {
		if _, err := c.MergeDataPR(assetsPR, stage+"-assets"); err != nil {
			return err
		}
	} else {
		relTag := fmt.Sprintf("%s-%s", region, resVer)
		relTree, err := c.ReleaseTargetTreeSHA(relTag)
		if err != nil {
			return err
		}
		regTree, err := c.BranchTreeSHA(region)
		if err != nil {
			return err
		}
		if relTree == "" || relTree != regTree {
			return fmt.Errorf("branch %s tree (%s) does not match release %s tree (%s)", region, regTree, relTag, relTree)
		}
	}

	verPR, err := c.FindPR(fmt.Sprintf("chore/bump-%s-version-%s", region, resVer), "master")
	if err != nil {
		return err
	}
	if verPR != nil {
		if _, err := c.MergeDataPR(verPR, stage+"-version"); err != nil {
			return err
		}
	}
	return nil
}
