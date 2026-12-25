"""Package Quality for GitHub Releases, an OCI registry or an offline installation."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import quality_images as images
from quality_images import LOCAL_IMAGES, VERSION, docker_command, release_output

BUNDLE = "quality-linux-x86_64.tar.gz"
MANIFEST = "release-images.json"


def sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def tag_image(image: str, target: str) -> None:
    existing = images.inspect_image(target)
    if existing and existing != image:
        raise ValueError(f"{target} already points to a different image")
    if not existing:
        subprocess.run(docker_command("image", "tag", image, target), check=True)


def push_reference(registry: str, profile: str, spec: dict) -> str:
    # The CLI version can change independently of the tools in this image.
    reference = f"{registry}:{profile}-v{spec['image_version']}-{spec['config_id'][7:19]}"
    tag_image(spec["id"], reference)
    output = subprocess.check_output(docker_command("image", "push", reference), text=True)
    match = re.search(r"digest: (sha256:[0-9a-f]{64})\b", output)
    if not match:
        raise RuntimeError(f"could not resolve the digest for {reference}")
    return f"{registry}@{match[1]}"


def inspect(reference: str) -> dict:
    details = json.loads(subprocess.check_output(docker_command("image", "inspect", reference)))[0]
    if details["Architecture"] != "amd64" or details["Os"] != "linux":
        raise ValueError(f"{reference} is not linux/amd64")
    version = (details["Config"].get("Labels") or {}).get("org.opencontainers.image.version")
    if not version:
        raise ValueError(f"{reference} has no image version")
    annotations = (details.get("Descriptor") or {}).get("annotations", {})
    return {
        "id": details["Id"],
        "config_id": annotations.get("config.digest", details["Id"]),
        "image_version": version,
        "platform": "linux/amd64",
    }


def export_image(output: Path, profile: str, image: str, tag: str) -> dict:
    tag_image(image, tag)
    archive = output / f"quality-{profile}-linux-x86_64.tar.gz"
    compressor = ["pigz", "-p", "4", "-1"] if shutil.which("pigz") else ["gzip", "-1"]
    with (
        archive.open("xb") as target,
        subprocess.Popen(docker_command("image", "save", tag), stdout=subprocess.PIPE) as save,
    ):
        subprocess.run(compressor, stdin=save.stdout, stdout=target, check=True)
        if save.wait():
            raise RuntimeError(f"could not export {tag}")
    print(f"{archive.name}\t{archive.stat().st_size:,} bytes")
    return {"archive": archive.name, "sha256": sha256(archive)}


def locked_images(manifest: Path, profiles=images.PROFILES) -> tuple[str, dict]:
    version, entries = images.read_manifest(manifest)
    for profile in profiles:
        spec = entries.get(profile)
        if not spec or "archive" in spec:
            raise ValueError(f"{profile} requires a pinned OCI entry in {manifest}")
        source = urlparse(spec.get("sources", ""))
        if (
            source.scheme != "https"
            or not source.netloc
            or not re.search(r"/releases/download/v[^/]+/source-index\.json$", source.path)
        ):
            raise ValueError(f"{profile} is missing a versioned source index in {manifest}")
    return version, entries


def prepare(output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise ValueError(f"choose an empty release directory: {output}")


def checksums(output: Path, entries: dict) -> None:
    # Avoid rereading multi-GiB archives that were just hashed during export.
    digests = {spec["archive"]: spec["sha256"] for spec in entries.values() if "archive" in spec}
    lines = [
        f"{digests.get(path.name) or sha256(path)}  {path.name}\n"
        for path in sorted(output.iterdir())
    ]
    (output / "SHA256SUMS").write_text("".join(lines), encoding="utf-8")


def package(
    output: Path,
    repository: str,
    updates: dict[str, str],
    registry: str | None,
    manifest: Path | None = None,
) -> None:
    entries = locked_images(manifest)[1] if manifest else {}
    prepare(output)
    base = f"https://github.com/{repository}/releases/download/v{VERSION}"
    # Freeze mutable build tags before exporting, publishing or collecting sources.
    pinned = {profile: inspect(original) for profile, original in updates.items()}
    for profile, spec in pinned.items():
        spec["sources"] = f"{base}/source-index.json"
        if registry:
            prior = entries.get(profile)
            if (
                prior
                and prior["config_id"] == spec["config_id"]
                and prior["pull"].partition("@")[0] == registry
            ):
                continue
            spec["tag"] = f"quality-{profile}:{spec['image_version']}-{spec['config_id'][7:19]}"
            spec["pull"] = push_reference(registry, profile, spec)
        else:
            if spec["image_version"] != images.TOOLCHAIN_VERSION:
                raise ValueError(f"{profile} does not match toolchain {images.TOOLCHAIN_VERSION}")
            tag = f"quality-{profile}:{VERSION}"
            spec["tag"] = tag
            spec.update(export_image(output, profile, spec["id"], tag))
            if (output / spec["archive"]).stat().st_size >= 2 * 1024**3:
                raise ValueError(f"{spec['archive']} exceeds the GitHub Release asset limit")
            spec["url"] = f"{base}/{spec['archive']}"
            spec["pull"] = ""
        entries[profile] = spec

    release = {"version": VERSION, **entries}
    (output / MANIFEST).write_text(json.dumps(release, indent=2) + "\n", encoding="utf-8")
    write_bundle(output, repository)
    checksums(output, entries)


def offline(output: Path, manifest: Path, tools: str) -> None:
    profiles = images.install_profiles(["core", *tools.split(",")])
    version, entries = locked_images(manifest, profiles)
    # Copy the original host package, including its byte-identical release manifest.
    with tarfile.open(manifest.parent / BUNDLE) as bundle:
        embedded = bundle.extractfile(MANIFEST)
        if not embedded or embedded.read() != manifest.read_bytes():
            raise ValueError(f"{BUNDLE} does not match {manifest}")
    prepare(output)
    for name in ("install.sh", BUNDLE):
        shutil.copy2(manifest.parent / name, output / name)
    shutil.copy2(manifest, output / MANIFEST)
    archives = {}
    for profile in profiles:
        spec = entries[profile]
        # Provision only this exact image, never an alternative capability provider.
        exact = {profile: spec}
        images.provision_images([profile], exact)
        selected = images.select_image(profile, exact, prefer_local=False)
        if not selected or inspect(selected.image)["config_id"] != spec["config_id"]:
            raise ValueError(f"{profile} does not match the locked image")
        archives[profile] = {**spec, **export_image(output, profile, selected.image, spec["tag"])}
    index = {"version": version, **archives}
    (output / "offline-images.json").write_text(
        json.dumps(index, indent=2) + "\n", encoding="utf-8"
    )
    checksums(output, archives)


def normalized(member: tarfile.TarInfo) -> tarfile.TarInfo:
    member.uid = member.gid = member.mtime = 0
    member.uname = member.gname = ""
    member.mode = 0o755 if member.isdir() or member.mode & 0o111 else 0o644
    return member


def write_bundle(output: Path, repository: str) -> None:
    """Package the host CLI with the exported image manifest."""
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    installer = installer.replace(
        "https://github.com/jiuhao47/quality/releases",
        f"https://github.com/{repository}/releases",
    )
    (output / "install.sh").write_text(installer, encoding="utf-8")
    with (
        gzip.GzipFile(str(output / BUNDLE), "wb", mtime=0) as compressed,
        tarfile.open(fileobj=compressed, mode="w") as bundle,
    ):
        for name in (
            "quality",
            "quality.py",
            "quality_images.py",
            "quality_agent.py",
            "quality_mcp.py",
            "quality-ts-check.cjs",
            "LICENSE",
            "ORIGIN.md",
            "THIRD_PARTY.md",
            "skills/local-quality",
        ):
            bundle.add(ROOT / name, arcname=name, filter=normalized)
        bundle.add(ROOT / "scripts/install.py", arcname="install.py", filter=normalized)
        bundle.add(output / MANIFEST, arcname=MANIFEST, filter=normalized)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--repository", default="jiuhao47/quality")
    parser.add_argument(
        "--manifest", type=Path, help="reuse a complete, digest-pinned OCI manifest"
    )
    for profile in LOCAL_IMAGES:
        parser.add_argument(f"--{profile}", metavar="IMAGE")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--push-registry",
        metavar="REPOSITORY",
        help="publish all images, or just the explicit overrides to --manifest",
    )
    mode.add_argument(
        "--offline",
        metavar="TOOLS",
        help="export Core and comma-separated tools for a local --manifest bundle",
    )
    args = parser.parse_args(argv)
    updates = {p: value for p in LOCAL_IMAGES if (value := getattr(args, p.replace("-", "_")))}
    if args.manifest and updates and not args.push_registry:
        parser.error("component overrides with --manifest require --push-registry")
    if args.offline is not None:
        if not args.manifest:
            parser.error("--offline requires --manifest")
        offline(release_output(args.output), args.manifest, args.offline)
        return
    if args.manifest and not args.push_registry:
        if not args.output:
            parser.error("specify --output to package without Docker configuration")
        output = args.output
    else:
        if args.manifest and not updates:
            parser.error("specify at least one image to update with --push-registry and --manifest")
        output = release_output(args.output)
    package(
        output,
        args.repository,
        updates if args.manifest else LOCAL_IMAGES | updates,
        args.push_registry,
        args.manifest,
    )


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.CalledProcessError,
        tarfile.TarError,
    ) as error:
        sys.exit(str(error))
