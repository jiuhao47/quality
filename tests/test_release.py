"""The installed launcher must work independently of a source checkout."""

import argparse
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from quality_images import VERSION

ROOT = Path(__file__).resolve().parents[1]


class ReleaseTests(unittest.TestCase):
    def test_bundle_installs_both_agent_entry_points(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(sys, "path", sys.path[:]):
            home = Path(directory)
            package = runpy.run_path(str(ROOT / "scripts/package-release.py"))["package"]
            package(home, "example/quality", {}, None)
            self.assertIn(f"version={VERSION}\n", (home / "install.sh").read_text())
            self.assertIn(f"ARG QUALITY_VERSION={VERSION}\n", (ROOT / "Dockerfile").read_text())
            subprocess.run(["tar", "xzf", "quality-linux-x86_64.tar.gz"], cwd=home, check=True)
            env = {
                "HOME": directory,
                "XDG_DATA_HOME": str(home / "data"),
                "XDG_CONFIG_HOME": str(home / "config"),
                "PYTHONPATH": "",
            }
            install = runpy.run_path(str(home / "install.py"))["install"]
            args = argparse.Namespace(agents="codex", tools="", with_full=False, image_dir=home)
            with (
                patch.dict(os.environ, env),
                patch.dict(install.__globals__, provision_images=lambda *_: None),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                install(args, home)
            launcher = home / ".local/bin/quality"
            self.assertIn(
                "quality_plan", (home / ".agents/skills/local-quality/SKILL.md").read_text()
            )
            plan = subprocess.check_output(
                [launcher, "plan", "--json", "--", "install.sh"], cwd=home, env=os.environ | env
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
                [launcher, "mcp"],
                input=json.dumps(request) + "\n",
                text=True,
                cwd=home,
                env=os.environ | env,
            )
            self.assertEqual(json.loads(hello)["result"]["serverInfo"]["version"], VERSION)
