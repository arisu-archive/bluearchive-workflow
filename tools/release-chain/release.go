package main

import (
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"time"
)

var (
	apkVerRe = regexp.MustCompile(`^[0-9]+(\.[0-9]+)+$`)
	resVerRe = regexp.MustCompile(`^[0-9A-Za-z._-]+$`)
)

func validateClient(client string) error {
	if client != "arona" && client != "plana" {
		return fmt.Errorf("invalid client: %q", client)
	}
	return nil
}

func validateSemverTag(name, tag string) error {
	if !semverTagRe.MatchString(tag) {
		return fmt.Errorf("invalid %s: %q", name, tag)
	}
	return nil
}

// BumpConfig configures a standard bump-PR -> release-please-PR -> tagged-release stage.
type BumpConfig struct {
	Workflow        string
	Inputs          map[string]string
	Branch          string
	ReleaseWorkflow string
	RequiredChecks  []string
	Matches         func(ref string) (bool, error)
}

func trimLine(s string) string {
	return strings.TrimRight(s, "\r\n")
}

func matchLatestRelease(c Client, matches func(ref string) (bool, error)) (string, bool, error) {
	tag, found, err := c.LatestReleaseTag()
	if err != nil || !found {
		return "", false, err
	}
	ok, err := matches(tag)
	if err != nil || !ok {
		return "", false, err
	}
	return tag, true, nil
}

func ensureMasterMatches(c Client, cfg BumpConfig) error {
	masterOK, err := cfg.Matches("master")
	if err != nil {
		return err
	}
	if !masterOK {
		if _, err := c.Dispatch(cfg.Workflow, cfg.Inputs); err != nil {
			return err
		}
		pr, err := c.FindPR(cfg.Branch, "master")
		if err != nil {
			return err
		}
		if pr != nil {
			mergeSHA, err := c.MergePR(pr, cfg.RequiredChecks)
			if err != nil {
				return err
			}
			return c.WaitPushWorkflow(cfg.ReleaseWorkflow, mergeSHA, true)
		}
		ok, err := cfg.Matches("master")
		if err != nil {
			return err
		}
		if !ok {
			return fmt.Errorf("PR %s -> master not found and master does not match target", cfg.Branch)
		}
	}
	masterSHA, err := c.HeadSHA("master")
	if err != nil {
		return err
	}
	return c.WaitPushWorkflow(cfg.ReleaseWorkflow, masterSHA, false)
}

// RunBumpAndRelease reuses the latest release if it already satisfies cfg.Matches;
// otherwise ensures master matches (via dispatch + PR merge), merges the pending
// release-please PR, and verifies the resulting tag points to the merge commit.
func RunBumpAndRelease(c Client, cfg BumpConfig) (string, error) {
	if tag, ok, err := matchLatestRelease(c, cfg.Matches); err != nil {
		return "", err
	} else if ok {
		fmt.Printf("Latest release %s already satisfies target; reusing.\n", tag)
		return tag, nil
	}

	if err := ensureMasterMatches(c, cfg); err != nil {
		return "", err
	}

	var relPR *PR
	var err error
	for attempt := 1; attempt <= 3; attempt++ {
		relPR, err = c.FindReleasePR()
		if err != nil {
			return "", err
		}
		if relPR != nil {
			break
		}
		if attempt < 3 {
			sleep(3 * time.Second)
		}
	}

	if relPR != nil {
		mergeSHA, err := c.MergePR(relPR, cfg.RequiredChecks)
		if err != nil {
			return "", err
		}
		if err := c.WaitPushWorkflow(cfg.ReleaseWorkflow, mergeSHA, true); err != nil {
			return "", err
		}
		newTag, err := c.VerifyReleaseForMerge(mergeSHA)
		if err != nil {
			return "", err
		}
		ok, err := cfg.Matches(newTag)
		if err != nil {
			return "", err
		}
		if !ok {
			return "", fmt.Errorf("released tag %s does not satisfy target check", newTag)
		}
		return newTag, nil
	}

	if tag, ok, err := matchLatestRelease(c, cfg.Matches); err != nil {
		return "", err
	} else if ok {
		return tag, nil
	}
	return "", fmt.Errorf("no release PR found and latest release does not match target")
}

