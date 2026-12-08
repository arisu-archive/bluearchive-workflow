import http.server
import json
import os
import stat
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "extract_version.sh"

STUB_CURL_SCRIPT = """#!/usr/bin/env python3
import json
import os
import sys

args = sys.argv[1:]
log_path = os.environ.get("STUB_CURL_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\\n")

status = int(os.environ.get("STUB_CURL_STATUS", "200"))
body = os.environ.get("STUB_CURL_BODY", "")
force_exit = os.environ.get("STUB_CURL_EXIT")

out_path = None
write_out = None
fail_flag = False

i = 0
while i < len(args):
    arg = args[i]
    if arg in ("-o", "--output") and i + 1 < len(args):
        out_path = args[i + 1]
        i += 2
        continue
    if arg in ("-w", "--write-out") and i + 1 < len(args):
        write_out = args[i + 1]
        i += 2
        continue
    if arg in ("-f", "--fail"):
        fail_flag = True
    i += 1

if force_exit is not None:
    if write_out is not None:
        sys.stdout.write(write_out.replace("%{http_code}", "000"))
    sys.stderr.write(f"curl: ({force_exit}) simulated network failure\\n")
    sys.exit(int(force_exit))

if fail_flag and status >= 400:
    if out_path is not None:
        with open(out_path, "wb") as fh:
            fh.write(b"")
    if write_out is not None:
        sys.stdout.write(write_out.replace("%{http_code}", str(status)))
    sys.stderr.write(f"curl: (22) The requested URL returned error: {status}\\n")
    sys.exit(22)

if out_path is not None:
    with open(out_path, "wb") as fh:
        fh.write(body.encode("utf-8"))
else:
    sys.stdout.write(body)

if write_out is not None:
    sys.stdout.write(write_out.replace("%{http_code}", str(status)))
sys.exit(0)
"""


