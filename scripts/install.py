"""Install the contents of a Quality release bundle for the current user."""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


# The install script is copied beside the module in the release bundle.
from quality_images import VERSION, install_profiles, provision_images, release_manifest

SKILL = Path("skills/local-quality/SKILL.md")
FILES = (
    "quality",
    "quality.py",
    "quality_images.py",
    "quality_agent.py",
    "quality_mcp.py",
    "quality-ts-check.cjs",
    "LICENSE",
    "ORIGIN.md",
    "THIRD_PARTY.md",
    "release-images.json",
)


def install(args: argparse.Namespace, bundle: Path) -> None:
    home = Path.home()
    data = Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share")
    config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
    skill_dirs = {
        "codex": home / ".agents",
        "claude-code": home / ".claude",
        "opencode": config / "opencode",
    }
    agents = list(dict.fromkeys(args.agents.split(","))) if args.agents else []
    for agent in agents:
        if agent not in skill_dirs:
            raise ValueError(f"unknown Agent: {agent}")

    release_file = bundle / "release-images.json"
    release = release_manifest(release_file)
    if "core" not in release:
        raise ValueError("missing Core in release-images.json")
    releases = data / "quality/releases"
    target = releases / VERSION
    launcher = home / ".local/bin/quality"
    managed = launcher.is_symlink() and launcher.resolve().is_relative_to(releases.resolve())
    if os.path.lexists(launcher) and not managed:
        raise ValueError(f"existing launcher left in place: {launcher}")
    existing = target / "release-images.json"
    if target.is_symlink() or (
        existing.exists() and existing.read_bytes() != release_file.read_bytes()
    ):
        raise ValueError(f"existing release differs: {target}")

    names = ["core", *(args.tools.split(",") if args.tools else [])]
    if args.with_full:
        names.append("full")
    profiles = install_profiles(names)
    releases.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".install-", dir=releases) as directory:
        staged = Path(directory) / VERSION
        staged.mkdir()
        for name in FILES:
            shutil.copy2(bundle / name, staged / name)
        (staged / "quality").chmod(0o755)
        provision_images(profiles, release, args.image_dir)
        if target.exists():
            # The manifest is unchanged. Repair only managed files, atomically
            # replacing each so the running version never sees a partial file.
            for name in FILES:
                (staged / name).replace(target / name)
        else:
            staged.rename(target)

    for agent in agents:
        skill = skill_dirs[agent] / SKILL
        if os.path.lexists(skill) or skill.parent.is_symlink():
            print(f"Kept existing {agent} skill at {skill}")
            continue
        skill.parent.mkdir(parents=True, exist_ok=True)
        with skill.open("xb") as destination:
            destination.write((bundle / SKILL).read_bytes())
        print(f"Installed {agent} skill at {skill}")

    launcher.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".quality-", dir=launcher.parent) as directory:
        staged_link = Path(directory) / launcher.name
        staged_link.symlink_to(target / "quality")
        staged_link.replace(launcher)

    print(f"Installed quality {VERSION} at {launcher}")
    if str(launcher.parent) not in os.get_exec_path():
        print('Add to your shell profile: export PATH="$HOME/.local/bin:$PATH"')
    print(f"Try: {launcher} doctor")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--with-full", action="store_true")
    parser.add_argument("--tools", help="comma-separated optional capabilities")
    parser.add_argument("--image-dir", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--agents", metavar="AGENTS", help="comma-separated Agent names")
    try:
        install(parser.parse_args(), Path(__file__).resolve().parent)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        print(f"Install failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
