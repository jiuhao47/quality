#!/usr/bin/env python3
"""Run the extracted, versioned quality toolchain against any project."""

from __future__ import annotations

import argparse
import ast
from contextlib import ExitStack, contextmanager
import csv
import fnmatch
import glob
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import NotRequired, TypedDict

if sys.version_info < (3, 11):
    raise SystemExit("Quality requires Python 3.11+. Install it and rerun the command.")

import tomllib

from quality_images import (
    CAPABILITIES,
    COMPONENTS,
    PRETTIER_FORMATS,
    RELEASE_FILE,
    TOOL_ROOT,
    TOOLCHAIN_VERSION,
    VERSION,
    ImageSpec,
    available_release,
    build_image,
    docker_cache,
    docker_command,
    docker_settings,
    inspect_image,
    install_profiles,
    provision_images,
    runtime_image,
    select_image,
)

EXCLUDED_PARTS = {
    ".git",
    ".venv",
    "venv",
    ".quality-tools",
    "__pycache__",
    "node_modules",
    ".mypy_cache",
    ".ruff_cache",
    ".pytest_cache",
    "target",
    "vendor",
    "build",
    "dist",
}
CPP = {".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".hxx"}
PRETTIER = set().union(*PRETTIER_FORMATS.values())
PYTHON = {".py", ".pyi"}
SHELL = {".sh", ".bash"}
JAVASCRIPT = PRETTIER_FORMATS["javascript"] | PRETTIER_FORMATS["typescript"]
TYPESCRIPT = PRETTIER_FORMATS["typescript"]
LUA = {".lua", ".luau"}
KOTLIN = {".kt", ".kts"}
SCALA = {".scala", ".sbt"}
DOTNET = {".cs", ".vb"}
DOTNET_FORMAT = ["dotnet-format", "whitespace", ".", "--folder"]
TERRAFORM = {".tf", ".tfvars", ".tofu"}
EXTRA_CHECKS = {
    "sql:lint": ({".sql"}, ["sqlfluff", "lint"]),
    "lua:lint": ({".lua"}, ["luacheck", "--no-color"]),
    "kotlin:lint": (KOTLIN, ["ktlint", "--relative"]),
    "csharp:lint": (
        {".cs"},
        [*DOTNET_FORMAT, "--verify-no-changes", "--include"],
    ),
    "vbnet:lint": (
        {".vb"},
        [*DOTNET_FORMAT, "--verify-no-changes", "--include"],
    ),
    "php:lint": ({".php"}, ["phpcs", "--report=full"]),
    "ruby:lint": (
        {".rb", ".rake", "Gemfile", "Rakefile"},
        ["rubocop", "--cache", "false", "--no-color", "--force-exclusion"],
    ),
    "dart:analysis": ({".dart"}, ["dart", "analyze", "--fatal-infos"]),
    "swift:lint": ({".swift"}, ["swiftlint", "lint", "--strict", "--no-cache"]),
    "powershell:lint": ({".ps1", ".psm1", ".psd1"}, ["quality-powershell-check"]),
    "clojure:lint": (
        {".clj", ".cljs", ".cljc", ".edn"},
        ["clj-kondo", "--cache", "false", "--lint"],
    ),
    "groovy:lint": (
        {".groovy", ".gradle", "Jenkinsfile"},
        ["npm-groovy-lint", "--noserver", "--files"],
    ),
    "perl:lint": ({".pl", ".pm", ".t"}, ["perlcritic"]),
    "r:lint": ({".r", ".R"}, ["quality-r-check"]),
    "raku:lint": ({".raku", ".rakumod", ".rakutest", ".p6", ".pm6"}, ["raku", "-c"]),
    "scala:lint": (SCALA, ["scalafmt", "--test", "--mode", "any"]),
    "salesforce:lint": ({".cls", ".trigger"}, ["quality-pmd-check"]),
    "protobuf:lint": ({".proto"}, ["protolint", "lint"]),
    "graphql:check": (PRETTIER_FORMATS["graphql"], ["prettier", "--check"]),
    "xml:lint": ({".xml", ".xsd", ".xsl", ".xslt", ".svg"}, ["xmllint", "--nonet", "--noout"]),
    "dotenv:lint": (set(), ["dotenv-linter", "--no-color"]),
    "terraform:format": (TERRAFORM, ["tofu", "fmt", "-check", "-diff"]),
}
SINGLE_FILE_CHECKS = {"dart:analysis", "groovy:lint", "raku:lint", "terraform:format"}
FINDING_EXITS = {
    "luacheck": {1, 2},
    "dotnet-format": {2},
    "phpcs": {1, 2},
    "dart": {1, 2, 3},
    "swiftlint": {2},
    "xmllint": {1, 4},
    "clj-kondo": {2, 3},
    "tofu": {1, 2, 3},
    "quality-pmd-check": {4},
    "perlcritic": {2},
    "check-jsonschema": {1},
}
YAML = {".yml", ".yaml"}
CHECKSTYLE_CONFIGS = ("checkstyle.xml", "config/checkstyle/checkstyle.xml", ".checkstyle.xml")
SHELL_INTERPRETERS = {"sh", "bash", "dash", "ash", "ksh", "mksh"}
TEXT_SUFFIXES = (CPP | PRETTIER | PYTHON | SHELL | LUA | {".go", ".java", ".rs", ".toml"}).union(
    *(set(item for item in formats if item.startswith(".")) for formats, _ in EXTRA_CHECKS.values())
)
TEXT_NAMES = {
    ".clang-format",
    ".dockerignore",
    ".editorconfig",
    ".gitignore",
    ".gitmodules",
    ".shellcheckrc",
    "AGENTS.md",
    "Dockerfile",
    "Justfile",
    "Makefile",
}.union(
    *(
        set(item for item in formats if not item.startswith("."))
        for formats, _ in EXTRA_CHECKS.values()
    )
)
OPTIONAL_FORMATTERS = {
    "prettier": PRETTIER,
    "rustfmt": {".rs"},
    "cpp-format": CPP,
    "java-format": {".java"},
    "lua": LUA,
    "terraform": TERRAFORM,
    "kotlin": KOTLIN,
    "scala": SCALA,
    "dotnet": DOTNET,
}
QUICK_FORMATTERS = (
    (PYTHON, ["ruff", "format", "--force-exclude"], ["--check"], []),
    (PRETTIER, ["prettier"], ["--check"], ["--write"]),
    (SHELL, ["shfmt", "--apply-ignore"], ["-d"], ["-w"]),
    ({".go"}, ["gofmt"], ["-l"], ["-w"]),
    (CPP, ["clang-format"], ["--dry-run", "--Werror"], ["-i"]),
    ({".java"}, ["google-java-format"], ["--dry-run", "--set-exit-if-changed"], ["--replace"]),
    (LUA, ["stylua", "--respect-ignores"], ["--check"], []),
    (TERRAFORM, ["tofu", "fmt"], ["-check", "-diff"], []),
    (KOTLIN, ["ktlint", "--relative"], [], ["--format"]),
    (SCALA, ["scalafmt", "--mode", "any"], ["--test"], []),
    (DOTNET, DOTNET_FORMAT, ["--verify-no-changes", "--include"], ["--include"]),
)
CHECK_MODES = ("quick", "check", "hygiene", "format-check", "lint-all", "type-check", "go-vet")
COMMANDS = (
    "plan",
    "mcp",
    "quick",
    "doctor",
    "tools",
    "build-core",
    "check",
    "hygiene",
    "format",
    "format-check",
    "lint-all",
    "type-check",
    "go-vet",
    "build",
    "versions",
    "run",
    "shell",
)


def run(command: list[str], cwd: Path) -> None:
    print("+ " + shlex.join(command), flush=True)
    subprocess.run(command, cwd=cwd, check=True)


def duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key!r}")
        result[key] = value
    return result


def is_dotenv(path: Path) -> bool:
    return path.name == ".env" or path.name.startswith(".env.")


def is_text(path: Path, suffix: str) -> bool:
    return (
        suffix in TEXT_SUFFIXES
        or is_dotenv(path)
        or path.name in TEXT_NAMES
        or path.name.startswith("Dockerfile")
        or path.name.endswith(".Dockerfile")
    )


def hygiene_diagnostics(path: Path, raw: bytes) -> list[str]:
    failures = []
    try:
        source = raw.decode("utf-8")
        if "\r" in source:
            failures.append(f"{path}: CR/CRLF line endings")
        if source and not source.endswith("\n"):
            failures.append(f"{path}: missing final newline")
        if path.suffix != ".md" and any(line.endswith((" ", "\t")) for line in source.splitlines()):
            failures.append(f"{path}: trailing whitespace")
        if path.suffix in PYTHON:
            ast.parse(source, filename=str(path))
        elif path.suffix == ".json":
            json.loads(source, object_pairs_hook=duplicate_keys)
        elif path.suffix == ".toml":
            tomllib.loads(source)
    except (UnicodeError, SyntaxError, ValueError) as error:
        failures.append(f"{path}: {error}")
    return failures


