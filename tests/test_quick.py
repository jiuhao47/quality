"""Exercise the public quick command against disposable workspaces."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import quality_images

ENTRY = Path(__file__).resolve().parents[1] / "quality"


class QuickCliTests(unittest.TestCase):
    def test_json_requires_explicit_files(self):
        result = subprocess.run(
            [ENTRY, "quick", "--fix", "--json"], capture_output=True, text=True, check=False
        )
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["checked"], 0)

    def test_docker_error_has_a_structured_incomplete_report(self):
        with tempfile.TemporaryDirectory() as config:
            env = os.environ | {
                "XDG_CONFIG_HOME": config,
                "DOCKER_HOST": "unix:///tmp/quality-test-nonexistent.sock",
            }
            env.pop("QUALITY_DOCKER_CONFIG", None)
            env.pop("DOCKER_CONTEXT", None)
            result = subprocess.run(
                [ENTRY, "quick", "--json", "--", "quality.py"],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
        report = json.loads(result.stdout)
        self.assertEqual(result.returncode, 2)
        self.assertIn("doctor", report["diagnostics"][0]["output"])

    def test_preparation_failure_blocks_cache_and_returns_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper = root / "prepare"
            helper.write_text('#!/bin/sh\necho unavailable "$1" >&2\nexit 1\n')
            helper.chmod(0o700)
            config = root / "docker.toml"
            config.write_text(
                f'socket = "{root}/docker.sock"\n'
                f'prepare = "{helper}"\n'
                f'cache_root = "{root}/cache"\n'
            )
            result = subprocess.run(
                [ENTRY, "quick", "--json", "--", "quality.py"],
                env=os.environ | {"QUALITY_DOCKER_CONFIG": str(config)},
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 2)
            report = json.loads(result.stdout)
            self.assertIn(f"unavailable {root}/docker.sock", report["diagnostics"][0]["output"])
            self.assertFalse((root / "cache").exists())

    def test_docker_endpoint_is_optional(self):
        with patch.object(quality_images, "docker_settings", return_value=None):
            self.assertEqual(quality_images.docker_command("info"), ["docker", "info"])
            self.assertIsNone(quality_images.docker_cache("work"))

        settings = quality_images.DockerSettings(socket="/run/example.sock")
        with patch.object(quality_images, "docker_settings", return_value=settings):
            command = quality_images.docker_command("info")
            self.assertEqual(command[-4:], ["docker", "--host", "unix:///run/example.sock", "info"])
            self.assertIsNone(quality_images.docker_cache("work"))

    def test_only_requested_checks_can_auto_install_a_pinned_component(self):
        release: dict[str, quality_images.ImageSpec] = {
            "core": {
                "tag": "quality-core:example",
                "id": "sha256:example",
                "config_id": "sha256:example",
                "archive": "core.tar.gz",
                "sha256": "example",
                "url": "https://example.org/core.tar.gz",
                "pull": "",
            }
        }
        with (
            patch.object(quality_images, "docker_settings") as settings,
            patch.object(quality_images, "inspect_image", return_value=None) as inspect,
            patch.object(quality_images, "provision_images") as provision,
        ):
            settings.return_value = quality_images.DockerSettings(socket="/run/example.sock")
            self.assertIsNone(quality_images.runtime_image("core", release, fetch=True))
            settings.return_value = quality_images.DockerSettings(
                socket="/run/example.sock", auto_install=True
            )
            self.assertIsNone(quality_images.runtime_image("core", release))
            self.assertIsNone(quality_images.runtime_image("core", {}, fetch=True))
            provision.assert_not_called()
            inspect.side_effect = [None, None, "sha256:example"]
            self.assertEqual(
                quality_images.runtime_image("core", release, fetch=True), "sha256:example"
            )
            provision.assert_called_once_with(["core"], release, quiet_stdout=True)


@unittest.skipUnless(os.environ.get("QUALITY_DOCKER_TESTS") == "1", "set QUALITY_DOCKER_TESTS=1")
class QuickDockerTests(unittest.TestCase):
    def invoke(self, root, *args):
        result = subprocess.run(
            [ENTRY, "--project", root, "quick", "--json", *args],
            env={key: value for key, value in os.environ.items() if key != "QUALITY_IMAGE"},
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertTrue(result.stdout, result.stderr)
        return result.returncode, json.loads(result.stdout)

    def test_checks_and_formats_only_requested_files(self):
        with tempfile.TemporaryDirectory(prefix="quality, project ") as directory:
            root = Path(directory)
            originals = {
                "with space.py": "value:int=1\n",
                "config.json": '{"answer":42}\n',
                "hello.sh": 'if true;then echo "ok";fi\n',
                "main.go": "package main\nfunc main(){println(1)}\n",
                "settings.toml": "flag = true\n",
            }
            for name, source in originals.items():
                (root / name).write_text(source)
            untouched = root / "untouched.py"
            untouched.write_text("x:int=9\n")
            args = ["--", *originals]
            status, report = self.invoke(root, *args)
            self.assertEqual(status, 1, report)
            self.assertEqual(report["checked"], 5)
            self.assertEqual(report["formatted"], 0)
            self.assertEqual({name: (root / name).read_text() for name in originals}, originals)

            status, report = self.invoke(root, "--fix", *args)
            self.assertEqual(status, 0, report)
            self.assertEqual(report["formatted"], 4)
            self.assertEqual(untouched.read_text(), "x:int=9\n")
            self.assertEqual(self.invoke(root, *args)[0], 0)

    def test_mixed_scope_blocks_format_and_reports_exclusions(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "quality.toml").write_text('[quality]\nexclude = ["skip.py"]\n')
            (root / ".prettierignore").write_text("skip.json\n")
            (root / ".editorconfig").write_text("[ignored.sh]\nignore = true\n")
            (root / "pyproject.toml").write_text('[tool.ruff]\nextend-exclude = ["ignored.py"]\n')
            files = {
                "app.py": "x:int=9\n",
                "skip.py": "x:int=9\n",
                "ignored.py": "x:int=9\n",
                "ignored.sh": "test    1 -eq 1\n",
                "skip.json": "{}\n",
                "lib.rs": "fn main() {}\n",
                "file.png": "",
            }
            for name, content in files.items():
                (root / name).write_text(content)
            status, report = self.invoke(root, "--fix", "--", *files, ".")
            self.assertEqual(status, 2, report)
            self.assertEqual(report["skipped"], 6)
            self.assertEqual(report["formatted"], 0)
            self.assertEqual((root / "app.py").read_text(), files["app.py"])
            self.assertIn("excluded by prettier", {item["reason"] for item in report["files"]})
            self.assertIn("excluded by ruff", {item["reason"] for item in report["files"]})
            self.assertIn("excluded by shfmt", {item["reason"] for item in report["files"]})

    def test_multi_image_fix_waits_for_all_native_preflight_checks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "README.md").write_text("#  Sample\n")
            (root / "main.rs").write_text('fn main(){println!("test");}\n')
            (root / ".prettierignore").write_text("README.md\n")
            paths = ["README.md", "main.rs"]
            result, report = self.invoke(root, "--fix", "--", *paths)
            self.assertEqual(result, 2, report)
            self.assertEqual(report["formatted"], 0, report)
            self.assertEqual((root / "main.rs").read_text(), 'fn main(){println!("test");}\n')
            (root / ".prettierignore").unlink()
            result, report = self.invoke(root, "--fix", "--", *paths)
            self.assertEqual(result, 0, report)
            self.assertEqual(report["formatted"], 2, report)

    def test_formats_new_extensions_and_respects_shebang_script_ignores(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = {
                "component.mdx": "#  Heading\n",
                "settings.jsonc": '{ "port":8080 }\n',
                "page.htm": "<div  id=main><span>Hello</span></div>\n",
                "client.mjs": "export const count=1;\n",
                "client.cjs": "module.exports={count:1};\n",
                "client.mts": "export const count:number=1;\n",
                "client.cts": "export const count:number=1;\n",
                "main.cxx": "int main(){return 0;}\n",
                "main.hh": "struct Wire{int length;};\n",
                "main.hxx": "struct Wire{int length;};\n",
                "setup.bash": "if true;then echo ok;fi\n",
                "run task": "#!/usr/bin/env -S bash -eu\nif true;then echo ok;fi\n",
                "plain-script": "#!/bin/sh\nif true;then echo ok;fi\n",
            }
            for name, source in files.items():
                (root / name).write_text(source)
            editorconfig = root / ".editorconfig"
            editorconfig.write_text("root = true\n[run task]\nignore = true\n")
            status, report = self.invoke(root, "--fix", "--", *files)
            self.assertEqual(status, 2, report)
            self.assertEqual(report["formatted"], 0)
            self.assertIn(
                {"file": "run task", "status": "skipped", "reason": "excluded by shfmt"},
                report["files"],
            )
            editorconfig.unlink()
            status, report = self.invoke(root, "--fix", "--", *files)
            self.assertEqual(status, 0, report)
            self.assertEqual(report["checked"], len(files))
            self.assertEqual(report["formatted"], len(files), report)
            self.assertIn("then echo ok; fi", (root / "run task").read_text())
            self.assertEqual(self.invoke(root, "--", *files)[0], 0)

    def test_type_check_selects_project_python_files_without_git_in_image(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "app.py").write_text("value: int = 'bad'\n")
            result = subprocess.run(
                [ENTRY, "--project", root, "type-check"],
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("reportAssignmentType", result.stdout)

    def test_vue_graphql_and_lua_share_quick_and_apply_stylua_ignore(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = {
                "App.vue": '<template><p>Hello</p></template>\n<script>export default {name:"App"}</script>\n',
                "api.graphql": "query{field}\n",
                "setup.lua": "local options={enabled=true}\n",
            }
            for name, content in original.items():
                (root / name).write_text(content)
            ignore = root / ".styluaignore"
            ignore.write_text("setup.lua\n")
            status, report = self.invoke(root, "--fix", "--", *original)
            self.assertEqual(status, 2, report)
            self.assertEqual({name: (root / name).read_text() for name in original}, original)
            ignore.unlink()
            status, report = self.invoke(root, "--fix", "--", *original)
            self.assertEqual(status, 0, report)
            self.assertEqual(report["formatted"], 3, report)

    def test_formats_explicit_worktree_file(self):
        with tempfile.TemporaryDirectory() as directory:
            prefix = Path(directory)
            root = prefix / "main"
            subprocess.run(["git", "init", "-q", root], check=True)
            subprocess.run(
                [
                    "git",
                    "-C",
                    root,
                    "-c",
                    "user.name=Test",
                    "-c",
                    "user.email=test@example.com",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "Initial",
                ],
                check=True,
            )
            checkout = prefix / "worktree"
            subprocess.run(
                ["git", "-C", root, "worktree", "add", "--detach", "-q", checkout], check=True
            )
            (checkout / "value.py").write_text("x:int=1\n")
            status, report = self.invoke(checkout, "--fix", "--", "value.py")
            self.assertEqual(status, 0, report)
            self.assertEqual(report["formatted"], 1)
