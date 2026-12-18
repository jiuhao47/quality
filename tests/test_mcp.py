"""Black-box stdio protocol, authorization and real Quality execution."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from quality_images import VERSION

ENTRY = Path(__file__).resolve().parents[1] / "quality"
INIT = {
    "protocolVersion": "2025-11-25",
    "clientInfo": {"name": "unit", "version": "1"},
    "capabilities": {},
}
META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": INIT["clientInfo"],
    "io.modelcontextprotocol/clientCapabilities": {},
}


def rpc(method, params=None, key: int | str | None = 1):
    message = {"jsonrpc": "2.0", "method": method, "params": params or {}}
    if key is not None:
        message["id"] = key
    return json.dumps(message) + "\n"


class McpTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.file = self.root / "a b.py"
        self.file.write_text("x:int=1\n")
        self.cmd = [str(ENTRY), "--project", str(self.root), "mcp"]

    def exchange(self, data, *flags):
        response = subprocess.run(
            [*self.cmd, *flags],
            input=data,
            capture_output=True,
            text=True,
            timeout=15,
            env=os.environ | {"QUALITY_DOCKER_CONFIG": str(self.root / "missing.toml")},
        )
        self.assertEqual(response.returncode, 0, response.stderr)
        return [json.loads(line) for line in response.stdout.splitlines()]

    def test_legacy_discovery_and_format_permissions(self):
        messages = (
            rpc("initialize", INIT)
            + rpc("notifications/initialized", key=None)
            + rpc("tools/list", key=2)
        )
        for flags in [[], ["--allow-format"]]:
            init, listing = self.exchange(messages, *flags)
            self.assertEqual(init["result"]["serverInfo"]["version"], VERSION)
            self.assertEqual(init["result"]["protocolVersion"], INIT["protocolVersion"])
            tools = {t["name"]: t for t in listing["result"]["tools"]}
            self.assertEqual(
                set(tools),
                {"quality_check", "quality_plan"} | ({"quality_format"} if flags else set()),
            )
            self.assertTrue(tools["quality_check"]["annotations"]["readOnlyHint"])
            if flags:
                self.assertFalse(tools["quality_format"]["annotations"]["readOnlyHint"])

    def test_modern_discovery_and_unsupported_version(self):
        meta = {"_meta": META}
        invalid = {"_meta": {**META, "io.modelcontextprotocol/protocolVersion": "unknown"}}
        discovery, listing, failure = self.exchange(
            rpc("server/discover", meta)
            + rpc("tools/list", meta, 2)
            + rpc("tools/list", invalid, 3)
        )
        self.assertIn("2026-07-28", discovery["result"]["supportedVersions"])
        self.assertEqual(listing["result"]["resultType"], "complete")
        self.assertEqual(failure["error"]["code"], -32022)

    def test_plan_progress_and_explicit_alias(self):
        call = {
            "name": "quality_plan",
            "arguments": {"files": ["/client/a b.py"]},
            "_meta": {**META, "progressToken": 0},
        }
        messages = self.exchange(rpc("tools/call", call, "plan"), "--path-alias", "/client")
        result = messages.pop()["result"]
        self.assertFalse(result["isError"])
        self.assertEqual(json.loads(result["content"][0]["text"]), result["structuredContent"])
        self.assertEqual(result["structuredContent"]["projects"][0]["files"], ["a b.py"])
        self.assertGreaterEqual(len(messages), 2)
        for step, item in enumerate(messages, 1):
            self.assertEqual(item["method"], "notifications/progress")
            self.assertEqual(item["params"]["progress"], step)
            self.assertEqual(item["params"]["progressToken"], 0)

    def test_capabilities_are_readable_without_docker(self):
        meta = {"_meta": META}
        _, listing, resource, malformed, missing = self.exchange(
            rpc("server/discover", meta)
            + rpc("resources/list", meta, 2)
            + rpc("resources/read", {**meta, "uri": "quality://capabilities"}, 3)
            + rpc(
                "tools/list",
                {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}},
                4,
            )
            + rpc("resources/read", {**meta, "uri": "quality://reports/expired"}, 5)
        )
        self.assertEqual(listing["result"]["resources"][0]["uri"], "quality://capabilities")
        self.assertIn("python:types", json.loads(resource["result"]["contents"][0]["text"]))
        self.assertEqual(malformed["error"]["code"], -32602)
        self.assertEqual(missing["error"]["code"], -32602)

    def test_reject_unsupported_commands_and_implicit_write(self):
        data = rpc("initialize", INIT)
        for i, (name, extra) in enumerate(
            [
                ("quality_format", {}),
                ("quality_check", {"mode": "run"}),
                ("quality_check", {"fix": True}),
                ("quality_check", {"files": []}),
                ("quality_plan", {"project": "/"}),
                ("quality_check", {"capabilities": ["--fix"]}),
                ("quality_check", {"mode": "quick", "capabilities": ["python:types"]}),
            ],
            2,
        ):
            data += rpc(
                "tools/call", {"name": name, "arguments": {"files": ["a b.py"], **extra}}, i
            )
        replies = self.exchange(data)
        self.assertEqual(len(replies), 8)
        for reply in replies[1:]:
            self.assertEqual(reply["error"]["code"], -32602)
        self.assertEqual(self.file.read_text(), "x:int=1\n")

    def test_recovery_and_incomplete_scope(self):
        args = {"name": "quality_format", "arguments": {"files": ["a b.py", "../bad.py"]}}
        replies = self.exchange(
            "{malformed\n" + rpc("initialize", INIT) + rpc("tools/call", args, 2), "--allow-format"
        )
        self.assertEqual(replies[0]["error"]["code"], -32700)
        result = replies[-1]["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(result["structuredContent"]["status"], "incomplete")
        self.assertEqual(self.file.read_text(), "x:int=1\n")

    def test_missing_environment_and_unknown_resource(self):
        args = {"name": "quality_check", "arguments": {"files": ["a b.py"]}}
        _, missing, blocked = self.exchange(
            rpc("initialize", INIT)
            + rpc("resources/read", {"uri": "file:///etc/passwd"}, 2)
            + rpc("tools/call", args, 3)
        )
        self.assertEqual(missing["error"]["code"], -32002)
        report = blocked["result"]["structuredContent"]
        self.assertEqual(report["status"], "incomplete")
        self.assertIn("missing.toml", report["blocked"][0]["message"])

    def test_cancellation_releases_next_request_without_a_late_response(self):
        # Simulate a slow Docker worker after the CLI has allocated its workspace.
        docker = self.root / "docker"
        docker.write_text(
            "#!/bin/sh\n"
            'if [ "$3" = image ]; then echo sha256:test; exit; fi\n'
            'for work in "$(dirname "$0")"/work/quality-*; do touch "$work/started"; done\n'
            "exec sleep 15\n"
        )
        docker.chmod(0o700)
        config = self.root / "docker.toml"
        config.write_text(f'socket = "/unused"\ncache_root = "{self.root}"\n')
        call = {
            "name": "quality_check",
            "arguments": {"files": ["a b.py"]},
            "_meta": {**META, "progressToken": "checking"},
        }
        with subprocess.Popen(
            self.cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env=os.environ
            | {
                "QUALITY_DOCKER_CONFIG": str(config),
                "PATH": f"{self.root}:{os.environ['PATH']}",
            },
        ) as process:
            assert process.stdin and process.stdout
            process.stdin.write(rpc("tools/call", call))
            process.stdin.flush()
            while True:
                event = json.loads(process.stdout.readline())
                self.assertEqual(event.get("method"), "notifications/progress", event)
                if event["params"]["message"].startswith("Checking files"):
                    break
            output, _ = process.communicate(
                rpc("notifications/cancelled", {"requestId": 1}, key=None)
                + rpc("ping", {"_meta": META}, 2)
                + rpc("tools/call", {**call, "name": "quality_plan", "_meta": META}, 3),
                timeout=5,
            )
        replies = [json.loads(line) for line in output.splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [2, 3])
        self.assertEqual(replies[1]["result"]["structuredContent"]["status"], "planned")
        self.assertEqual(list((self.root / "work").iterdir()), [])

    @unittest.skipUnless(
        os.environ.get("QUALITY_DOCKER_TESTS") == "1", "set QUALITY_DOCKER_TESTS=1"
    )
    def test_docker_check_read_report_and_format(self):
        with subprocess.Popen(
            [*self.cmd, "--allow-format"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        ) as process:
            assert process.stdin and process.stdout
            try:
                process.stdin.write(rpc("initialize", INIT))
                process.stdin.flush()
                self.assertIn("result", json.loads(process.stdout.readline()))
                args = {
                    "name": "quality_check",
                    "arguments": {"files": ["a b.py"]},
                    "_meta": {"progressToken": "test"},
                }
                process.stdin.write(rpc("tools/call", args, 2))
                process.stdin.flush()
                phases = []
                while True:
                    message = json.loads(process.stdout.readline())
                    if "result" in message:
                        break
                    phases.append(message["params"]["message"])
                self.assertTrue(any("Checking files" in text for text in phases), phases)
                self.assertEqual(self.file.read_text(), "x:int=1\n")
                report = message["result"]["structuredContent"]
                self.assertEqual(report["status"], "issues")
                self.assertFalse(message["result"]["isError"])
                process.stdin.write(rpc("resources/read", {"uri": report["report_uri"]}, 3))
                process.stdin.flush()
                data = json.loads(
                    json.loads(process.stdout.readline())["result"]["contents"][0]["text"]
                )
                self.assertTrue(data["reports"][0]["diagnostics"])
                self.assertTrue(data["reports"][0]["workers"][0]["read_only"])
                args = {"name": "quality_format", "arguments": {"files": ["a b.py"]}}
                process.stdin.write(rpc("tools/call", args, 4))
                process.stdin.flush()
                written = json.loads(process.stdout.readline())["result"]["structuredContent"]
                self.assertEqual(
                    written, {"status": "passed", "checked": 1, "formatted": ["a b.py"]}
                )
                self.assertEqual(self.file.read_text(), "x: int = 1\n")
            finally:
                process.stdin.close()
