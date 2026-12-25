"""End-to-end report recovery plus deterministic cache and scheduling checks."""

import asyncio
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import quality_mcp as mcp
from test_mcp import ENTRY, META, rpc


class ReportTests(unittest.TestCase):
    def test_missing_files_fit_one_summary_and_all_pages_are_readable(self):
        files = [f"deleted_{i:04}.py" for i in range(1000)]
        call = {"name": "quality_check", "arguments": {"files": files}, "_meta": META}
        with (
            tempfile.TemporaryDirectory() as root,
            subprocess.Popen(
                [ENTRY, "--project", root, "mcp"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            ) as process,
        ):
            assert process.stdin and process.stdout
            process.stdin.write(rpc("tools/call", call))
            process.stdin.flush()
            line = process.stdout.readline()
            self.assertLessEqual(len(line.encode()), 8192)
            result = json.loads(line)["result"]
            summary = result["structuredContent"]
            self.assertTrue(result["isError"])
            self.assertEqual(summary, json.loads(result["content"][0]["text"]))
            self.assertEqual(summary["skipped_count"], len(files))
            self.assertEqual(summary["skipped_omitted"], len(files) - len(summary["skipped"]))
            self.assertEqual(summary["skipped_by_reason"], {summary["skipped"][0]["reason"]: 1000})
            uri = summary["report_uri"]
            recovered = []
            pages = 0
            while uri:
                pages += 1
                self.assertLess(pages, 30)
                process.stdin.write(rpc("resources/read", {"_meta": META, "uri": uri}, pages + 1))
                process.stdin.flush()
                resource = json.loads(process.stdout.readline())["result"]["contents"][0]
                self.assertEqual(resource["uri"], uri)
                page = json.loads(resource["text"])
                recovered.extend(
                    item["value"]["file"]
                    for item in page["records"]
                    if item["path"][:2] == ["plan", "skipped"]
                )
                uri = page.get("next_uri")
            self.assertGreater(pages, 1)
            self.assertEqual(recovered, files)
            call["arguments"]["details"] = True
            line, _ = process.communicate(rpc("tools/call", call, 100), timeout=10)
            full = json.loads(line)["result"]["structuredContent"]
            self.assertEqual(len(full["details"]["plan"]["skipped"]), len(files))

    def test_cache_evicts_whole_reports_and_retains_writes_on_large_logs(self):
        server = mcp.Server(Path.cwd(), [], False)
        a, b = {}, {}
        with patch.object(mcp, "MAX_CACHE", 1000):
            server.remember(a, {"message": "a" * 600})
            server.remember(b, {"message": "b" * 600})
            self.assertNotIn(a["report_uri"], server.reports)
            self.assertIn(b["report_uri"], server.reports)
            with patch.object(mcp, "send") as send:
                request = rpc("resources/read", {"_meta": META, "uri": a["report_uri"]})
                server.dispatch(json.loads(request))
                self.assertIn("expired", send.call_args.kwargs["error"]["message"])
            written: dict = {"formatted": ["already changed.py"]}
            server.remember(written, {"message": "c" * 1200})
            self.assertIn("cache limit", written["report_error"])
            uri = written["report_uri"]
            self.assertEqual(
                json.loads(server.reports[uri][uri])["formatted"], written["formatted"]
            )

    def test_split_long_diagnostic_is_recoverable(self):
        message = "大型诊断 😃" * 4000
        pages = mcp.report_pages("quality://reports/test", {"output": message})
        parts = [row for text in pages.values() for row in json.loads(text)["records"]]
        self.assertEqual("".join(record["value"] for record in parts), message)
        for item in parts:
            self.assertEqual(item["path"], ["output"])
            self.assertTrue(message.startswith(item["value"], item["offset"]))


class CallTests(unittest.IsolatedAsyncioTestCase):
    async def test_multi_project_budget_counts_previously_omitted_findings(self):
        server = mcp.Server(Path.cwd(), [], True)
        report = {
            "status": "incomplete",
            "checked": 50,
            "projects": [
                {
                    "project": f"/work/{i}",
                    "issues": [{"file": "app.py", "message": "x" * 100}] * 10,
                    "issues_omitted": 4,
                    "skipped": [{"file": "a.md", "reason": "excluded"}],
                    "missing_components": [{"component": "go", "files": ["main.go"] * 500}],
                }
                for i in range(50)
            ],
            "details": {"plan": {}, "reports": []},
        }
        with (
            patch.object(server, "execute", AsyncMock(return_value=report)),
            patch.object(mcp, "send") as send,
        ):
            await server.call(1, "quality_check", [], False, None, True)
        response = send.call_args.kwargs
        self.assertLess(len(mcp.encode({"jsonrpc": "2.0", **response})), 8192)
        summary = response["result"]["structuredContent"]
        self.assertEqual(summary["projects_count"], 50)
        self.assertEqual(summary["skipped_by_reason"], {"excluded": 50})
        self.assertEqual(summary["issues_omitted"] + len(summary["issues"]), 700)
        self.assertEqual(summary["issues"][0]["project"], "/work/0")
        self.assertEqual(summary["missing_components_count"], 50)

    async def test_writer_excludes_previews_checks_and_other_writers(self):
        server = mcp.Server(Path.cwd(), [], True)
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def execute(command, progress):
            calls.append(command)
            started.set()
            await release.wait()
            return {"status": "passed", "checked": 1}

        with patch.object(server, "execute", execute), patch.object(mcp, "send"):
            writer = asyncio.create_task(
                server.call(1, "quality_format", ["first"], False, None, True)
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            waiting = [
                asyncio.create_task(server.call(i, tool, [tool], False, None, True))
                for i, tool in enumerate(server.tools, 2)
            ]
            await asyncio.sleep(0)
            self.assertEqual(calls, [["first"]])
            release.set()
            await asyncio.wait_for(asyncio.gather(writer, *waiting), timeout=2)
        self.assertEqual(len(calls), 4)