class Project:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.excludes: list[str] = []
        self.verification: list[str] = []
        self.schemas: dict[str, str] = {}
        self.kubernetes: dict[str, str] = {}
        config = self.root / "quality.toml"
        if config.is_file():
            settings = tomllib.loads(config.read_text(encoding="utf-8")).get("quality", {})
            if not isinstance(settings, dict):
                raise ValueError("quality.toml requires a [quality] table")
            self.verification = settings.get("verification", [])
            if not isinstance(self.verification, list) or not all(
                isinstance(entry, str) for entry in self.verification
            ):
                raise ValueError("quality.verification must be an array of project instructions")
            self.excludes = settings.get("exclude", [])
            if not isinstance(self.excludes, list) or not all(
                isinstance(p, str) for p in self.excludes
            ):
                raise ValueError("quality.exclude must be an array of relative path patterns")
            for key in ("schemas", "kubernetes"):
                mapping = settings.get(key, {})
                if not isinstance(mapping, dict) or not all(
                    isinstance(value, str) for value in mapping.values()
                ):
                    raise ValueError(
                        f"quality.{key} must map file patterns to project-relative schema paths"
                    )
                if key == "schemas":
                    self.schemas = mapping
                else:
                    self.kubernetes = mapping

    def schema_path(self, path: Path, mapping: dict[str, str]) -> Path | None:
        for pattern, source in mapping.items():
            if fnmatch.fnmatchcase(path.as_posix(), pattern):
                candidate = Path(source)
                absolute = (self.root / candidate).resolve()
                if candidate.is_absolute() or not absolute.is_relative_to(self.root):
                    raise ValueError(f"schema must be project-relative: {source}")
                return absolute
        return None

    def active(self, path: Path) -> bool:
        name = path.as_posix()
        return not any(part in EXCLUDED_PARTS for part in path.parts) and not any(
            fnmatch.fnmatchcase(name, pattern)
            or name == pattern.rstrip("/")
            or name.startswith(pattern.rstrip("/") + "/")
            for pattern in self.excludes
        )

    def file_suffix(self, path: Path) -> str:
        if path.suffix:
            return path.suffix
        with (self.root / path).open("rb") as source:
            line = source.readline(256)
        if not line.startswith(b"#!"):
            return ""
        command = line[2:].decode("utf-8", errors="replace").split()
        if not command:
            return ""
        interpreter = Path(command[0]).name
        if interpreter == "env":
            arguments = command[1:]
            if arguments[:1] == ["-S"]:
                arguments = arguments[1:]
            interpreter = arguments[0] if arguments else ""
        return ".sh" if interpreter in SHELL_INTERPRETERS else ""

    def nearest_config(self, path: Path, names: tuple[str, ...]) -> Path | None:
        for parent in path.parents:
            for name in names:
                candidate = parent / name
                if (self.root / candidate).is_file():
                    return candidate
        return None

    def discover(self, given: list[str]) -> list[Path]:
        paths: list[Path] = []

        def walk(directory: Path) -> None:
            for current, dirs, files in os.walk(directory):
                parent = Path(current)
                dirs[:] = [d for d in dirs if self.active((parent / d).relative_to(self.root))]
                paths.extend((parent / f).relative_to(self.root) for f in files)

        if given:
            for value in given:
                absolute = Path(value) if Path(value).is_absolute() else self.root / value
                absolute = absolute.resolve()
                if not absolute.is_relative_to(self.root):
                    raise ValueError(f"path is outside project: {value}")
                if absolute.is_dir():
                    if self.active(absolute.relative_to(self.root)):
                        walk(absolute)
                elif absolute.is_file():
                    paths.append(absolute.relative_to(self.root))
                else:
                    raise ValueError(f"path does not exist: {value}")
        elif shutil.which("git"):
            git = subprocess.run(
                ["git", "ls-files", "-co", "--exclude-standard", "-z"],
                cwd=self.root,
                capture_output=True,
            )
            if git.returncode == 0:
                paths = [Path(os.fsdecode(p)) for p in git.stdout.split(b"\0") if p]
            else:
                walk(self.root)
        else:
            walk(self.root)
        return sorted(
            {
                p
                for p in paths
                if self.active(p)
                and (self.root / p).is_file()
                and (self.root / p).resolve().is_relative_to(self.root)
            }
        )

    def manifests(
        self, paths: list[Path], filename: str, suffix: str, omitted: set[Path] | None = None
    ) -> list[Path]:
        manifests = {p for p in paths if p.name == filename}
        for path in paths:
            if path.suffix != suffix:
                continue
            for parent in path.parents:
                candidate = parent / filename
                if (self.root / candidate).is_file():
                    manifests.add(candidate)
                    break
            else:
                if omitted is not None:
                    omitted.add(path)
        return sorted(manifests)

    def rust_edition(self, path: Path) -> str:
        for parent in path.parents:
            manifest = self.root / parent / "Cargo.toml"
            if manifest.is_file():
                data = tomllib.loads(manifest.read_text())
                edition = data.get("package", {}).get("edition")
                if isinstance(edition, str):
                    return edition
                inherited = data.get("workspace", {}).get("package", {}).get("edition")
                if isinstance(inherited, str):
                    return inherited
        return "2015"

    def rust_format_jobs(self, paths: list[Path]):
        editions: dict[str, list[str]] = {}
        for path in paths:
            if path.suffix == ".rs":
                editions.setdefault(self.rust_edition(path), []).append(f"./{path}")
        for edition, files in editions.items():
            yield ["rustfmt", "--edition", edition, "--config", "skip_children=true"], files


def batches(values: list[str], size: int = 100):
    for offset in range(0, len(values), size):
        yield values[offset : offset + size]


class FileResult(TypedDict):
    changed: NotRequired[bool]
    file: str
    status: str
    reason: str


class Diagnostic(TypedDict):
    findings: NotRequired[list[dict]]
    tool: str
    files: list[str]
    status: str
    output: str


class MissingComponent(TypedDict):
    component: str
    files: list[str]
    install_command: str


class QuickReport:
    def __init__(self) -> None:
        self.start = time.monotonic()
        self.reports: list[dict] = []
        self.checks: list[dict] = []
        self.not_run: list[dict] = []
        self.coverage: dict[str, int] = {}
        self.input_targets: dict[str, list[str]] = {}
        self.files: list[FileResult] = []
        self.diagnostics: list[Diagnostic] = []
        self.missing_components: list[MissingComponent] = []

    def notice(self, tool: str, files: list[str], status: str, output: str) -> None:
        self.diagnostics.append(
            {
                "tool": tool,
                "files": [str(Path(file)) for file in files],
                "status": status,
                "output": output.strip(),
            }
        )

    def record(self, kind: str, files: list[str], start: int) -> None:
        findings = self.diagnostics[start:]
        status = (
            "incomplete"
            if any(d["status"] == "incomplete" for d in findings)
            else "issues"
            if findings
            else "passed"
        )
        self.checks.append(
            {
                "check": kind,
                "targets": [str(Path(name)) for name in files],
                "status": status,
                "diagnostics": list(range(start, len(self.diagnostics))),
            }
        )

    def merge(self, data: dict, prefix: Path = Path(".")) -> None:
        """Keep diagnostic indexes local to the report in which they appear."""
        offset = len(self.diagnostics)
        for check in data.get("checks", []):
            self.checks.append(
                {
                    **check,
                    "targets": [str(prefix / f) for f in check["targets"]],
                    "diagnostics": [offset + index for index in check["diagnostics"]],
                }
            )
        for name, targets in data.get("input_targets", {}).items():
            self.input_targets[str(prefix / name)] = [str(prefix / f) for f in targets]
        for row in data.get("not_run", []):
            self.not_run.append({**row, "file": str(prefix / row["file"])})
        for item in data["diagnostics"]:
            diagnostic: Diagnostic = item.copy()
            diagnostic["files"] = [str(prefix / f) for f in item["files"]]
            if "findings" in item:
                diagnostic["findings"] = [
                    {**finding, "file": str(prefix / finding["file"])}
                    if "file" in finding
                    else finding
                    for finding in item["findings"]
                ]
            self.diagnostics.append(diagnostic)
        for missing in data["missing_components"]:
            add_missing(self, missing["component"], [str(prefix / f) for f in missing["files"]])
        for item in data["files"]:
            entry: FileResult = item.copy()
            entry["file"] = str(prefix / entry["file"])
            self.files.append(entry)

    def data(self) -> dict:
        incomplete = (
            bool(self.missing_components)
            or any(file["status"] in {"skipped", "partial"} for file in self.files)
            or any(item["status"] == "incomplete" for item in self.diagnostics)
        )
        failed = any(item["status"] == "issues" for item in self.diagnostics)
        status = "incomplete" if incomplete else "issues" if failed else "passed"
        formatted = sum(
            file["status"] == "formatted" or file.get("changed", False) for file in self.files
        )
        skipped = sum(file["status"] in {"skipped", "ignored"} for file in self.files)
        partial = sum(file["status"] == "partial" for file in self.files)
        checked = len(self.files) - skipped - partial
        elapsed = round(time.monotonic() - self.start, 3)
        return {
            "version": VERSION,
            "report_version": 1,
            "checks": self.checks,
            "not_run": self.not_run,
            **({"coverage": self.coverage} if self.coverage else {}),
            **({"input_targets": self.input_targets} if self.input_targets else {}),
            "status": status,
            "checked": checked,
            "formatted": formatted,
            "skipped": skipped,
            "partial": partial,
            "missing_components": self.missing_components,
            "elapsed_seconds": elapsed,
            "files": self.files,
            "diagnostics": self.diagnostics,
        }

    def finish(self, as_json: bool, *, color: bool = False) -> int:
        data = self.data()
        status = data["status"]
        if as_json:
            print(json.dumps(data))
        else:
            for file in self.files:
                if file.get("changed") and status == "incomplete":
                    print(f"Changed {file['file']}")
                if file["status"] in {"skipped", "ignored"}:
                    print(f"Skipped {file['file']} ({file['reason']})")
                if file["status"] == "partial":
                    print(f"Partial {file['file']} ({file['reason']})")
            for row in self.not_run:
                print(f"Not run · {row['check']} · {row['file']} ({row['reason']})")
            for missing in self.missing_components:
                print(f"Install {missing['component']} · {missing['install_command']}")
            for item in self.diagnostics:
                print(f"{item['tool']} · {item['status']}")
                print(item["output"])
            heading = {"incomplete": "Incomplete", "issues": "Issues found", "passed": "Passed"}[
                status
            ]
            if color:
                code = {"incomplete": 33, "issues": 31, "passed": 32}[status]
                heading = f"\x1b[{code}m{heading}\x1b[0m"
            print(
                f"{heading} · {data['checked']} checked · {data['formatted']} formatted · "
                f"{data['partial']} partial · {data['skipped']} skipped · {data['elapsed_seconds']:.3f}s"
            )
        return {"passed": 0, "issues": 1, "incomplete": 2}[status]


