"""Collect exact Debian source packages corresponding to the release images."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import lzma
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from quality_images import (
    LOCAL_IMAGES,
    VERSION,
    docker_cache,
    docker_command,
    read_manifest,
    release_output,
    select_image,
)

SNAPSHOT = "https://snapshot.debian.org"
MIRRORS = (
    ("https://deb.debian.org/debian", "bookworm"),
    ("https://deb.debian.org/debian", "bookworm-updates"),
    ("https://deb.debian.org/debian-security", "bookworm-security"),
)
MAX_ARCHIVE_BYTES = 1800 * 1024**2
PACKAGE_FIELDS = "${binary:Package}\t${Version}\t${source:Package}\t${source:Version}\\n"
UPSTREAM_SOURCES = {
    "hadolint-2.12.0-source.tar.gz": (
        "https://codeload.github.com/hadolint/hadolint/tar.gz/refs/tags/v2.12.0"
    ),
    "checkstyle-10.26.1-source.tar.gz": (
        "https://codeload.github.com/checkstyle/checkstyle/tar.gz/refs/tags/checkstyle-10.26.1"
    ),
}


def fetch(url: str, target: Path) -> None:
    for attempt in range(4):
        try:
            with urlopen(url, timeout=90) as source, target.open("wb") as output:
                shutil.copyfileobj(source, output)
            return
        except (HTTPError, URLError, TimeoutError):
            if attempt == 3:
                raise
            time.sleep(2**attempt)


def snapshot_json(path: str) -> Any:
    for attempt in range(4):
        try:
            with urlopen(f"{SNAPSHOT}{path}", timeout=45) as response:
                return json.load(response)
        except (HTTPError, URLError, TimeoutError):
            if attempt == 3:
                raise
            time.sleep(2**attempt)


def snapshot_file(directory: Path, digest: str) -> str:
    info = snapshot_json(f"/mr/file/{digest}/info")["result"][0]
    name = info["name"]
    if Path(name).name != name:
        raise ValueError(f"invalid snapshot filename: {name}")
    target = directory / name
    if not target.is_file() or target.stat().st_size != info["size"]:
        fetch(f"{SNAPSHOT}/file/{digest}", target)
    with target.open("rb") as source:
        matched = hashlib.file_digest(source, "sha1").hexdigest() == digest
    if not matched:
        target.unlink()
        raise ValueError(f"source content mismatch for {directory.name}: {name}")
    return name


def fetch_package(package: str, version: str, cache: Path) -> Path:
    directory = cache / package / version
    if (directory / ".complete").exists():
        return directory
    directory.mkdir(parents=True, exist_ok=True)
    entries = snapshot_json(
        f"/mr/package/{quote(package, safe='')}/{quote(version, safe='')}/srcfiles"
    )
    digests = [entry["hash"] for entry in entries["result"]]
    if len(digests) > 32:
        with ThreadPoolExecutor(max_workers=8) as pool:
            names = list(pool.map(lambda digest: snapshot_file(directory, digest), digests))
    else:
        names = [snapshot_file(directory, digest) for digest in digests]
    if not any(name.endswith(".dsc") for name in names):
        raise ValueError(f"no Debian control file for {package} {version}")
    (directory / ".complete").touch()
    return directory


def mirror_sources(
    cache: Path, wanted: set[tuple[str, str]]
) -> dict[tuple[str, str], list[tuple[str, str, str]]]:
    index = {}
    cache.mkdir(parents=True, exist_ok=True)
    for mirror, suite in MIRRORS:
        metadata = cache / f"{suite}-Sources.xz"
        fetch(f"{mirror}/dists/{suite}/main/source/Sources.xz", metadata)
        with lzma.open(metadata, "rt", encoding="utf-8") as source:
            for record in source.read().split("\n\n"):
                fields: dict[str, str] = {}
                key = ""
                for line in record.splitlines():
                    if line.startswith(" ") and key == "Checksums-Sha256":
                        fields[key] += "\n" + line.strip()
                    elif not line.startswith((" ", "\t")):
                        key, _, value = line.partition(": ")
                        if key in {"Package", "Version", "Directory", "Checksums-Sha256"}:
                            fields[key] = value
                identity = (fields.get("Package", ""), fields.get("Version", ""))
                if identity not in wanted or "Checksums-Sha256" not in fields:
                    continue
                files = []
                for line in fields["Checksums-Sha256"].strip().splitlines():
                    digest, _, name = line.split()
                    files.append((f"{mirror}/{fields['Directory']}/{name}", name, digest))
                index[identity] = files
    return index


def mirror_file(directory: Path, entry: tuple[str, str, str]) -> bool:
    url, name, digest = entry
    target = directory / name
    if not target.is_file():
        try:
            fetch(url, target)
        except OSError:
            return False
    with target.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() == digest:
            return True
    target.unlink()
    return False


def collect_package(
    package: str, version: str, cache: Path, mirror: list[tuple[str, str, str]]
) -> Path:
    directory = cache / package / version
    if not mirror or (directory / ".complete").exists():
        return fetch_package(package, version, cache)
    directory.mkdir(parents=True, exist_ok=True)
    if len(mirror) > 32:
        # Multi-component source packages can contain hundreds of small files.
        with ThreadPoolExecutor(max_workers=8) as pool:
            matches = all(pool.map(lambda entry: mirror_file(directory, entry), mirror))
    else:
        matches = all(mirror_file(directory, entry) for entry in mirror)
    if not matches:
        return fetch_package(package, version, cache)
    (directory / ".complete").touch()
    return directory


def save_sources(dirs: list[Path], output: Path, cache: Path) -> None:
    group: list[Path] = []
    size = 0
    number = 1
    for directory in dirs:
        length = sum(item.stat().st_size + 2048 for item in directory.iterdir())
        if size + length > MAX_ARCHIVE_BYTES and group:
            write_archive(output, number, group, cache)
            group = []
            size = 0
            number += 1
        group.append(directory)
        size += length
    if group:
        write_archive(output, number, group, cache)


def normalized(member: tarfile.TarInfo) -> tarfile.TarInfo:
    # Source cache timestamps, ownership and umasks vary between build machines.
    member.uid = member.gid = member.mtime = 0
    member.uname = member.gname = ""
    member.mode = 0o644
    return member


def write_archive(output: Path, number: int, group: list[Path], cache: Path) -> None:
    target = output / f"debian-sources-{number:02d}.tar"
    with tarfile.open(target, "x") as bundle:
        for directory in group:
            for file in sorted(directory.iterdir()):
                if file.name != ".complete":
                    bundle.add(file, arcname=file.relative_to(cache), filter=normalized)
    print(f"{target.name}\t{target.stat().st_size:,} bytes", flush=True)


def source_images(args: argparse.Namespace) -> tuple[str, str, dict[str, str]]:
    manifest = args.manifest or args.output / "release-images.json"
    overrides = {p: ref for p in LOCAL_IMAGES if (ref := getattr(args, p.replace("-", "_")))}
    if not args.manifest and not manifest.is_file():
        return VERSION, "", LOCAL_IMAGES | overrides
    if overrides:
        raise ValueError("cannot override images when collecting from a release manifest")
    version, entries = read_manifest(manifest)
    offline = manifest.name == "offline-images.json"
    base = ""
    pinned = {}
    for profile, spec in entries.items():
        source = spec.get("sources")
        if source and not offline:
            if not source.endswith(f"/v{version}/source-index.json"):
                # This component already has corresponding sources in an older release.
                continue
            base = source.rsplit("/", 1)[0] + "/"
        selected = select_image(profile, {profile: spec}, prefer_local=False)
        if not selected:
            raise ValueError(f"missing locked {profile} image {spec['id']} for source collection")
        pinned[profile] = selected.image
    return version, base, pinned


def sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def reuse_debian(directory: Path, dirs: list[Path], cache: Path) -> dict[str, dict]:
    """Reference verified, published source tarballs even when tar metadata differs."""
    version, entries = read_manifest(directory / "release-images.json")
    url = entries.get("core", {}).get("url", "")
    base = url.rpartition("/")[0]
    if not base.startswith("https://") or not base.endswith(f"/releases/download/v{version}"):
        raise ValueError(f"expected a published archive release in {directory}")
    sums = {}
    for line in (directory / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split(maxsplit=1)
        sums[name.removeprefix("./")] = digest
    wanted = {
        file.relative_to(cache).as_posix(): file
        for folder in dirs
        for file in folder.iterdir()
        if file.name != ".complete"
    }
    reused = {}
    for path in sorted(directory.glob("debian-sources-*.tar")):
        digest = sha256(path)
        if digest != sums.get(path.name):
            raise ValueError(f"checksum mismatch for {path}")
        with tarfile.open(path) as archive:
            for member in archive:
                file = wanted.pop(member.name, None)
                if file is None:
                    continue
                source = archive.extractfile(member) if member.isfile() else None
                if not source or member.size != file.stat().st_size:
                    return {}
                with source, file.open("rb") as cached:
                    while chunk := cached.read(1024 * 1024):
                        if source.read(len(chunk)) != chunk:
                            return {}
                reused[path.name] = {"url": f"{base}/{path.name}", "sha256": digest}
    return {} if wanted else reused


def index_sources(
    output: Path, version: str, base: str, images: dict[str, str], reused: dict
) -> None:
    names = [f"{profile}-debian-packages.tsv" for profile in images]
    names.extend(path.name for path in sorted(output.glob("debian-sources-*.tar")))
    names.extend(name for name in UPSTREAM_SOURCES if (output / name).is_file())
    files = {name: {"url": base + name, "sha256": sha256(output / name)} for name in names}
    index = output / "source-index.json"
    index.write_text(
        json.dumps({"version": version, "images": images, "files": files | reused}, indent=2)
        + "\n",
        encoding="utf-8",
    )
    with (output / "SHA256SUMS").open("a", encoding="utf-8") as sums:
        for name, item in files.items():
            sums.write(f"{item['sha256']}  {name}\n")
        sums.write(f"{sha256(index)}  {index.name}\n")


def collect(args: argparse.Namespace) -> None:
    release_version, base, images = source_images(args)
    if not images:
        print("All images reuse published sources.")
        return
    args.output.mkdir(parents=True, exist_ok=True)
    if (args.output / "source-index.json").exists() or any(
        args.output.glob("debian-sources-*.tar")
    ):
        raise ValueError(f"source assets already exist: {args.output}")
    packages = set()
    for profile, image in images.items():
        rows = subprocess.check_output(
            docker_command(
                "run",
                "--pull",
                "never",
                "--network",
                "none",
                "--rm",
                image,
                "dpkg-query",
                "-W",
                f"-f={PACKAGE_FIELDS}",
            ),
            text=True,
        )
        (args.output / f"{profile}-debian-packages.tsv").write_text(
            "binary_package\tbinary_version\tsource_package\tsource_version\n" + rows,
            encoding="utf-8",
        )
        for line in rows.splitlines():
            _, _, name, version = line.split("\t")
            packages.add((name, version))

    print(f"Fetching {len(packages)} Debian source package versions", flush=True)
    try:
        uncached = {
            (name, version)
            for name, version in packages
            if not (args.cache / name / version / ".complete").is_file()
        }
        index = mirror_sources(args.cache, uncached) if uncached else {}
    except (OSError, ValueError) as error:
        print(f"Mirror index unavailable, using Debian Snapshot: {error}", flush=True)
        index = {}
    dirs = []
    failures = []
    with ThreadPoolExecutor(max_workers=16) as pool:
        pending = {
            pool.submit(
                collect_package, name, version, args.cache, index.get((name, version), [])
            ): (name, version)
            for name, version in packages
        }
        for index, result in enumerate(as_completed(pending), 1):
            try:
                dirs.append(result.result())
            except (OSError, ValueError) as error:
                name, version = pending[result]
                failures.append(f"{name} {version}: {error}")
            if index % 25 == 0:
                print(f"{index}/{len(packages)} packages processed", flush=True)
    if failures:
        raise RuntimeError("Unavailable Debian sources:\n" + "\n".join(sorted(failures)))
    reused = {}
    if args.reuse_sources:
        if not base:
            raise ValueError("--reuse-sources requires an online release with a source index")
        reused = reuse_debian(args.reuse_sources, dirs, args.cache)
    if not reused:
        save_sources(sorted(dirs), args.output, args.cache)
    for name, url in UPSTREAM_SOURCES.items():
        if (name.startswith("hadolint-") and "dockerfile-lint" in images) or (
            name.startswith("checkstyle-") and "java-lint" in images
        ):
            fetch(url, args.output / name)
    index_sources(args.output, release_version, base, images, reused)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--cache", type=Path)
    parser.add_argument(
        "--reuse-sources",
        type=Path,
        help="reuse matching Debian archives from a published archive release",
    )
    parser.add_argument(
        "--manifest", type=Path, help="collect only locked release or offline images"
    )
    for profile in LOCAL_IMAGES:
        parser.add_argument(f"--{profile}", metavar="IMAGE")
    try:
        args = parser.parse_args()
        args.output = release_output(args.output)
        if args.cache is None:
            args.cache = docker_cache("debian-sources")
            if args.cache is None:
                parser.error("--cache is required unless cache_root is configured")
        collect(args)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
