"""Offline integration tests for scripts/decompile.sh and workflow S3/CI contracts."""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DECOMPILE_SH = REPO_ROOT / "scripts" / "decompile.sh"
WIRE_ORDER_DIR = REPO_ROOT / "scripts" / "wire_order"
WF_DIR = REPO_ROOT / ".github" / "workflows"
EXPECTED_OFFSET = "0x1234ABCD"
PC_CS = (
    "namespace MX.NetworkProtocol\n{\n\tpublic static class ProtocolConverter\n\t{\n"
    f"\t\tpublic int TypeConversion(uint crc, Protocol protocol); // {EXPECTED_OFFSET}-0x1234ABFF\n\t}}\n}}\n"
)


def _write_exec(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _setup_workspace(
    root: Path, *, inspector_exit: int = 0, has_offset: bool = True, wo_mode: str = "ok", real_wo: bool = False
) -> tuple[Path, Path, dict[str, str]]:
    (root / "libil2cpp.so").write_bytes(b"not-a-valid-elf")
    (root / "global-metadata.dat").write_bytes(b"not-valid-metadata")
    trace, gh_out = root / "trace.log", root / "github_output.txt"
    gh_out.write_text("", encoding="utf-8")

    pc_repr = repr(PC_CS if has_offset else "namespace MX.NetworkProtocol {}\n")
    _write_exec(
        root / ".tools" / "Il2CppInspector",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, sys
            from pathlib import Path
            Path("trace.log").open("a").write(json.dumps({{"tool": "Il2CppInspector", "argv": sys.argv[1:]}}) + "\\n")
            if {inspector_exit}: sys.exit({inspector_exit})
            p = Path("DiffableCs/BlueArchive/MX/NetworkProtocol/ProtocolConverter.cs")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text({pc_repr}, encoding="utf-8")
            """
        ),
    )
    if real_wo:
        (root / "scripts").mkdir(parents=True, exist_ok=True)
        os.symlink(WIRE_ORDER_DIR, root / "scripts" / "wire_order")
    else:
        wo = root / "scripts" / "wire_order" / "__main__.py"
        wo.parent.mkdir(parents=True, exist_ok=True)
        wo.write_text(
            textwrap.dedent(
                f"""\
                import json, sys
                from pathlib import Path
                Path("trace.log").open("a").write(json.dumps({{"tool": "wire_order", "argv": sys.argv[1:]}}) + "\\n")
                rep = Path(sys.argv[sys.argv.index("--report") + 1])
                if {wo_mode!r} == "fail":
                    rep.write_text(json.dumps({{"schema": 1, "summary": {{"failed": 1}}, "errors": ["boom"]}}) + "\\n")
                    sys.exit(1)
                rep.write_text(json.dumps({{"schema": 1, "summary": {{"verified": 1, "moved": 0, "skipped": 0, "failed": 0}}}}) + "\\n")
                """
            ),
            encoding="utf-8",
        )
    ek = root / "scripts" / "extract_key.py"
    ek.parent.mkdir(parents=True, exist_ok=True)
    ek.write_text(
        'import json, sys\nfrom pathlib import Path\n'
        'Path("trace.log").open("a").write(json.dumps({"tool": "extract_key", "argv": sys.argv[1:]}) + "\\n")\n'
        'Path(sys.argv[sys.argv.index("--output") + 1]).write_text("KEY\\n")\n',
        encoding="utf-8",
    )
    bin_dir = root / "_bin"
    _write_exec(bin_dir / "python", f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    if shutil.which("rg") is None:
        _write_exec(
            bin_dir / "rg",
            f"#!{sys.executable}\nimport re, sys\n"
            "args = sys.argv[1:]\npat = re.compile(args[0])\n"
            "rep = args[args.index('-r') + 1] if '-r' in args else None\n"
            "hits = [m.group(1) if rep == '$1' else m.group(0) for ln in open(args[-1]) if (m := pat.search(ln.rstrip('\\r\\n')))]\n"
            "for h in hits: print(h)\nsys.exit(0 if hits else 1)\n",
        )
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}", "GITHUB_OUTPUT": str(gh_out), "PYTHONDONTWRITEBYTECODE": "1"}
    return trace, gh_out, env


class DecompileAndWorkflowTests(unittest.TestCase):
    def test_decompile_sh_ordering_and_fail_closed(self) -> None:
        cases = [
            ("ok", {}, 0, ["Il2CppInspector", "wire_order", "extract_key"], True, True),
            ("stub_wo_fail", {"wo_mode": "fail"}, 1, ["Il2CppInspector", "wire_order"], False, False),
            ("real_wo_fail", {"real_wo": True}, 1, ["Il2CppInspector"], False, False),
            ("inspector_fail", {"inspector_exit": 2}, 2, ["Il2CppInspector"], False, False),
            ("missing_offset", {"has_offset": False}, 1, ["Il2CppInspector", "wire_order"], False, False),
        ]
        for label, opts, exp_rc, exp_tools, expect_key, expect_off in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                trace_f, gh_out, env = _setup_workspace(root, **opts)
                proc = subprocess.run(["bash", str(DECOMPILE_SH)], cwd=root, env=env, capture_output=True, text=True, check=False)
                self.assertEqual(proc.returncode, exp_rc, msg=proc.stderr)
                trace = [json.loads(ln) for ln in trace_f.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual([e["tool"] for e in trace], exp_tools)
                self.assertEqual((root / "key.pem").is_file(), expect_key)
                if expect_off:
                    self.assertIn(f"offset={EXPECTED_OFFSET}\n", gh_out.read_text(encoding="utf-8"))
                    self.assertEqual(trace[1]["argv"], ["--binary", "libil2cpp.so", "--metadata", "global-metadata.dat", "--cs", "DiffableCs", "--report", "wire-order.json"])
                else:
                    self.assertEqual(gh_out.read_text(encoding="utf-8"), "")
                if opts.get("real_wo"):
                    rep = json.loads((root / "wire-order.json").read_text(encoding="utf-8"))
                    self.assertGreaterEqual(rep["summary"]["failed"], 1)
                    self.assertTrue(rep.get("errors"))

    def test_workflows_s3_ordering_and_readonly_ci(self) -> None:
        for wf in ("japan.yml", "global.yml"):
            with self.subTest(workflow=wf):
                text = (WF_DIR / wf).read_text(encoding="utf-8")
                self.assertEqual([ln.strip() for ln in text.splitlines() if "zip -r decompiled.zip" in ln], ["zip -r decompiled.zip ./DiffableCs/"])
                dec = "aws s3 cp ./decompiled.zip s3://bluearchive/${{ env.PACKAGE_NAME }}/${{ steps.inspect-apk.outputs.version }}/decompiled.zip"
                wo = "aws s3 cp ./wire-order.json s3://bluearchive/${{ env.PACKAGE_NAME }}/${{ steps.inspect-apk.outputs.version }}/wire-order.json"
                ver = "aws s3 cp ./version.txt s3://bluearchive/${{ env.PACKAGE_NAME }}/version.txt"
                self.assertLess(text.index(dec), text.index(wo))
                self.assertLess(text.index(wo), text.index(ver))

        ci = (WF_DIR / "test-scripts.yml").read_text(encoding="utf-8")
        self.assertIn("contents: read", ci)
        self.assertIn("unittest discover -s scripts/tests", ci)
        self.assertNotIn("aws s3", ci)
        self.assertNotRegex(ci, re.compile(r"\bsecrets\."))


if __name__ == "__main__":
    unittest.main()
