import base64
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "upload.sh"

STUB_AWS_SCRIPT = """#!/usr/bin/env python3
import base64
import json
import os
import sys

args = sys.argv[1:]
log_path = os.environ["STUB_AWS_LOG"]
fail_on = os.environ.get("STUB_AWS_FAIL_ON", "")

content_b64 = None
if len(args) >= 4 and args[0] == "s3" and args[1] == "cp":
    src = args[2]
    if os.path.isfile(src):
        with open(src, "rb") as fh:
            content_b64 = base64.b64encode(fh.read()).decode("ascii")

with open(log_path, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"args": args, "content_b64": content_b64}) + "\\n")

if len(args) >= 4 and args[0] == "s3" and args[1] == "cp" and not os.path.isfile(args[2]):
    sys.stderr.write(f"fatal error: An error occurred (404) when calling s3 cp: {args[2]} not found\\n")
    sys.exit(1)

if fail_on and any(fail_on in a for a in args):
    sys.stderr.write(f"simulated aws failure on {fail_on}\\n")
    sys.exit(1)

sys.exit(0)
"""


class UploadScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.workdir = Path(self._tmp.name)
        self.bin_dir = self.workdir / "bin"
        self.bin_dir.mkdir()
        self.aws_log = self.workdir / "aws_calls.jsonl"

        aws_stub = self.bin_dir / "aws"
        aws_stub.write_text(STUB_AWS_SCRIPT, encoding="utf-8")
        aws_stub.chmod(aws_stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        for name in (
            "offset.txt",
            "output.xapk",
            "libil2cpp.so",
            "global-metadata.dat",
            "decompiled.zip",
            "GameMainConfig.json",
            "key.pem",
        ):
            (self.workdir / name).write_text(f"payload:{name}", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def run_upload(
        self,
        args: list[str],
        *,
        fail_on: str = "",
    ) -> tuple[subprocess.CompletedProcess[str], list[dict[str, object]]]:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        env["STUB_AWS_LOG"] = str(self.aws_log)
        if fail_on:
            env["STUB_AWS_FAIL_ON"] = fail_on

        proc = subprocess.run(
            ["bash", str(SCRIPT_PATH), *args],
            cwd=self.workdir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        calls: list[dict[str, object]] = []
        if self.aws_log.exists():
            calls = [
                json.loads(line)
                for line in self.aws_log.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
        return proc, calls

    def test_global_uploads_files_then_version_txt_last_without_newline(self) -> None:
        files = [
            "./offset.txt",
            "./output.xapk",
            "./libil2cpp.so",
            "./global-metadata.dat",
            "./decompiled.zip",
            "./key.pem",
        ]
        proc, calls = self.run_upload(["com.nexon.bluearchive", "1.96.484093", *files])
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(len(calls), len(files) + 1)

        expected_destinations = [
            "s3://bluearchive/com.nexon.bluearchive/1.96.484093/offset.txt",
            "s3://bluearchive/com.nexon.bluearchive/1.96.484093/output.xapk",
            "s3://bluearchive/com.nexon.bluearchive/1.96.484093/libil2cpp.so",
            "s3://bluearchive/com.nexon.bluearchive/1.96.484093/global-metadata.dat",
            "s3://bluearchive/com.nexon.bluearchive/1.96.484093/decompiled.zip",
            "s3://bluearchive/com.nexon.bluearchive/1.96.484093/key.pem",
            "s3://bluearchive/com.nexon.bluearchive/version.txt",
        ]
        actual_destinations = [call["args"][3] for call in calls]
        self.assertEqual(actual_destinations, expected_destinations)

        for call in calls:
            self.assertEqual(call["args"][:2], ["s3", "cp"])

        version_call = calls[-1]
        self.assertIsNotNone(version_call["content_b64"])
        uploaded_version_bytes = base64.b64decode(version_call["content_b64"])
        self.assertEqual(uploaded_version_bytes, b"1.96.484093")

    def test_japan_uploads_game_main_config_and_version_last(self) -> None:
        files = [
            "./output.xapk",
            "./libil2cpp.so",
            "./global-metadata.dat",
            "./offset.txt",
            "./decompiled.zip",
            "./GameMainConfig.json",
            "./key.pem",
        ]
        proc, calls = self.run_upload(["com.YostarJP.BlueArchive", "1.75.479435", *files])
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(len(calls), len(files) + 1)
        self.assertEqual(
            calls[5]["args"][3],
            "s3://bluearchive/com.YostarJP.BlueArchive/1.75.479435/GameMainConfig.json",
        )
        self.assertEqual(
            calls[-1]["args"][3],
            "s3://bluearchive/com.YostarJP.BlueArchive/version.txt",
        )
        self.assertEqual(base64.b64decode(calls[-1]["content_b64"]), b"1.75.479435")

    def test_failed_decompiled_zip_stops_before_version_txt(self) -> None:
        files = [
            "./offset.txt",
            "./output.xapk",
            "./libil2cpp.so",
            "./global-metadata.dat",
            "./decompiled.zip",
            "./key.pem",
        ]
        proc, calls = self.run_upload(
            ["com.nexon.bluearchive", "1.96.484093", *files],
            fail_on="decompiled.zip",
        )
        self.assertNotEqual(proc.returncode, 0)
        destinations = [call["args"][3] for call in calls]
        self.assertNotIn("s3://bluearchive/com.nexon.bluearchive/version.txt", destinations)
        self.assertNotIn("s3://bluearchive/com.nexon.bluearchive/1.96.484093/key.pem", destinations)
        self.assertEqual(
            destinations[-1],
            "s3://bluearchive/com.nexon.bluearchive/1.96.484093/decompiled.zip",
        )

    def test_invalid_version_exits_2_before_any_upload(self) -> None:
        for bad_version in ("error code: 522", "196", "1.96.484093\n", "../bad", ""):
            with self.subTest(bad_version=bad_version):
                self.aws_log.unlink(missing_ok=True)
                proc, calls = self.run_upload(
                    ["com.nexon.bluearchive", bad_version, "./offset.txt"]
                )
                self.assertEqual(proc.returncode, 2, msg=proc.stdout + proc.stderr)
                self.assertEqual(calls, [])

    def test_missing_files_exits_2(self) -> None:
        proc, calls = self.run_upload(["com.nexon.bluearchive", "1.96.484093"])
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(calls, [])

    def test_invalid_package_exits_2_before_any_upload(self) -> None:
        for bad_pkg in ("", "../bad", "a/b", "com.nexon bluearchive", ".", ".."):
            with self.subTest(bad_pkg=bad_pkg):
                self.aws_log.unlink(missing_ok=True)
                proc, calls = self.run_upload([bad_pkg, "1.96.484093", "./offset.txt"])
                self.assertEqual(proc.returncode, 2, msg=proc.stdout + proc.stderr)
                self.assertEqual(calls, [])

    def test_nonexistent_file_exits_2_before_any_upload(self) -> None:
        for file_args in (
            ["./does-not-exist.zip"],
            ["./offset.txt", "./does-not-exist.zip"],
            ["./offset.txt", ""],
        ):
            with self.subTest(file_args=file_args):
                self.aws_log.unlink(missing_ok=True)
                (self.workdir / "version.txt").unlink(missing_ok=True)
                proc, calls = self.run_upload(
                    ["com.nexon.bluearchive", "1.96.484093", *file_args]
                )
                self.assertEqual(proc.returncode, 2, msg=proc.stdout + proc.stderr)
                self.assertEqual(calls, [])
                self.assertFalse((self.workdir / "version.txt").exists())

    def test_files_with_spaces_upload_intact_before_version_txt(self) -> None:
        spaced_dir = self.workdir / "sub dir"
        spaced_dir.mkdir()
        spaced_file = spaced_dir / "my asset file.txt"
        spaced_file.write_text("spaced payload", encoding="utf-8")

        proc, calls = self.run_upload(
            ["com.nexon.bluearchive", "1.96.484093", "./offset.txt", "./sub dir/my asset file.txt"]
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertEqual(len(calls), 3)
        self.assertEqual(
            calls[1]["args"],
            [
                "s3",
                "cp",
                "./sub dir/my asset file.txt",
                "s3://bluearchive/com.nexon.bluearchive/1.96.484093/my asset file.txt",
            ],
        )
        self.assertEqual(base64.b64decode(calls[1]["content_b64"]), b"spaced payload")
        self.assertEqual(
            calls[-1]["args"][3],
            "s3://bluearchive/com.nexon.bluearchive/version.txt",
        )
        self.assertEqual(base64.b64decode(calls[-1]["content_b64"]), b"1.96.484093")


if __name__ == "__main__":
    unittest.main()
