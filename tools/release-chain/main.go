package main

import (
	"fmt"
	"os"
	"strings"
)

func main() {
	if err := run(os.Args[1:]); err != nil {
		fmt.Fprintf(os.Stderr, "::error::%v\n", err)
		os.Exit(1)
	}
}

type envReader struct{ err error }

func (e *envReader) req(name string) string {
	v := os.Getenv(name)
	if v == "" && e.err == nil {
		e.err = fmt.Errorf("missing required env %s", name)
	}
	return v
}

func run(args []string) error {
	if len(args) != 1 {
		return fmt.Errorf("usage: release-chain <flatbuffers|protos|dao|encoder|go-client|assets-dumper|data>")
	}
	stage := args[0]

	var env envReader
	switch stage {
	case "flatbuffers":
		repo, ver, branch := env.req("TARGET_REPO"), env.req("VER"), env.req("BRANCH")
		if env.err != nil {
			return env.err
		}
		tag, err := RunFlatbuffers(NewGHClient(repo), ver, branch)
		if err != nil {
			return err
		}
		return writeOutput("tag", tag)

	case "protos":
		repo := env.req("TARGET_REPO")
		client, ver := env.req("CLIENT"), env.req("VER")
		fbTag, branch := env.req("FB_TAG"), env.req("BRANCH")
		if env.err != nil {
			return env.err
		}
		tag, err := RunProtos(NewGHClient(repo), client, ver, fbTag, branch)
		if err != nil {
			return err
		}
		return writeOutput("tag", tag)

	case "dao":
		repo := env.req("TARGET_REPO")
		client, ver := env.req("CLIENT"), env.req("VER")
		fbTag, branch := env.req("FB_TAG"), env.req("BRANCH")
		if env.err != nil {
			return env.err
		}
		tag, err := RunDAO(NewGHClient(repo), client, ver, fbTag, branch)
		if err != nil {
			return err
		}
		return writeOutput("tag", tag)

	case "encoder":
		repo, client, ver, protosTag := env.req("TARGET_REPO"), env.req("CLIENT"), env.req("VER"), env.req("PROTOS_TAG")
		if env.err != nil {
			return env.err
		}
		tag, err := RunEncoder(NewGHClient(repo), client, ver, protosTag)
		if err != nil {
			return err
		}
		return writeOutput("tag", tag)

	case "go-client":
		repo := env.req("TARGET_REPO")
		client := env.req("CLIENT")
		fbTag, protosTag, encTag := env.req("FB_TAG"), env.req("PROTOS_TAG"), env.req("ENC_TAG")
		if env.err != nil {
			return env.err
		}
		tag, err := RunGoClient(NewGHClient(repo), client, fbTag, protosTag, encTag)
		if err != nil {
			return err
		}
		return writeOutput("tag", tag)

	case "assets-dumper":
		repo, client, fbTag, daoTag := env.req("TARGET_REPO"), env.req("CLIENT"), env.req("FB_TAG"), env.req("DAO_TAG")
		if env.err != nil {
			return env.err
		}
		sha, err := RunAssetsDumper(NewGHClient(repo), client, fbTag, daoTag)
		if err != nil {
			return err
		}
		return writeOutput("sha", sha)

	case "data":
		repo := env.req("TARGET_REPO")
		client, region, ver := env.req("CLIENT"), env.req("REGION"), env.req("VER")
		goTag, adSHA := env.req("GO_TAG"), env.req("AD_SHA")
		if env.err != nil {
			return env.err
		}
		runData := RunData
		if os.Getenv("RESUME") == "true" {
			runData = ResumeData
		}
		return runData(NewGHClient(repo), client, region, ver, goTag, adSHA, os.Getenv("RUNNER_TEMP"))

	default:
		return fmt.Errorf("unknown stage %q", stage)
	}
}

func writeOutput(key, value string) error {
	if strings.ContainsAny(value, "\r\n") {
		return fmt.Errorf("output %s contains newline", key)
	}
	path := os.Getenv("GITHUB_OUTPUT")
	if path == "" {
		fmt.Printf("%s=%s\n", key, value)
		return nil
	}
	f, err := os.OpenFile(path, os.O_APPEND|os.O_CREATE|os.O_WRONLY, 0o644)
	if err != nil {
		return fmt.Errorf("open GITHUB_OUTPUT: %w", err)
	}
	defer f.Close()
	if _, err := fmt.Fprintf(f, "%s=%s\n", key, value); err != nil {
		return fmt.Errorf("write GITHUB_OUTPUT: %w", err)
	}
	return nil
}