def quick_error(args: argparse.Namespace, message: str) -> int:
    report = QuickReport()
    report.notice("quality", [], "incomplete", message)
    return report.finish(args.json, color=args.color)


def quick_paths(
    project: Project, values: list[str], report: QuickReport, *, read_source: bool = True
) -> dict[Path, tuple[FileResult, bytes]]:
    selected = {}
    for value in dict.fromkeys(values):
        relative = Path(value)
        absolute = project.root / relative
        reason = ""
        source = b""
        try:
            if relative.is_absolute() or ".." in relative.parts:
                reason = "use a project-relative file path"
            elif absolute.resolve() != absolute:
                reason = "symbolic links are outside quick's file selection"
            elif not project.active(relative):
                reason = "excluded by quality file selection"
            elif not absolute.is_file():
                reason = "expected an existing regular file"
            elif not is_text(relative, project.file_suffix(relative)):
                reason = "unsupported file type"
            elif read_source:
                source = absolute.read_bytes()
                if b"\0" in source:
                    reason = "binary file"
        except (OSError, RuntimeError) as error:
            reason = str(error)

        if not reason and relative in selected:
            continue
        file: FileResult = {
            "file": str(relative),
            "status": "skipped" if reason else "checked",
            "reason": reason,
        }
        if reason or read_source:
            report.files.append(file)
        if not reason:
            selected[relative] = (file, source)
    return selected


# Prettier's CLI exits successfully for ignored files. Query its file API first
# so a skipped file is visible to both text and JSON callers.
PRETTIER_IGNORES = """
const fs = require('node:fs');
const prettier = require('/usr/local/lib/node_modules/prettier');
const files = JSON.parse(fs.readFileSync(0, 'utf8'));
const ignorePath = ['.gitignore', '.prettierignore'];
Promise.all(files.map(async file =>
  (await prettier.getFileInfo(file, { ignorePath, resolveConfig: false })).ignored
)).then(results => process.stdout.write(JSON.stringify(results))).catch(error => {
  process.stderr.write(String(error));
  process.exitCode = 1;
});
"""


def prepared_quick_paths(project: Project, files: list[str], tool: str) -> list[str]:
    if tool == "ruff":
        result = subprocess.run(
            ["ruff", "check", "--force-exclude", "--show-files", *files],
            cwd=project.root,
            text=True,
            capture_output=True,
            errors="replace",
        )
        if result.returncode:
            raise ValueError(result.stderr.strip() or "Ruff could not resolve its file selection")
        found = set(result.stdout.splitlines())
        return [file for file in files if str(project.root / file) in found]
    if tool == "prettier":
        result = subprocess.run(
            ["node", "-e", PRETTIER_IGNORES],
            input=json.dumps(files),
            cwd=project.root,
            text=True,
            capture_output=True,
            errors="replace",
        )
        if result.returncode:
            raise ValueError(
                result.stderr.strip() or "Prettier could not resolve its file selection"
            )
        return [
            file
            for file, ignored in zip(files, json.loads(result.stdout), strict=True)
            if not ignored
        ]
    if tool == "shfmt":
        result = subprocess.run(
            ["shfmt", "--apply-ignore", "-f=0", *files],
            cwd=project.root,
            text=True,
            capture_output=True,
            errors="replace",
        )
        if result.returncode:
            raise ValueError(result.stderr.strip() or "shfmt could not resolve its file selection")
        found = set(result.stdout.split("\0"))
        return [file for file in files if file in found]
    if tool == "stylua":
        result = subprocess.run(
            ["stylua", "--respect-ignores", "--check", "--verbose", *files],
            cwd=project.root,
            text=True,
            capture_output=True,
            errors="replace",
        )
        if result.returncode not in {0, 1}:
            raise ValueError(command_error(result))
        found = {
            line.removeprefix("debug: formatted ").rsplit(" in ", 1)[0]
            for line in result.stderr.splitlines()
            if line.startswith("debug: formatted ")
        }
        return [file for file in files if file in found]
    return files


def shfmt_explicit_path(project: Project, file: str) -> bool:
    # Discovery misses some shebangs, including env -S. Stdin mode still
    # applies the file's EditorConfig rules and emits nothing if ignored.
    with (project.root / file).open("rb") as source:
        result = subprocess.run(
            ["shfmt", "--apply-ignore", "--filename", file],
            cwd=project.root,
            stdin=source,
            capture_output=True,
        )
    return bool(result.stdout or result.returncode)


def pyright_diagnostics(
    report: QuickReport, scope: list[str], result: subprocess.CompletedProcess[str], output: str
) -> None:
    tool = "pyright"
    try:
        entries = json.loads(result.stdout)["generalDiagnostics"]
    except (ValueError, KeyError, TypeError):
        entries = []
    if not entries:
        report.notice(tool, scope, "incomplete", output or "Pyright did not report diagnostics")
        return
    parsed = []
    messages = []
    for entry in entries:
        position = entry.get("range", {}).get("start", {})
        name = entry.get("file", "").removeprefix("/workspace/")
        finding = {"tool": tool, "message": entry["message"], "severity": entry["severity"]}
        if name:
            finding["file"] = name
        if position:
            finding.update(line=position["line"] + 1, column=position["character"] + 1)
            name += f":{finding['line']}:{finding['column']}"
        if rule := entry.get("rule"):
            finding["rule"] = rule
        parsed.append(finding)
        messages.append(
            f"{name} - {entry['severity']}: {entry['message']}" + (f" ({rule})" if rule else "")
        )
    if result.stderr.strip():
        messages.append(result.stderr.strip())
    report.notice(tool, scope, "issues", "\n".join(messages))
    report.diagnostics[-1]["findings"] = parsed


