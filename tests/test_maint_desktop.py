"""Desktop maintenance checks against a disposable, fully synthetic install."""

import json
import os
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from desktop import launch, menu
    from maintenance.desktop_check import check
finally:
    sys.path.pop(0)


def fixture(content):
    member = dict(size=len(content), offset="0", integrity=launch.integrity(content))
    nested = member
    for key in reversed(launch.MODULE.split("/")):
        nested = {"files": {key: nested}}
    header = json.dumps(nested).encode()
    padded = (len(header) + 3) // 4 * 4
    block = struct.pack("<4I", 4, padded + 8, padded + 4, len(header))
    return block + header.ljust(padded, b"\0") + content


class DesktopDoctor(unittest.TestCase):
    def substitute(self, item):
        self.addCleanup(item.stop)
        return item.start()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.substitute(patch.dict(os.environ, {"HOME": str(self.home)}, clear=True))
        self.substitute(patch.dict(sys.modules, {"launch": launch}))
        self.substitute(patch("subprocess.Popen", side_effect=AssertionError("spawn")))
        self.substitute(patch("os.execv", side_effect=AssertionError("exec")))

        package = self.home / "package"
        self.view = package / launch.VIEW
        self.view.parent.mkdir(parents=True)
        self.view.write_bytes(fixture((launch.TARGET + launch.MOUNT).encode()))
        self.info = package / "resources/linux-package-metadata.json"
        self.info.write_text(json.dumps({"version": launch.EDITION}))
        stock = self.home / "stock.desktop"
        stock.write_text("[Desktop Entry]\nName=Test\nType=Application\nExec=chatgpt %U\n")
        original = self.home / "stock"
        original.write_bytes(b"synthetic")
        original.chmod(0o700)
        self.substitute(patch.object(menu, "STOCK", stock))
        self.substitute(patch.object(launch, "PACKAGE", package))
        self.substitute(patch.object(launch, "ORIGINAL", str(original)))
        # Files in this tiny fixture do not belong to root like the real app.
        self.substitute(patch.object(launch, "TESTED", {}))
        self.folder, self.entry = menu.locations()
        menu.install()
        # CI may run on a noexec or low-space temporary filesystem.
        self.substitute(patch("os.access", return_value=True))
        self.volume = self.substitute(patch("os.statvfs")).return_value
        self.volume.f_flag = 0
        self.disk = self.substitute(patch("shutil.disk_usage")).return_value
        self.disk.free = 1024**3

    def probe(self):
        def snapshot():
            return {p: (p.lstat().st_mode, p.lstat().st_mtime_ns) for p in self.home.rglob("*")}

        before = snapshot()
        status = check()
        self.assertEqual(before, snapshot(), "diagnosis must not change the installation")
        self.assertNotIn(str(self.home), json.dumps(status))
        return status

    def test_static_match(self):
        status = self.probe()
        self.assertTrue(status["ok"], status)
        self.assertEqual(status["installed_version"], status["pinned_version"])
        self.assertEqual(status["menu"], "current")
        self.assertEqual(status["cache"], "ready")
        self.assertFalse((self.home / ".cache").exists())

    def test_launch_space_and_directory_privacy(self):
        self.disk.free = 920 * 1024 * 1024
        result = self.probe()
        self.assertFalse(result["ok"])
        self.assertEqual(result["cache"], "insufficient_space")
        self.disk.free += 1
        self.assertTrue(self.probe()["ok"])
        self.volume.f_flag = os.ST_NOEXEC
        self.assertEqual(self.probe()["cache"], "noexec")
        self.volume.f_flag = 0
        cache = self.home / ".cache" / menu.NAME
        cache.parent.mkdir()
        cache.symlink_to(self.folder, target_is_directory=True)
        self.assertEqual(self.probe()["cache"], "unsafe")
        cache.unlink()
        cache.mkdir(mode=0o700)
        cache.chmod(0o755)
        self.assertEqual(self.probe()["cache"], "unsafe")

    def test_cache_ancestor_dangling_symlink_blocks_creation(self):
        link = self.home / "link"
        target = self.home / "volume"
        link.symlink_to(target, target_is_directory=True)
        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(link / "cache")}):
            result = self.probe()
            self.assertFalse(result["ok"])
            self.assertEqual(result["cache"], "unavailable")
            with self.assertRaises(OSError):
                launch.cache_dir()
            target.mkdir()
            self.assertEqual(self.probe()["cache"], "ready")

    def test_existing_cache_locks_must_be_usable_without_following_links(self):
        cache = launch.cache_dir()
        for name in ("active.lock", "starting.lock"):
            lock = cache / name
            with self.subTest(name=name):
                lock.symlink_to(self.entry)
                self.assertEqual(self.probe()["cache"], "unsafe")
                lock.unlink()
                lock.hardlink_to(self.info)
                self.assertEqual(self.probe()["cache"], "unsafe")
                lock.unlink()
                lock.touch(mode=0o600)
                self.assertEqual(self.probe()["cache"], "ready")
                with patch("os.access", side_effect=lambda path, mode: path != lock):
                    self.assertEqual(self.probe()["cache"], "unavailable")

    def test_correct_modes_without_execute_access(self):
        for name in (menu.START, menu.RESTORE):
            blocked = self.folder / name
            self.assertEqual(blocked.stat().st_mode & 0o777, 0o700)
            with (
                self.subTest(name=name),
                patch(
                    "os.access",
                    side_effect=lambda path, mode, blocked=blocked: not (
                        path == blocked and mode & os.X_OK
                    ),
                ),
            ):
                result = self.probe()
                self.assertFalse(result["ok"])
                self.assertEqual(result["menu"], "noexec")

    def test_version_drift_stops_before_applying_the_bridge(self):
        self.info.write_text('{"version":"80.1234.999"}')
        with patch.object(launch, "write_view", side_effect=AssertionError):
            result = self.probe()
        self.assertFalse(result["ok"])
        self.assertEqual(result["compatibility"], "version_changed")
        self.assertEqual(result["menu"], "current")
        self.assertEqual(result["installed_version"], "80.1234.999")

    def test_package_replacement_during_snapshot_or_publication_keeps_old_shortcut(self):
        read_sources, write = launch.read_sources, menu.write
        paths = (self.entry, self.folder / menu.START, self.folder / menu.RESTORE, self.folder / menu.SAVED)
        before = [menu.read_file(p) for p in paths]

        def upgrade():
            self.info.write_text('{"version":"80.1234.999"}')

        def snapshot():
            assets = read_sources()
            assets["voice.css"] += "\n"
            upgrade()
            return assets

        def publish(path, data, mode):
            write(path, data, mode)
            if path == self.entry:
                upgrade()

        for target, name, action in (
            (launch, "read_sources", snapshot), (menu, "write", publish),
        ):
            self.info.write_text(json.dumps({"version": launch.EDITION}))
            with self.subTest(stage=name), patch.object(target, name, action):
                with self.assertRaisesRegex(RuntimeError, "变更"):
                    menu.install()
                self.assertEqual([menu.read_file(p) for p in paths], before)
                self.assertFalse((self.folder / menu.PENDING).exists())

    def test_missing_or_invalid_metadata_never_exposes_text(self):
        self.info.unlink()
        self.assertEqual(self.probe()["compatibility"], "metadata_unavailable")
        self.info.write_text('{"version":"SENSITIVE-DATA"}')
        result = self.probe()
        self.assertNotIn("SENSITIVE", json.dumps(result))
        self.assertIsNone(result["installed_version"])
        self.assertFalse(result["ok"])

    def test_ambiguous_metadata_is_unavailable(self):
        self.info.write_text(f'{{"version":"80.1234.999","version":"{launch.EDITION}"}}')
        result = self.probe()
        self.assertEqual(result["compatibility"], "metadata_unavailable")
        self.assertIsNone(result["installed_version"])

    def test_metadata_replaced_between_version_probe_and_package_check(self):
        check_package = launch.check_package

        def updating():
            replacement = self.info.with_suffix(".new")
            replacement.write_bytes(self.info.read_bytes())
            replacement.replace(self.info)
            return check_package()

        with patch.object(launch, "check_package", side_effect=updating):
            self.assertEqual(check()["compatibility"], "package_changed")

    def test_same_version_untrusted_or_replaced_assets(self):
        with patch.object(launch, "TESTED", {launch.VIEW: "0" * 64}):
            self.assertEqual(self.probe()["compatibility"], "package_changed")
        with patch.object(launch, "unchanged", return_value=False):
            self.assertEqual(self.probe()["compatibility"], "package_changed")

    def test_version_changes_during_archive_check(self):
        write_view = launch.write_view

        def updating(*args):
            write_view(*args)
            if remove:
                self.info.unlink()
            else:
                self.info.write_text('{"version":"80.1234.999"}')

        for remove in (False, True):
            with (
                self.subTest(remove=remove),
                patch.object(launch, "write_view", side_effect=updating),
            ):
                self.info.write_text(json.dumps({"version": launch.EDITION}))
                result = check()
                self.assertFalse(result["ok"])
                self.assertEqual(result["compatibility"], "package_changed")

    def test_ui_selector_changed(self):
        self.view.write_bytes(fixture(b"incompatible composer"))
        self.assertEqual(self.probe()["compatibility"], "bridge_changed")

    def test_stale_embedded_css(self):
        assets = launch.read_sources()
        assets["voice.css"] += "\n"
        with patch.object(launch, "read_sources", return_value=assets):
            result = self.probe()
        self.assertFalse(result["ok"])
        self.assertEqual(result["compatibility"], "verified")
        self.assertEqual(result["menu"], "source_changed")

    def test_shortcut_changes_never_overwritten(self):
        self.entry.write_text(self.entry.read_text().replace("RestoreVoice", "Other"))
        self.assertEqual(self.probe()["menu"], "modified")
        self.entry.unlink()
        self.entry.symlink_to(menu.STOCK)
        self.assertEqual(self.probe()["menu"], "unsafe")

    def test_external_edit_during_diagnosis_is_not_current(self):
        render = menu.render

        def editing(*args):
            expected = render(*args)
            self.entry.write_text("personal")
            return expected

        with patch.object(menu, "render", side_effect=editing):
            result = check()
        self.assertFalse(result["ok"])
        self.assertEqual(result["menu"], "modified")
        self.assertEqual(self.entry.read_text(), "personal")

    def test_read_only_folders_cannot_restore(self):
        self.folder.chmod(0o500)
        try:
            self.assertEqual(self.probe()["menu"], "unsafe")
        finally:
            self.folder.chmod(0o700)
        with patch("os.access", side_effect=lambda path, mode: path != self.entry.parent):
            self.assertEqual(self.probe()["menu"], "unsafe")

    def test_redirected_applications_is_not_a_current_install(self):
        parent = self.entry.parent
        moved = parent.rename(self.home / "relocated")
        parent.symlink_to(moved, target_is_directory=True)
        self.assertEqual(self.probe()["menu"], "unsafe")

    def test_applications_moved_during_check_is_unsafe(self):
        render = menu.render

        def move(*args):
            expected = render(*args)
            parent = self.entry.parent
            moved = parent.rename(self.home / "relocated")
            parent.symlink_to(moved, target_is_directory=True)
            return expected

        with patch.object(menu, "render", side_effect=move):
            self.assertEqual(check()["menu"], "unsafe")

    def test_modified_icon_or_record_mode_is_unsafe(self):
        for path, mode in ((self.entry, 0o600), (self.folder / menu.SAVED, 0o700)):
            with self.subTest(name=path.name):
                original = path.stat().st_mode & 0o777
                path.chmod(mode)
                try:
                    self.assertEqual(self.probe()["menu"], "unsafe")
                finally:
                    path.chmod(original)

    def test_incomplete_operation_cannot_be_current(self):
        (self.folder / menu.PENDING).mkdir(mode=0o700)
        self.assertEqual(self.probe()["menu"], "unsafe")

    def test_user_script_never_executed(self):
        code = b'raise AssertionError("SENSITIVE-SCRIPT")'
        (self.folder / menu.START).write_bytes(code)
        self.assertEqual(self.probe()["menu"], "modified")
        record = self.folder / menu.SAVED
        state = json.loads(record.read_bytes())
        state["owned"][menu.START] = menu.digest(code)
        record.write_text(json.dumps(state))
        self.assertEqual(self.probe()["menu"], "unsafe")
        # Even if the recorded checksums all match, compare the installed
        # script to source without importing or executing the installed copy.
        del state["stateHash"]
        state["stateHash"] = menu.checksum(state)
        record.write_text(json.dumps(state))
        result = self.probe()
        self.assertNotIn("SENSITIVE", json.dumps(result))
        self.assertEqual(result["menu"], "source_changed")

    def test_missing_icon_and_stock(self):
        for p in self.folder.iterdir():
            p.unlink()
        self.folder.rmdir()
        self.entry.unlink()
        self.assertEqual(self.probe()["menu"], "missing")
        Path(launch.ORIGINAL).unlink()
        self.assertFalse(self.probe()["stock_available"])

    def test_missing_record_with_stale_icon_needs_attention(self):
        self.folder.rename(self.home / "moved")
        status = self.probe()
        self.assertEqual(status["menu"], "orphaned")
        self.assertIn("恢复记录", status["advice"])

    def test_insecure_restore_and_modified_stock(self):
        (self.folder / menu.RESTORE).chmod(0o755)
        self.assertEqual(self.probe()["menu"], "unsafe")
        (self.folder / menu.RESTORE).chmod(0o700)
        menu.STOCK.write_text("[Desktop Entry]\nExec=changed %U\n")
        self.assertEqual(self.probe()["menu"], "stock_entry_changed")

    def assert_incompatible_template(self, stock, old):
        # Recreate the old renderer's output with matching state and scripts.
        menu.STOCK.write_bytes(stock)
        with patch.object(menu, "render", return_value=old):
            menu.install()
        self.assertEqual(self.entry.read_bytes(), old)
        self.assertEqual(self.probe()["menu"], "stock_entry_changed")

    def test_commented_command_in_legacy_install_is_not_current(self):
        prefix = b"Exec=chatgpt --new %U\n#Exec="
        self.assert_incompatible_template(
            menu.STOCK.read_bytes().replace(b"Exec=", prefix, 1),
            self.entry.read_bytes().replace(b"Exec=", prefix, 1),
        )

    def test_inactive_or_non_application_entry_is_not_current(self):
        stock, old = menu.STOCK.read_bytes(), self.entry.read_bytes()
        for flag in (
            b"Hidden=true", b"NoDisplay=true", b"DBusActivatable=true", b"Type=Link",
            b"OnlyShowIn=Other;", b"NotShowIn=Fixture;", b"Terminal=true",
        ):
            with self.subTest(flag=flag):
                field = flag + b"\nName="
                self.assert_incompatible_template(
                    stock.replace(b"Name=", field, 1), old.replace(b"Name=", field, 1)
                )
        for field in (b"Name=Test\n", b"Type=Application\n"):
            with self.subTest(missing=field):
                self.assert_incompatible_template(stock.replace(field, b""), old.replace(field, b""))
        self.assert_incompatible_template(
            stock.replace(b"Type=Application", b"Type=Link"),
            old.replace(b"Type=Application", b"Type=Link"),
        )
        active = b"Hidden=false\nNoDisplay=false\nDBusActivatable=false\n"
        menu.STOCK.write_bytes(stock.replace(b"Name=", active + b"Name=", 1))
        menu.install()
        self.assertIn(active, self.entry.read_bytes())
        self.assertTrue(self.probe()["ok"])

    def test_untrusted_stock_template_is_not_current(self):
        target = menu.STOCK.rename(self.home / "moved.desktop")
        menu.STOCK.symlink_to(target)
        self.assertEqual(self.probe()["menu"], "stock_entry_changed")

    def install_over_stock(self):
        menu.restore()
        self.entry.write_bytes(menu.STOCK.read_bytes())
        self.entry.chmod(0o640)
        menu.install()
        self.assertTrue(self.probe()["ok"])

    def test_verified_backup_remains_valid_after_stock_update(self):
        self.install_over_stock()
        menu.STOCK.write_text(menu.STOCK.read_text().replace("Name=Test", "Name=New"))
        self.assertEqual(self.probe()["menu"], "stock_entry_changed")
        menu.install()
        self.assertTrue(self.probe()["ok"])

    def test_legacy_backup_requires_matching_template(self):
        old = launch.read_sources()
        old["voice.css"] += "\n"
        with patch.object(launch, "read_sources", return_value=old):
            self.install_over_stock()
        record = self.folder / menu.SAVED
        state = json.loads(record.read_bytes())
        state["id"] = "voice-notes@voice-local/menu-1"
        del state["stateHash"]
        record.write_text(json.dumps(state))
        self.assertEqual(self.probe()["menu"], "source_changed")
        menu.STOCK.write_text(menu.STOCK.read_text().replace("Name=Test", "Name=New"))
        self.assertEqual(self.probe()["menu"], "unsafe")

    def test_duplicate_rollback_fields_are_not_trusted(self):
        record = self.folder / menu.SAVED
        record.write_bytes(b'{"prior":{"bytes":"Zm9yZ2Vk","mode":384},' + record.read_bytes()[1:])
        self.assertEqual(self.probe()["menu"], "unsafe")

    def test_damaged_backup_permissions_are_not_trusted(self):
        self.install_over_stock()
        record = self.folder / menu.SAVED
        state = json.loads(record.read_bytes())
        state["prior"]["mode"] ^= 0o040
        record.write_text(json.dumps(state))
        self.assertEqual(self.probe()["menu"], "unsafe")

    def test_untrusted_rollback_content(self):
        record = self.folder / menu.SAVED
        state = json.loads(record.read_bytes())
        state["prior"] = {"mode": 0o600, "bytes": "Zm9yZ2Vk"}
        record.write_text(json.dumps(state))
        self.assertEqual(self.probe()["menu"], "unsafe")


if __name__ == "__main__":
    unittest.main()