def parse_github_output(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.exists():
        return result
    for line in path.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            result[key] = value
    return result


class ExtractVersionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self._tmp.name)
        self.bin_dir = self.workdir / "bin"
        self.bin_dir.mkdir()
        self.github_output = self.workdir / "github_output.txt"
        self.github_output.write_text("", encoding="utf-8")
        self.curl_log = self.workdir / "curl_calls.jsonl"

        curl_stub = self.bin_dir / "curl"
        curl_stub.write_text(STUB_CURL_SCRIPT, encoding="utf-8")
        curl_stub.chmod(curl_stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write_output_json(self, payload: object) -> None:
        (self.workdir / "output.json").write_text(json.dumps(payload), encoding="utf-8")

    def run_script(
        self,
        package: str = "com.nexon.bluearchive",
        force_update: str = "false",
        blacklist: str | None = None,
        *,
        use_stub_curl: bool = True,
        extra_env: dict[str, str] | None = None,
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, str], list[list[str]]]:
        env = os.environ.copy()
        if use_stub_curl:
            env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
            env["STUB_CURL_LOG"] = str(self.curl_log)
        env["GITHUB_OUTPUT"] = str(self.github_output)
        if extra_env:
            env.update(extra_env)

        cmd = ["bash", str(SCRIPT_PATH), package, force_update]
        if blacklist is not None:
            cmd.append(blacklist)

        proc = subprocess.run(
            cmd,
            cwd=self.workdir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        outputs = parse_github_output(self.github_output)
        calls: list[list[str]] = []
        if self.curl_log.exists():
            calls = [
                json.loads(line)
                for line in self.curl_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        return proc, outputs, calls

    def test_http_522_error_body_fails_without_skip_false(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        proc, outputs, calls = self.run_script(
            extra_env={
                "STUB_CURL_STATUS": "522",
                "STUB_CURL_BODY": "error code: 522",
            }
        )
        self.assertNotEqual(proc.returncode, 0, msg=f"stdout={proc.stdout!r} stderr={proc.stderr!r}")
        self.assertNotEqual(outputs.get("skip"), "false")
        self.assertIn("::error", proc.stdout + proc.stderr)
        self.assertEqual(len(calls), 1)
        args = calls[0]
        for flag in ("-sS", "--fail", "--location", "--retry-all-errors"):
            self.assertIn(flag, args)
        self.assertIn("--retry", args)
        self.assertEqual(args[args.index("--retry") + 1], "3")
        self.assertIn("--connect-timeout", args)
        self.assertEqual(args[args.index("--connect-timeout") + 1], "15")
        self.assertIn("--max-time", args)
        self.assertEqual(args[args.index("--max-time") + 1], "60")

    def test_http_200_html_body_fails(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        proc, outputs, _ = self.run_script(
            extra_env={
                "STUB_CURL_STATUS": "200",
                "STUB_CURL_BODY": "<html><body>502 Bad Gateway</body></html>",
            }
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotEqual(outputs.get("skip"), "false")
        self.assertIn("::error", proc.stdout + proc.stderr)

    def test_http_200_empty_body_fails(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        proc, outputs, _ = self.run_script(
            extra_env={
                "STUB_CURL_STATUS": "200",
                "STUB_CURL_BODY": "",
            }
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotEqual(outputs.get("skip"), "false")
        self.assertIn("::error", proc.stdout + proc.stderr)

    def test_http_200_multiline_body_fails(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        proc, outputs, _ = self.run_script(
            extra_env={
                "STUB_CURL_STATUS": "200",
                "STUB_CURL_BODY": "1.96.484093\n1.96.484094\n",
            }
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotEqual(outputs.get("skip"), "false")
        self.assertIn("::error", proc.stdout + proc.stderr)

    def test_http_200_with_trailing_newline_compares_equal(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        for suffix in ("\n", "\r\n", "\r", ""):
            with self.subTest(suffix=repr(suffix)):
                self.github_output.write_text("", encoding="utf-8")
                proc, outputs, _ = self.run_script(
                    extra_env={
                        "STUB_CURL_STATUS": "200",
                        "STUB_CURL_BODY": f"1.96.484093{suffix}",
                    }
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
                self.assertEqual(outputs.get("version"), "1.96.484093")
                self.assertEqual(outputs.get("skip"), "true")

    def test_http_200_different_version_proceeds(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        proc, outputs, _ = self.run_script(
            extra_env={
                "STUB_CURL_STATUS": "200",
                "STUB_CURL_BODY": "1.96.474931",
            }
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(outputs.get("version"), "1.96.484093")
        self.assertEqual(outputs.get("skip"), "false")

    def test_http_404_treated_as_new_version(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        proc, outputs, _ = self.run_script(
            extra_env={
                "STUB_CURL_STATUS": "404",
                "STUB_CURL_BODY": "Not Found",
            }
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(outputs.get("version"), "1.96.484093")
        self.assertEqual(outputs.get("skip"), "false")

    def test_http_404_still_honors_blacklist(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        proc, outputs, _ = self.run_script(
            blacklist="1.95.0,1.96.484093",
            extra_env={
                "STUB_CURL_STATUS": "404",
                "STUB_CURL_BODY": "Not Found",
            },
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(outputs.get("skip"), "true")

    def test_http_500_fails(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        proc, outputs, _ = self.run_script(
            extra_env={
                "STUB_CURL_STATUS": "500",
                "STUB_CURL_BODY": "Internal Server Error",
            }
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotEqual(outputs.get("skip"), "false")
        self.assertIn("::error", proc.stdout + proc.stderr)

    def test_curl_network_error_fails(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        proc, outputs, _ = self.run_script(
            extra_env={
                "STUB_CURL_EXIT": "7",
            }
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotEqual(outputs.get("skip"), "false")
        self.assertIn("::error", proc.stdout + proc.stderr)

    def test_missing_output_json_skips(self) -> None:
        proc, outputs, calls = self.run_script()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(outputs.get("skip"), "true")
        self.assertEqual(calls, [])

    def test_crawler_empty_version_skips(self) -> None:
        self.write_output_json([{"version": ""}])
        proc, outputs, calls = self.run_script()
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(outputs.get("skip"), "true")
        self.assertEqual(calls, [])

    def test_crawler_invalid_version_fails(self) -> None:
        for bad_version in ("error code: 522", "196", "1.96.abc"):
            for force in ("false", "true"):
                with self.subTest(bad_version=bad_version, force=force):
                    self.github_output.write_text("", encoding="utf-8")
                    self.curl_log.unlink(missing_ok=True)
                    self.write_output_json([{"version": bad_version}])
                    proc, outputs, calls = self.run_script(force_update=force)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertNotEqual(outputs.get("skip"), "false")
                    self.assertEqual(calls, [])

    def test_force_update_skips_version_check(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        proc, outputs, calls = self.run_script(force_update="true")
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(outputs.get("version"), "1.96.484093")
        self.assertEqual(outputs.get("skip"), "false")
        self.assertEqual(calls, [])

    def test_blacklist_skips_matching_version(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        proc, outputs, _ = self.run_script(
            blacklist="1.95.400000,1.96.484093",
            extra_env={
                "STUB_CURL_STATUS": "200",
                "STUB_CURL_BODY": "1.96.474931",
            },
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(outputs.get("skip"), "true")

    def test_blacklist_non_matching_proceeds(self) -> None:
        self.write_output_json([{"version": "1.96.484093"}])
        proc, outputs, _ = self.run_script(
            blacklist="1.95.400000,1.96.400000",
            extra_env={
                "STUB_CURL_STATUS": "200",
                "STUB_CURL_BODY": "1.96.474931",
            },
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(outputs.get("version"), "1.96.484093")
        self.assertEqual(outputs.get("skip"), "false")

    def test_version_base_url_with_real_curl(self) -> None:
        responses: dict[str, tuple[int, bytes]] = {
            "/com.nexon.bluearchive/version.txt": (200, b"1.96.484093\n"),
            "/com.example.html/version.txt": (200, b"<html>error</html>"),
        }
        requested_paths: list[str] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                requested_paths.append(self.path)
                status, body = responses.get(self.path, (404, b"not found"))
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{port}"
            self.write_output_json([{"version": "1.96.484093"}])

            proc, outputs, _ = self.run_script(
                package="com.nexon.bluearchive",
                use_stub_curl=False,
                extra_env={"VERSION_BASE_URL": base_url},
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            self.assertEqual(outputs.get("skip"), "true")
            self.assertIn("/com.nexon.bluearchive/version.txt", requested_paths)

            self.github_output.write_text("", encoding="utf-8")
            proc, outputs, _ = self.run_script(
                package="com.example.html",
                use_stub_curl=False,
                extra_env={"VERSION_BASE_URL": base_url},
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertNotEqual(outputs.get("skip"), "false")
            self.assertIn("/com.example.html/version.txt", requested_paths)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
