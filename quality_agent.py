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


def file_checks(
    project: core.Project, path: Path, options: argparse.Namespace, not_run: list[dict]
) -> dict[str, str]:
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
        if options.fix and options.compact and not any(name.endswith(":format") for name in checks):
            raise ValueError("no formatter for this file type")
        return checks
    checks = core.plan_checks(project, [path], options, not_run)
    return {kind: targets[0] for kind, targets in checks.items()}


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


def plan(args: argparse.Namespace, projects: dict[Path, core.Project], *, scan: bool) -> dict:
    root = Path(args.project).resolve()
    if not root.is_dir():
        raise ValueError(f"project directory {root} does not exist")
    if not args.paths:
        raise ValueError("provide at least one explicit file")
    aliases = [Path(alias) for alias in args.path_alias]
    if any(not alias.is_absolute() or ".." in alias.parts for alias in aliases):
        raise ValueError("path aliases must be absolute directories")
    projects[root] = open_project(root)
    groups: dict[Path, dict] = {}
    skipped = []
    seen = set()
    explicit = args.paths
    discovered = []
    if scan:
        directories = [value for value in args.paths if (root / value).is_dir()]
        if directories:
            explicit = [value for value in args.paths if value not in directories]
            discovered = projects[root].discover(directories)
    for index, value in enumerate([*explicit, *map(str, discovered)]):
        automatic = index >= len(explicit)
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
                if automatic:
                    continue
                raise ValueError("excluded by worktree file selection")
            not_run = []
            checks = file_checks(project, file, args, not_run)
            if not checks:
                if automatic:
                    continue
                if not_run:
                    raise ValueError(not_run[0]["reason"])
                raise ValueError("no applicable checks for the selected mode or capability")
            with (directory / file).open("rb") as source:
                if any(b"\0" in chunk for chunk in iter(lambda: source.read(65536), b"")):
                    raise ValueError("binary file")
            configs = config_files(project, file, checks)
            if (directory / "quality.toml").is_file():
                configs.add("quality.toml")
            group = groups.setdefault(
                directory, {"project": str(directory), "files": [], "checks": {}, "configs": set()}
            )
            group["files"].append(str(file))
            group["configs"].update(configs)
            if not_run:
                group.setdefault("not_run", []).extend(not_run)
            targets = set(checks.values())
            if targets != {str(file)}:
                group.setdefault("input_targets", {})[str(file)] = sorted(targets)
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
            kind: files for kind, files in group["checks"].items() if kind in core.MODULE_CONFIGS
        }
        if "typescript:types" in group["checks"]:
            broader["typescript:types"] = [
                path for path in group["configs"] if core.is_tsconfig(Path(path))
            ]
        if broader:
            group["module_checks"] = broader
    blocked = any(
        row["check"] in args.capability
        for group in groups.values()
        for row in group.get("not_run", [])
    )
    unused = set(args.capability).difference(*(group["checks"] for group in groups.values()))
    result = {
        "status": "incomplete" if skipped or unused or blocked else "planned",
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
    if "findings" in item:
        return [{**row, "message": row["message"][:500]} for row in item["findings"]]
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
    formatted = [
        entry["file"]
        for entry in data["files"]
        if entry["status"] == "formatted" or entry.get("changed")
    ]
    if formatted:
        result["formatted"] = formatted
    skipped = [
        entry for entry in data["files"] if entry["status"] in {"ignored", "skipped", "partial"}
    ]
    if skipped:
        result["skipped"] = skipped
    if data.get("not_run"):
        result["not_run"] = data["not_run"]
        result["checks_run"] = list(
            dict.fromkeys(
                item["check"] for item in data["checks"] if item["status"] != "incomplete"
            )
        )
    if data["missing_components"]:
        result["missing_components"] = data["missing_components"]
    issues, blocked = [], []
    for item in data["diagnostics"]:
        for finding in findings(item):
            if item["status"] == "incomplete":
                blocked.append(finding)
                continue
            if finding.get("rule") in {"reportMissingImports", "reportMissingModuleSource"}:
                finding["reason"] = "import unresolved in the Quality environment"
            issues.append(finding)
    for key, entries in (("issues", issues), ("blocked", blocked)):
        if entries:
            result[key] = entries[:10]
            if len(entries) > 10:
                result[key + "_omitted"] = len(entries) - 10
    return result


def coverage(group: dict, report: core.QuickReport) -> dict[str, int]:
    states = {item["file"]: item["status"] for item in report.files}
    counts = {
        "requested": len(group["files"]),
        "completed": 0,
        "partial": 0,
        "uncovered": 0,
        "targets": len(states),
    }
    for name in group["files"]:
        targets = group.get("input_targets", {}).get(name, [name])
        statuses = {states.get(target) for target in targets}
        if statuses <= {"formatted", "checked"}:
            counts["completed"] += 1
        elif statuses.intersection({"partial", "formatted", "checked"}):
            counts["partial"] += 1
        else:
            counts["uncovered"] += 1
    return counts


def run_groups(
    args: argparse.Namespace, selection: dict, projects: dict[Path, core.Project]
) -> core.QuickReport:
    combined = core.QuickReport()
    for entry in selection.get("skipped", []):
        combined.files.append(
            {"file": entry["file"], "status": "skipped", "reason": entry["reason"]}
        )
    count = len(combined.files)
    combined.coverage = {
        "requested": count,
        "completed": 0,
        "partial": 0,
        "uncovered": count,
        "targets": 0,
    }
    for kind in selection.get("unused_capabilities", []):
        combined.notice("quality", [], "incomplete", f"No applicable files for {kind}")
    groups = selection["projects"]
    blocked_write = args.fix and (len(groups) != 1 or selection["status"] == "incomplete")
    if blocked_write:
        combined.notice(
            "quality",
            [],
            "incomplete",
            "format requires a complete selection in one worktree (no files written)",
        )
        if args.compact or len(groups) != 1:
            for group in groups:
                combined.coverage["requested"] += len(group["files"])
                combined.coverage["uncovered"] += len(group["files"])
                prefix = Path(group["project"]).relative_to(Path(args.project).resolve())
                combined.files.extend(
                    {
                        "file": str(prefix / name),
                        "status": "skipped",
                        "reason": "write preflight failed",
                    }
                    for name in group["files"]
                )
            return combined
    for group in groups:
        project = projects[Path(group["project"])]
        scoped = argparse.Namespace(**vars(args))
        scoped.project, scoped.paths = str(project.root), group["files"]
        scoped.workers = []
        scoped.checks = group["checks"]
        scoped.not_run = group.get("not_run", [])
        scoped.fix = args.fix and not blocked_write
        try:
            core.progress(scoped, "Preparing Docker engine")
            report = core.execute(scoped, project, core.available_release())
        except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
            report = core.QuickReport()
            report.notice("quality", scoped.paths, "incomplete", str(error))
            report.files.extend(
                {"file": name, "status": "skipped", "reason": "execution failed"}
                for name in scoped.paths
            )
        prefix = project.root.relative_to(Path(args.project).resolve())
        report.input_targets = group.get("input_targets", {})
        report.coverage = coverage(group, report)
        for name, count in report.coverage.items():
            combined.coverage[name] += count
        data = report.data()
        combined.merge(data, prefix)
        if args.compact:
            combined.reports.append(
                {**data, "project": str(project.root), "workers": scoped.workers}
            )
    return combined


def compact_result(args: argparse.Namespace, selection: dict, combined: core.QuickReport) -> dict:
    groups = selection["projects"]
    summaries = []
    for group, report in zip(groups, combined.reports):
        summary = summarize(report)
        if "module_checks" in group:
            summary["module_checks"] = group["module_checks"]
            if len(groups) > 1:
                summary["coverage"] = report["coverage"]
        if len(groups) > 1 or Path(group["project"]) != Path(args.project).resolve():
            summary["project"] = group["project"]
        summaries.append(summary)
    if len(summaries) == 1:
        result = summaries[0]
    else:
        result = {"checked": sum(s["checked"] for s in summaries), "projects": summaries}
    result["status"] = combined.data()["status"]
    if any("module_checks" in group for group in groups):
        result["coverage"] = combined.coverage
    if not combined.reports and args.fix:
        result["error"] = combined.diagnostics[-1]["output"]
    if selection["status"] == "incomplete":
        if "skipped" in selection:
            result.setdefault("skipped", []).extend(selection["skipped"])
        if "unused_capabilities" in selection:
            result["unused_capabilities"] = selection["unused_capabilities"]
    if args.details:
        result["details"] = {"plan": selection, "reports": combined.reports}
    return result


def agent_command(args: argparse.Namespace) -> int:
    preview = args.command == "plan"
    if preview:
        args = argparse.Namespace(**vars(args))
        args.command = args.mode or ("check" if args.capability else "quick")
        if args.capability and args.command != "check":
            raise ValueError("capabilities require check mode")
    core.progress(args, "Planning file scope")
    projects = {}
    selection = plan(
        args, projects, scan=not preview and not args.compact and args.command != "quick"
    )
    if preview:
        result = selection
        core.progress(args, "Finished")
    else:
        combined = run_groups(args, selection, projects)
        if combined.data()["status"] != "incomplete":
            core.progress(args, "Finished")
        if not args.compact:
            return combined.finish(args.json, color=args.color)
        result = compact_result(args, selection, combined)
    print(
        json.dumps(result, separators=(",", ":"))
        if args.json or args.compact
        else json.dumps(result, indent=2)
    )
    return {"incomplete": 2, "issues": 1}.get(result["status"], 0)
