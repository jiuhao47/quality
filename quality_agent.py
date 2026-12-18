"""File-scoped planning and concise reports shared by the CLI and MCP."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import subprocess

import quality as core


def relative_file(root: Path, aliases: list[Path], value: str) -> Path:
    path = Path(value)
    if ".." in path.parts or "\0" in value:
        raise ValueError("invalid file path")
    if path.is_absolute():
        for base in (root, *aliases):
            if path.is_relative_to(base):
                path = path.relative_to(base)
                break
        else:
            raise ValueError("path is outside the project. Map a container root with --path-alias.")
    if ".git" in path.parts or (root / path).resolve() != root / path:
        raise ValueError("Git metadata and symbolic links are not selectable")
    if not (root / path).is_file():
        raise ValueError("expected a regular file visible on the host")
    return path


def file_checks(project: core.Project, path: Path, options: argparse.Namespace) -> dict[str, str]:
    if options.command in {"quick", "format-check", "format"}:
        suffix = project.file_suffix(path)
        if not core.is_text(path, suffix):
            raise ValueError("unsupported file type")
        checks = {"hygiene": str(path)} if options.command == "quick" else {}
        for extensions, command, *_ in core.QUICK_FORMATTERS:
            if suffix in extensions:
                checks[command[0] + ":format"] = str(path)
                if command[0] == "ruff" and options.command == "quick":
                    checks["ruff:check"] = str(path)
        if suffix == ".rs":
            checks["rustfmt:format"] = str(path)
        if options.fix and not any(name.endswith(":format") for name in checks):
            raise ValueError("no formatter for this file type")
        return checks
    result = {}
    for kind in core.selected_checks(options):
        targets = core.select_check_files(
            project, [path], kind, automatic=options.command == "lint-all"
        )
        if targets:
            result[kind] = str(targets[0])
    return result


def config_files(project: core.Project, path: Path, checks: dict[str, str]) -> set[str]:
    # Report files found on disk. Native tools retain final say over overrides and ignores.
    names = [(".editorconfig",)]
    if path.suffix in core.PYTHON:
        names += [(".ruff.toml", "ruff.toml", "pyproject.toml"), ("pyrightconfig.json",)]
    if path.suffix in core.PRETTIER:
        names += [
            (".prettierrc", ".prettierrc.json", "prettier.config.js", ".prettierrc.yaml"),
            (".prettierignore",),
        ]
    if path.suffix in core.CPP:
        names += [(".clang-format", "_clang-format")]
    if path.suffix == ".rs":
        names += [("Cargo.toml",), ("rustfmt.toml", ".rustfmt.toml")]
    found = {str(config) for group in names if (config := project.nearest_config(path, group))}
    if "javascript:lint" in checks and (config := core.eslint_config(project, path)):
        found.add(str(config))
    if "typescript:types" in checks:
        ts = path if core.is_tsconfig(path) else project.nearest_config(path, ("tsconfig.json",))
        if ts:
            found.add(str(ts))
    return found


def open_project(root: Path) -> core.Project:
    if not (root / "quality.toml").resolve().is_relative_to(root):
        raise ValueError("quality.toml points outside the project")
    return core.Project(root)


def plan(args: argparse.Namespace) -> dict:
    root = Path(args.project).resolve()
    if not root.is_dir():
        raise ValueError(f"project directory {root} does not exist")
    if not args.paths:
        raise ValueError("provide at least one explicit file")
    aliases = [Path(alias) for alias in args.path_alias]
    if any(not alias.is_absolute() or ".." in alias.parts for alias in aliases):
        raise ValueError("path aliases must be absolute directories")
    projects = {root: open_project(root)}
    groups: dict[Path, dict] = {}
    skipped = []
    seen = set()
    for value in args.paths:
        try:
            path = relative_file(root, aliases, value)
            if path in seen:
                continue
            seen.add(path)
            if not projects[root].active(path):
                raise ValueError("excluded by project file selection")
            directory = root
            for parent in path.parents:
                if parent != Path(".") and (root / parent / ".git").exists():
                    directory = root / parent
                    break
            if directory not in projects:
                projects[directory] = open_project(directory)
            project = projects[directory]
            file = (root / path).relative_to(directory)
            if not project.active(file):
                raise ValueError("excluded by worktree file selection")
            with (directory / file).open("rb") as source:
                if b"\0" in source.read(8192):
                    raise ValueError("binary file")
            checks = file_checks(project, file, args)
            if not checks:
                raise ValueError("no applicable checks for the selected mode or capability")
            configs = config_files(project, file, checks)
            if (directory / "quality.toml").is_file():
                configs.add("quality.toml")
            group = groups.setdefault(
                directory, {"project": str(directory), "files": [], "checks": {}, "configs": set()}
            )
            group["files"].append(str(file))
            group["configs"].update(configs)
            if project.verification:
                group["project_verification"] = project.verification
            for kind, target in checks.items():
                group["checks"].setdefault(kind, set()).add(target)
        except (ValueError, RuntimeError, OSError) as error:
            skipped.append({"file": value, "reason": str(error)})
    for group in groups.values():
        group["configs"] = sorted(group["configs"])
        group["checks"] = {kind: sorted(files) for kind, files in group["checks"].items()}
        broader = {
            kind: files
            for kind, files in group["checks"].items()
            if kind in {"go:analysis", "go-vet", "rust:analysis"}
        }
        if "typescript:types" in group["checks"]:
            broader["typescript:types"] = [
                path for path in group["configs"] if core.is_tsconfig(Path(path))
            ]
        if broader:
            group["module_checks"] = broader
    unused = set(args.capability).difference(*(group["checks"] for group in groups.values()))
    result = {
        "status": "incomplete" if skipped or unused else "planned",
        "mode": args.command,
        "projects": list(groups.values()),
    }
    if skipped:
        result["skipped"] = skipped
    if unused:
        result["unused_capabilities"] = sorted(unused)
    return result


# Ruff, Clang and Pyright all emit file:line:column locations. Other tools keep
# their original text rather than attributing a batch diagnostic to a guessed file.
LOCATION = re.compile(r"^\s*(?:-->\s+)?(?:/workspace/|\./)?(.+?):(\d+):(\d+)(?::|\s|$)\s*(.*)$")
TSC = re.compile(r"^(?:/workspace/|\./)?(.+?)\((\d+),(\d+)\): (?:error|warning) (TS\d+): (.+)$")
PYRIGHT_RULE = re.compile(r" \((report\w+)\)$")
RUFF = re.compile(r"^([A-Z]+\d+) (.+)$")


def findings(item: dict) -> list[dict]:
    tool = item["tool"]
    lines = item["output"].splitlines()
    result = []
    for index, line in enumerate(lines):
        if tool == "tsc" and (match := TSC.match(line)):
            path, row, column, rule, message = match.groups()
            result.append(
                {
                    "tool": tool,
                    "file": path,
                    "line": int(row),
                    "column": int(column),
                    "rule": rule,
                    "message": message[:500],
                }
            )
            continue
        position = LOCATION.match(line)
        if not position:
            if tool == "pyright" and result and (match := PYRIGHT_RULE.search(line)):
                result[-1]["rule"] = match.group(1)
            continue
        path, row, column, message = position.groups()
        diagnostic = {"tool": tool, "file": path, "line": int(row), "column": int(column)}
        if not message and index:
            message = lines[index - 1]
        if tool == "ruff" and (match := RUFF.match(message)):
            diagnostic["rule"], message = match.groups()
        elif tool == "pyright":
            message = message.removeprefix("- error: ")
            if match := PYRIGHT_RULE.search(message):
                diagnostic["rule"] = match.group(1)
                message = message[: match.start()]
        diagnostic["message"] = message[:500]
        result.append(diagnostic)
    if not result:
        diagnostic = {"tool": tool, "message": item["output"][:500]}
        if len(item["files"]) == 1:
            diagnostic["file"] = item["files"][0]
        result.append(diagnostic)
    return result


def summarize(data: dict) -> dict:
    result = {"status": data["status"], "checked": data["checked"]}
    formatted = [entry["file"] for entry in data["files"] if entry["status"] == "formatted"]
    if formatted:
        result["formatted"] = formatted
    skipped = [
        entry for entry in data["files"] if entry["status"] in {"ignored", "skipped", "partial"}
    ]
    if skipped:
        result.update(status="incomplete", skipped=skipped)
    if data["missing_components"]:
        result["missing_components"] = data["missing_components"]
    if not data["checked"] and not skipped and not data["diagnostics"]:
        result.update(status="incomplete", error="no files were checked")
    issues, blocked = [], []
    for item in data["diagnostics"]:
        for finding in findings(item):
            if item["status"] == "incomplete":
                blocked.append(finding)
            elif finding.get("rule") in {"reportMissingImports", "reportMissingModuleSource"}:
                finding["reason"] = "import unresolved in the Quality environment"
                blocked.append(finding)
            else:
                issues.append(finding)
    if blocked:
        result["status"] = "incomplete"
    for key, entries in (("issues", issues), ("blocked", blocked)):
        if entries:
            result[key] = entries[:10]
            if len(entries) > 10:
                result[key + "_omitted"] = len(entries) - 10
    return result


def run_groups(args: argparse.Namespace, selection: dict) -> dict:
    groups = selection["projects"]
    if args.fix and (len(groups) != 1 or selection["status"] == "incomplete"):
        return {
            **selection,
            "status": "incomplete",
            "error": "format requires a complete selection in one worktree (no files written)",
        }
    reports = []
    summaries = []
    for group in groups:
        project = open_project(Path(group["project"]))
        scoped = argparse.Namespace(**vars(args))
        scoped.project, scoped.paths = str(project.root), group["files"]
        scoped.workers = []
        try:
            report = core.execute(scoped, project, core.available_release()).data()
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
            failure = core.QuickReport()
            failure.notice("quality", scoped.paths, "incomplete", str(error))
            report = failure.data()
        report["workers"] = scoped.workers
        reports.append(report)
        summary = summarize(report)
        if "module_checks" in group:
            summary["module_checks"] = group["module_checks"]
        if len(groups) > 1 or project.root != Path(args.project).resolve():
            summary["project"] = str(project.root)
        summaries.append(summary)
    if len(summaries) == 1:
        result = summaries[0]
    else:
        states = {s["status"] for s in summaries}
        status = (
            "incomplete"
            if not states or "incomplete" in states
            else "issues"
            if "issues" in states
            else "passed"
        )
        result = {
            "status": status,
            "checked": sum(s["checked"] for s in summaries),
            "projects": summaries,
        }
    if selection["status"] == "incomplete":
        result["status"] = "incomplete"
        if "skipped" in selection:
            result.setdefault("skipped", []).extend(selection["skipped"])
        if "unused_capabilities" in selection:
            result["unused_capabilities"] = selection["unused_capabilities"]
    if args.details:
        result["details"] = {"plan": selection, "reports": reports}
    return result


def agent_command(args: argparse.Namespace) -> int:
    preview = args.command == "plan"
    if preview:
        args = argparse.Namespace(**vars(args))
        args.command = args.mode or ("check" if args.capability else "quick")
        if args.capability and args.command != "check":
            raise ValueError("capabilities require check mode")
    core.progress(args, "Planning file scope")
    selection = plan(args)
    result = selection if preview else run_groups(args, selection)
    core.progress(args, "Finished")
    print(
        json.dumps(result, separators=(",", ":"))
        if args.json or args.compact
        else json.dumps(result, indent=2)
    )
    return {"incomplete": 2, "issues": 1}.get(result["status"], 0)
