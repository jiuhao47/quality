"""Versioned OCI toolchains, local mirrors and legacy archive installs."""

import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import quality_images as images

MANIFEST = "sha256:" + "1" * 64
CONFIG = "sha256:" + "2" * 64
DIGEST = "sha256:" + "3" * 64
SPEC: images.ImageSpec = {
    "id": MANIFEST,
    "config_id": CONFIG,
    "tag": "quality-core:0.0.2-222222222222",
    "platform": "linux/amd64",
    "image_version": "0.0.2",
    "pull": "ghcr.io/example/quality@" + DIGEST,
    "sources": "https://example.org/source-index.json",
}


class DistributionTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.path = Path(work.name)
        self.manifest = self.path / "release-images.json"
        self.index = self.path / "offline-images.json"
        self.archive = self.path / "core.tar.gz"
        self.archive.write_bytes(b"quality core")
        self.legacy = {
            "tag": "quality-core:0.0.2",
            "id": MANIFEST,
            "config_id": CONFIG,
            "pull": "",
            "archive": self.archive.name,
            "sha256": hashlib.sha256(self.archive.read_bytes()).hexdigest(),
            "url": "https://example.org/core.tar.gz",
        }
        self.release = {"core": SPEC.copy()}
        self.entries = dict(self.release["core"]) | {
            "archive": self.archive.name,
            "sha256": self.legacy["sha256"],
        }
        self.store = {}
        self.start_patch(images, "docker_settings", return_value=None)
        self.start_patch(images, "inspect_image", side_effect=self.store.get)
        self.docker = self.start_patch(subprocess, "run")
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def start_patch(self, target, attr, **options):
        return self.enterContext(patch.object(target, attr, **options))

    def write(self, spec, version=None):
        self.manifest.write_text(json.dumps({"version": version or images.VERSION, "core": spec}))

    def test_cli_and_image_versions_have_different_contracts(self):
        with patch.object(images, "VERSION", "0.1.0"):
            self.write(self.legacy, "0.0.2")
            with self.assertRaisesRegex(ValueError, "version mismatch"):
                images.release_manifest(self.manifest)
            old = images.release_manifest(self.manifest, checkout=True)
            self.assertEqual(old["core"].get("image_version"), "0.0.2")
            self.write(self.legacy, "0.0.1")
            self.assertEqual(images.release_manifest(self.manifest, checkout=True), {})
            self.write(SPEC)
            self.assertEqual(images.release_manifest(self.manifest), self.release)

    def test_reject_mutable_or_incomplete_registry_references(self):
        for changes in (
            {"pull": "ghcr.io/example/quality:latest"},
            {"pull": ""},
            {"config_id": ""},
            {"image_version": ""},
            {"platform": "linux/arm64"},
        ):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "core"):
                self.write(dict(SPEC) | changes)
                images.release_manifest(self.manifest)
        self.docker.assert_not_called()

    def test_provider_controls_version_and_execution_identity(self):
        release = {"rust-analysis": SPEC.copy()}
        release["rust-analysis"]["image_version"] = "2.6.0"
        self.store[CONFIG] = CONFIG
        selection = images.select_image("rustfmt", release)
        assert selection is not None
        self.assertEqual(selection.profile, "rust-analysis")
        self.assertEqual(selection.version, "2.6.0")
        self.assertEqual(selection.image, images.runtime_image("rustfmt", release))
        images.provision_images(["rustfmt"], release)
        self.docker.assert_not_called()

    def test_checkout_can_use_development_tag_while_installer_stays_pinned(self):
        self.store.update({images.LOCAL_IMAGES["core"]: "development", MANIFEST: MANIFEST})
        self.assertEqual(images.runtime_image("core", self.release), "development")
        chosen = images.select_image("core", self.release, prefer_local=False)
        assert chosen is not None
        self.assertEqual(chosen.image, MANIFEST)
        self.assertFalse(chosen.local)
        images.provision_images(["core"], self.release, prefer_local=True)
        self.docker.assert_not_called()

    def test_online_pull_uses_digest_and_rejects_mismatch(self):
        def pull(cmd, **_):
            self.assertEqual(cmd, ["docker", "image", "pull", SPEC["pull"]])
            self.store[SPEC["pull"]] = CONFIG

        self.docker.side_effect = pull
        with contextlib.redirect_stderr(io.StringIO()) as log:
            images.provision_images(["core"], self.release, quiet_stdout=True)
            images.provision_images(["core"], self.release, quiet_stdout=True)
        self.assertEqual(log.getvalue().count("quality: Fetching core image"), 1)
        self.docker.assert_called_once()
        self.store[SPEC["pull"]] = "sha256:" + "f" * 64
        with self.assertRaisesRegex(ValueError, "core"):
            images.provision_images(["core"], self.release)

    def test_offline_with_both_docker_identity_formats(self):
        self.index.write_text(json.dumps({"version": images.VERSION, "core": self.entries}))
        for image_id in MANIFEST, CONFIG, DIGEST:
            with self.subTest(image_id=image_id):
                self.store.clear()

                def load(cmd, image_id=image_id, **_):
                    self.assertEqual(cmd, ["docker", "image", "load", "--input", str(self.archive)])
                    self.store[SPEC["tag"]] = self.store[image_id] = image_id

                self.docker.side_effect = load
                images.provision_images(["core"], self.release, self.path)
                self.assertEqual(images.runtime_image("core", self.release), image_id)

    def test_invalid_offline_inputs_cannot_fall_back_to_pull_or_replace_a_tag(self):
        with self.assertRaisesRegex(ValueError, "core"):
            images.provision_images(["core"], self.release, self.path)
        for changes in (
            {"sha256": "0" * 64},
            {"config_id": MANIFEST},
            {"pull": "unexpected"},
            {"archive": "not-present.tar.gz"},
            {"archive": "../core.tar.gz"},
            {"tag": "unrelated"},
        ):
            self.index.write_text(
                json.dumps({"version": images.VERSION, "core": self.entries | changes})
            )
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "core"):
                images.provision_images(["core"], self.release, self.path)
        self.index.write_text(json.dumps({"version": images.VERSION, "core": self.entries}))
        self.store[SPEC["tag"]] = "unrelated"
        with self.assertRaisesRegex(ValueError, "already points elsewhere"):
            images.provision_images(["core"], self.release, self.path)
        self.docker.assert_not_called()

    def test_legacy_install_uses_verified_archive(self):
        self.write(self.legacy)
        manifest = images.release_manifest(self.manifest)
        self.docker.side_effect = lambda *a, **kw: self.store.update({self.legacy["tag"]: CONFIG})
        with patch.object(
            images.urllib.request, "urlopen", return_value=self.archive.open("rb")
        ) as get:
            images.provision_images(["core"], manifest)
        get.assert_called_once_with(self.legacy["url"], timeout=60)
        self.assertEqual(self.docker.call_args.args[0][:4], ["docker", "image", "load", "--input"])
