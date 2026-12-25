"""Scope planning must work without Docker, including mixed worktrees."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from quality import QuickReport
from quality_agent import summarize

ENTRY = Path(__file__).resolve().parents[1] / "quality"


class PlanTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "a b.py").write_text("x=42\n")
        (self.root / "README.md").write_text("# Test\n")

    def invoke(self, *args, status=0):
        run = subprocess.run(
            [ENTRY, "--project", self.root, *args],
            env=os.environ | {"QUALITY_DOCKER_CONFIG": str(self.root / "absent.toml")},
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(run.returncode, status, run.stderr + run.stdout)
        return json.loads(run.stdout)

    def test_mapped_worktrees_and_config_sources_without_docker(self):
        (self.root / "quality.toml").write_text('[quality]\nverification = ["just test"]\n')
        for name in ("repo", "linked"):
            tree = self.root / name
            tree.mkdir()
            if name == "repo":
                (tree / ".git").mkdir()
            else:
                (tree / ".git").write_text("gitdir: /not/mounted\n")
            (tree / "pyproject.toml").write_text("[tool.ruff]\n")
            (tree / "sub").mkdir()
            (tree / "sub/b.py").touch()
        result = self.invoke(
            "plan",
            "--json",
            "--path-alias",
            "/client",
            "--",
            "/client/a b.py",
            "a b.py",
            "repo/sub/b.py",
            "linked/sub/b.py",
        )
        self.assertEqual(result["status"], "planned")
        first, repo, linked = result["projects"]
        self.assertEqual(first["files"], ["a b.py"])
        self.assertEqual(first["project_verification"], ["just test"])
        self.assertEqual(first["checks"]["ruff:check"], ["a b.py"])
        self.assertEqual(repo["configs"], ["pyproject.toml"])
        self.assertEqual(linked["project"], str(self.root / "linked"))
        self.assertEqual(linked["files"], ["sub/b.py"])

    def test_incomplete_plan_explains_each_skipped_file(self):
        (self.root / "quality.toml").write_text('[quality]\nexclude = ["README.md"]\n')
        (self.root / "link.py").symlink_to("a b.py")
        (self.root / "binary.py").write_bytes(b"x\0")
        invalid = [
            "README.md",
            "link.py",
            "binary.py",
            "../outside.py",
            "/unmapped/remote.py",
            ".",
            "missing.py",
        ]
        result = self.invoke("plan", "--", "a b.py", *invalid, status=2)
        self.assertEqual(result["status"], "incomplete")
        self.assertEqual([item["file"] for item in result["skipped"]], invalid)
        self.assertTrue(all(item["reason"] for item in result["skipped"]))

    def test_no_selection_or_inapplicable_capability_cannot_pass(self):
        for mode in ["plan", "quick", "check", "lint-all"]:
            result = self.invoke(mode, "--compact", "--", status=2)
            self.assertEqual(result["status"], "incomplete")
        result = self.invoke(
            "check", "--compact", "--capability", "python:types", "--", "README.md", status=2
        )
        self.assertEqual(result["checked"], 0)
        self.assertEqual(result["unused_capabilities"], ["python:types"])
        self.assertIn("no applicable", result["skipped"][0]["reason"])

    def test_module_scope_is_explicit(self):
        (self.root / "go.mod").touch()
        (self.root / "main.go").touch()
        for name in ("main.go", "go.mod"):
            result = self.invoke("plan", "--capability", "go:analysis", "--", name)
            self.assertEqual(result["projects"][0]["module_checks"], {"go:analysis": ["go.mod"]})

    def test_missing_go_module_explains_automatic_and_required_checks(self):
        (self.root / "main.go").touch()
        auto = self.invoke("plan", "--mode", "lint-all", "--", "main.go")
        group = auto["projects"][0]
        self.assertEqual(group["checks"], {"hygiene": ["main.go"]})
        self.assertEqual(group["not_run"][0]["reason"], "No go.mod found")
        explicit = self.invoke("plan", "--mode", "go-vet", "--", "main.go", status=2)
        self.assertEqual(explicit["skipped"][0]["reason"], "No go.mod found")

    def test_external_project_config_is_not_read(self):
        with tempfile.TemporaryDirectory() as directory:
            other = Path(directory) / "outside.toml"
            other.write_text('[quality]\nverification = ["private"]\n')
            (self.root / "quality.toml").symlink_to(other)
            result = self.invoke("plan", "--", "a b.py", status=2)
            self.assertIn("outside the project", result["error"])
            self.assertNotIn("private", str(result))

    def test_write_requires_complete_single_worktree_before_starting_docker(self):
        (self.root / "linked/.git").mkdir(parents=True)
        (self.root / "linked/b.py").write_text("y=42\n")
        (self.root / "settings.toml").touch()
        for path in ("missing.py", "linked/b.py", "settings.toml"):
            result = self.invoke("quick", "--compact", "--fix", "--", "a b.py", path, status=2)
            self.assertIn("no files written", result["error"])
        self.assertEqual((self.root / "a b.py").read_text(), "x=42\n")
        self.assertEqual((self.root / "linked/b.py").read_text(), "y=42\n")


class SummaryTests(unittest.TestCase):
    def test_compact_success_and_changed_paths(self):
        report = QuickReport()
        report.files.append({"file": "a.py", "status": "checked", "reason": ""})
        self.assertEqual(summarize(report.data()), {"status": "passed", "checked": 1})
        report.files[0]["status"] = "formatted"
        self.assertEqual(summarize(report.data())["formatted"], ["a.py"])

    def test_missing_import_retains_source_status_and_environment_hint(self):
        report = QuickReport()
        report.notice(
            "pyright",
            ["a.py"],
            "issues",
            '/workspace/a.py:1:8 - error: Import "numpy" could not be resolved (reportMissingImports)',
        )
        report.notice("ruff", ["a.py"], "issues", "F401 Unused import\n --> a.py:3:1")
        result = summarize(report.data())
        self.assertEqual(result["status"], "issues")
        missing, issue = result["issues"]
        self.assertEqual(missing["rule"], "reportMissingImports")
        self.assertIn("environment", missing["reason"])
        self.assertEqual(
            (issue["file"], issue["line"], issue["column"], issue["rule"]), ("a.py", 3, 1, "F401")
        )

    def test_multiline_type_rules_and_ts_locations(self):
        report = QuickReport()
        report.notice(
            "pyright",
            ["src/a.py"],
            "issues",
            "  /workspace/src/a.py:4:14 - error: Type mismatch\n    Expression is incompatible (reportAssignmentType)",
        )
        report.notice(
            "tsc", ["tsconfig.json"], "issues", "lib/a.ts(2,3): error TS2322: Type mismatch"
        )
        py, ts = summarize(report.data())["issues"]
        self.assertEqual((py["file"], py["rule"]), ("src/a.py", "reportAssignmentType"))
        self.assertEqual(
            (ts["file"], ts["line"], ts["column"], ts["rule"]), ("lib/a.ts", 2, 3, "TS2322")
        )

    def test_diagnostic_limit_preserves_full_report(self):
        report = QuickReport()
        for _ in range(13):
            report.notice("hygiene", ["a.py"], "issues", "bad file")
        result = summarize(report.data())
        self.assertEqual(len(result["issues"]), 10)
        self.assertEqual(result["issues_omitted"], 3)
        self.assertEqual(len(report.data()["diagnostics"]), 13)