func RunFlatbuffers(c Client, ver, branch string) (string, error) {
	return RunBumpAndRelease(c, BumpConfig{
		Workflow:        "generate-schema.yml",
		Inputs:          map[string]string{"version": ver},
		Branch:          branch,
		ReleaseWorkflow: "release.yml",
		RequiredChecks:  []string{"verify", "test (3.10)", "test (3.14)"},
		Matches: func(ref string) (bool, error) {
			content, found, err := c.RawFile(ref, "version.txt")
			if err != nil || !found {
				return false, err
			}
			return trimLine(content) == ver, nil
		},
	})
}

func RunProtos(c Client, client, ver, fbTag, branch string) (string, error) {
	fbMod := "github.com/arisu-archive/" + client + "-flatbuffers"
	return RunBumpAndRelease(c, BumpConfig{
		Workflow:        "generate.yml",
		Inputs:          map[string]string{"version": ver, "flatbuffers_version": fbTag},
		Branch:          branch,
		ReleaseWorkflow: "release-please.yml",
		RequiredChecks:  []string{"verify"},
		Matches: func(ref string) (bool, error) {
			content, found, err := c.RawFile(ref, "version.txt")
			if err != nil || !found || trimLine(content) != ver {
				return false, err
			}
			reqs, found, err := c.GoModRequires(ref, "go.mod")
			if err != nil || !found {
				return false, err
			}
			return reqs[fbMod] == fbTag, nil
		},
	})
}

func RunDAO(c Client, client, ver, fbTag, branch string) (string, error) {
	if err := validateClient(client); err != nil {
		return "", err
	}
	if !apkVerRe.MatchString(ver) {
		return "", fmt.Errorf("invalid version: %q", ver)
	}
	if err := validateSemverTag("flatbuffers_version", fbTag); err != nil {
		return "", err
	}
	if branch == "" {
		return "", fmt.Errorf("missing branch")
	}
	fbMod := "github.com/arisu-archive/" + client + "-flatbuffers"
	return RunBumpAndRelease(c, BumpConfig{
		Workflow:        "generate.yml",
		Inputs:          map[string]string{"version": ver, "flatbuffers_version": fbTag},
		Branch:          branch,
		ReleaseWorkflow: "release-please.yml",
		RequiredChecks:  []string{"verify"},
		Matches: func(ref string) (bool, error) {
			content, found, err := c.RawFile(ref, "version.txt")
			if err != nil || !found || trimLine(content) != ver {
				return false, err
			}
			reqs, found, err := c.GoModRequires(ref, "go.mod")
			if err != nil || !found {
				return false, err
			}
			return reqs[fbMod] == fbTag, nil
		},
	})
}

func hasTablegenVersion(content, ver string) bool {
	for line := range strings.SplitSeq(content, "\n") {
		fields := strings.Fields(line)
		if len(fields) >= 3 && fields[0] == "//" && fields[1] == "tablegen-version:" && fields[2] == ver {
			return true
		}
	}
	return false
}

func RunEncoder(c Client, client, ver, protosTag string) (string, error) {
	protosMod := "github.com/arisu-archive/" + client + "-protos"
	tableFile := fmt.Sprintf("pkg/encoder/%s/table_gen.go", client)
	return RunBumpAndRelease(c, BumpConfig{
		Workflow: "bump.yml",
		Inputs: map[string]string{
			"go_package":     client,
			"version":        ver,
			"protos_version": protosTag,
		},
		Branch:          fmt.Sprintf("feat/update-%s-table-%s", client, ver),
		ReleaseWorkflow: "release-please.yml",
		RequiredChecks:  []string{"Runtime library", "Generator tools"},
		Matches: func(ref string) (bool, error) {
			content, found, err := c.RawFile(ref, tableFile)
			if err != nil || !found || !hasTablegenVersion(content, ver) {
				return false, err
			}
			for _, modFile := range []string{"go.mod", "tools/go.mod"} {
				reqs, found, err := c.GoModRequires(ref, modFile)
				if err != nil || !found || reqs[protosMod] != protosTag {
					return false, err
				}
			}
			return true, nil
		},
	})
}

