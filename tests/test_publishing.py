"""Exercise release staging locally. Registry writes and Docker tags are simulated."""

import argparse
import contextlib
import hashlib
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import quality_images as images

ROOT = Path(__file__).resolve().parents[1]
REPOSITORY = "ghcr.io/example/quality"
BASE = "https://github.com/example/quality/releases/download/v0.0.1"
ID = "sha256:" + "1" * 64
CONFIG = "sha256:" + "2" * 64
DIGEST = "sha256:" + "3" * 64


class PublishingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(sys, "path", sys.path[:]))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(images, "docker_settings", return_value=None))
        self.main = runpy.run_path(str(ROOT / "scripts/package-release.py"))["main"]
        self.collect = runpy.run_path(str(ROOT / "scripts/debian-sources.py"))["collect"]
        self.previous = self.root / "previous.json"
        self.lock = {
            p: {
                "id": ID,
                "config_id": CONFIG,
                "tag": f"quality-{p}:1-222222222222",
                "image_version": "1",
                "platform": "linux/amd64",
                "pull": f"{REPOSITORY}@{DIGEST}",
                "sources": f"{BASE}/source-index.json",
            }
            for p in images.PROFILES
        }
        self.previous.write_text(json.dumps({"version": "0.0.1", **self.lock}))
        self.output = self.root / "release"
        self.manifest = self.output / "release-images.json"

    def package(self, *args):
        self.main(["--output", str(self.output), "--manifest", str(self.previous), *args])

    def source_args(self, manifest):
        return argparse.Namespace(
            output=manifest.parent,
            manifest=manifest,
            cache=self.root / "cache",
            reuse_sources=None,
            **{p.replace("-", "_"): None for p in images.PROFILES},
        )

    def test_host_upgrade_has_no_docker_dependency_and_preserves_every_pin(self):
        with (
            patch.object(images, "docker_settings", side_effect=AssertionError),
            patch.object(subprocess, "Popen", side_effect=AssertionError),
        ):
            self.package()
            self.collect(self.source_args(self.manifest))
            self.assertEqual(
                json.loads(self.manifest.read_text()), {"version": images.VERSION, **self.lock}
            )
            self.assertEqual(
                {item.name for item in self.output.iterdir()},
                {"install.sh", "quality-linux-x86_64.tar.gz", self.manifest.name, "SHA256SUMS"},
            )
            before = (self.output / "quality-linux-x86_64.tar.gz").read_bytes()
            self.output = self.root / "repeat"
            self.package()
            self.assertEqual((self.output / "quality-linux-x86_64.tar.gz").read_bytes(), before)
            with self.assertRaisesRegex(ValueError, "empty release directory"):
                self.package()

    def test_refuse_missing_component_mutable_tag_and_missing_source_before_packaging(self):
        for invalid in (None, {"pull": f"{REPOSITORY}:latest"}, {"sources": ""}):
            with self.subTest(invalid=invalid):
                self.previous.write_text(
                    json.dumps(
                        {
                            "version": "0.0.1",
                            **self.lock,
                            "core": self.lock["core"] | invalid if invalid else None,
                        }
                    )
                )
                with self.assertRaisesRegex(ValueError, "core"):
                    self.package()
                self.assertFalse(self.output.exists())

    def test_explicit_rebuild_keeps_identical_config_without_a_second_push(self):
        with (
            patch.dict(self.main.__globals__, inspect=lambda _: self.lock["core"].copy()),
            patch.object(subprocess, "Popen", side_effect=AssertionError),
        ):
            self.package("--push-registry", REPOSITORY, "--core", "example:local")
        self.assertEqual(json.loads(self.manifest.read_text())["core"], self.lock["core"])

    def test_oci_publishing_never_exports_and_uses_registry_digest(self):
        digest = "sha256:" + "4" * 64
        details = json.dumps(
            [
                {
                    "Os": "linux",
                    "Architecture": "amd64",
                    "Id": ID,
                    "Descriptor": {"annotations": {"config.digest": "sha256:" + "5" * 64}},
                    "Config": {"Labels": {"org.opencontainers.image.version": "3"}},
                }
            ]
        )
        for updated in (["core"], list(images.PROFILES)):
            with (
                self.subTest(count=len(updated)),
                patch.object(images, "inspect_image", return_value=None),
                patch.object(
                    subprocess,
                    "check_output",
                    side_effect=[details] * len(updated) + [f"digest: {digest}"] * len(updated),
                ) as command,
                patch.object(subprocess, "run") as tag,
                patch.object(subprocess, "Popen", side_effect=AssertionError),
            ):
                self.output = self.root / f"registry-{len(updated)}"
                flags = ["--push-registry", REPOSITORY]
                if len(updated) == 1:
                    self.package(*flags, "--core", "example:local")
                else:
                    self.main(["--output", str(self.output), *flags])
                data = json.loads((self.output / "release-images.json").read_text())
                self.assertEqual(tag.call_count, len(updated))
                self.assertEqual(
                    [c.args[0][2] for c in command.call_args_list],
                    ["inspect"] * len(updated) + ["push"] * len(updated),
                )
                for call in tag.call_args_list:
                    self.assertEqual(call.args[0][:4], ["docker", "image", "tag", ID])
                for profile, old in self.lock.items():
                    if profile in updated:
                        self.assertEqual(data[profile]["pull"], f"{REPOSITORY}@{digest}")
                        self.assertEqual(data[profile]["image_version"], "3")
                        self.assertNotIn("archive", data[profile])
                    else:
                        self.assertEqual(data[profile], old)

    def test_legacy_archives_record_the_actual_toolchain_version(self):
        def export(output, profile, image, tag):
            self.assertEqual(image, ID)
            self.assertEqual(tag, f"quality-core:{images.VERSION}")
            archive = output / "core.tar.gz"
            archive.write_bytes(b"legacy")
            return {"archive": archive.name, "sha256": hashlib.sha256(b"legacy").hexdigest()}

        def inspect(_):
            return {"id": ID, "config_id": CONFIG, "image_version": "7", "platform": "linux/amd64"}

        with (
            patch.object(images, "TOOLCHAIN_VERSION", "7"),
            patch.dict(self.main.__globals__, inspect=inspect, export_image=export),
            patch.object(subprocess, "Popen", side_effect=AssertionError),
        ):
            self.main.__globals__["package"](
                self.output, "example/quality", {"core": "example:local"}, None
            )
        record = images.release_manifest(self.manifest)["core"]
        self.assertEqual(record.get("image_version"), "7")
        self.assertEqual(record.get("archive"), "core.tar.gz")
        self.assertEqual(
            record.get("url"),
            f"https://github.com/example/quality/releases/download/v{images.VERSION}/core.tar.gz",
        )

    def test_offline_export_preserves_bundle_and_limits_selection(self):
        self.package()
        directory = self.root / "offline"

        def export(output, profile, image, tag):
            self.assertEqual(image, CONFIG)
            self.assertEqual(tag, self.lock[profile]["tag"])
            archive = output / f"{profile}.tar.gz"
            archive.write_bytes(profile.encode())
            return {
                "archive": archive.name,
                "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
            }

        args = [
            "--output",
            str(directory),
            "--manifest",
            str(self.manifest),
            "--offline",
            "markdown",
        ]
        with (
            patch.object(images, "inspect_image", return_value=CONFIG),
            patch.dict(self.main.__globals__, export_image=export),
            patch.object(subprocess, "Popen", side_effect=AssertionError),
        ):
            self.main(args)
        for name in ("install.sh", "quality-linux-x86_64.tar.gz", self.manifest.name):
            self.assertEqual((self.output / name).read_bytes(), (directory / name).read_bytes())
        version, entries = images.read_manifest(directory / "offline-images.json")
        self.assertEqual(version, images.VERSION)
        self.assertEqual(set(entries), {"core", "prettier"})
        release = images.release_manifest(self.manifest)
        for profile in entries:
            spec, archive = images.offline_image(profile, release[profile], directory)
            self.assertEqual(spec.get("sha256"), hashlib.sha256(archive.read_bytes()).hexdigest())
        self.manifest.write_text(self.manifest.read_text() + "\n")
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.main(args)

    def test_offline_export_accepts_pulled_manifest_digest_and_rejects_unknown_id(self):
        self.package()
        args = ["--manifest", str(self.manifest), "--offline", "core"]
        with (
            patch.object(images, "inspect_image", return_value="sha256:" + "f" * 64),
            self.assertRaisesRegex(ValueError, "unexpected image"),
        ):
            self.main([*args, "--output", str(self.root / "wrong")])

        # A containerd pull can report the manifest ID without a config.digest annotation.
        def export(output, profile, image, tag):
            self.assertEqual(image, DIGEST)
            return {"archive": "core.tar.gz", "sha256": "a" * 64}

        directory = self.root / "pulled"
        with (
            patch.object(images, "inspect_image", return_value=DIGEST),
            patch.object(subprocess, "Popen", side_effect=AssertionError),
            patch.dict(self.main.__globals__, export_image=export),
        ):
            self.main([*args, "--output", str(directory)])
        _, entries = images.read_manifest(directory / "offline-images.json")
        self.assertEqual(entries["core"]["config_id"], CONFIG)

    def test_sources_use_pinned_images_and_normalize_file_metadata(self):
        index_url = f"https://github.com/example/quality/releases/download/v{images.VERSION}/source-index.json"
        self.lock["core"]["sources"] = index_url
        args = self.source_args(self.manifest)
        package = args.cache / "quality-example" / "1.0"
        package.mkdir(parents=True)
        (package / ".complete").touch()
        control = package / "example.dsc"
        outputs = []
        for mode in (0o664, 0o644):
            control.write_text("file\n")
            control.chmod(mode)
            args.output = self.root / str(mode)
            args.output.mkdir()
            args.manifest = args.output / "release-images.json"
            args.manifest.write_text(json.dumps({"version": images.VERSION, **self.lock}))
            with (
                patch.object(
                    images,
                    "inspect_image",
                    side_effect={ID: ID, images.LOCAL_IMAGES["core"]: "wrong"}.get,
                ),
                patch.object(
                    subprocess, "check_output", return_value="binary\t1\tquality-example\t1.0\n"
                ) as docker,
                patch.dict(
                    self.collect.__globals__, fetch=lambda *_: self.fail("unexpected download")
                ),
            ):
                self.collect(args)
            docker.assert_called_once()
            self.assertIn(ID, docker.call_args.args[0])
            index = json.loads((args.output / "source-index.json").read_text())
            self.assertEqual(index["version"], images.VERSION)
            self.assertEqual(index["images"], {"core": ID})
            self.assertEqual(
                set(index["files"]), {"core-debian-packages.tsv", "debian-sources-01.tar"}
            )
            tar = args.output / "debian-sources-01.tar"
            with tarfile.open(tar) as bundle:
                self.assertEqual(bundle.getnames(), ["quality-example/1.0/example.dsc"])
            outputs.append(tar.read_bytes())
            self.assertEqual(
                index["files"][tar.name]["sha256"], hashlib.sha256(outputs[-1]).hexdigest()
            )
        self.assertEqual(outputs[0], outputs[1])

    def test_published_debian_archive_reuse_requires_matching_bytes_and_checksum(self):
        reuse = self.collect.__globals__["reuse_debian"]
        cache = self.root / "cache"
        folder = cache / "pkg/1.0"
        folder.mkdir(parents=True)
        source = folder / "pkg.dsc"
        source.write_text("content")
        published = self.root / "published"
        published.mkdir()
        name = "debian-sources-01.tar"
        archive = published / name
        with tarfile.open(archive, "w") as bundle:
            bundle.add(source, arcname="pkg/1.0/pkg.dsc")
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        (published / "SHA256SUMS").write_text(f"{digest}  ./{name}\n")
        spec = self.lock["core"] | {"archive": "core.tar.gz", "url": f"{BASE}/core.tar.gz"}
        (published / "release-images.json").write_text(
            json.dumps({"version": "0.0.1", "core": spec})
        )
        source.chmod(0o600)
        self.assertEqual(
            reuse(published, [folder], cache), {name: {"url": f"{BASE}/{name}", "sha256": digest}}
        )
        source.write_text("changed")
        self.assertEqual(reuse(published, [folder], cache), {})
        archive.write_text("bad")
        with self.assertRaisesRegex(ValueError, "checksum mismatch"):
            reuse(published, [folder], cache)
