"""Offline release tests with tiny disposable source trees."""

import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from maintenance import bundle  # noqa: E402


class ProjectContract(unittest.TestCase):
    """Check what a new installation actually copies into the plugin cache."""

    def test_standalone_plugin_keeps_project_license(self):
        name = "plugins/voice-notes/LICENSE"
        manifest = (bundle.ROOT / bundle.MANIFEST).read_text().splitlines()
        self.assertIn(name, manifest)
        self.assertEqual((bundle.ROOT / name).read_bytes(), (bundle.ROOT / "LICENSE").read_bytes())

    def test_surface_versions_match_installed_version(self):
        root = bundle.ROOT / "plugins" / "voice-notes"
        version = json.loads((root / "plugin.json").read_bytes())["version"]
        self.assertRegex(version, r"^\d+\.\d+\.\d+$")
        for source, marker in [
            (root / "server.py", '"version": "' + version + '"'),
            (root / "ui/panel.js", "appInfo: { name: 'voicenotes', version: '" + version + "'"),
            (bundle.ROOT / "desktop/voice.js", "dataset.voiceNotes = '" + version.rsplit(".", 1)[0] + "'"),
        ]:
            with self.subTest(filename=source.name):
                self.assertEqual(source.read_text().count(marker), 1)


class BundleTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name).resolve()
        self.root = self.out / "项目"
        replace = mock.patch.object(bundle, "ROOT", self.root)
        replace.start()
        self.addCleanup(replace.stop)
        self.files = {
            "README.md": b"test",
            "desktop/launch.py": b"pass",
            "安装声笺.sh": b"#!/bin/sh\n",
            ".agents/plugins/marketplace.json": b"{}",
            "maintenance/FILES": b"",
        }
        for name, data in self.files.items():
            self.write(name, data)
        self.manifest()
        self.dest = self.out / "声笺.zip"

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def manifest(self, *extra):
        value = ("\n".join([*self.files, *extra]) + "\n").encode()
        self.files[bundle.MANIFEST] = value
        self.write(bundle.MANIFEST, value)

    def rejected(self):
        with self.assertRaises((OSError, ValueError)):
            bundle.build(self.dest)
        self.assertFalse(self.dest.exists())

    def test_repeated_builds_include_only_reviewed_bytes_and_keep_modes(self):
        self.write(".git/config", b"not for publication")
        self.write("tests/__pycache__/sample.pyc", b"cache")
        first = bundle.build(self.dest)
        other = self.out / "second.zip"
        for name in self.files:
            os.utime(self.root / name, (100000, 100000))
            (self.root / name).chmod(0o700)
        self.assertEqual(bundle.build(other), first)
        self.assertEqual(other.read_bytes(), self.dest.read_bytes())
        self.assertEqual(
            first,
            {
                "ok": True,
                "files": len(self.files),
                "bytes": self.dest.stat().st_size,
                "sha256": hashlib.sha256(self.dest.read_bytes()).hexdigest(),
                "fingerprint": bundle.fingerprint(self.files),
            },
        )
        with zipfile.ZipFile(self.dest) as archive:
            self.assertIsNone(archive.testzip())
            self.assertEqual(archive.namelist(), ["声笺/" + f for f in sorted(self.files)])
            for name, raw in self.files.items():
                info = archive.getinfo("声笺/" + name)
                self.assertEqual(info.date_time, (1980, 1, 1, 0, 0, 0))
                self.assertEqual(archive.read(info), raw)
                mode = stat.S_IMODE(info.external_attr >> 16)
                self.assertEqual(mode, 0o755 if name.endswith((".sh", "launch.py")) else 0o644)

    def test_publish_checks_the_verified_snapshot(self):
        stamp = bundle.fingerprint(bundle.sources())
        changed = "tests/check.py"
        self.write(changed, b"# additional file")
        self.manifest(changed)
        with self.assertRaises(ValueError):
            bundle.build(self.dest, expect=stamp)
        self.assertFalse(self.dest.exists())
        current = bundle.fingerprint(bundle.sources())
        self.assertEqual(bundle.build(self.dest, expect=current)["fingerprint"], current)

    def test_missing_extra_duplicate_and_invalid_manifest_entries(self):
        (self.root / bundle.MANIFEST).unlink()
        self.rejected()
        for name in (
            "../outside.py",
            "a//b.py",
            "bad\\x.py",
            "C:/temp.py",
            "README.md",
            "readme.md",
            "",
            "does-not-exist.py",
        ):
            with self.subTest(name=name):
                self.manifest(name)
                self.rejected()
        self.manifest()
        self.write("unexpected.py", b"extra")
        self.rejected()

    def test_deny_private_material_even_if_listed(self):
        for name in (
            "voiceprint-v1.bin",
            "tests/data.webm",
            "history.jsonl",
            "secrets.py",
            "cookie.json",
            ".env",
            "path/.hidden.md",
            "config.local.js",
            "session/credentials.md",
            "my-mic.wav",
        ):
            with self.subTest(name=name):
                path = self.write(name, b"x")
                self.manifest(name)
                self.rejected()
                path.unlink()
        self.manifest()
        for raw in (b"\x00", b"\xff", b"-----BEGIN " + b"PRIVATE KEY-----", b"sk-" + b"a" * 32):
            self.write("README.md", raw)
            self.rejected()

    def test_model_requires_its_license_and_nonempty_notice(self):
        model = "plugins/voice-notes/silero_vad_16k_sequence.onnx"
        data = b"model"
        license_name = "plugins/voice-notes/LICENSE.silero.txt"
        notice = "plugins/voice-notes/NOTICE.vad.txt"
        self.write(model, data)
        with mock.patch.dict(bundle.PINNED, {model: hashlib.sha256(data).hexdigest()}):
            self.manifest(model)
            self.rejected()
            self.write(license_name, b"terms")
            self.manifest(model, license_name)
            self.rejected()
            self.write(notice, b"  ")
            self.manifest(model, license_name, notice)
            self.rejected()
            self.write(notice, b"source and attribution")
            self.write(license_name, b"")
            self.rejected()
            self.write(license_name, b"terms")
            self.assertEqual(bundle.sources()[model], data)

    def test_optional_installers_keep_their_own_notices(self):
        for directory, script in (("speaker", "install_speaker.py"), ("aux", "install_asr.py")):
            with self.subTest(component=directory):
                base = "plugins/voice-notes/" + directory + "/"
                action, notice = base + script, base + "NOTICE.txt"
                installer = self.write(action, b"pass")
                self.manifest(action)
                self.rejected()
                terms = self.write(notice, b"  ")
                self.manifest(action, notice)
                self.rejected()
                self.write(notice, b"source and attribution")
                self.assertEqual(bundle.sources()[action], b"pass")
                installer.unlink()
                terms.unlink()

    def test_replaced_audio_and_model_rejected(self):
        evidence = ["plugins/voice-notes/LICENSE.silero.txt", "plugins/voice-notes/NOTICE.vad.txt"]
        for item in evidence:
            self.write(item, b"terms")
        for name in bundle.PINNED:
            with self.subTest(name=name):
                data = b"synthetic placeholder"
                path = self.write(name, data)
                self.manifest(name, *evidence)
                self.rejected()
                with mock.patch.dict(bundle.PINNED, {name: hashlib.sha256(data).hexdigest()}):
                    self.assertEqual(bundle.sources()[name], data)
                path.unlink()

    def test_plugin_license_cannot_drift_or_disappear_from_archive(self):
        name = "plugins/voice-notes/LICENSE"
        manifest = "plugins/voice-notes/plugin.json"
        self.write(manifest, b"{}")
        self.write("LICENSE", b"terms")
        self.manifest("LICENSE", manifest)
        self.rejected()
        self.write(name, b"out of date")
        self.manifest("LICENSE", manifest, name)
        self.rejected()
        self.write(name, b"terms")
        self.assertEqual(bundle.sources()[name], b"terms")

    def test_reject_links_and_special_files(self):
        p = self.root / "README.md"
        p.unlink()
        p.symlink_to(self.out / "unused")
        self.rejected()
        p.unlink()
        p.symlink_to(self.out, target_is_directory=True)
        self.rejected()
        p.unlink()
        os.link(self.root / "安装声笺.sh", p)
        self.rejected()
        p.unlink()
        os.mkfifo(p)
        self.rejected()

    def test_changed_snapshot_refuses_to_publish(self):
        read = bundle._read

        def raced(name, signatures):
            raw = read(name, signatures)
            if name == "README.md":
                self.write("README.md", b"updated source")
            return raw

        with mock.patch.object(bundle, "_read", raced):
            self.rejected()

    def test_existing_destination_unchanged_and_no_partial_files_left(self):
        self.dest.write_bytes(b"existing release")
        with self.assertRaises(FileExistsError):
            bundle.build(self.dest)
        self.assertEqual(self.dest.read_bytes(), b"existing release")
        self.dest.unlink()
        self.dest.symlink_to(self.out / "nonexistent")
        with self.assertRaises(FileExistsError):
            bundle.build(self.dest)
        self.assertTrue(self.dest.is_symlink())
        self.assertFalse(self.dest.exists())
        self.assertFalse(list(self.out.glob(".voice-release-*")))

    def test_invalid_destination_and_symlink_parent(self):
        link = self.out / "alias"
        link.symlink_to(self.out, target_is_directory=True)
        for path in (self.root / "inside.zip", self.out / "danger.sh", link / "alias.zip"):
            with self.subTest(path=path.name):
                with self.assertRaises(ValueError):
                    bundle.build(path)
                self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
