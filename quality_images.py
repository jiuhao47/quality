"""Versioned Docker components and their installable capabilities."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import NotRequired, TypedDict, cast
import urllib.request

TOOL_ROOT = Path(__file__).resolve().parent
VERSION = "0.1.0-rc.1"
TOOLCHAIN_VERSION = "0.0.2"
RELEASE_FILE = TOOL_ROOT / "release-images.json"

PRETTIER_FORMATS = {
    "markdown": {".md", ".mdx"},
    "json": {".json", ".jsonc"},
    "yaml": {".yaml", ".yml"},
    "javascript": {".js", ".jsx", ".mjs", ".cjs"},
    "typescript": {".ts", ".tsx", ".mts", ".cts"},
    "css": {".css", ".scss"},
    "html": {".html", ".htm"},
    "vue": {".vue"},
    "graphql": {".graphql", ".gql"},
}
CAPABILITIES: dict[str, tuple[str, ...]] = {
    "core": ("python", "go", "shell"),
    "prettier": (*PRETTIER_FORMATS, "graphql:check"),
    "python-types": ("python:types",),
    "javascript-lint": ("javascript:lint",),
    "typescript-types": ("typescript:types",),
    "rustfmt": ("rust",),
    "cpp-format": ("cpp",),
    "cpp-analysis": ("cpp:analysis",),
    "java-format": ("java",),
    "go-analysis": ("go:analysis",),
    "rust-analysis": ("rust:analysis",),
    "shell-lint": ("shell:lint",),
    "yaml-lint": ("yaml:lint",),
    "dockerfile-lint": ("dockerfile:lint",),
    "markdown-lint": ("markdown:lint",),
    "github-actions-lint": ("github-actions:lint",),
    "java-lint": ("java:lint",),
    "sql": ("sql:lint",),
    "lua": ("lua:lint",),
    "kotlin": ("kotlin:lint",),
    "dotnet": ("csharp", "csharp:lint", "vbnet", "vbnet:lint"),
    "php": ("php:lint",),
    "ruby": ("ruby:lint",),
    "dart": ("dart:analysis",),
    "swift": ("swift:lint",),
    "powershell": ("powershell:lint",),
    "clojure": ("clojure:lint",),
    "groovy": ("groovy:lint",),
    "perl": ("perl:lint",),
    "r": ("r:lint",),
    "raku": ("raku:lint",),
    "scala": ("scala:lint",),
    "pmd": ("salesforce", "salesforce:lint"),
    "protobuf": ("protobuf:lint",),
    "xml": ("xml:lint",),
    "dotenv": ("dotenv:lint",),
    "terraform": ("terraform:format", "opentofu"),
    "schema": ("schema:check",),
    "kubernetes": ("kubernetes:check",),
}
PROFILES = tuple(CAPABILITIES)
PROFILE_PROVIDERS = {"rustfmt": "rust-analysis", "shell-lint": "github-actions-lint"}
COMPONENTS = {
    alias: profile for profile, aliases in CAPABILITIES.items() for alias in (profile, *aliases)
}
LOCAL_IMAGES = {profile: f"quality-{profile}:local" for profile in PROFILES}


class ImageSpec(TypedDict):
    tag: str
    id: str
    config_id: str
    pull: str
    image_version: NotRequired[str]
    platform: NotRequired[str]
    sources: NotRequired[str]
    archive: NotRequired[str]
    sha256: NotRequired[str]
    url: NotRequired[str]


@dataclass(frozen=True)
class ImageSelection:
    profile: str
    image: str
    reference: str
    local: bool
    version: str


@dataclass(frozen=True)
class DockerSettings:
    socket: str
    user: str = ""
    prepare: str = ""
    data_root: str = ""
    cache_root: str = ""
    manifest: str = ""
    auto_install: bool = False


@cache
def docker_settings() -> DockerSettings | None:
    # Only the user's configuration can select a Docker endpoint or run a helper.
    default = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    override = os.environ.get("QUALITY_DOCKER_CONFIG")
    path = Path(override or default / "quality/docker.toml")
    try:
        with path.open("rb") as stream:
            settings = DockerSettings(**tomllib.load(stream))
    except FileNotFoundError:
        if override:
            raise ValueError(f"Quality Docker configuration is missing: {path}") from None
        return None
    except TypeError as error:
        raise ValueError(f"invalid Quality Docker configuration {path}: {error}") from error

    for name in ("socket", "prepare", "data_root", "cache_root", "manifest"):
        value = getattr(settings, name)
        if value == "" and name != "socket":
            continue
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError(f"{path}: {name} must be an absolute path")
    if not isinstance(settings.user, str) or not isinstance(settings.auto_install, bool):
        raise ValueError(f"{path}: expected a user string and an auto_install boolean")
    if settings.prepare:
        result = subprocess.run(
            [settings.prepare, settings.socket],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
        )
        if result.returncode:
            detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
            raise RuntimeError(f"Docker preparation failed: {detail}")
    return settings


def docker_command(*args: str) -> list[str]:
    settings = docker_settings()
    if settings is None:
        return ["docker", *args]
    return [
        "env",
        "-u",
        "DOCKER_HOST",
        "-u",
        "DOCKER_CONTEXT",
        "-u",
        "BUILDX_BUILDER",
        "docker",
        "--host",
        f"unix://{settings.socket}",
        *args,
    ]


def docker_cache(name: str) -> Path | None:
    settings = docker_settings()
    if not settings or not settings.cache_root:
        return None
    path = Path(settings.cache_root) / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def release_output(output: Path | None) -> Path:
    # Run the user helper before creating even an explicitly selected output directory.
    settings = docker_settings()
    if output is not None:
        return output
    if not settings or not settings.cache_root:
        raise ValueError("--output is required unless cache_root is configured")
    return Path(settings.cache_root) / "release-staging" / f"v{VERSION}"


def read_manifest(path: Path) -> tuple[str, dict[str, ImageSpec]]:
    """Read a component lock independently of the CLI version that produced it."""
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("version"), str):
        raise ValueError(f"invalid release manifest: {path}")
    profiles: dict[str, ImageSpec] = {}
    digest = r"sha256:[0-9a-f]{64}"
    for profile in PROFILES:
        if profile not in manifest:
            continue
        spec = manifest[profile]
        if not isinstance(spec, dict) or not spec.get("tag") or not spec.get("id"):
            raise ValueError(f"{profile}: invalid image identity in {path}")
        pull = spec.get("pull", "")
        if pull and (
            not isinstance(pull, str) or not re.fullmatch(r"[^@\s-][^@\s]*@" + digest, pull)
        ):
            raise ValueError(f"{profile}: expected a registry reference pinned by digest")
        if "archive" not in spec and (
            not pull
            or not spec.get("image_version")
            or spec.get("platform") != "linux/amd64"
            or not re.fullmatch(digest, str(spec["id"]))
            or not re.fullmatch(digest, str(spec.get("config_id", "")))
        ):
            raise ValueError(f"{profile}: invalid or incomplete linux/amd64 image in {path}")
        profiles[profile] = cast(ImageSpec, spec)
    return manifest["version"], profiles


def release_manifest(path: Path = RELEASE_FILE, *, checkout: bool = False) -> dict[str, ImageSpec]:
    if not path.is_file():
        return {}
    version, profiles = read_manifest(path)
    if version != VERSION and not checkout:
        raise ValueError("installation version mismatch; rerun the release installer")
    release = {}
    for profile, spec in profiles.items():
        image_version = spec.setdefault("image_version", version)
        if version == VERSION or image_version == TOOLCHAIN_VERSION:
            release[profile] = spec
    return release


def available_release() -> dict[str, ImageSpec]:
    if RELEASE_FILE.is_file():
        return release_manifest()
    settings = docker_settings()
    if not settings or not settings.manifest:
        return {}
    manifest = Path(settings.manifest)
    if not manifest.is_file():
        raise ValueError(f"Quality image manifest is missing: {manifest}")
    return release_manifest(manifest, checkout=True)


def install_profiles(names: Iterable[str]) -> list[str]:
    profiles = []
    for name in names:
        if name == "full":
            profiles.extend(PROFILES)
        elif name in COMPONENTS:
            profiles.append(COMPONENTS[name])
        else:
            raise ValueError(f"unknown component {name!r}; see 'quality tools list'")
    return list(dict.fromkeys(profiles))


def inspect_image(reference: str) -> str | None:
    result = subprocess.run(
        docker_command("image", "inspect", "--format", "{{.Id}}", reference),
        text=True,
        capture_output=True,
        errors="replace",
    )
    if result.returncode == 0:
        return result.stdout.strip()
    if "No such image" in result.stderr or "No such object" in result.stderr:
        return None
    detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
    raise RuntimeError(f"{detail}; run 'quality doctor'")


def archive_image_ids(spec: ImageSpec) -> tuple[str, ...]:
    # Classic Docker reports the config digest. Containerd may report the
    # pushed manifest digest instead of the original builder's local ID.
    identities = [spec["id"], spec.get("config_id", spec["id"])]
    if pull := spec.get("pull"):
        identities.append(pull.partition("@")[2])
    return tuple(dict.fromkeys(identities))


def select_image(
    profile: str, release: dict[str, ImageSpec], *, prefer_local: bool | None = None
) -> ImageSelection | None:
    """Use one resolution order for execution, availability and version reporting."""
    if prefer_local is None:
        prefer_local = not RELEASE_FILE.is_file()
    for candidate in (profile, PROFILE_PROVIDERS.get(profile)):
        if not candidate:
            continue
        spec = release.get(candidate)
        if prefer_local or not release:
            local = LOCAL_IMAGES[candidate]
            image = inspect_image(local)
            if image:
                return ImageSelection(candidate, image, local, True, TOOLCHAIN_VERSION)
        if not spec:
            continue
        identities = archive_image_ids(spec)
        references = list(identities)
        if pull := spec.get("pull"):
            references.insert(0, pull)
        for reference in references:
            image = inspect_image(reference)
            if image:
                if image not in identities:
                    raise ValueError(f"{candidate}: {reference} resolves to an unexpected image")
                return ImageSelection(
                    candidate, image, reference, False, spec.get("image_version", VERSION)
                )
    return None


def runtime_image(
    profile: str, release: dict[str, ImageSpec], *, fetch: bool = False
) -> str | None:
    settings = docker_settings()
    selected = select_image(profile, release)
    if selected is None and fetch and settings and settings.auto_install and profile in release:
        provision_images([profile], release, quiet_stdout=True)
        selected = select_image(profile, release, prefer_local=False)
    return selected.image if selected else None


def build_image(profile: str, image: str | None = None) -> None:
    subprocess.run(
        docker_command(
            "build",
            "--provenance=false",
            "--target",
            profile,
            "--tag",
            image or LOCAL_IMAGES[profile],
            str(TOOL_ROOT),
        ),
        check=True,
    )


def load_archive(spec: ImageSpec, archive: Path, *, to_stderr: bool = False) -> None:
    with archive.open("rb") as source:
        checksum = hashlib.file_digest(source, "sha256").hexdigest()
    if checksum != spec.get("sha256"):
        raise ValueError(f"checksum mismatch for {archive.name}")
    identities = archive_image_ids(spec)
    existing_tag = inspect_image(spec["tag"])
    if existing_tag and existing_tag not in identities:
        raise ValueError(f"image tag {spec['tag']} already points elsewhere; rename it and retry")
    subprocess.run(
        docker_command("image", "load", "--input", str(archive)),
        stdout=sys.stderr if to_stderr else None,
        check=True,
    )
    if inspect_image(spec["tag"]) not in identities:
        raise ValueError(f"loaded image {spec['tag']} does not match the release")


def offline_image(profile: str, spec: ImageSpec, directory: Path) -> tuple[ImageSpec, Path]:
    # Legacy releases carried the checksums inside the host bundle. OCI releases
    # can export a subset later without changing a single byte of that bundle.
    if "archive" not in spec:
        index = directory / "offline-images.json"
        if not index.is_file():
            raise ValueError(f"{profile}: missing offline index {index}")
        _, entries = read_manifest(index)
        entry = entries.get(profile)
        if not entry:
            raise ValueError(f"{profile}: no archive in {index}")
        if any(entry.get(key) != spec.get(key) for key in ("id", "config_id", "tag", "pull")):
            raise ValueError(f"{profile}: offline image does not match the release")
        spec = entry
    name = spec.get("archive", "")
    if not name or Path(name).name != name or not (directory / name).is_file():
        raise ValueError(f"{profile}: missing or invalid archive {name!r} in {directory}")
    return spec, directory / name


def provision_images(
    profiles: Iterable[str],
    release: dict[str, ImageSpec],
    archive_dir: Path | None = None,
    *,
    quiet_stdout: bool = False,
    prefer_local: bool = False,
) -> None:
    output = sys.stderr if quiet_stdout else sys.stdout
    for profile in profiles:
        present = select_image(profile, release, prefer_local=prefer_local)
        if present:
            print(f"{profile} · already installed ({present.reference})", file=output, flush=True)
            continue
        if not release:
            if archive_dir is not None:
                raise ValueError("--from requires an installed release")
            build_image(profile)
            continue
        if profile not in release:
            raise ValueError(f"component {profile!r} is unavailable in this release")
        spec = release[profile]
        if archive_dir is not None:
            entry, archive = offline_image(profile, spec, archive_dir)
            load_archive(entry, archive, to_stderr=quiet_stdout)
            continue
        if quiet_stdout:
            print(f"quality: Fetching {profile} image", file=sys.stderr, flush=True)
        if pull := spec.get("pull"):
            subprocess.run(
                docker_command("image", "pull", pull),
                stdout=sys.stderr if quiet_stdout else None,
                check=True,
            )
            if not select_image(profile, release, prefer_local=False):
                raise ValueError(f"could not verify the pulled image for {profile}")
        else:
            name = spec.get("archive", "")
            url = spec.get("url")
            if not url or not name or Path(name).name != name:
                raise ValueError(f"{profile}: no downloadable archive for this release")
            with tempfile.TemporaryDirectory(
                prefix="quality-image-", dir=docker_cache("downloads")
            ) as directory:
                archive = Path(directory) / name
                print(f"Downloading {archive.name}", file=output, flush=True)
                with (
                    urllib.request.urlopen(url, timeout=60) as response,
                    archive.open("wb") as target,
                ):
                    shutil.copyfileobj(response, target)
                load_archive(spec, archive, to_stderr=quiet_stdout)
