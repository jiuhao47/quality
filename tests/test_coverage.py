"""The same explicit request must have one outcome in all three interfaces."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from test_mcp import INIT, rpc

ENTRY = Path(__file__).resolve().parents[1] / "quality"


class CoverageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.command = [ENTRY, "--project", self.root]
        (self.root / "README.md").write_text("# Title\n")
        (self.root / "a.py").write_text("x = 1\n")

    def reports(self, mode, files, code, checked, capability=None):
        state = ("passed", "issues", "incomplete")[code]
        reports = []
        for flag in ("--json", "--compact"):
            args = [*self.command, mode, flag]
            if capability:
                args += ["--capability", capability]
            result = subprocess.run(
                [*args, "--", *files], text=True, capture_output=True, timeout=120
            )
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
            reports.append(json.loads(result.stdout))
        arguments = {"files": files, "mode": mode}
        if capability:
            arguments["capabilities"] = [capability]
        request = {"name": "quality_check", "arguments": arguments}
        result = subprocess.run(
            [*self.command, "mcp"],
            input=rpc("initialize", INIT) + rpc("tools/call", request, 2),
            text=True,
            capture_output=True,
            check=True,
            timeout=120,
        )
        messages = {m["id"]: m for m in map(json.loads, result.stdout.splitlines())}
        reply = messages[2]["result"]
        self.assertEqual(reply["isError"], code == 2, reply)
        reports.append(reply["structuredContent"])
        for report in reports:
            self.assertEqual((report["status"], report["checked"]), (state, checked), report)
        return reports

    def test_explicit_inapplicable_and_excluded_without_docker(self):
        (self.root / "quality.toml").write_text('[quality]\nexclude = ["a.py"]\n')
        for mode, file in (("type-check", "README.md"), ("check", "a.py")):
            with self.subTest(mode=mode):
                full, compact, tool = self.reports(mode, [file], 2, 0)
                self.assertEqual(full["files"][0]["file"], file)
                self.assertEqual(full["files"][0]["reason"], compact["skipped"][0]["reason"])
                self.assertEqual(compact["skipped"], tool["skipped"])

    def test_late_binary_marker_does_not_count_as_coverage(self):
        (self.root / "a.py").write_bytes(b"#" * 8192 + b"\x00\n")
        for mode in ("quick", "hygiene"):
            with self.subTest(mode=mode):
                reports = self.reports(mode, ["a.py"], 2, 0)
                for report in reports:
                    self.assertIn("binary file", str(report))

    @unittest.skipUnless(os.environ.get("QUALITY_DOCKER_TESTS") == "1", "requires Pyright")
    def test_mixed_selection_and_missing_import(self):
        reports = self.reports("check", ["a.py", "README.md"], 2, 1, "python:types")
        for report in reports:
            self.assertIn("README.md", str(report))
        (self.root / "a.py").write_text("import quality_fixture_uninstalled_23987\n")
        reports = self.reports("type-check", ["a.py"], 1, 1)
        self.assertEqual(
            reports[0]["diagnostics"][0]["findings"][0]["rule"], "reportMissingImports"
        )
        for report in reports:
            self.assertIn("reportMissingImports", str(report))
            self.assertNotIn("blocked", report)

    @unittest.skipUnless(os.environ.get("QUALITY_DOCKER_TESTS") == "1", "requires TypeScript")
    def test_typescript_reports_both_errors_and_unchecked_files(self):
        (self.root / "b.ts").write_text("const unrelated = 1;\n")
        (self.root / "tsconfig.json").write_text('{"files":["a.ts"]}\n')
        for value in ("'wrong'", "42"):
            (self.root / "a.ts").write_text(f"const expected: number = {value};\n")
            reports = self.reports("check", ["a.ts", "b.ts"], 2, 1, "typescript:types")
            self.assertEqual(reports[0]["coverage"]["uncovered"], 1)
            for report in reports:
                self.assertIn("b.ts", str(report))
                self.assertEqual("TS2322" in str(report), value == "'wrong'")

    def test_directory_does_not_hide_an_explicit_uncovered_file(self):
        (self.root / "docs").mkdir()
        (self.root / "docs/guide.md").touch()
        result = subprocess.run(
            [*self.command, "type-check", "--json", "--", "docs", "README.md"],
            text=True,
            capture_output=True,
        )
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual([row["file"] for row in report["files"]], ["README.md"])
        self.assertEqual(report["coverage"]["uncovered"], 1)

    @unittest.skipUnless(os.environ.get("QUALITY_DOCKER_TESTS") == "1", "requires Core")
    def test_automatic_typescript_fallback_is_visible(self):
        (self.root / "a.ts").write_text("const value: number = 'wrong';\n")
        full, compact, tool = self.reports("lint-all", ["a.ts"], 0, 1)
        self.assertEqual(full["report_version"], 1)
        self.assertEqual([entry["check"] for entry in full["checks"]], ["hygiene"])
        for report in (full, compact, tool):
            self.assertIn("typescript:types", {row["check"] for row in report["not_run"]})
        self.assertEqual(compact["checks_run"], ["hygiene"])
        self.assertEqual(compact, tool)

    @unittest.skipUnless(os.environ.get("QUALITY_DOCKER_TESTS") == "1", "requires Go")
    def test_module_inputs_and_targets_are_counted_separately(self):
        (self.root / "go.mod").write_text("module local/sample\n\ngo 1.23\n")
        files = ["a.go", "b.go", "c.go"]
        for file in files:
            (self.root / file).write_text("package sample\n")
        reports = self.reports("go-vet", files, 0, 1)
        self.assertEqual(reports[0]["input_targets"], {file: ["go.mod"] for file in files})
        for report in reports:
            self.assertEqual(
                report["coverage"],
                {"requested": 3, "completed": 3, "partial": 0, "uncovered": 0, "targets": 1},
            )
