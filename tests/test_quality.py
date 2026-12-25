"""Regression tests for extraction boundaries and read-only quality gates."""

import argparse
import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import quality


class ProjectTests(unittest.TestCase):
    def test_non_git_discovery_and_config_protect_excluded_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "quality.toml").write_text('[quality]\nexclude = ["archive"]\n')
            for name in ["src/main.py", "node_modules/bad.py", "archive/old.py"]:
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text("invalid Python\n")
            project = quality.Project(root)
            self.assertEqual(project.discover(["archive"]), [])
            self.assertEqual(project.discover(["src"]), [Path("src/main.py")])
            self.assertEqual(set(project.discover([])), {Path("quality.toml"), Path("src/main.py")})

    def test_git_discovery_honors_gitignore_and_handles_spaces(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / ".gitignore").write_text("ignored.py\n")
            (root / "ignored.py").write_text("bad\n")
            (root / "with space.py").write_text("pass\n")
            self.assertEqual(
                quality.Project(root).discover([]), [Path(".gitignore"), Path("with space.py")]
            )

    def test_outside_paths_and_links_cannot_enter_project_selection(self):
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as other:
            root = Path(directory)
            outside = Path(other) / "secret.py"
            outside.write_text("pass\n")
            (root / "link.py").symlink_to(outside)
            project = quality.Project(root)
            self.assertEqual(project.discover([]), [])
            with self.assertRaisesRegex(ValueError, "outside project"):
                project.discover([str(outside)])

    def test_hygiene_rejects_duplicate_keys_and_bad_python(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "data.json").write_text('{"key": 1, "key": 2}\n')
            (root / "bad.py").write_text("def broken(\n")
            json_issues = quality.hygiene_diagnostics(
                Path("data.json"), (root / "data.json").read_bytes()
            )
            self.assertIn("duplicate JSON key", json_issues[0])
            self.assertTrue(
                quality.hygiene_diagnostics(Path("bad.py"), (root / "bad.py").read_bytes())
            )

    def test_gofmt_zero_exit_with_reported_changes_is_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            project = quality.Project(Path(directory))
            result = subprocess.CompletedProcess([], 0, "bad.go\n", "")
            report = quality.QuickReport()
            with patch.object(quality.subprocess, "run", return_value=result):
                quality.quick_tool(project, report, ["gofmt", "-l"], ["bad.go"])
            self.assertEqual(report.diagnostics[0]["status"], "issues")
            self.assertIn("need formatting", report.diagnostics[0]["output"])

    def test_rust_workspace_edition_and_dynamic_go_modules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Cargo.toml").write_text('[workspace.package]\nedition = "2024"\n')
            (root / "crate/src").mkdir(parents=True)
            (root / "crate/Cargo.toml").write_text("[package]\nedition.workspace = true\n")
            (root / "go-service").mkdir()
            (root / "go-service/go.mod").write_text("module local/test\n")
            project = quality.Project(root)
            self.assertEqual(project.rust_edition(Path("crate/src/lib.rs")), "2024")
            self.assertEqual(
                project.manifests([Path("go-service/main.go")], "go.mod", ".go"),
                [Path("go-service/go.mod")],
            )

    def test_check_mount_is_read_only_but_format_mount_is_writable(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.object(quality, "docker_command", side_effect=lambda *args: ["docker", *args]),
            patch.object(quality, "docker_cache", return_value=None),
            patch.object(quality, "docker_settings", return_value=None),
        ):
            for command, writable in [("check", False), ("format", True)]:
                args = argparse.Namespace(command=command, network="none", image=None)
                with quality.docker_runner(
                    args, Path(directory), "sha256:test", writable=writable
                ) as argv:
                    mount = next(value for value in argv if "target=/workspace" in value)
                    self.assertEqual(mount.endswith(",readonly"), not writable)
                    self.assertIn("sha256:test", argv)
                    self.assertIn("none", argv)

    def test_go_only_lint_all_reports_only_applicable_missing_components(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "go.mod").write_text("module example.com/quality\n")
            (root / "a.go").write_text("package main\n")
            with (
                patch.object(quality, "available_release", return_value={}),
                patch.object(quality, "runtime_image", return_value=None) as images,
                patch.object(quality.subprocess, "run") as run,
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(
                    quality.main(["--project", directory, "lint-all", "--json", "--", "a.go"]), 2
                )
                report = json.loads(output.getvalue())
                self.assertEqual(
                    {item["component"] for item in report["missing_components"]},
                    {"core", "go:analysis"},
                )
                self.assertEqual(
                    {call.args[0] for call in images.call_args_list}, {"core", "go-analysis"}
                )
                run.assert_not_called()

    def test_missing_web_profile_preserves_other_checks_and_suggests_one_install(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for path in ("app.py", "README.md", "settings.json"):
                (root / path).touch()
            report = quality.QuickReport()
            args = argparse.Namespace(
                image=None, format_only=False, paths=["app.py", "README.md", "settings.json"]
            )
            with patch.object(
                quality,
                "runtime_image",
                side_effect=lambda profile, _, **options: "core-id" if profile == "core" else None,
            ):
                jobs, without = quality.route_quick(args, quality.Project(root), report, {})
            self.assertEqual(jobs, {"core-id": args.paths})
            self.assertEqual(without, ["prettier"])
            self.assertEqual(
                report.missing_components,
                [
                    {
                        "component": "markdown",
                        "files": ["README.md", "settings.json"],
                        "install_command": "quality tools add markdown",
                    }
                ],
            )

    def test_build_selects_unique_components_before_building(self):
        with patch.object(quality, "build_image") as build:
            self.assertEqual(quality.main(["build", "json", "markdown", "python:types"]), 0)
            self.assertEqual(
                [call.args for call in build.call_args_list], [("prettier",), ("python-types",)]
            )
            build.reset_mock()
            with contextlib.redirect_stderr(io.StringIO()) as error:
                self.assertEqual(quality.main(["build", "core", "unknown-tool"]), 1)
            self.assertIn("unknown component", error.getvalue())
            build.assert_not_called()

    def test_format_aliases_and_full_install_are_deduplicated(self):
        self.assertEqual(
            quality.install_profiles(["markdown", "json", "rust", "python:types"]),
            ["prettier", "rustfmt", "python-types"],
        )
        self.assertEqual(
            set(quality.install_profiles(["core", "markdown", "full"])), set(quality.CAPABILITIES)
        )
        self.assertEqual(
            len(quality.install_profiles(["core", "markdown", "full"])), len(quality.CAPABILITIES)
        )
        self.assertEqual(quality.install_profiles(["cpp"]), ["cpp-format"])

    def test_check_catalog_and_component_routing_are_complete(self):
        catalog = quality.check_catalog()
        self.assertEqual(set(catalog), set(quality.CHECK_CAPABILITIES))
        for kind, record in catalog.items():
            self.assertEqual(record["component"], quality.check_profile(kind))
            self.assertTrue(record["tools"])
            with tempfile.TemporaryDirectory() as directory:
                quality.select_check_files(quality.Project(Path(directory)), [], kind)
        self.assertEqual(set(quality.PROFILE_VERSIONS), set(quality.CAPABILITIES))
        self.assertEqual(
            {record["component"] for record in catalog.values()}
            | quality.OPTIONAL_FORMATTERS.keys(),
            set(quality.CAPABILITIES),
        )

    def test_failed_formatter_reports_changed_files_and_incomplete_check(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "a.go"
            source.write_text("package main\n")

            def run(command, **kwargs):
                if "-w" in command:
                    source.write_text("package main\n\n")
                    return subprocess.CompletedProcess(command, 1, "", "write failed")
                return subprocess.CompletedProcess(command, 0, "", "")

            with (
                patch.object(quality.shutil, "which", return_value="/bin/gofmt"),
                patch.object(quality.subprocess, "run", side_effect=run),
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                status = quality.main(
                    ["--worker", "--project", directory, "quick", "--fix", "--json", "--", "a.go"]
                )
            data = json.loads(output.getvalue())
            self.assertEqual(status, 2, data)
            self.assertEqual(data["formatted"], 1)
            self.assertEqual(data["partial"], 1)
            self.assertEqual(data["checks"][0]["status"], "incomplete")
            self.assertEqual(data["checks"][0]["diagnostics"], [0])
            from quality_agent import summarize

            self.assertEqual(summarize(data)["formatted"], ["a.go"])


if __name__ == "__main__":
    unittest.main()
