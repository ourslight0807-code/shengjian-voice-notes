"""Exercise version changes and unsafe cache state without starting a real client."""

import io
import json
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from test_desktop_install import ARGS, FakeProcess, Isolated, launcher
    from test_maint_desktop import fixture
finally:
    sys.path.pop(0)


class LauncherGuard(Isolated):
    def setUp(self):
        super().setUp()
        self.stub_stock()
        self.spawn.side_effect = lambda argv: FakeProcess()
        # Use the normal hash, copy and archive paths with tiny local stand-ins.
        tested = {}
        for name in launcher.TESTED:
            path = self.package / name
            data = (
                fixture((launcher.TARGET + launcher.MOUNT).encode())
                if name == launcher.VIEW else name.encode()
            )
            path.write_bytes(data)
            path.chmod(0o644)
            tested[name] = launcher.hash_file(path)
        self.patch(patch.object(launcher, "TESTED", tested))
        disk = SimpleNamespace(free=2**31)
        self.patch(patch.object(launcher.shutil, "disk_usage", return_value=disk))
        lstat = Path.lstat

        def synthetic_owner(path):
            info = lstat(path)
            if not path.is_relative_to(self.package):
                return info
            fields = ("st_mode", "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
            return SimpleNamespace(st_uid=0, **{key: getattr(info, key) for key in fields})

        self.patch(patch.object(Path, "lstat", synthetic_owner))

    def assert_stock(self):
        self.returns.clear()
        self.spawn.reset_mock()
        launcher.run(ARGS)
        self.assertEqual(self.returns, [(self.original, [self.original, *ARGS], [])])
        self.spawn.assert_not_called()

    def test_stable_synthetic_package_launches_once(self):
        self.assertEqual(launcher.run(ARGS), 0)
        self.spawn.assert_called_once()
        self.assertEqual(self.spawn.call_args.args[0][1:], ARGS)
        self.assertEqual(self.returns, [])
        self.assertFalse(list(self.cache.glob("run-*")))

    def test_version_changes_during_hash(self):
        digest = launcher.hash_file

        def upgrading(path):
            result = digest(path)
            if path == self.package / "ChatGPT":
                self.metadata.write_text('{"version":"future"}')
            return result

        with patch.object(launcher, "hash_file", upgrading):
            self.assert_stock()

    def test_source_or_staged_version_changes_during_build(self):
        write_view = launcher.write_view
        for source in (True, False):
            with self.subTest(source=source):
                self.metadata.write_text(json.dumps({"version": launcher.EDITION}))

                def updating(path, dest, assets):
                    write_view(path, dest, assets)
                    target = self.metadata if source else dest.parent / self.metadata.name
                    target.write_text('{"version":"future"}')

                with patch.object(launcher, "write_view", updating):
                    self.assert_stock()

    def test_permission_change_after_hash(self):
        write_view = launcher.write_view

        def changed(*args):
            write_view(*args)
            (self.package / "ChatGPT").chmod(0o666)

        with patch.object(launcher, "write_view", changed):
            self.assert_stock()

    def test_archive_replaced_after_hash_by_an_unrecognized_format(self):
        assets = launcher.read_sources()

        def replacing():
            raw = b'{"files":[]}'
            header = struct.pack("<4I", 4, 20, 16, len(raw))
            (self.package / launcher.VIEW).write_bytes(header + raw)
            return assets

        with patch.object(launcher, "read_sources", replacing):
            self.assert_stock()

    def test_negative_archive_size_cannot_mean_read_to_end(self):
        source = self.package / launcher.VIEW
        dest = self.tmp / "result"
        length = str(len((launcher.TARGET + launcher.MOUNT).encode()))
        original = f'"size": {length}'.encode()
        damaged = b'"size": ' + b'-1'.rjust(len(length))
        source.write_bytes(source.read_bytes().replace(original, damaged, 1))
        with self.assertRaises(ValueError):
            launcher.write_view(source, dest, launcher.read_sources())
        self.assertFalse(dest.exists())

    def test_malformed_size_and_symlink_metadata(self):
        valid = self.metadata.read_bytes()
        duplicate = b'{"version":"future",' + valid[1:]
        for value in (b"[" * 2000 + b"]" * 2000, valid + b" " * 65536, duplicate, None):
            with self.subTest(length=len(value) if value else None):
                if value:
                    self.metadata.write_bytes(value)
                else:
                    target = self.tmp / "metadata"
                    target.write_bytes(valid)
                    self.metadata.unlink()
                    self.metadata.symlink_to(target)
                self.assert_stock()

    def test_lock_cannot_create_a_symlink_target_or_lock_another_file(self):
        base = launcher.cache_dir()
        for name in ("starting.lock", "active.lock"):
            with self.subTest(name=name):
                lock = base / name
                lock.unlink(missing_ok=True)
                target = self.tmp / name
                lock.symlink_to(target)
                self.assert_stock()
                self.assertFalse(target.exists())
                lock.unlink()
                target.touch()
                lock.hardlink_to(target)
                self.assert_stock()
                lock.unlink()

    def test_legacy_regular_locks_still_work(self):
        base = launcher.cache_dir()
        for name in ("starting.lock", "active.lock"):
            lock = base / name
            lock.touch()
            lock.chmod(0o644)
        self.assertEqual(launcher.run(ARGS), 0)
        self.spawn.assert_called_once()
        self.assertEqual(self.returns, [])

    def test_missing_or_invalid_pid_is_not_an_abandoned_run(self):
        for index, pid in enumerate((False, 0, -1, 1 << 90, "0", [], 0.5, float("inf"), "missing")):
            with self.subTest(pid=pid):
                base = launcher.private_directory(self.tmp / f"cache-{index}")
                run = base / f"run-{index:08d}"
                run.mkdir(mode=0o700)
                info = dict(owner=launcher.OWNER, name=run.name)
                if pid != "missing":
                    info["pid"] = pid
                (run / ".owner").write_text(json.dumps(info))
                launcher.clean_abandoned(base)
                self.assertTrue(run.is_dir())

    def test_replaced_owner_marker_preserves_the_directory(self):
        base = launcher.cache_dir()
        run = base / "run-01234567"
        run.mkdir(mode=0o700)
        launcher.mark(run, None)
        read = launcher.read_record

        def replace(*args, **kwargs):
            result = read(*args, **kwargs)
            launcher.mark(run, 1)
            return result

        with patch.object(launcher, "read_record", replace):
            launcher.clean_abandoned(base)
        self.assertTrue(run.is_dir())

    def test_hardlinked_marker_is_not_an_abandoned_run(self):
        base = launcher.cache_dir()
        run = base / "run-abcd1234"
        run.mkdir(mode=0o700)
        launcher.mark(run, None)
        (self.tmp / "other").hardlink_to(run / ".owner")
        launcher.clean_abandoned(base)
        self.assertTrue(run.is_dir())

    def test_ambiguous_marker_is_preserved(self):
        base = launcher.cache_dir()
        run = base / "run-abcd1234"
        run.mkdir(mode=0o700)
        launcher.mark(run, None)
        marker = run / ".owner"
        marker.write_bytes(b'{"pid":1,' + marker.read_bytes()[1:])
        launcher.clean_abandoned(base)
        self.assertTrue(run.is_dir())

    def test_noexec_cache_falls_back_without_copying_the_host(self):
        with (
            patch.object(launcher.os, "statvfs", return_value=SimpleNamespace(f_flag=launcher.os.ST_NOEXEC)),
            patch.object(launcher.shutil, "copyfile", side_effect=AssertionError("useless copy")),
        ):
            self.assert_stock()

    def test_stock_launch_failure_never_replays_or_prints_arguments(self):
        self.metadata.unlink()
        for exc, code in ((FileNotFoundError, 127), (PermissionError, 126)):
            with self.subTest(error=exc.__name__), patch.object(sys, "stderr", io.StringIO()) as err:
                self.exec.reset_mock()
                self.exec.side_effect = exc("fixture private path")
                self.assertEqual(launcher.run(ARGS), code)
                self.exec.assert_called_once_with(self.original, [self.original, *ARGS])
                self.spawn.assert_not_called()
                self.assertIn("无法启动系统原版", err.getvalue())
                self.assertNotIn("fixture private path", err.getvalue())
                for value in ARGS:
                    self.assertNotIn(value, err.getvalue())

    def test_fallback_when_error_stream_is_closed(self):
        self.metadata.unlink()
        stream = io.StringIO()
        stream.close()
        with patch.object(sys, "stderr", stream):
            self.assert_stock()


if __name__ == "__main__":
    unittest.main()
