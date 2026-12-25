"""The installed launcher must work independently of a source checkout."""

import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from quality_images import TOOLCHAIN_VERSION, VERSION

ROOT = Path(__file__).resolve().parents[1]


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        home = self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.launcher = home / ".local/bin/quality"
        self.releases = home / "data/quality/releases"
        self.target = self.releases / VERSION
        self.bundle = home / "quality-linux-x86_64.tar.gz"
        self.skill = home / ".agents/skills/local-quality/SKILL.md"
        self.env = {
            "HOME": str(home),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_CONFIG_HOME": str(home / "config"),
            "PATH": f"{home}:{os.environ['PATH']}",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

        # Exercise the shell script, extracted installer and image resolver. The
        # substituted Docker executable confines all image state to this HOME.
        self.image = home / "image"
        docker = home / "docker"
        docker.write_text(
            """#!/bin/sh
set -eu
case "$2" in
    inspect)
        if [ -f "$HOME/image" ]; then cat "$HOME/image"; else
            echo "No such image" >&2
            exit 1
        fi ;;
    load) cat "$4" > "$HOME/image" ;;
    pull) cp "$HOME/core.tar.gz" "$HOME/image" ;;
    *) exit 99 ;;
esac
"""
        )
        docker.chmod(0o755)
        curl = home / "curl"
        curl.write_text('#!/bin/sh\ncp "$HOME/quality-linux-x86_64.tar.gz" "$6"\n')
        curl.chmod(0o755)
        self.spec = {
            "image_version": TOOLCHAIN_VERSION,
            "platform": "linux/amd64",
            "id": "sha256:" + "0" * 64,
            "config_id": "sha256:" + "1" * 64,
            "pull": "ghcr.io/example/quality@sha256:" + "2" * 64,
            "tag": "quality-core:test",
        }
        self.archive = home / "core.tar.gz"
        self.archive.write_text(self.spec["config_id"])
        entry = self.spec | {
            "archive": self.archive.name,
            "sha256": hashlib.sha256(self.archive.read_bytes()).hexdigest(),
        }
        (home / "offline-images.json").write_text(json.dumps({"version": VERSION, "core": entry}))
        (home / "release-images.json").write_text(
            json.dumps({"version": VERSION, "core": self.spec})
        )
        with patch.object(sys, "path", sys.path[:]):
            package = runpy.run_path(str(ROOT / "scripts/package-release.py"))
            package["write_bundle"](home, "example/quality")

    def install(self, *, offline=True, success=True):
        command = ["sh", "install.sh"]
        if offline:
            command += ["--bundle", str(self.bundle)]
        result = subprocess.run(
            [*command, "--agents", "codex"],
            cwd=self.home,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0 if success else 1, result.stdout + result.stderr)
        return result

    def test_bundle_installs_both_agent_entry_points(self):
        self.assertIn(f"version={VERSION}\n", (self.home / "install.sh").read_text())
        self.assertIn(
            f"ARG QUALITY_VERSION={TOOLCHAIN_VERSION}\n", (ROOT / "Dockerfile").read_text()
        )
        self.install()
        self.assertEqual(self.image.read_text(), self.spec["config_id"])
        self.assertIn("quality_plan", self.skill.read_text())
        plan = subprocess.check_output(
            [self.launcher, "plan", "--json", "--", "install.sh"], cwd=self.home, env=self.env
        )
        self.assertEqual(json.loads(plan)["status"], "planned")
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        }
        hello = subprocess.check_output(
            [self.launcher, "mcp"],
            input=json.dumps(request) + "\n",
            text=True,
            cwd=self.home,
            env=self.env,
        )
        self.assertEqual(json.loads(hello)["result"]["serverInfo"]["version"], VERSION)

    def test_same_version_repairs_modules_across_install_channels(self):
        self.install(offline=False)
        module = self.target / "quality_mcp.py"
        module.unlink()
        self.skill.write_text("custom skill")
        note = self.target / "local-note"
        note.write_text("preserve me")
        self.image.unlink()
        self.install()
        self.assertEqual(module.read_bytes(), (ROOT / module.name).read_bytes())
        self.assertEqual(self.skill.read_text(), "custom skill")
        self.assertEqual(note.read_text(), "preserve me")
        self.assertEqual(self.launcher.resolve(), self.target / "quality")

    def test_upgrade_failure_keeps_previous_launcher_then_allows_retry(self):
        old = self.releases / "0.0.1/quality"
        old.parent.mkdir(parents=True)
        old.write_text("previous launcher")
        self.launcher.parent.mkdir(parents=True)
        self.launcher.symlink_to(old)
        self.archive.unlink()
        self.assertIn("pull", self.install(offline=False, success=False).stderr)
        self.assertEqual(self.launcher.resolve(), old)
        self.archive.write_text("damaged")
        self.assertIn("checksum mismatch", self.install(success=False).stderr)
        self.assertEqual(self.launcher.resolve(), old)
        self.assertFalse(self.target.exists())
        self.archive.write_text(self.spec["config_id"])
        self.install()
        self.assertEqual(self.launcher.resolve(), self.target / "quality")
        self.assertEqual(old.read_text(), "previous launcher")

    def test_unmanaged_launcher_is_preserved(self):
        self.launcher.parent.mkdir(parents=True)
        self.launcher.write_text("local")
        self.assertIn("existing launcher", self.install(success=False).stderr)
        self.assertEqual(self.launcher.read_text(), "local")
        self.assertFalse(self.image.exists())