def quick_tool(
    project: Project,
    report: QuickReport,
    command: list[str],
    files: list[str],
    *,
    writing: bool = False,
    cwd: Path | None = None,
    affected: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> None:
    tool = Path(command[0]).name
    scope = files if affected is None else affected
    try:
        result = subprocess.run(
            [*command, *files],
            cwd=cwd or project.root,
            env=env,
            text=True,
            capture_output=True,
            errors="replace",
        )
    except OSError as error:
        report.notice(tool, scope, "incomplete", str(error))
        return
    output = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
    if tool == "pyright" and result.returncode == 1:
        pyright_diagnostics(report, scope, result, output)
        return
    if result.returncode:
        # Ruff and Prettier use exit 2 for configuration errors as well as
        # some syntax errors. Preserve the tool's native diagnostic.
        source_issue = (
            result.returncode in FINDING_EXITS.get(tool, {1})
            or (tool == "cargo" and result.returncode == 101)
            or (tool == "checkstyle" and "Checkstyle ends with" in output)
            or tool == "gofmt"
            or "SyntaxError:" in output
        )
        if writing:
            source_issue = False
        report.notice(
            tool,
            scope,
            "issues" if source_issue else "incomplete",
            output or f"Exited with status {result.returncode}",
        )
    elif tool == "gofmt" and not writing and result.stdout.strip():
        report.notice(tool, scope, "issues", f"Go files need formatting:\n{result.stdout.rstrip()}")


def quick(args: argparse.Namespace) -> int:
    report = QuickReport()
    project = Project(Path(args.project))
    selected = quick_paths(project, args.paths, report)
    for path, (file, _) in selected.items():
        for profile in args.without:
            if path.suffix in OPTIONAL_FORMATTERS[profile]:
                status = "skipped" if args.format_only else "partial"
                reason = (
                    "formatter unavailable"
                    if args.format_only
                    else "formatter unavailable; ran hygiene"
                )
                file.update(status=status, reason=reason)

    prepared = []
    extensions = {path: project.file_suffix(path) for path in selected}
    jobs = [
        (
            command,
            check,
            write,
            [
                f"./{path}"
                for path, (file, _) in selected.items()
                if extensions[path] in suffixes and file["status"] == "checked"
            ],
        )
        for suffixes, command, check, write in QUICK_FORMATTERS
    ]
    active = [path for path, (file, _) in selected.items() if file["status"] == "checked"]
    jobs.extend(
        (command, ["--check"], [], files) for command, files in project.rust_format_jobs(active)
    )
    for command, check, write, files in jobs:
        if not files:
            continue
        tool = command[0]
        explicit_shell = []
        try:
            available = [tool, "node"] if tool == "prettier" else [tool]
            for executable in available:
                if shutil.which(executable) is None:
                    raise ValueError(f"{executable} is missing from the selected image")
            eligible = []
            for batch in batches(files):
                eligible.extend(prepared_quick_paths(project, batch, tool))
            if tool == "shfmt":
                found = set(eligible)
                explicit_shell = [
                    file
                    for file in files
                    if file not in found
                    and not Path(file).suffix
                    and shfmt_explicit_path(project, file)
                ]
        except (OSError, ValueError) as error:
            eligible = []
            report.notice(tool, files, "incomplete", str(error))
            reason = f"{tool} could not determine coverage"
            skipped_status = "skipped"
        else:
            reason = f"excluded by {tool}"
            skipped_status = "ignored" if args.format_only else "skipped"
        eligible_set = set(eligible).union(explicit_shell)
        for file in files:
            if file not in eligible_set:
                selected[Path(file)][0].update(status=skipped_status, reason=reason)
        if eligible:
            prepared.append((command, check, write, eligible))
        if explicit_shell:
            prepared.append((["shfmt"], check, write, explicit_shell))

    safe_to_write = all(file["status"] in {"checked", "ignored"} for file in report.files)
    if args.barrier:
        # All image workers finish their native preflight before any one formats.
        print(json.dumps({"ready": safe_to_write}), flush=True)
        decision = sys.stdin.readline().strip()
        safe_to_write = safe_to_write and decision == "format"
    if args.fix and safe_to_write:
        for command, _, write, files in prepared:
            for batch in batches(files, size=1 if command[0] == "tofu" else 100):
                start = len(report.diagnostics)
                quick_tool(project, report, [*command, *write], batch, writing=True)
                report.record(command[0] + ":write", batch, start)

    for path, (file, before) in selected.items():
        if file["status"] in {"skipped", "ignored"}:
            continue
        try:
            after = (project.root / path).read_bytes() if args.fix and safe_to_write else before
        except OSError as error:
            file.update(status="skipped", reason=str(error))
            continue
        if after != before:
            file["status"] = "formatted"
            file["changed"] = True
        if not args.format_only:
            start = len(report.diagnostics)
            for diagnostic in hygiene_diagnostics(path, after):
                report.notice("hygiene", [str(path)], "issues", diagnostic)
            report.record("hygiene", [str(path)], start)

    for command, check, _, files in prepared:
        for batch in batches(files, size=1 if command[0] == "tofu" else 100):
            start = len(report.diagnostics)
            quick_tool(project, report, [*command, *check], batch)
            report.record(command[0] + ":format", batch, start)
            if command[0] == "ruff" and not args.format_only:
                start = len(report.diagnostics)
                quick_tool(project, report, ["ruff", "check", "--force-exclude"], batch)
                report.record("ruff:check", batch, start)
    failures = {
        name
        for item in report.diagnostics
        if item["status"] == "incomplete"
        for name in item["files"]
    }
    for entry in report.files:
        if entry["file"] in failures and entry["status"] in {"checked", "formatted"}:
            entry.update(status="partial", reason="tool did not complete")
    return report.finish(args.json, color=args.color)


def capability_name(profile: str) -> str:
    return "core" if profile == "core" else CAPABILITIES[profile][0]


def image_hint(profile: str) -> str:
    return f"run 'quality tools add {capability_name(profile)}'"


def add_missing(report: QuickReport, capability: str, files: list[str]) -> None:
    report.missing_components.append(
        {
            "component": capability,
            "files": files,
            "install_command": f"quality tools add {capability}",
        }
    )


def requested_image(reference: str) -> str:
    image = inspect_image(reference)
    if not image:
        raise ValueError(f"image {reference!r} is unavailable; run 'quality doctor'")
    return image


def command_error(result: subprocess.CompletedProcess[str]) -> str:
    return result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"


def docker_mount(source: Path, target: str, *, readonly: bool = False) -> str:
    # Docker parses --mount as CSV. Quote the entire field, including its key.
    value = io.StringIO()
    fields = ["type=bind", f"source={source}", f"target={target}"]
    if readonly:
        fields.append("readonly")
    csv.writer(value).writerow(fields)
    return value.getvalue().removesuffix("\r\n")


def doctor(args: argparse.Namespace) -> int:
    print(f"Quality {VERSION} · Python {'.'.join(map(str, sys.version_info[:3]))}")
    if shutil.which("docker") is None:
        print("Docker CLI unavailable. Install Docker Engine and start the daemon.")
        return 1
    settings = docker_settings()
    if settings:
        print(f"Quality Docker · {settings.socket}")
        if settings.cache_root:
            print(f"Cache · {settings.cache_root}")
    daemon = subprocess.run(
        docker_command("info", "--format", "{{.ServerVersion}}\n{{.DockerRootDir}}"),
        text=True,
        capture_output=True,
        errors="replace",
    )
    if daemon.returncode:
        print(
            f"Docker unavailable. Start Docker or select an accessible local Docker context.\n{command_error(daemon)}"
        )
        return 1
    version, _, root = daemon.stdout.strip().partition("\n")
    print(f"Docker {version} · reachable · data root {root}")
    if settings and settings.data_root and Path(root) != Path(settings.data_root):
        print(f"Expected Quality Docker data root {settings.data_root}")
        return 1
    release = available_release()
    healthy = True
    for profile in ("core",) if args.image else CAPABILITIES:
        choice = None if args.image else select_image(profile, release)
        image = choice.image if choice else inspect_image(args.image) if args.image else None
        if image is None:
            print(f"{profile} · missing · {image_hint(profile)}")
            healthy = healthy and profile != "core"
            continue
        version = subprocess.check_output(
            docker_command(
                "image",
                "inspect",
                "--format",
                '{{index .Config.Labels "org.opencontainers.image.version"}}',
                image,
            ),
            text=True,
        ).strip()
        expected = choice.version if choice else TOOLCHAIN_VERSION
        source = str(args.image)
        provider = choice.profile if choice else profile
        if choice:
            source = f"local {choice.reference}" if choice.local else f"locked {provider}"
        lock = release.get(provider)
        if lock:
            source += f" · pinned {lock.get('image_version', VERSION)} {lock['id'][:19]}"
        print(f"{profile} · {version or 'unlabelled'} · {image[:19]} · {source}")
        if version != expected:
            hint = (
                "select a compatible --image"
                if args.image
                else f"run 'quality build {provider}'"
                if choice and choice.local
                else image_hint(profile)
            )
            print(f"  expected image version {expected} · {hint}")
            healthy = False
    return 0 if healthy else 1


# The planner and workers share these definitions so a reported capability
# corresponds to the same tool and scope at selection and execution time.
FILE_CHECKS = {
    "python": (PYTHON, ["ruff", "check"]),
    "python:types": (PYTHON, ["pyright", "--outputjson"]),
    "shell:lint": (SHELL, ["shellcheck", "--severity=warning"]),
    "yaml:lint": ({".yaml", ".yml"}, ["yamllint"]),
    "markdown:lint": ({".md"}, ["markdownlint-cli2"]),
    "cpp:analysis": (
        CPP,
        [
            "cppcheck",
            "--quiet",
            "--enable=warning,performance,portability",
            "--error-exitcode=1",
            "--suppress=missingIncludeSystem",
        ],
    ),
}
WORKFLOW_CHECKS = [
    ["actionlint"],
    [
        "zizmor",
        "--offline",
        "--no-progress",
        "--min-severity",
        "medium",
        "--min-confidence",
        "high",
    ],
]
CHECK_CAPABILITIES = (
    "hygiene",
    "python",
    "rust",
    "python:types",
    "javascript:lint",
    "typescript:types",
    "go:analysis",
    "rust:analysis",
    "shell:lint",
    "yaml:lint",
    "markdown:lint",
    "cpp:analysis",
    "dockerfile:lint",
    "github-actions:lint",
    "java:lint",
    "schema:check",
    "kubernetes:check",
    *EXTRA_CHECKS,
)
DEFAULT_CHECKS = ("hygiene", "python", "python:types", "rust")
PROFILE_VERSIONS = {
    "core": ("python3", "ruff", "shfmt"),
    "prettier": ("prettier",),
    "python-types": ("pyright",),
    "javascript-lint": ("eslint",),
    "typescript-types": ("tsc",),
    "rustfmt": ("rustfmt",),
    "cpp-format": ("clang-format",),
    "cpp-analysis": ("cppcheck",),
    "java-format": ("google-java-format",),
    "go-analysis": ("go", "staticcheck"),
    "rust-analysis": ("cargo", "rustc"),
    "shell-lint": ("shellcheck",),
    "yaml-lint": ("yamllint",),
    "dockerfile-lint": ("hadolint",),
    "markdown-lint": ("markdownlint-cli2",),
    "github-actions-lint": ("actionlint", "zizmor"),
    "java-lint": ("checkstyle",),
    "sql": ("sqlfluff",),
    "lua": ("stylua", "luacheck"),
    "kotlin": ("ktlint",),
    "dotnet": ("dotnet-format",),
    "php": ("phpcs",),
    "ruby": ("rubocop",),
    "dart": ("dart",),
    "swift": ("swiftlint",),
    "powershell": ("pwsh",),
    "clojure": ("clj-kondo",),
    "groovy": ("npm-groovy-lint",),
    "perl": ("perlcritic",),
    "r": ("Rscript",),
    "raku": ("raku",),
    "pmd": ("pmd",),
    "scala": ("scalafmt",),
    "protobuf": ("protolint",),
    "xml": ("xmllint",),
    "dotenv": ("dotenv-linter",),
    "terraform": ("tofu",),
    "schema": ("check-jsonschema",),
    "kubernetes": ("kubeconform",),
}


class CheckJob(TypedDict):
    kind: str
    files: list[str]


def dockerfile(path: Path) -> bool:
    return path.name.startswith("Dockerfile") or path.name.endswith(".Dockerfile")


ESLINT_FLAT_CONFIGS = (
    "eslint.config.js",
    "eslint.config.mjs",
    "eslint.config.cjs",
    "eslint.config.ts",
    "eslint.config.mts",
    "eslint.config.cts",
)
ESLINT_LEGACY_CONFIGS = (
    ".eslintrc",
    ".eslintrc.js",
    ".eslintrc.cjs",
    ".eslintrc.json",
    ".eslintrc.yaml",
    ".eslintrc.yml",
)


def eslint_config(project: Project, path: Path) -> Path | None:
    config = project.nearest_config(path, ESLINT_FLAT_CONFIGS) or project.nearest_config(
        path, ESLINT_LEGACY_CONFIGS
    )
    if config:
        return config
    for parent in path.parents:
        candidate = parent / "package.json"
        try:
            settings = json.loads((project.root / candidate).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(settings, dict) and isinstance(settings.get("eslintConfig"), dict):
            return candidate
    return None


def eslint_check(project: Project, report: QuickReport, paths: list[Path]) -> None:
    groups: dict[Path, list[Path]] = {}
    for path in paths:
        config = eslint_config(project, path)
        if not config:
            report.notice("eslint", [str(path)], "incomplete", "No ESLint configuration found")
            continue
        groups.setdefault(config, []).append(path)
    for config, selected in groups.items():
        directory = config.parent
        executable = project.nearest_config(directory / "source.js", ("node_modules/.bin/eslint",))
        command = [str(project.root / executable) if executable else "eslint", "--"]
        cwd = project.root / directory
        env = {
            **os.environ,
            "ESLINT_USE_FLAT_CONFIG": str(config.name in ESLINT_FLAT_CONFIGS).lower(),
        }
        for offset in range(0, len(selected), 100):
            files = selected[offset : offset + 100]
            relative = [f"./{path.relative_to(directory)}" for path in files]
            quick_tool(
                project,
                report,
                command,
                relative,
                cwd=cwd,
                env=env,
                affected=[str(path) for path in files],
            )


def is_tsconfig(path: Path) -> bool:
    return path.name == "tsconfig.json" or (
        path.name.startswith("tsconfig.") and path.suffix == ".json"
    )


def typescript_check(project: Project, report: QuickReport, paths: list[Path]) -> None:
    configs: dict[Path, list[Path]] = {}
    for path in paths:
        config = path if is_tsconfig(path) else project.nearest_config(path, ("tsconfig.json",))
        if not config:
            report.notice("tsc", [str(path)], "incomplete", "No tsconfig.json found")
            continue
        configs.setdefault(config, []).append(path)
    for config, selected in configs.items():
        scope = [str(path) for path in selected]
        sources = [path for path in selected if not is_tsconfig(path)]
        try:
            result = subprocess.run(
                [
                    "node",
                    str(TOOL_ROOT / "quality-ts-check.cjs"),
                    str(project.root / config),
                    *[str(project.root / path) for path in sources],
                ],
                cwd=project.root,
                text=True,
                capture_output=True,
                errors="replace",
            )
            if result.returncode:
                raise ValueError(command_error(result))
            payload = json.loads(result.stdout)
        except (OSError, ValueError) as error:
            report.notice("tsc", scope, "incomplete", str(error))
            continue
        if payload["status"]:
            report.notice(
                "tsc",
                scope,
                "issues",
                "\n".join(payload["diagnostics"])
                or f"TypeScript exited with status {payload['status']}",
            )
        for file in payload["unchecked"]:
            rel = Path(file).relative_to(project.root)
            report.notice(
                "tsc",
                [str(rel)],
                "incomplete",
                f"{rel} is outside the TypeScript project selected by {config}",
            )


def select_check_files(
    project: Project,
    paths: list[Path],
    kind: str,
    *,
    automatic: bool = False,
    omitted: set[Path] | None = None,
) -> list[Path]:
    if kind == "hygiene":
        return [path for path in paths if is_text(path, project.file_suffix(path))]
    if kind in {"schema:check", "kubernetes:check"}:
        mapping = project.schemas if kind == "schema:check" else project.kubernetes
        suffixes = YAML | {".json"}
        return [
            path
            for path in paths
            if path.suffix in suffixes and (not automatic or project.schema_path(path, mapping))
        ]
    if kind == "java:lint":
        return [
            path
            for path in paths
            if path.suffix == ".java"
            and (not automatic or project.nearest_config(path, CHECKSTYLE_CONFIGS))
        ]
    if kind == "dotenv:lint":
        return [path for path in paths if is_dotenv(path)]
    if kind in EXTRA_CHECKS:
        extensions, _ = EXTRA_CHECKS[kind]
        return [path for path in paths if path.suffix in extensions or path.name in extensions]
    if kind == "shell:lint":
        return [path for path in paths if project.file_suffix(path) in SHELL]
    if kind in FILE_CHECKS:
        return [path for path in paths if path.suffix in FILE_CHECKS[kind][0]]
    if kind == "javascript:lint":
        return [
            path
            for path in paths
            if path.suffix in JAVASCRIPT | PRETTIER_FORMATS["vue"]
            and (not automatic or eslint_config(project, path))
        ]
    if kind == "typescript:types":
        return [
            path
            for path in paths
            if is_tsconfig(path)
            or (
                path.suffix in TYPESCRIPT
                and (not automatic or project.nearest_config(path, ("tsconfig.json",)))
            )
        ]
    if kind == "rust":
        return [path for path in paths if path.suffix == ".rs"]
    if kind == "rust:analysis":
        return project.manifests(paths, "Cargo.toml", ".rs", omitted)
    if kind in {"go-vet", "go:analysis"}:
        return project.manifests(paths, "go.mod", ".go", omitted)
    if kind == "dockerfile:lint":
        return [path for path in paths if dockerfile(path)]
    if kind == "github-actions:lint":
        return [
            path
            for path in paths
            if path.suffix in YAML and path.parts[:2] == (".github", "workflows")
        ]
    raise ValueError(f"unknown check: {kind}")


def check_profile(kind: str) -> str:
    if kind == "hygiene":
        return "core"
    if kind == "go-vet":
        return COMPONENTS["go:analysis"]
    return COMPONENTS[kind]


MODULE_CONFIGS = {"go:analysis": "go.mod", "go-vet": "go.mod", "rust:analysis": "Cargo.toml"}
CONFIG_REQUIREMENTS = {
    **MODULE_CONFIGS,
    "javascript:lint": "ESLint configuration",
    "typescript:types": "tsconfig.json",
    "schema:check": "quality.schemas",
    "kubernetes:check": "quality.kubernetes",
}


def check_catalog() -> dict[str, dict]:
    """Describe the same capabilities accepted by check, plan and MCP."""
    tools = {
        "hygiene": ["hygiene"],
        "rust": ["rustfmt"],
        "go:analysis": ["go", "staticcheck"],
        "rust:analysis": ["cargo", "clippy"],
        "kubernetes:check": ["kubeconform"],
        "schema:check": ["check-jsonschema"],
        "github-actions:lint": [cmd[0] for cmd in WORKFLOW_CHECKS],
        "java:lint": ["checkstyle"],
        "dockerfile:lint": ["hadolint"],
        "javascript:lint": ["eslint"],
        "typescript:types": ["tsc"],
    }
    for kind, (_, command) in {**FILE_CHECKS, **EXTRA_CHECKS}.items():
        tools[kind] = [command[0]]
    catalog = {}
    for kind in CHECK_CAPABILITIES:
        component = check_profile(kind)
        record = {
            "component": component,
            "install_aliases": list(CAPABILITIES[component]),
            "tools": tools[kind],
            "scope": "module"
            if kind in MODULE_CONFIGS
            else "project"
            if kind == "typescript:types"
            else "file",
        }
        if kind in CONFIG_REQUIREMENTS:
            record["requires"] = CONFIG_REQUIREMENTS[kind]
        catalog[kind] = record
    return catalog


def selected_checks(args: argparse.Namespace) -> tuple[str, ...]:
    match args.command:
        case "check":
            return tuple(dict.fromkeys(args.capability)) if args.capability else DEFAULT_CHECKS
        case "lint-all":
            return tuple(dict.fromkeys((*DEFAULT_CHECKS, *CHECK_CAPABILITIES)))
        case "type-check":
            return ("python:types",)
        case "go-vet":
            return ("go-vet",)
        case _:
            return ("hygiene",)


def plan_checks(
    project: Project, paths: list[Path], args: argparse.Namespace, not_run: list[dict]
) -> dict[str, list[str]]:
    checks = {}
    automatic = args.command == "lint-all"
    for kind in selected_checks(args):
        omitted: set[Path] = set()
        targets = select_check_files(project, paths, kind, automatic=automatic, omitted=omitted)
        if automatic and kind in {"javascript:lint", "typescript:types"}:
            omitted = set(select_check_files(project, paths, kind)).difference(targets)
        for path in sorted(omitted):
            not_run.append(
                {
                    "file": str(path),
                    "check": kind,
                    "reason": f"No {CONFIG_REQUIREMENTS[kind]} found",
                }
            )
        if targets:
            checks[kind] = [str(path) for path in targets]
    return checks


def schema_check(
    project: Project, report: QuickReport, paths: list[Path], *, kubernetes: bool
) -> None:
    mapping = project.kubernetes if kubernetes else project.schemas
    tool = "kubeconform" if kubernetes else "check-jsonschema"
    setting = "kubernetes" if kubernetes else "schemas"
    groups: dict[Path, list[str]] = {}
    for path in paths:
        schema = project.schema_path(path, mapping)
        if not schema or not (schema.is_dir() if kubernetes else schema.is_file()):
            report.notice(
                tool,
                [str(path)],
                "incomplete",
                f"No local schema for {path}; configure [quality.{setting}]",
            )
            continue
        groups.setdefault(schema, []).append(f"./{path}")
    for schema, files in groups.items():
        if kubernetes:
            template = str(schema / "{{.ResourceKind}}{{.KindSuffix}}.json")
            command = [tool, "-strict", "-schema-location", template]
        else:
            command = [tool, "--schemafile", str(schema)]
        for batch in batches(files):
            quick_tool(project, report, command, batch)


def check_in_worker(project: Project, report: QuickReport, job: CheckJob) -> None:
    kind = job["kind"]
    files = [f"./{file}" for file in job["files"]]
    paths = [Path(file) for file in job["files"]]
    if kind == "hygiene":
        for path in paths:
            raw = (project.root / path).read_bytes()
            if b"\0" in raw:
                report.notice("hygiene", [str(path)], "incomplete", f"{path}: binary file")
                continue
            for diagnostic in hygiene_diagnostics(path, raw):
                report.notice("hygiene", [str(path)], "issues", diagnostic)
    elif kind == "javascript:lint":
        eslint_check(project, report, paths)
    elif kind == "typescript:types":
        typescript_check(project, report, paths)
    elif kind == "java:lint":
        groups: dict[str, list[str]] = {}
        for path, file in zip(paths, files, strict=True):
            config = project.nearest_config(path, CHECKSTYLE_CONFIGS)
            groups.setdefault(
                str(project.root / config) if config else "/sun_checks.xml", []
            ).append(file)
        for config, targets in groups.items():
            for batch in batches(targets):
                quick_tool(project, report, ["checkstyle", "-c", config], batch)
    elif kind in {"schema:check", "kubernetes:check"}:
        schema_check(project, report, paths, kubernetes=kind == "kubernetes:check")
    elif kind in EXTRA_CHECKS:
        _, command = EXTRA_CHECKS[kind]
        for batch in batches(files, size=1 if kind in SINGLE_FILE_CHECKS else 100):
            if kind == "groovy:lint":
                quick_tool(project, report, command, [glob.escape(batch[0][2:])], affected=batch)
            else:
                quick_tool(project, report, command, batch)
    elif kind == "rust":
        for command, matches in project.rust_format_jobs(paths):
            for batch in batches(matches):
                quick_tool(project, report, [*command, "--check"], batch)
    elif kind == "rust:analysis":
        for file in files:
            quick_tool(
                project,
                report,
                [
                    "cargo",
                    "clippy",
                    "--manifest-path",
                    file,
                    "--all-targets",
                    "--locked",
                    "--",
                    "-D",
                    "warnings",
                ],
                [],
                affected=[file],
            )
    elif kind in {"go-vet", "go:analysis"}:
        for manifest in paths:
            cwd = project.root / manifest.parent
            quick_tool(
                project, report, ["go", "vet", "./..."], [], cwd=cwd, affected=[str(manifest)]
            )
            if kind == "go:analysis":
                quick_tool(
                    project, report, ["staticcheck", "./..."], [], cwd=cwd, affected=[str(manifest)]
                )
    else:
        if kind == "github-actions:lint":
            commands = WORKFLOW_CHECKS
        elif kind == "dockerfile:lint":
            commands = [["hadolint", "--failure-threshold", "error"]]
        else:
            commands = [FILE_CHECKS[kind][1]]
        for command in commands:
            for batch in batches(files):
                quick_tool(project, report, command, batch)


def check_worker(args: argparse.Namespace) -> int:
    project = Project(Path(args.project))
    jobs: list[CheckJob] = json.load(sys.stdin)
    report = QuickReport()
    for job in jobs:
        start = len(report.diagnostics)
        check_in_worker(project, report, job)
        report.record(job["kind"], job["files"], start)
    files = dict.fromkeys(file for job in jobs for file in job["files"])
    completed = set()
    for check in report.checks:
        blocked = {
            file
            for index in check["diagnostics"]
            if report.diagnostics[index]["status"] == "incomplete"
            for file in report.diagnostics[index]["files"]
        }
        completed.update(set(check["targets"]) - blocked)
    failures = {
        file: item["tool"]
        for item in report.diagnostics
        if item["status"] == "incomplete"
        for file in item["files"]
    }
    report.files.extend(
        {
            "file": file,
            "status": "skipped"
            if file not in completed
            else "partial"
            if file in failures
            else "checked",
            "reason": f"{failures[file]} did not complete" if file in failures else "",
        }
        for file in files
    )
    return report.finish(True)


def progress(args: argparse.Namespace, message: str) -> None:
    if getattr(args, "progress", False):
        print(f"quality: {message}", file=sys.stderr, flush=True)


def run_checks(
    args: argparse.Namespace, project: Project, release: dict[str, ImageSpec]
) -> QuickReport:
    results = QuickReport()
    checks = getattr(args, "checks", None)
    if checks is None:
        paths = project.discover(args.paths)
        checks = plan_checks(project, paths, args, results.not_run)
    else:
        results.not_run.extend(args.not_run)
    for row in results.not_run:
        if row["check"] in args.capability:
            results.files.append(
                {"file": row["file"], "status": "skipped", "reason": row["reason"]}
            )
            results.checks.append(
                {
                    "check": row["check"],
                    "targets": [row["file"]],
                    "status": "incomplete",
                    "diagnostics": [],
                }
            )
    groups: dict[str, list[CheckJob]] = {}
    refs: dict[str, str | None] = {}
    override = requested_image(args.image) if args.image else None
    for kind, files in checks.items():
        if not files:
            continue
        profile = check_profile(kind)
        if profile not in refs:
            refs[profile] = override or runtime_image(profile, release, fetch=True)
        image = refs[profile]
        if image:
            groups.setdefault(image, []).append({"kind": kind, "files": files})
        else:
            add_missing(results, kind if kind in COMPONENTS else capability_name(profile), files)
            results.checks.append(
                {"check": kind, "targets": files, "status": "incomplete", "diagnostics": []}
            )
            results.files.extend(
                {
                    "file": file,
                    "status": "skipped",
                    "reason": f"{capability_name(profile)} unavailable",
                }
                for file in files
            )
    for image, jobs in groups.items():
        with docker_runner(args, project.root, image, writable=False, interactive=True) as docker:
            run = subprocess.run(
                [*docker, *worker_command("check", "--json")],
                input=json.dumps(jobs),
                text=True,
                capture_output=True,
                errors="replace",
            )
        files = list(dict.fromkeys(file for job in jobs for file in job["files"]))
        start = len(results.diagnostics)
        collect_quick(results, files, run.returncode, run.stdout, run.stderr)
        if not run.stdout or run.returncode not in {0, 1, 2}:
            for job in jobs:
                results.record(job["kind"], job["files"], start)
    combined: dict[str, FileResult] = {}
    for result in results.files:
        name = result["file"]
        previous = combined.get(name)
        if not previous:
            combined[name] = result
        elif previous["status"] != result["status"] and previous["status"] != "partial":
            combined[name] = {
                "file": name,
                "status": "partial",
                "reason": previous["reason"] or result["reason"],
            }
    results.files = [combined[name] for name in sorted(combined)]
    return results


def worker(args: argparse.Namespace) -> int:
    if args.command == "quick":
        return quick(args)
    if args.command != "versions":
        return check_worker(args)
    for tool in PROFILE_VERSIONS[args.component or "core"]:
        flag = {"go": "version", "kubeconform": "-v", "protolint": "version"}.get(tool, "--version")
        run([tool, flag], Path.cwd())
    return 0


@contextmanager
def docker_runner(
    args: argparse.Namespace,
    project: Path,
    image: str,
    *,
    writable: bool,
    interactive: bool = False,
):
    with tempfile.TemporaryDirectory(prefix="quality-", dir=docker_cache("work")) as temporary:
        cache = Path(temporary)
        for directory in ["home", "cargo", "go", "cache", "target"]:
            (cache / directory).mkdir()
        settings = docker_settings()
        if hasattr(args, "workers"):
            args.workers.append(
                {"image": image, "read_only": not writable, "network": args.network}
            )
        docker = docker_command(
            "run",
            "--rm",
            "--pull",
            "never",
            "--read-only",
            "--network",
            args.network,
            "--user",
            settings.user if settings and settings.user else f"{os.getuid()}:{os.getgid()}",
            "--tmpfs",
            "/tmp:rw,mode=1777",
            "--mount",
            docker_mount(project, "/workspace", readonly=not writable),
            "--mount",
            docker_mount(cache, "/quality-work"),
            "--env",
            "HOME=/quality-work/home",
            "--env",
            "XDG_CACHE_HOME=/quality-work/cache",
            "--env",
            "RUFF_CACHE_DIR=/quality-work/cache/ruff",
            "--env",
            "CARGO_HOME=/quality-work/cargo",
            "--env",
            "CARGO_TARGET_DIR=/quality-work/target",
            "--env",
            "RUSTUP_HOME=/usr/local/rustup",
            "--env",
            "GOPATH=/quality-work/go",
            "--env",
            "GOTOOLCHAIN=local",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--workdir",
            "/workspace",
        )
        # Keep the worker protocol in sync with this CLI across toolchain upgrades.
        docker += ["--mount", docker_mount(TOOL_ROOT, "/opt/quality", readonly=True)]
        if interactive:
            docker.append("-i")
        elif args.command == "shell" and sys.stdin.isatty():
            docker.append("-it")
        if not getattr(args, "progress", False):
            yield [*docker, image]
            return

        # The worker and host share only this invocation's temporary directory.
        # Docker may spend considerable time before or after the worker runs.
        done = threading.Event()

        def watch_worker():
            for marker, message in (
                ("started", f"Checking files with {args.command}"),
                ("finished", "Waiting for Docker cleanup"),
            ):
                while not (cache / marker).exists():
                    if done.wait(0.2) and not (cache / marker).exists():
                        return
                progress(args, message)

        progress(args, f"Starting Docker worker ({image[:19]})")
        watcher = threading.Thread(target=watch_worker)
        watcher.start()
        try:
            yield [*docker, "--env", "QUALITY_PROGRESS=1", image]
        finally:
            done.set()
            watcher.join()
            progress(args, "Cleaning up temporary workspace")


def worker_command(command: str, *args: str) -> list[str]:
    return [
        "python3",
        "/opt/quality/quality.py",
        "--worker",
        "--project",
        "/workspace",
        command,
        *args,
    ]


def collect_quick(
    report: QuickReport, files: list[str], status: int, output: str, error: str
) -> None:
    if status in {0, 1, 2} and output:
        report.merge(json.loads(output))
    else:
        detail = error.strip() or output.strip() or f"Docker exited with status {status}"
        report.notice("docker", files, "incomplete", detail)
        report.files.extend(
            {"file": file, "status": "skipped", "reason": "Docker worker failed"} for file in files
        )


def run_quick_jobs(
    args: argparse.Namespace,
    project: Path,
    report: QuickReport,
    jobs: dict[str, list[str]],
    without: list[str],
) -> None:
    write = args.fix and not report.files and not report.missing_components
    barrier = write and len(jobs) > 1
    options = ["--json"]
    if write:
        options.append("--fix")
    if barrier:
        options.append("--barrier")
    if args.format_only:
        options.append("--format-only")
    for profile in without:
        options.extend(("--without", profile))

    if not barrier:
        for image, files in jobs.items():
            with docker_runner(args, project, image, writable=write) as docker:
                result = subprocess.run(
                    [*docker, *worker_command("quick", *options, "--", *files)],
                    text=True,
                    capture_output=True,
                    errors="replace",
                )
            collect_quick(report, files, result.returncode, result.stdout, result.stderr)
        return

    # Keep each container running across the preflight/write boundary, so a
    # multi-image fix still starts only one container per chosen image.
    with ExitStack() as stack:
        running = []
        for image, files in jobs.items():
            docker = stack.enter_context(
                docker_runner(args, project, image, writable=True, interactive=True)
            )
            log = stack.enter_context(tempfile.TemporaryFile(mode="w+t"))
            process = stack.enter_context(
                subprocess.Popen(
                    [*docker, *worker_command("quick", *options, "--", *files)],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=log,
                    text=True,
                    errors="replace",
                )
            )
            assert process.stdin is not None and process.stdout is not None
            stack.callback(process.stdin.close)
            running.append((process, log, files))
        preflight = []
        for process, _, _ in running:
            assert process.stdout is not None
            line = process.stdout.readline()
            signal = json.loads(line) if line else {}
            preflight.append((signal.get("ready"), line))
        decision = "format\n" if all(ready is True for ready, _ in preflight) else "check\n"
        for (process, _, _), (ready, _) in zip(running, preflight, strict=True):
            assert process.stdin is not None
            if ready is not None:
                process.stdin.write(decision)
            process.stdin.close()
            process.stdin = None
        for (process, log, files), (ready, first_line) in zip(running, preflight, strict=True):
            stdout, _ = process.communicate()
            log.seek(0)
            output = stdout if ready is not None else first_line + stdout
            collect_quick(report, files, process.returncode, output, log.read())


def route_quick(
    args: argparse.Namespace,
    project: Project,
    report: QuickReport,
    release: dict[str, ImageSpec],
) -> tuple[dict[str, list[str]], list[str]]:
    # Explicit inputs have already passed the shared host planner. The worker
    # still reads the actual bytes and verifies native tool exclusions.
    selected = (
        [Path(value) for value in args.paths]
        if hasattr(args, "checks")
        else list(quick_paths(project, args.paths, report, read_source=False))
    )
    if not selected:
        return {}, []
    if args.image:
        image = requested_image(args.image)
        return {image: [str(path) for path in selected]}, []

    resolved: dict[str, str | None] = {}

    def image_for(profile: str) -> str | None:
        if profile not in resolved:
            resolved[profile] = runtime_image(profile, release, fetch=True)
        return resolved[profile]

    assignments: dict[Path, str | None] = {}
    missing_profiles = []
    for profile, suffixes in OPTIONAL_FORMATTERS.items():
        files = [path for path in selected if path.suffix in suffixes]
        if not files:
            continue
        image = image_for(profile)
        if not image:
            missing_profiles.append(profile)
            if profile == "prettier":
                first_suffix = files[0].suffix
                component = next(
                    name
                    for name, extensions in PRETTIER_FORMATS.items()
                    if first_suffix in extensions
                )
            else:
                component = CAPABILITIES[profile][0]
            add_missing(report, component, [str(path) for path in files])
        assignments.update(dict.fromkeys(files, image))

    base = next((image for image in assignments.values() if image), None)
    base = base or image_for("core")
    if args.format_only:
        selected = [path for path in selected if path not in assignments or assignments[path]]
        report.files.extend(
            {"file": str(path), "status": "skipped", "reason": "formatter unavailable"}
            for path, image in assignments.items()
            if not image
        )
    if not selected:
        return {}, missing_profiles
    if not base:
        report.notice("quality", [], "incomplete", f"Core image unavailable; {image_hint('core')}")
        report.files.extend(
            {"file": str(path), "status": "skipped", "reason": "no suitable image"}
            for path in selected
        )
        return {}, missing_profiles
    jobs: dict[str, list[str]] = {}
    for path in selected:
        jobs.setdefault(assignments.get(path) or base, []).append(str(path))
    return jobs, missing_profiles


def tools_command(paths: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="quality tools")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("list", help="show installed and available capabilities")
    sub.add_parser("checks", help="describe --capability checks, tools and scope as JSON")
    add = sub.add_parser("add", help="install named capabilities")
    add.add_argument(
        "--from", type=Path, dest="archive_dir", help="load release images from a local directory"
    )
    add.add_argument("names", nargs="+", metavar="CAPABILITY")
    args = parser.parse_args(paths)
    if args.action == "checks":
        print(json.dumps(check_catalog(), indent=2))
        return 0
    if shutil.which("docker") is None:
        raise RuntimeError("Docker CLI unavailable; run 'quality doctor'")
    release = available_release()
    if args.action == "add":
        provision_images(
            install_profiles(args.names),
            release,
            args.archive_dir,
            prefer_local=not RELEASE_FILE.is_file(),
        )
    else:
        for profile, capabilities in CAPABILITIES.items():
            choice = select_image(profile, release)
            status = "installed" if choice else "available"
            source = ""
            if choice:
                via = choice.reference if choice.local else f"locked {choice.profile}"
                source = f" · {via} {choice.image[:19]}"
            print(f"{profile:<19} {status:<10} {' '.join(capabilities)}{source}")
    return 0


def execute(
    args: argparse.Namespace, workspace: Project, release: dict[str, ImageSpec]
) -> QuickReport:
    progress(args, "Selecting components")
    if args.command in {"quick", "format", "format-check"}:
        report = QuickReport()
        if args.format_only and not hasattr(args, "checks"):
            patterns = set().union(*(suffixes for suffixes, *_ in QUICK_FORMATTERS), {".rs"})
            args.paths = [
                str(path)
                for path in workspace.discover(args.paths)
                if workspace.file_suffix(path) in patterns
            ]
        jobs, without = route_quick(args, workspace, report, release)
        run_quick_jobs(args, workspace.root, report, jobs, without)
        order = {
            file: index
            for index, file in enumerate(dict.fromkeys(str(Path(value)) for value in args.paths))
        }
        report.files.sort(key=lambda file: order.get(file["file"], len(order)))
        return report
    return run_checks(args, workspace, release)


def container(args: argparse.Namespace) -> int:
    if args.command == "build-core":
        build_image("core", args.image)
        return 0
    if args.command == "build":
        if args.image:
            raise ValueError("use build-core or select a Docker build target to set an image tag")
        if RELEASE_FILE.is_file():
            raise ValueError("build requires a source checkout; use 'quality tools add full'")
        for profile in install_profiles(args.paths) if args.paths else CAPABILITIES:
            build_image(profile)
        return 0
    if shutil.which("docker") is None:
        raise RuntimeError("Docker CLI unavailable; run 'quality doctor'")
    release = available_release()
    project = Path(args.project).resolve()
    if not project.is_dir():
        raise ValueError(f"project directory does not exist: {project}")

    if args.command not in {"versions", "run", "shell"}:
        report = execute(args, Project(project), release)
        if not report.files and not report.diagnostics:
            report.not_run.append(
                {"file": ".", "check": args.command, "reason": "No applicable files discovered"}
            )
        return report.finish(args.json, color=args.color)

    profile = COMPONENTS[args.component] if args.component else "core"
    if args.command == "versions":
        profiles = [profile] if args.component else list(CAPABILITIES)
        custom = requested_image(args.image) if args.image else None
        status = 0
        for version_profile in profiles:
            image = custom or runtime_image(version_profile, release)
            if not image and args.component:
                raise ValueError(image_hint(version_profile))
            if image:
                with docker_runner(args, project, image, writable=False) as docker:
                    cmd = worker_command("versions")
                    cmd[2:2] = ["--component", version_profile]
                    status = max(status, subprocess.call([*docker, *cmd]))
        return status

    image = (
        requested_image(args.image) if args.image else runtime_image(profile, release, fetch=True)
    )
    if not image:
        raise RuntimeError(f"image for {profile} is unavailable; {image_hint(profile)}")
    if args.command == "run":
        if not args.paths:
            raise ValueError("run requires a command, e.g. quality run ruff --version")
        command = args.paths
    else:
        if args.paths:
            raise ValueError("shell takes no arguments; choose a component before the command")
        command = ["bash"]
    with docker_runner(args, project, image, writable=True) as docker:
        return subprocess.call([*docker, *command])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="quality",
        description="Check and format code with the local Quality Docker toolchain.",
        epilog="Try: quality quick -- src/main.py   |   quality doctor",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    parser.add_argument(
        "--project", default=str(Path.cwd()), help="project directory (default: current directory)"
    )
    parser.add_argument(
        "--image", default=os.environ.get("QUALITY_IMAGE"), help="override the Docker image"
    )
    parser.add_argument(
        "--network",
        choices=("none", "bridge"),
        default="none",
        help="container network (default: none)",
    )
    parser.add_argument(
        "--component",
        choices=COMPONENTS,
        metavar="CAPABILITY",
        help="select an installed component for run, shell, or versions",
    )
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument(
        "paths", nargs=argparse.REMAINDER, help="selected project-relative paths, or run arguments"
    )
    args = parser.parse_args(argv)
    args.json = False
    args.color = False
    args.fix = args.command == "format"
    args.format_only = args.command in {"format", "format-check"}
    args.capability = []
    args.compact = False
    if args.command == "mcp" and not args.worker:
        from quality_mcp import serve

        return serve(args.project, args.paths)
    reporting = {
        "plan",
        "quick",
        "format",
        "format-check",
        "check",
        "lint-all",
        "hygiene",
        "type-check",
        "go-vet",
    }
    if args.command in reporting:
        command_parser = argparse.ArgumentParser(prog=f"quality {args.command}")
        command_parser.add_argument("--json", action="store_true", help="emit a JSON report")
        if not args.worker:
            command_parser.add_argument(
                "--progress", action="store_true", help="show phases on stderr"
            )
            command_parser.add_argument(
                "--compact", action="store_true", help="summarize explicit files as JSON"
            )
            command_parser.add_argument(
                "--details", action="store_true", help="include full reports with --compact"
            )
            command_parser.add_argument(
                "--path-alias",
                action="append",
                default=[],
                help="absolute alias for the project root in plan or compact mode",
            )
        if args.command == "plan":
            command_parser.add_argument("--mode", choices=CHECK_MODES)
        if args.command in {"check", "plan"}:
            command_parser.add_argument(
                "--capability", action="append", default=[], choices=CHECK_CAPABILITIES
            )
        if args.command == "quick":
            command_parser.add_argument(
                "--fix", action="store_true", help="format the selected files"
            )
            if args.worker:
                command_parser.add_argument(
                    "--format-only", action="store_true", help=argparse.SUPPRESS
                )
                command_parser.add_argument(
                    "--barrier", action="store_true", help=argparse.SUPPRESS
                )
                command_parser.add_argument(
                    "--without",
                    action="append",
                    default=[],
                    choices=OPTIONAL_FORMATTERS,
                    help=argparse.SUPPRESS,
                )
        command_parser.add_argument("paths", nargs="*", metavar="FILE")
        args = command_parser.parse_args(args.paths, namespace=args)
        if not args.worker:
            args.color = sys.stdout.isatty() and not args.json and "NO_COLOR" not in os.environ
        if args.command == "quick" and not args.paths and not args.compact:
            return quick_error(args, "provide at least one project-relative file")
    elif args.paths[:1] == ["--"]:
        args.paths = args.paths[1:]
    if args.component and args.command not in {"run", "shell", "versions"}:
        parser.error("--component is available for run, shell, or versions")
    try:
        if args.command == "doctor":
            if args.paths:
                parser.error("doctor takes no file arguments")
            return doctor(args)
        if args.command == "tools":
            return tools_command(args.paths)
        if args.worker:
            if os.environ.get("QUALITY_PROGRESS") != "1":
                return worker(args)
            Path("/quality-work/started").touch()
            try:
                return worker(args)
            finally:
                Path("/quality-work/finished").touch()
        if (
            args.command != "plan"
            and not args.compact
            and (getattr(args, "path_alias", None) or getattr(args, "details", False))
        ):
            parser.error("--path-alias and --details require plan or --compact")
        if args.command in reporting and (
            args.command == "plan"
            or args.compact
            or args.command == "quick"
            or any(not (Path(args.project) / name).is_dir() for name in args.paths)
        ):
            from quality_agent import agent_command

            return agent_command(args)
        return container(args)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        if args.command == "plan" or args.compact:
            print(json.dumps({"status": "incomplete", "error": str(error)}))
            return 2
        if args.command in reporting:
            return quick_error(args, str(error))
        print(f"quality: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    # The CLI and its lazily imported planner share one set of check definitions.
    sys.modules["quality"] = sys.modules[__name__]
    raise SystemExit(main())
