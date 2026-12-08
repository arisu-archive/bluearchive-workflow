import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"

EXPECTED_DOCTOR_REPOS = [
    "arona-flatbuffers",
    "arona-protos",
    "assets-dumper",
    "bluearchive-data",
    "bluearchive-workflow",
    "go-arona",
    "go-plana",
    "plana-flatbuffers",
    "plana-protos",
    "protocol-encoder-go",
]


def extract_step_block(workflow_text: str, step_name: str) -> str:
    """Return the indented YAML block for a named step under `steps:`."""
    lines = workflow_text.splitlines()
    pattern = re.compile(rf"^(\s*)-\s+name:\s+['\"]?{re.escape(step_name)}['\"]?\s*$")
    for idx, line in enumerate(lines):
        match = pattern.match(line)
        if not match:
            continue
        indent = len(match.group(1))
        block = [line]
        for next_line in lines[idx + 1 :]:
            if next_line.strip() == "":
                block.append(next_line)
                continue
            next_indent = len(next_line) - len(next_line.lstrip(" "))
            if next_indent < indent or (
                next_indent == indent and next_line.lstrip(" ").startswith("-")
            ):
                break
            block.append(next_line)
        return "\n".join(block)
    raise AssertionError(f"Step {step_name!r} not found")


def extract_run_body(step_block: str) -> str:
    """Return the shell script inside a step's `run:` key."""
    lines = step_block.splitlines()
    for idx, line in enumerate(lines):
        match = re.match(r"^(\s*)run:\s*(.*)$", line)
        if not match:
            continue
        key_indent = len(match.group(1))
        rest = match.group(2).strip()
        if rest and not rest.startswith("|") and not rest.startswith(">"):
            return rest
        body_lines: list[str] = []
        for next_line in lines[idx + 1 :]:
            if next_line.strip() == "":
                body_lines.append("")
                continue
            next_indent = len(next_line) - len(next_line.lstrip(" "))
            if next_indent <= key_indent:
                break
            body_lines.append(next_line[key_indent + 2 :])
        return "\n".join(body_lines)
    raise AssertionError("No `run:` found in step block")


class WorkflowTests(unittest.TestCase):
    def test_global_upload_step_uses_upload_script(self) -> None:
        text = (WORKFLOWS_DIR / "global.yml").read_text(encoding="utf-8")
        step_block = extract_step_block(text, "Upload to S3")
        run_body = extract_run_body(step_block)

        self.assertRegex(run_body, r"(?:^|\s)(?:\./)?scripts/upload\.sh\b")
        self.assertNotRegex(text, r"aws s3 cp\s+[^ \n]*version\.txt")
        self.assertNotIn("aws s3 cp", run_body)
        for filename in (
            "offset.txt",
            "output.xapk",
            "libil2cpp.so",
            "global-metadata.dat",
            "decompiled.zip",
            "key.pem",
        ):
            self.assertIn(filename, run_body)
        self.assertNotIn("GameMainConfig.json", run_body)
        self.assertRegex(run_body, r'echo\s+"[^"]+"\s*>\s*offset\.txt')

    def test_japan_upload_step_uses_upload_script(self) -> None:
        text = (WORKFLOWS_DIR / "japan.yml").read_text(encoding="utf-8")
        step_block = extract_step_block(text, "Upload to S3")
        run_body = extract_run_body(step_block)

        self.assertRegex(run_body, r"(?:^|\s)(?:\./)?scripts/upload\.sh\b")
        self.assertNotRegex(text, r"aws s3 cp\s+[^ \n]*version\.txt")
        self.assertNotIn("aws s3 cp", run_body)
        for filename in (
            "output.xapk",
            "libil2cpp.so",
            "global-metadata.dat",
            "offset.txt",
            "decompiled.zip",
            "GameMainConfig.json",
            "key.pem",
        ):
            self.assertIn(filename, run_body)
        self.assertRegex(run_body, r'echo\s+-n\s+"[^"]+"\s*>\s*offset\.txt')

    def test_ci_workflow_contract(self) -> None:
        ci_path = WORKFLOWS_DIR / "ci.yml"
        self.assertTrue(ci_path.is_file(), "Missing .github/workflows/ci.yml")
        text = ci_path.read_text(encoding="utf-8")

        self.assertRegex(text, r"(?m)^on:")
        self.assertIn("pull_request:", text)
        self.assertIn("push:", text)
        self.assertIn("master", text)
        self.assertRegex(text, r"(?m)^  test:")
        self.assertIn("actions/checkout@", text)
        self.assertIn("actions/setup-python@", text)
        self.assertIn("3.14", text)
        self.assertIn("python -m unittest discover -s tests -t . -v", text)
        self.assertIn("actionlint@v1.7.12", text)

    def test_release_chain_doctor_workflow_contract(self) -> None:
        doctor_path = WORKFLOWS_DIR / "release-chain-doctor.yml"
        self.assertTrue(doctor_path.is_file(), "Missing .github/workflows/release-chain-doctor.yml")
        text = doctor_path.read_text(encoding="utf-8")

        self.assertRegex(text, r"(?m)^on:\s*\n\s+workflow_dispatch:\s*$")
        self.assertNotIn("push:", text)
        self.assertNotIn("pull_request:", text)
        self.assertNotIn("schedule:", text)
        self.assertRegex(text, r"(?m)^permissions:\s*\{\s*\}\s*$")
        self.assertIn(
            "actions/create-github-app-token@f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc",
            text,
        )
        self.assertIn("client-id: ${{ vars.RELEASE_CHAIN_APP_CLIENT_ID }}", text)
        self.assertIn("private-key: ${{ secrets.RELEASE_CHAIN_APP_PRIVATE_KEY }}", text)
        self.assertIn("owner: arisu-archive", text)

        for perm_line in (
            "permission-actions: write",
            "permission-checks: read",
            "permission-contents: write",
            "permission-issues: write",
            "permission-pull-requests: write",
            "permission-statuses: read",
        ):
            self.assertIn(perm_line, text)

        token_repos_match = re.search(
            r"^\s*repositories:\s*\|\s*\n((?:\s+[A-Za-z0-9_.-]+\s*\n)+)",
            text,
            re.MULTILINE,
        )
        self.assertIsNotNone(token_repos_match, "repositories block not found in doctor workflow")
        token_repos = sorted(
            line.strip() for line in token_repos_match.group(1).splitlines() if line.strip()
        )
        self.assertEqual(token_repos, EXPECTED_DOCTOR_REPOS)

        expected_heredoc_match = re.search(
            r"expected=\$\(sort <<'EOF'\n(.*?)\n\s*EOF\b",
            text,
            re.DOTALL,
        )
        self.assertIsNotNone(
            expected_heredoc_match, "expected repository heredoc not found in doctor workflow"
        )
        heredoc_repos = sorted(
            line.strip() for line in expected_heredoc_match.group(1).splitlines() if line.strip()
        )
        self.assertEqual(heredoc_repos, EXPECTED_DOCTOR_REPOS)

        self.assertIn(
            "gh api installation/repositories --paginate --jq '.repositories[].name'",
            text,
        )


if __name__ == "__main__":
    unittest.main()
