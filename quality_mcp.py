"""Local, newline-delimited MCP transport. Tool calls use the public CLI."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
from pathlib import Path
import signal
import sys
import uuid

from quality import CHECK_CAPABILITIES, CHECK_MODES, TOOL_ROOT, VERSION

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
NAMESPACE = "io.modelcontextprotocol/"
INFO = {"name": "quality", "version": VERSION}
CAPABILITIES = {"tools": {}, "resources": {}}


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


class Server:
    def __init__(self, project: Path, aliases: list[str], allow_format: bool):
        self.project = project
        self.aliases = aliases
        self.tools = tools(allow_format)
        self.pending: dict[str | int, asyncio.Task] = {}
        self.lock = asyncio.Lock()
        self.reports: dict[str, str] = {}
        self.legacy = False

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

    async def execute(self, command: list[str], token) -> dict:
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
            step = 0
            async for line in process.stderr:
                if token is not None and line.startswith(b"quality: "):
                    step += 1
                    send(
                        method="notifications/progress",
                        params={
                            "progressToken": token,
                            "progress": step,
                            "message": line[9:].decode(errors="replace").strip(),
                        },
                    )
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
                await process.wait()
            output.cancel()

    async def call(
        self, request_id, command: list[str], details: bool, token, modern: bool
    ) -> None:
        try:
            async with self.lock:
                report = await self.execute(command, token)
            if not details and "details" in report:
                full = report.pop("details")
                if report["status"] != "passed":
                    uri = f"quality://reports/{uuid.uuid4().hex}"
                    self.reports[uri] = encode(full)
                    if len(self.reports) > 8:
                        del self.reports[next(iter(self.reports))]
                    report["report_uri"] = uri
        except (ValueError, RuntimeError, OSError) as exc:
            report = {"status": "incomplete", "error": str(exc)}
        result = {
            "content": [{"type": "text", "text": encode(report)}],
            "structuredContent": report,
            "isError": report["status"] == "incomplete",
        }
        self.respond(request_id, result, modern)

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
                if type(key) in (int, str) and key in self.pending:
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
                self.call(key, command, arguments.get("details", False), token, modern)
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
                    }
                ]
            }
        elif method == "resources/templates/list":
            result = {"resourceTemplates": []}
        elif method == "resources/read":
            uri = params.get("uri")
            if uri == "quality://capabilities":
                text = encode(CHECK_CAPABILITIES)
            elif isinstance(uri, str) and uri in self.reports:
                text = self.reports[uri]
            else:
                return error(key, -32602 if modern else -32002, "Unknown or expired Quality report")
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
        if self.pending:
            await asyncio.gather(*self.pending.values(), return_exceptions=True)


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
