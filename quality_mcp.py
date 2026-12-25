"""Local, newline-delimited MCP transport. Tool calls use the public CLI."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from collections.abc import Callable, Iterator
import contextlib
import json
import os
from pathlib import Path
import select
import signal
import sys
import uuid

from quality import CHECK_CAPABILITIES, CHECK_MODES, TOOL_ROOT, VERSION, check_catalog

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
NAMESPACE = "io.modelcontextprotocol/"
INFO = {"name": "quality", "version": VERSION}
CAPABILITIES = {"tools": {}, "resources": {}}
MAX_RESPONSE = 8 * 1024
MAX_CACHE = 16 * 1024 * 1024
PAGE_SIZE = 16 * 1024


def tools(allow_format: bool) -> dict[str, dict]:
    descriptions = {
        "quality_plan": "Preview file scope, checks and configuration without starting Docker.",
        "quality_check": "Check files. Quick checks formatting and hygiene. Use type-check for Python types.",
    }
    if allow_format:
        descriptions["quality_format"] = (
            "Format authorized files in one worktree and run quick checks."
        )
    result = {}
    for name, description in descriptions.items():
        writing = name == "quality_format"
        properties = {
            "files": {
                "type": "array",
                "minItems": 1,
                "items": {"type": "string", "minLength": 1},
                "description": "Explicit project-relative files. No directories or globs.",
            },
        }
        if not writing:
            properties["mode"] = {"type": "string", "enum": list(CHECK_MODES)}
            properties["capabilities"] = {
                "type": "array",
                "minItems": 1,
                "items": {"type": "string"},
                "description": "Checks such as python:types. See quality://capabilities. Implies check mode.",
            }
        if name != "quality_plan":
            properties["details"] = {"type": "boolean", "description": "Include full reports."}
        result[name] = {
            "name": name,
            "description": description,
            "inputSchema": {
                "type": "object",
                "properties": properties,
                "required": ["files"],
                "additionalProperties": False,
            },
            "annotations": {"readOnlyHint": not writing, "destructiveHint": writing},
        }
    return result


def encode(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), allow_nan=False)


def send(**message) -> None:
    print(encode({"jsonrpc": "2.0", **message}), flush=True)


def error(request_id, code: int, message: str, **extra) -> None:
    send(id=request_id, error={"code": code, "message": message, **extra})


def records(value, path: list) -> Iterator[dict]:
    """Split only large branches. Each record is meaningful without the other pages."""
    if len(encode(value)) <= PAGE_SIZE:
        yield {"path": path, "value": value}
    elif isinstance(value, str):
        # An astral character can occupy twelve ASCII bytes in escaped JSON.
        size = PAGE_SIZE // 12
        for offset in range(0, len(value), size):
            yield {"path": path, "offset": offset, "value": value[offset : offset + size]}
    else:
        for key, child in value.items() if isinstance(value, dict) else enumerate(value):
            yield from records(child, [*path, key])


def report_pages(uri: str, report: dict) -> dict[str, str]:
    text = encode(report)
    if len(text) > MAX_CACHE:
        return {}
    if len(text) <= PAGE_SIZE:
        return {uri: text}
    pages = {}
    current = uri
    items = []
    length = 0
    for record in records(report, []):
        size = len(encode(record)) + 1
        if items and length + size > PAGE_SIZE:
            following = f"{uri}?page={len(pages) + 2}"
            pages[current] = encode({"records": items, "next_uri": following})
            current, items, length = following, [], 0
        items.append(record)
        length += size
    pages[current] = encode({"records": items})
    return pages if sum(map(len, pages.values())) <= MAX_CACHE else {}


def tool_result(report: dict) -> dict:
    return {
        "content": [{"type": "text", "text": encode(report)}],
        "structuredContent": report,
        "isError": report["status"] == "incomplete",
    }


def within_budget(key, report: dict) -> bool:
    # Include both copies of the summary, escaping, the modern envelope and newline.
    result = {**tool_result(report), "resultType": "complete"}
    return len(encode({"jsonrpc": "2.0", "id": key, "result": result})) < MAX_RESPONSE


def condensed(key, report: dict) -> dict:
    """Share one budget across worktrees. Counts survive even an oversized first entry."""
    summary = {
        k: report[k]
        for k in ("status", "checked", "mode", "report_uri", "report_error", "coverage")
        if k in report
    }
    projects = report.get("projects", [])
    groups = [report, *projects]
    if projects:
        summary["projects_count"] = len(projects)
        if "mode" in report:
            summary["files_count"] = sum(len(group["files"]) for group in projects)
    examples = {}
    for field in ("blocked", "issues", "skipped", "missing_components", "formatted", "not_run"):
        omitted = field + "_omitted"
        total = sum(len(g.get(field, [])) + g.get(omitted, 0) for g in groups)
        if total:
            summary[omitted] = summary[field + "_count"] = total
            examples[field] = []
    reasons = Counter()
    for group in groups:
        for item in group.get("skipped", []):
            reasons[item["reason"]] += 1
        for field, sample in examples.items():
            for item in group.get(field, [])[: 3 - len(sample)]:
                if field == "missing_components":
                    item = {k: v for k, v in item.items() if k != "files"}
                if "project" in group and isinstance(item, dict):
                    item = {"project": group["project"], **item}
                sample.append(item)
    for reason, count in reasons.most_common(5):
        counts = {**summary.get("skipped_by_reason", {}), reason: count}
        if within_budget(key, {**summary, "skipped_by_reason": counts}):
            summary["skipped_by_reason"] = counts
    for field in ("error", "unused_capabilities", "project", "checks_run"):
        if field in report and within_budget(key, {**summary, field: report[field]}):
            summary[field] = report[field]
    for index in range(3):
        for field, sample in examples.items():
            if index < len(sample):
                items = [*summary.get(field, []), sample[index]]
                if within_budget(key, {**summary, field: items}):
                    summary[field] = items
                    summary[field + "_omitted"] -= 1
    return summary


class Server:
    def __init__(self, project: Path, aliases: list[str], allow_format: bool):
        self.project = project
        self.aliases = aliases
        self.tools = tools(allow_format)
        self.pending: dict[str | int, asyncio.Task] = {}
        self.check_lock = asyncio.Lock()
        self.plan_lock = asyncio.Lock()
        self.reports: dict[str, dict[str, str]] = {}
        self.legacy = False

    def remember(self, report: dict, full: dict) -> None:
        uri = f"quality://reports/{uuid.uuid4().hex}"
        pages = report_pages(uri, full)
        if not pages:
            report["report_error"] = (
                "Report exceeds cache limit. Use details=true on read-only checks."
            )
            if not report.get("formatted"):
                return
            # Do not require a second write to recover the actual list of changed files.
            pages = report_pages(uri, {"formatted": report["formatted"]})
            if not pages:
                return
        self.reports[uri] = pages
        while (
            len(self.reports) > 8
            or sum(len(text) for group in self.reports.values() for text in group.values())
            > MAX_CACHE
        ):
            del self.reports[next(iter(self.reports))]
        report["report_uri"] = uri

    def summarize(self, request_id, report: dict) -> dict:
        full = report.pop("details", None)
        if full is not None and report["status"] != "passed":
            self.remember(report, full)
        if within_budget(request_id, report):
            return report
        if "report_uri" not in report and "report_error" not in report:
            self.remember(report, full or report)
        return condensed(request_id, report)

    def command(self, name: str, arguments: dict) -> list[str]:
        if not isinstance(name, str) or name not in self.tools:
            raise ValueError("unknown or disabled tool")
        allowed = self.tools[name]["inputSchema"]["properties"]
        if not isinstance(arguments, dict) or arguments.keys() - allowed.keys():
            raise ValueError("unexpected tool arguments")
        files = arguments.get("files")
        if (
            not isinstance(files, list)
            or not files
            or not all(isinstance(f, str) and f and "\0" not in f for f in files)
        ):
            raise ValueError("files must be a non-empty list of file names")
        capabilities = arguments.get("capabilities", [])
        if (
            not isinstance(capabilities, list)
            or ("capabilities" in arguments and not capabilities)
            or any(c not in CHECK_CAPABILITIES for c in capabilities)
        ):
            raise ValueError("choose supported checks from quality://capabilities")
        mode = arguments.get("mode", "check" if capabilities else "quick")
        if mode not in CHECK_MODES or (capabilities and mode != "check"):
            raise ValueError("invalid check mode or incompatible capabilities")
        if not isinstance(arguments.get("details", False), bool):
            raise ValueError("details must be boolean")
        command = [sys.executable, str(TOOL_ROOT / "quality.py"), "--project", str(self.project)]
        if name == "quality_plan":
            command.extend(["plan", "--json", "--mode", mode])
        else:
            command.extend([mode, "--compact", "--details"])
            if name == "quality_format":
                command.append("--fix")
        command.append("--progress")
        for alias in self.aliases:
            command.append("--path-alias=" + alias)
        for capability in capabilities:
            command.append("--capability=" + capability)
        return [*command, "--", *files]

    async def execute(self, command: list[str], progress: Callable[[str], None]) -> dict:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        assert process.stdout and process.stderr
        output = asyncio.create_task(process.stdout.read())
        try:
            async for line in process.stderr:
                if line.startswith(b"quality: "):
                    progress(line[9:].decode(errors="replace").strip())
            raw = await output
            code = await process.wait()
            if code not in {0, 1, 2} or not raw:
                raise RuntimeError(f"Quality exited with status {code} without a report")
            return json.loads(raw)
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    # Let the CLI unwind its Docker and temporary directory contexts.
                    os.killpg(process.pid, signal.SIGINT)
                try:
                    await asyncio.wait_for(process.wait(), timeout=5)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    await process.wait()
            output.cancel()

    async def call(
        self, request_id, name: str, command: list[str], details: bool, token, modern: bool
    ) -> None:
        step = 0

        def progress(message: str) -> None:
            nonlocal step
            if token is not None:
                step += 1
                send(
                    method="notifications/progress",
                    params={"progressToken": token, "progress": step, "message": message},
                )

        # A server is bound to one root. Writers hold both locks in a fixed order,
        # including while their workers clean up after cancellation.
        locks = {
            "quality_plan": (self.plan_lock,),
            "quality_check": (self.check_lock,),
            "quality_format": (self.check_lock, self.plan_lock),
        }
        try:
            async with contextlib.AsyncExitStack() as stack:
                for lock in locks[name]:
                    if lock.locked():
                        progress("Queued behind another Quality operation")
                    await stack.enter_async_context(lock)
                report = await self.execute(command, progress)
        except (ValueError, RuntimeError, OSError) as exc:
            report = {"status": "incomplete", "error": str(exc)}
        if not details:
            report = self.summarize(request_id, report)
        self.respond(request_id, tool_result(report), modern)

    def respond(self, request_id, result: dict, modern: bool):
        if modern:
            result["resultType"] = "complete"
        send(id=request_id, result=result)

    def dispatch(self, request: dict) -> None:
        if (
            not isinstance(request, dict)
            or request.get("jsonrpc") != "2.0"
            or not isinstance(request.get("method"), str)
        ):
            return error(None, -32600, "Invalid Request")
        method = request["method"]
        params = request.get("params", {})
        if "id" not in request:
            if method == "notifications/cancelled" and isinstance(params, dict):
                key = params.get("requestId")
                if (
                    type(key) in (int, str)
                    and key in self.pending
                    and not self.pending[key].cancelling()
                ):
                    self.pending[key].cancel()
            return
        key = request["id"]
        if type(key) not in (int, str):
            return error(None, -32600, "Invalid request ID")
        if key in self.pending:
            return error(key, -32600, "Duplicate request ID")
        if not isinstance(params, dict) or not isinstance(params.get("_meta", {}), dict):
            return error(key, -32602, "Invalid parameters")
        meta = params.get("_meta", {})
        version = meta.get(NAMESPACE + "protocolVersion")
        modern = version == MODERN
        if NAMESPACE + "protocolVersion" in meta and not isinstance(version, str):
            return error(key, -32602, "Invalid protocol version")
        if version is not None and not modern:
            return error(
                key,
                -32022,
                "Unsupported protocol version",
                data={"requested": version, "supported": [MODERN, *LEGACY]},
            )
        if modern and not isinstance(meta.get(NAMESPACE + "clientCapabilities"), dict):
            return error(key, -32602, "Missing MCP client capabilities")
        if method == "initialize":
            requested = params.get("protocolVersion")
            self.legacy = True
            result = {
                "protocolVersion": requested if requested in LEGACY else LEGACY[0],
                "serverInfo": INFO,
                "capabilities": CAPABILITIES,
            }
        elif method == "server/discover":
            if not modern:
                return error(key, -32602, "Missing MCP request metadata")
            result = {
                "supportedVersions": [MODERN, *LEGACY],
                "capabilities": CAPABILITIES,
                "_meta": {NAMESPACE + "serverInfo": INFO},
            }
        elif method == "ping":
            result = {}
        elif not modern and not self.legacy:
            return error(key, -32602, "Initialize first or supply MCP request metadata")
        elif method == "tools/list":
            result = {"tools": list(self.tools.values())}
        elif method == "tools/call":
            arguments = params.get("arguments", {})
            try:
                command = self.command(params.get("name", ""), arguments)
            except ValueError as exc:
                return error(key, -32602, str(exc))
            token = meta.get("progressToken")
            if token is not None and type(token) not in (str, int):
                return error(key, -32602, "Invalid progress token")
            task = asyncio.create_task(
                self.call(
                    key, params["name"], command, arguments.get("details", False), token, modern
                )
            )
            self.pending[key] = task
            task.add_done_callback(lambda _: self.pending.pop(key, None))
            return
        elif method == "resources/list":
            result = {
                "resources": [
                    {
                        "uri": "quality://capabilities",
                        "name": "Supported checks",
                        "mimeType": "application/json",
                    },
                    {
                        "uri": "quality://checks",
                        "name": "Check tools and scope",
                        "mimeType": "application/json",
                    },
                ]
            }
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        elif method == "resources/read":
            uri = params.get("uri")
            if uri == "quality://capabilities":
                text = encode(CHECK_CAPABILITIES)
            elif uri == "quality://checks":
                text = encode(check_catalog())
            elif isinstance(uri, str) and uri.startswith("quality://reports/"):
                text = self.reports.get(uri.partition("?")[0], {}).get(uri)
                if text is None:
                    return error(
                        key,
                        -32602 if modern else -32002,
                        "Unknown or expired Quality report page. Reports are local to this session and may be evicted.",
                    )
            else:
                return error(key, -32602 if modern else -32002, "Unknown Quality resource")
            result = {"contents": [{"uri": uri, "mimeType": "application/json", "text": text}]}
        else:
            return error(key, -32601, "Method not found")
        self.respond(key, result, modern)

    async def listen(self) -> None:
        while line := await asyncio.to_thread(sys.stdin.buffer.readline):
            try:
                request = json.loads(line)
            except (ValueError, RecursionError):
                error(None, -32700, "Parse error")
                continue
            self.dispatch(request)
        # Batch clients may close stdin and keep reading answers. Only cancel
        # outstanding calls when their output pipe has also been disconnected.
        poller = select.poll()
        poller.register(sys.stdout, select.POLLERR | select.POLLHUP)
        while self.pending:
            tasks = list(self.pending.values())
            if poller.poll(0):
                for task in tasks:
                    if not task.cancelling():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                break
            await asyncio.wait(tasks, timeout=0.2)


def serve(project: str, argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="quality mcp", description="Serve local Quality tools over stdio."
    )
    parser.add_argument(
        "--allow-format", action="store_true", help="enable the writable quality_format tool"
    )
    parser.add_argument(
        "--path-alias", action="append", default=[], help="absolute container path for this project"
    )
    args = parser.parse_args(argv)
    root = Path(project).resolve()
    if not root.is_dir():
        parser.error("project directory does not exist")
    asyncio.run(Server(root, args.path_alias, args.allow_format).listen())
    return 0
