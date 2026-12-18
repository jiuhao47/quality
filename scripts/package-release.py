"""Export versioned images and the Linux installer bundle for GitHub Releases."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from quality_images import LOCAL_IMAGES, VERSION, docker_command, release_output


def push_reference(registry: str, profile: str, image: str) -> str:
    reference = f"{registry}:{profile}-v{VERSION}"
    subprocess.run(docker_command("image", "tag", image, reference), check=True)
    output = subprocess.check_output(docker_command("image", "push", reference), text=True)
    match = re.search(r"digest: (sha256:[0-9a-f]{64})", output)
    if not match:
        raise RuntimeError(f"could not resolve the digest for {reference}")
    return f"{registry}@{match[1]}"


def package(output: Path, repository: str, images: dict[str, str], registry: str | None) -> None:
    output.mkdir(parents=True, exist_ok=True)
    release: dict[str, object] = {"version": VERSION}
    base = f"https://github.com/{repository}/releases/download/v{VERSION}"
    for profile, original in images.items():
        tag = f"quality-{profile}:{VERSION}"
        archive = output / f"quality-{profile}-linux-x86_64.tar.gz"
        subprocess.run(docker_command("image", "tag", original, tag), check=True)
        details = json.loads(subprocess.check_output(docker_command("image", "inspect", tag)))[0]
        if details["Architecture"] != "amd64" or details["Os"] != "linux":
            raise ValueError(f"{tag} is not linux/amd64")
        if details["Config"]["Labels"].get("org.opencontainers.image.version") != VERSION:
            raise ValueError(f"{tag} does not match release {VERSION}")
        compressor = ["pigz", "-p", "4", "-1"] if shutil.which("pigz") else ["gzip", "-1"]
        with (
            archive.open("wb") as target,
            subprocess.Popen(docker_command("image", "save", tag), stdout=subprocess.PIPE) as save,
        ):
            subprocess.run(compressor, stdin=save.stdout, stdout=target, check=True)
            if save.wait():
                raise RuntimeError(f"could not export {tag}")
        if archive.stat().st_size >= 2 * 1024**3:
            raise ValueError(f"{archive} exceeds the GitHub Release asset limit")
        with archive.open("rb") as source:
            checksum = hashlib.file_digest(source, "sha256").hexdigest()
        release[profile] = {
            "tag": tag,
            "id": details["Id"],
            "config_id": (details.get("Descriptor") or {})
            .get("annotations", {})
            .get("config.digest", details["Id"]),
            "sha256": checksum,
            "archive": archive.name,
            "url": f"{base}/{archive.name}",
            "pull": push_reference(registry, profile, tag) if registry else "",
        }
        print(f"{archive.name}\t{archive.stat().st_size:,} bytes")

    manifest = output / "release-images.json"
    manifest.write_text(json.dumps(release, indent=2) + "\n", encoding="utf-8")
    write_bundle(output, repository)


def write_bundle(output: Path, repository: str) -> None:
    """Package the host CLI with the exported image manifest."""
    installer = (ROOT / "install.sh").read_text(encoding="utf-8")
    installer = installer.replace(
        "https://github.com/jiuhao47/quality/releases",
        f"https://github.com/{repository}/releases",
    )
    (output / "install.sh").write_text(installer, encoding="utf-8")
    with tarfile.open(output / "quality-linux-x86_64.tar.gz", "w:gz") as bundle:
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
            bundle.add(ROOT / name, arcname=name)
        bundle.add(ROOT / "scripts/install.py", arcname="install.py")
        bundle.add(output / "release-images.json", arcname="release-images.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--repository", default="jiuhao47/quality")
    for profile, image in LOCAL_IMAGES.items():
        parser.add_argument(f"--{profile}", default=image)
    parser.add_argument(
        "--push-registry",
        metavar="REPOSITORY",
        help="publish the images to this OCI repository and record their digests",
    )
    args = parser.parse_args()
    images = {profile: getattr(args, profile.replace("-", "_")) for profile in LOCAL_IMAGES}
    try:
        args.output = release_output(args.output)
        package(args.output, args.repository, images, args.push_registry)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