func RunGoClient(c Client, client, fbTag, protosTag, encTag string) (string, error) {
	fbMod := "github.com/arisu-archive/" + client + "-flatbuffers"
	protosMod := "github.com/arisu-archive/" + client + "-protos"
	const encMod = "github.com/arisu-archive/protocol-encoder-go/v2"
	return RunBumpAndRelease(c, BumpConfig{
		Workflow: "bump-deps.yml",
		Inputs: map[string]string{
			"flatbuffers_version": fbTag,
			"protos_version":      protosTag,
			"encoder_version":     encTag,
		},
		Branch:          fmt.Sprintf("chore/bump-deps-%s-%s-%s", fbTag, protosTag, encTag),
		ReleaseWorkflow: "release-please.yml",
		RequiredChecks:  []string{"verify"},
		Matches: func(ref string) (bool, error) {
			reqs, found, err := c.GoModRequires(ref, "go.mod")
			if err != nil || !found {
				return false, err
			}
			return reqs[fbMod] == fbTag && reqs[protosMod] == protosTag && reqs[encMod] == encTag, nil
		},
	})
}

func RunAssetsDumper(c Client, client, fbTag, daoTag string) (string, error) {
	if err := validateClient(client); err != nil {
		return "", err
	}
	if err := validateSemverTag("flatbuffers_version", fbTag); err != nil {
		return "", err
	}
	if err := validateSemverTag("dao_version", daoTag); err != nil {
		return "", err
	}
	fbMod := "github.com/arisu-archive/" + client + "-flatbuffers"
	daoMod := "github.com/arisu-archive/" + client + "-dao"
	matches := func(ref string) (bool, error) {
		reqs, found, err := c.GoModRequires(ref, "go.mod")
		if err != nil || !found {
			return false, err
		}
		return reqs[fbMod] == fbTag && reqs[daoMod] == daoTag, nil
	}

	ok, err := matches("master")
	if err != nil {
		return "", err
	}
	var sha string
	if !ok {
		if _, err := c.Dispatch("bump.yml", map[string]string{
			"region":              client,
			"flatbuffers_version": fbTag,
			"dao_version":         daoTag,
		}); err != nil {
			return "", err
		}
		pr, err := c.FindPR(fmt.Sprintf("chore/bump-%s-deps-%s-%s", client, fbTag, daoTag), "master")
		if err != nil {
			return "", err
		}
		if pr != nil {
			sha, err = c.MergePR(pr, []string{"Run Tests", "Code Quality"})
			if err != nil {
				return "", err
			}
		}
	}
	if sha == "" {
		sha, err = c.HeadSHA("master")
		if err != nil {
			return "", err
		}
	}
	if !hex40Re.MatchString(sha) {
		return "", fmt.Errorf("invalid sha: %q", sha)
	}
	ok, err = matches(sha)
	if err != nil {
		return "", err
	}
	if !ok {
		return "", fmt.Errorf("assets-dumper go.mod at %s does not contain %s-flatbuffers %s and %s-dao %s", sha, client, fbTag, client, daoTag)
	}
	return sha, nil
}

// ResumeData finishes a game version whose data is not out yet. Once it is out, newer patches are
// left to the data repository's own schedule.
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
	if !found {
		return fmt.Errorf("master:%s not found", ktPath)
	}
	if trimLine(content) != goTag {
		if _, err := c.Dispatch("bump-key-tool.yml", map[string]string{
			"key_tool": client,
			"version":  goTag,
		}); err != nil {
			return err
		}
		pr, err := c.FindPR(fmt.Sprintf("chore/bump-%s-key-tool-%s", client, goTag), "master")
		if err != nil {
			return err
		}
		if pr != nil {
			if _, err := c.MergePR(pr, nil); err != nil {
				return err
			}
		}
		content, found, err = c.RawFile("master", ktPath)
		if err != nil {
			return err
		}
		if !found || trimLine(content) != goTag {
			return fmt.Errorf("master:%s is %q, expected %q", ktPath, trimLine(content), goTag)
		}
	}
	return nil
}

func RunData(c Client, client, region, ver, goTag, adSHA, tempDir string) error {
	if err := pinKeyTool(c, client, goTag); err != nil {
		return err
	}

	runID, err := c.Dispatch(region+".yml", map[string]string{
		"expected_client_version": ver,
		"assets_dumper_version":   adSHA,
	})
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
		if _, err := c.MergePR(assetsPR, nil); err != nil {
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
		if _, err := c.MergePR(verPR, nil); err != nil {
			return err
		}
	}

	verPath := region + ".txt"
	content, found, err := c.RawFile("master", verPath)
	if err != nil {
		return err
	}
	if !found || trimLine(content) != resVer {
		return fmt.Errorf("master:%s is %q, expected %q", verPath, trimLine(content), resVer)
	}
	return nil
}
