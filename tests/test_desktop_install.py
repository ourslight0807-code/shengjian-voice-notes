"""Unit tests for the Linux voice-button desktop launcher.

Uses a disposable HOME, a tiny local archive fixture and simulated processes.
No real application, microphone, user profile or network is involved.
Run: python3 -I -B tests/test_desktop_install.py
"""

from __future__ import annotations

import base64
from contextlib import contextmanager, ExitStack
import importlib.util
import json
import os
from pathlib import Path
import py_compile
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parents[1] / "desktop"


def load(name, path=None):
    spec = importlib.util.spec_from_file_location("voice_" + name, path or HERE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


launcher = load("launch")
menu = load("menu")

ENTRY = b"""[Desktop Entry]
Name=Test Codex
Type=Application
Exec=chatgpt %U
Icon=chatgpt
MimeType=x-scheme-handler/codex;
"""
ARGS = ["codex://threads/new?prompt=a%20b", "/a/\u4e2d\u6587 file", "--restore", "$(untrusted)"]


class FakeProcess:
    def __init__(self, status=0, done=None):
        self.pid = os.getpid()
        self._status = status
        self._done = done
        self.returncode = None

    def wait(self, timeout=None):
        if self._done is not None and not self._done.wait(8 if timeout is None else timeout):
            raise subprocess.TimeoutExpired("test-process", timeout)
        self.returncode = self._status
        return self.returncode

    def poll(self):
        if self._done is None or self._done.is_set():
            self.returncode = self._status
        return self.returncode


class Isolated(unittest.TestCase):
    def patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.patch(
            mock.patch.dict(
                os.environ,
                {
                    "HOME": str(self.tmp),
                    "XDG_CACHE_HOME": str(self.tmp / "cache"),
                    "XDG_DATA_HOME": str(self.tmp / "data"),
                },
                clear=True,
            )
        )
        self.patch(mock.patch.dict(sys.modules, {"launch": launcher}))
        self.package = self.tmp / "fake-package"
        (self.package / "resources").mkdir(parents=True)
        self.metadata = self.package / "resources" / "linux-package-metadata.json"
        self.metadata.write_text(json.dumps({"version": launcher.EDITION}))
        self.patch(mock.patch.object(launcher, "PACKAGE", self.package))
        self.original = str(self.tmp / "stock")
        self.patch(mock.patch.object(launcher, "ORIGINAL", self.original))
        self.exec = self.patch(
            mock.patch.object(os, "execv", side_effect=AssertionError("Unexpected exec"))
        )
        self.spawn = self.patch(
            mock.patch.object(
                launcher.subprocess, "Popen", side_effect=AssertionError("Unexpected spawn")
            )
        )
        self.stock_entry = self.tmp / "system.desktop"
        self.stock_entry.write_bytes(ENTRY)
        self.patch(mock.patch.object(menu, "STOCK", self.stock_entry))
        self.cache = self.tmp / "cache" / "voice-notes-desktop"

    def stub_materialize(self):
        def build(directory):
            self.assertEqual(self.cache, directory.parent)
            (directory / "app").write_bytes(b"fixture only")
            return directory / "app"

        return self.patch(mock.patch.object(launcher, "materialize", side_effect=build))

    def stub_stock(self):
        self.returns = []

        def fake(exe, argv):
            self.returns.append((exe, list(argv), list(self.cache.glob("run-????????"))))
            return 0

        self.exec.side_effect = fake


class MenuTest(Isolated):
    def setUp(self):
        super().setUp()
        self.patch(mock.patch.object(launcher, "check_package", return_value={}))
        self.bin, self.entry = menu.locations()
        self.assertTrue(self.entry.is_relative_to(self.tmp))

    def prepare_entry(self, case, *, prior=True):
        os.environ["XDG_DATA_HOME"] = str(self.tmp / case)
        self.bin, self.entry = menu.locations()
        self.assertTrue(self.bin.is_relative_to(self.tmp) and self.entry.is_relative_to(self.tmp))
        self.entry.parent.mkdir(parents=True)
        if prior:
            self.entry.write_bytes(ENTRY)
            self.entry.chmod(0o640)

    def snapshot(self):
        paths = [self.entry] + [self.bin / name for name in (menu.START, menu.RESTORE, menu.SAVED)]
        return {
            p.name: (menu.digest(p.read_bytes()), stat.S_IMODE(p.stat().st_mode))
            for p in paths
            if p.exists()
        }

    @contextmanager
    def before_mutation(self, target, inject, *, side="either"):
        """Run the fault once at the filesystem boundary, without sleeps."""
        triggered = False

        def intercept(name):
            call = getattr(os, name)

            def wrapped(*args, **kwargs):
                nonlocal triggered
                remove = side != "publish" and name != "link" and Path(args[0]) == target
                publish = side != "remove" and name != "unlink" and Path(args[1]) == target
                if not triggered and (remove or publish):
                    triggered = True
                    inject()
                return call(*args, **kwargs)

            return wrapped

        with ExitStack() as stack:
            for name in ("rename", "replace", "unlink", "link"):
                stack.enter_context(mock.patch.object(os, name, intercept(name)))
            yield
        self.assertTrue(triggered, f"operation never reached {target.name}")

    def test_install_reinstall_restore(self):
        menu.install()
        self.assertEqual(self.entry.stat().st_mode & 0o777, 0o644)
        self.assertEqual(stat.S_IMODE(self.bin.stat().st_mode), 0o700)
        for name in (menu.START, menu.RESTORE):
            s = self.bin / name
            self.assertEqual(stat.S_IMODE(s.stat().st_mode), 0o700)
            compile(s.read_bytes(), str(s), "exec")
        self.assertEqual(stat.S_IMODE((self.bin / menu.SAVED).stat().st_mode), 0o600)
        data = self.entry.read_text()
        self.assertIn(f"\nExec={self.bin / menu.START} %U\n", data)
        self.assertIn(f"\nTryExec={self.bin / menu.START}\n", data)
        self.assertIn("MimeType=x-scheme-handler/codex;", data)
        self.assertIn("[Desktop Action Stock]", data)
        self.assertIn("[Desktop Action RestoreVoice]", data)
        self.assertNotIn("sh -c", data)
        menu.install()
        self.assertEqual(self.entry.read_text(), data)
        menu.restore()
        menu.restore()
        self.assertFalse(self.entry.exists())
        self.assertFalse(self.bin.exists())
        self.assertEqual(self.stock_entry.read_bytes(), ENTRY)

    def test_noexec_reverts_before_publishing_icon_even_during_upgrade(self):
        access = os.access
        for update in (False, True):
            for name in (menu.START, menu.RESTORE):
                with self.subTest(update=update, script=name):
                    self.prepare_entry(f"blocked-{update}-{name}")
                    if update:
                        menu.install()
                    before = self.snapshot()
                    blocked = self.bin / name

                    def deny(path, mode, *args, **kwargs):
                        if Path(path) == blocked and mode & os.X_OK:
                            self.assertEqual(self.snapshot()[self.entry.name], before[self.entry.name])
                            return False
                        return access(path, mode, *args, **kwargs)

                    with (
                        mock.patch.object(os, "access", deny),
                        mock.patch.object(menu, "create_launcher", return_value=b"new launcher"),
                        self.assertRaisesRegex(RuntimeError, "执行"),
                    ):
                        menu.install()
                    self.assertEqual(self.snapshot(), before)
                    self.assertFalse((self.bin / menu.PENDING).exists())
                    menu.install()
                    menu.restore()
                    self.assertEqual(menu.read_file(self.entry), (ENTRY, 0o640))

    def test_host_template_changes_during_publication_roll_back(self):
        self.prepare_entry("template-replaced")
        menu.install()
        before = self.snapshot()
        write = menu.write

        def updating(path, data, mode):
            write(path, data, mode)
            if path == self.entry:
                self.stock_entry.write_bytes(ENTRY.replace(b"Test Codex", b"New Codex"))

        with (
            mock.patch.object(menu, "write", updating),
            mock.patch.object(menu, "create_launcher", return_value=b"new launcher"),
            self.assertRaisesRegex(RuntimeError, "正在变更"),
        ):
            menu.install()
        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.bin / menu.PENDING).exists())
        menu.restore()
        self.assertEqual(menu.read_file(self.entry), (ENTRY, 0o640))

    def test_truncated_pending_plan_preserved_with_recovery_message(self):
        menu.install()
        before = self.snapshot()
        pending = self.bin / menu.PENDING
        pending.mkdir(mode=0o700)
        plan = pending / "preparing"
        plan.write_bytes(b"{")
        for operation in (menu.install, menu.restore):
            with self.assertRaisesRegex(RuntimeError, "保留"):
                operation()
            self.assertEqual(plan.read_bytes(), b"{")
            self.assertEqual(self.snapshot(), before)

    def test_previous_stock_copy_and_permission_restored(self):
        self.entry.parent.mkdir(parents=True)
        self.entry.write_bytes(ENTRY)
        self.entry.chmod(0o640)
        menu.install()
        menu.install()
        menu.restore()
        self.assertEqual(self.entry.read_bytes(), ENTRY)
        self.assertEqual(stat.S_IMODE(self.entry.stat().st_mode), 0o640)

    def test_installed_restore_uses_the_verified_launcher(self):
        self.prepare_entry("generated")
        menu.install()
        base = launcher.cache_dir()
        (base / "active.lock").touch()
        old = base / "run-01234567"
        old.mkdir(mode=0o700)
        launcher.mark(old, None)
        self.stock_entry.unlink()
        undo = load("undo", self.bin / menu.RESTORE)
        undo.STOCK = self.stock_entry
        other = mock.Mock()
        with mock.patch.dict(sys.modules, {"launch": other}):
            undo.restore()
        other.reclaim_on_restore.assert_not_called()
        self.assertFalse(old.exists())
        self.assertFalse(self.bin.exists())
        self.assertEqual(self.entry.read_bytes(), ENTRY)
        self.assertEqual(stat.S_IMODE(self.entry.stat().st_mode), 0o640)

    def test_restore_action_cannot_cross_profiles(self):
        menu.install()
        before = self.snapshot()
        script = self.bin / menu.RESTORE
        undo = load("undo", script)
        second = self.tmp / "second"
        with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(second)}):
            with self.assertRaises(RuntimeError):
                undo.restore()
            self.assertFalse(second.exists())
            menu.install()
            folder, entry = menu.locations()
            content = entry.read_bytes()
            with self.assertRaises(RuntimeError):
                undo.restore()
            # Even moving the old action into the new location must not
            # grant it authority over the new profile.
            copy = folder / menu.RESTORE
            copy.write_bytes(script.read_bytes())
            with self.assertRaises(RuntimeError):
                load("copied", copy).restore()
            self.assertEqual(entry.read_bytes(), content)
            self.assertTrue((folder / menu.SAVED).exists())
        self.assertEqual(self.snapshot(), before)
        undo.restore()
        self.assertFalse(self.entry.exists())

    def test_orphaned_icon_requires_its_restore_record(self):
        menu.install()
        content = self.entry.read_bytes()
        moved = self.bin.rename(self.tmp / "relocated")
        with self.assertRaisesRegex(RuntimeError, "恢复记录"):
            menu.restore()
        self.assertEqual(self.entry.read_bytes(), content)
        moved.rename(self.bin)
        menu.restore()
        self.assertFalse(self.entry.exists())

    def test_shared_cache_preserves_empty_locks_across_reinstall(self):
        os.environ["XDG_CACHE_HOME"] = os.environ["XDG_DATA_HOME"]
        menu.install()
        locks = (self.bin / "active.lock", self.bin / "starting.lock")
        for lock in locks:
            lock.touch(mode=0o600)
        original = [p.stat().st_ino for p in locks]
        menu.restore()
        menu.install()
        menu.restore()
        self.assertEqual([p.stat().st_ino for p in locks], original)
        locks[0].write_bytes(b"private")
        with self.assertRaises(RuntimeError):
            menu.install()
        self.assertEqual(locks[0].read_bytes(), b"private")
        self.assertFalse(self.entry.exists())

    def test_unsupported_data_paths_refused_before_writing(self):
        for name in ("has space", "资料"):
            root = self.tmp / name
            with self.subTest(name=name), mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(root)}):
                with self.assertRaisesRegex(RuntimeError, "空格"):
                    menu.install()
                self.assertFalse(root.exists())

    def test_corrupt_record_blocks_install_and_both_restore_paths(self):
        for fault in ("one-bit", "mode", "missing", "owned", "invalid-base64"):
            for action in ("install", "restore", "installed-restore"):
                with self.subTest(fault=fault, action=action):
                    self.prepare_entry(f"{fault}-{action}")
                    menu.install()
                    record = self.bin / menu.SAVED
                    state = json.loads(record.read_bytes())
                    if fault == "one-bit":
                        # T -> U flips one bit but leaves both formats valid.
                        damaged = ENTRY.replace(b"Test Codex", b"Uest Codex")
                        state["prior"]["bytes"] = base64.b64encode(damaged).decode()
                    elif fault == "mode":
                        state["prior"]["mode"] ^= 0o004
                    elif fault == "missing":
                        state["prior"] = None
                    elif fault == "owned":
                        state["owned"][menu.START] = "0" * 64
                    else:
                        state["prior"]["bytes"] = "!"
                    record.write_text(json.dumps(state))
                    before = self.snapshot()
                    if action == "installed-restore":
                        undo = load("undo", self.bin / menu.RESTORE)
                        undo.STOCK = self.stock_entry
                        operation = undo.restore
                    else:
                        operation = getattr(menu, action)
                    with self.assertRaises((RuntimeError, ValueError)):
                        operation()
                    self.assertEqual(self.snapshot(), before)

    def legacy_record(self, case):
        """Reproduce the four fields persisted by the 1.6 installer."""
        self.stock_entry.write_bytes(ENTRY)
        self.prepare_entry(case)
        menu.install()
        record = self.bin / menu.SAVED
        state = json.loads(record.read_bytes())
        legacy = {key: state[key] for key in ("entryHash", "owned", "prior")}
        legacy["id"] = "voice-notes@voice-local/menu-1"
        record.write_text(json.dumps(legacy))
        return record

    def test_legacy_upgrade_validates_stock_then_survives_system_update(self):
        record = self.legacy_record("legacy-upgrade")
        menu.install()
        self.assertNotEqual(json.loads(record.read_bytes())["id"], "voice-notes@voice-local/menu-1")
        self.stock_entry.write_bytes(ENTRY.replace(b"Test Codex", b"Updated"))
        menu.restore()
        self.assertEqual(self.entry.read_bytes(), ENTRY)
        self.assertEqual(stat.S_IMODE(self.entry.stat().st_mode), 0o640)
        self.assertFalse(self.bin.exists())

    def test_legacy_prior_must_be_verifiable(self):
        for fault in ("backup", "unreadable", "stock"):
            with self.subTest(fault=fault):
                record = self.legacy_record(f"legacy-{fault}")
                changed = ENTRY.replace(b"Test Codex", b"Updated")
                if fault != "stock":
                    state = json.loads(record.read_bytes())
                    if fault == "backup":
                        state["prior"]["bytes"] = base64.b64encode(changed).decode()
                    else:
                        state["prior"]["mode"] = 0
                    record.write_text(json.dumps(state))
                else:
                    self.stock_entry.write_bytes(changed)
                before = self.snapshot()
                for operation in (menu.install, menu.restore):
                    with self.assertRaises(RuntimeError):
                        operation()
                    self.assertEqual(self.snapshot(), before)

    def test_legacy_cleanup_resumes_only_for_exact_restored_copy(self):
        self.legacy_record("legacy-cleanup")
        self.entry.write_bytes(ENTRY)
        self.entry.chmod(0o600)
        before = self.snapshot()
        with self.assertRaises(RuntimeError):
            menu.restore()
        self.assertEqual(self.snapshot(), before)
        self.entry.chmod(0o640)
        menu.restore()
        self.assertFalse(self.bin.exists())
        self.assertEqual(self.entry.read_bytes(), ENTRY)
        self.assertEqual(stat.S_IMODE(self.entry.stat().st_mode), 0o640)

    def test_stock_upgrade_keeps_valid_older_personal_copy(self):
        self.prepare_entry("upgrade")
        menu.install()
        self.stock_entry.write_bytes(ENTRY.replace(b"Test Codex", b"New Version"))
        menu.install()
        self.assertIn(b"Name=New Version", self.entry.read_bytes())
        menu.restore()
        self.assertEqual(self.entry.read_bytes(), ENTRY)
        self.assertEqual(stat.S_IMODE(self.entry.stat().st_mode), 0o640)

    def test_restore_preflights_scripts_before_changing_entry(self):
        self.prepare_entry("linked")
        menu.install()
        backup = self.tmp / "backup"
        backup.hardlink_to(self.bin / menu.START)
        before = self.snapshot()
        with self.assertRaises(RuntimeError):
            menu.restore()
        self.assertEqual(self.snapshot(), before)
        backup.unlink()
        menu.restore()
        self.assertEqual(self.entry.read_bytes(), ENTRY)
        self.assertFalse(self.bin.exists())

    def test_cleanup_failure_keeps_record_and_restore_is_retryable(self):
        def fail():
            raise PermissionError("fixture: temporarily locked")

        for prior in (False, True):
            for name in (menu.START, menu.RESTORE, menu.SAVED):
                with self.subTest(prior=prior, name=name):
                    self.prepare_entry(f"cleanup-{prior}-{name}", prior=prior)
                    menu.install()
                    with (
                        self.before_mutation(self.bin / name, fail, side="remove"),
                        self.assertRaises(OSError),
                    ):
                        menu.restore()
                    self.assertTrue((self.bin / menu.SAVED).is_file())
                    menu.restore()
                    self.assertFalse(self.bin.exists())
                    if prior:
                        self.assertEqual(self.entry.read_bytes(), ENTRY)
                        self.assertEqual(stat.S_IMODE(self.entry.stat().st_mode), 0o640)
                    else:
                        self.assertFalse(self.entry.exists())

    def test_keyboard_interrupt_after_script_write_allows_retry(self):
        for update in (False, True):
            with self.subTest(update=update):
                self.prepare_entry(f"interrupt-{update}")
                if update:
                    menu.install()
                write = menu.write
                interrupted = False

                def stop(path, data, mode):
                    nonlocal interrupted
                    write(path, data, mode)
                    if path == self.bin / menu.START and not interrupted:
                        interrupted = True
                        raise KeyboardInterrupt

                with (
                    mock.patch.object(menu, "write", stop),
                    mock.patch.object(menu, "create_launcher", return_value=b"updated"),
                    self.assertRaises(KeyboardInterrupt),
                ):
                    menu.install()
                self.assertTrue(interrupted)
                menu.install()
                menu.restore()
                self.assertEqual(self.entry.read_bytes(), ENTRY)
                self.assertEqual(stat.S_IMODE(self.entry.stat().st_mode), 0o640)
                self.assertFalse(self.bin.exists())

    def interrupt_committed_cleanup(self, operation):
        pending = self.bin / ".pending"

        def fail():
            raise PermissionError("fixture: interrupted final cleanup")

        with (
            self.before_mutation(pending / menu.SAVED, fail, side="remove"),
            self.assertRaises(OSError),
        ):
            operation()
        self.assertTrue((pending / "done").is_file())
        return pending

    def test_retries_cleanup_after_restore_commit(self):
        self.prepare_entry("committed")
        menu.install()
        self.interrupt_committed_cleanup(menu.restore)
        self.assertEqual(self.entry.read_bytes(), ENTRY)
        menu.restore()
        self.assertFalse(self.bin.exists())
        self.assertEqual(self.entry.read_bytes(), ENTRY)
        self.assertEqual(stat.S_IMODE(self.entry.stat().st_mode), 0o640)

    def test_damaged_commit_preserves_last_valid_record_until_repaired(self):
        self.prepare_entry("damaged-commit")
        menu.install()
        record = self.bin / menu.SAVED
        previous = record.read_bytes()
        with mock.patch.object(menu, "create_launcher", return_value=b"# fixture update"):
            pending = self.interrupt_committed_cleanup(menu.install)
        committed = record.read_bytes()
        self.assertNotEqual(previous, committed)
        record.write_bytes(b"{")
        for operation in (menu.restore, menu.install):
            with self.assertRaises((RuntimeError, ValueError)):
                operation()
            self.assertEqual(record.read_bytes(), b"{")
            self.assertEqual((pending / menu.SAVED).read_bytes(), previous)
        record.write_bytes(committed)
        menu.restore()
        self.assertEqual(self.entry.read_bytes(), ENTRY)
        self.assertEqual(stat.S_IMODE(self.entry.stat().st_mode), 0o640)
        self.assertFalse(self.bin.exists())

    def test_edit_during_cleanup_keeps_last_valid_record(self):
        for operation in (menu.install, menu.restore):
            with self.subTest(operation=operation.__name__):
                self.prepare_entry(f"cleanup-{operation.__name__}")
                menu.install()
                pending = self.bin / menu.PENDING
                record = self.bin / menu.SAVED
                previous = record.read_bytes()
                active = self.entry if operation is menu.restore else record
                committed = None

                def damage():
                    nonlocal committed
                    committed = active.read_bytes()
                    active.write_bytes(b"{")

                with (
                    self.before_mutation(pending / menu.START, damage, side="remove"),
                    mock.patch.object(menu, "create_launcher", return_value=b"new launcher"),
                    self.assertRaisesRegex(RuntimeError, "保留"),
                ):
                    operation()
                self.assertEqual(active.read_bytes(), b"{")
                self.assertTrue((pending / "done").is_file())
                self.assertEqual((pending / menu.SAVED).read_bytes(), previous)
                active.write_bytes(committed)
                menu.recover_pending(self.bin, self.entry)
                self.assertFalse(pending.exists())
                menu.restore()
                self.assertEqual(menu.read_file(self.entry), (ENTRY, 0o640))

    def test_damaged_pending_journal_preserves_both_script_versions(self):
        self.prepare_entry("journal")
        menu.install()
        old = (self.bin / menu.START).read_bytes()
        pending = self.bin / ".pending"
        undo = pending / "undo"
        write = menu.write
        original = None

        def interrupt(path, data, mode):
            nonlocal original
            write(path, data, mode)
            if path == self.bin / menu.START:
                original = undo.read_bytes()
                state = json.loads(original)
                state["files"][menu.START][1] = "0" * 64
                undo.write_text(json.dumps(state))
                raise OSError("fixture: update interrupted")

        with (
            mock.patch.object(menu, "write", interrupt),
            mock.patch.object(menu, "create_launcher", return_value=b"replacement"),
            self.assertRaises((RuntimeError, OSError)),
        ):
            menu.install()
        self.assertIsNotNone(original)
        before = self.snapshot()
        for operation in (menu.install, menu.restore):
            with self.assertRaises(RuntimeError):
                operation()
            self.assertEqual(self.snapshot(), before)
            self.assertEqual((pending / menu.START).read_bytes(), old)
            self.assertEqual((self.bin / menu.START).read_bytes(), b"replacement")
        undo.write_bytes(original)
        menu.restore()
        self.assertEqual(self.entry.read_bytes(), ENTRY)
        self.assertFalse(self.bin.exists())

    def test_missing_original_keeps_undo_until_the_backup_returns(self):
        for operation in (menu.install, menu.restore):
            for name in (menu.START, menu.RESTORE, menu.SAVED, self.entry.name):
                with self.subTest(operation=operation.__name__, missing=name):
                    self.stock_entry.write_bytes(ENTRY)
                    self.prepare_entry(f"lost-{operation.__name__}-{name}")
                    menu.install()
                    before = self.snapshot()
                    pending = self.bin / menu.PENDING
                    backup = pending / name
                    rescued = self.bin.parent / "rescued"
                    self.stock_entry.write_bytes(ENTRY.replace(b"Test Codex", b"New Codex"))

                    def interrupt():
                        backup.rename(rescued)
                        raise OSError("fixture: interrupted before commit")

                    with (
                        self.before_mutation(pending / "done", interrupt, side="publish"),
                        mock.patch.object(menu, "create_launcher", return_value=b"new launcher"),
                        self.assertRaises((OSError, RuntimeError)),
                    ):
                        operation()
                    self.assertTrue((pending / "undo").is_file())
                    with self.assertRaisesRegex(RuntimeError, "保留"):
                        menu.recover_pending(self.bin, self.entry)
                    rescued.rename(backup)
                    menu.recover_pending(self.bin, self.entry)
                    self.assertEqual(self.snapshot(), before)
                    self.assertFalse(pending.exists())

    def test_external_save_just_before_entry_change_survives(self):
        # Race both displacement of an existing file and publication of its
        # replacement. An editor may save into the gap between those steps.
        replace = os.replace
        cases = (
            (False, menu.install, "publish"),
            (False, menu.restore, "remove"),
            (True, menu.install, "either"),
            (True, menu.restore, "either"),
            (True, menu.install, "publish"),
            (True, menu.restore, "publish"),
        )
        for prior, operation, side in cases:
            with self.subTest(prior=prior, operation=operation.__name__, side=side):
                self.prepare_entry(f"edit-{prior}-{operation.__name__}-{side}", prior=prior)
                if operation is menu.restore:
                    menu.install()
                editor = self.entry.with_suffix(".new")
                editor.write_bytes(b"personal edit")

                def save():
                    replace(editor, self.entry)

                with (
                    self.before_mutation(self.entry, save, side=side),
                    self.assertRaises((RuntimeError, OSError)),
                ):
                    operation()
                self.assertFalse(editor.exists())
                self.assertEqual(self.entry.read_bytes(), b"personal edit")
                if operation is menu.restore:
                    self.assertTrue((self.bin / menu.SAVED).is_file())

    def test_restore_cleans_stale_ui_but_keeps_unrelated_files(self):
        menu.install()
        base = launcher.cache_dir()
        (base / "active.lock").touch()
        old = base / "run-01234567"
        old.mkdir(mode=0o700)
        launcher.mark(old, None)
        other = base / "run-abcdef01"
        other.mkdir(mode=0o700)
        menu.restore()
        self.assertFalse(old.exists())
        self.assertTrue(other.exists())

    def test_restore_leaves_the_active_window_alone(self):
        menu.install()
        with launcher.runtime() as current:
            menu.restore()
            self.assertTrue(current.is_dir())
        self.assertFalse(current.exists())

    def test_failure_updating_cache_marker_preserves_prior_owner(self):
        with launcher.runtime() as current:
            tag = current / ".owner"
            old = tag.read_bytes()
            with mock.patch.object(os, "replace", side_effect=OSError), self.assertRaises(OSError):
                launcher.mark(current, os.getpid())
            self.assertEqual(tag.read_bytes(), old)

    def test_existing_custom_entry_untouched(self):
        self.entry.parent.mkdir(parents=True)
        self.entry.write_bytes(b"personalized")
        with self.assertRaises(RuntimeError):
            menu.install()
        self.assertEqual(self.entry.read_bytes(), b"personalized")

    def test_edited_entry_not_overwritten(self):
        menu.install()
        self.entry.write_bytes(b"edited")
        for operation in (menu.install, menu.restore):
            with self.assertRaises(RuntimeError):
                operation()
            self.assertEqual(self.entry.read_bytes(), b"edited")

    def test_modified_asset_survives_restore(self):
        menu.install()
        edited = self.bin / menu.START
        edited.write_bytes(b"edited")
        marker = self.bin / "owned-by-user"
        marker.write_text("user")
        with self.assertRaises(RuntimeError):
            menu.install()
        menu.restore()
        self.assertEqual(edited.read_bytes(), b"edited")
        self.assertEqual(marker.read_text(), "user")
        self.assertFalse(self.entry.exists())

    def test_symlink_to_other_entry_rejected(self):
        self.entry.parent.mkdir(parents=True)
        self.entry.symlink_to(self.stock_entry)
        with self.assertRaises(RuntimeError):
            menu.install()
        self.assertTrue(self.entry.is_symlink())
        self.assertEqual(self.stock_entry.read_bytes(), ENTRY)

    def test_symlinked_applications_does_not_redirect_install(self):
        target = self.tmp / "other-applications"
        target.mkdir()
        self.entry.parent.parent.mkdir(parents=True, exist_ok=True)
        self.entry.parent.symlink_to(target, target_is_directory=True)
        with self.assertRaises((RuntimeError, OSError)):
            menu.install()
        self.assertEqual(list(target.iterdir()), [])
        self.assertFalse(self.bin.exists())

    def test_personal_attributes_on_the_icon_are_not_lost(self):
        for managed in (False, True):
            for attr in ("user.custom", "system.posix_acl_access"):
                with self.subTest(managed=managed, attr=attr):
                    self.prepare_entry(f"metadata-{managed}-{attr}")
                    if managed:
                        menu.install()
                    before = self.snapshot()
                    icon = self.entry.stat()

                    def attributes(fd):
                        return [attr] if os.path.samestat(icon, os.fstat(fd)) else []

                    with mock.patch.object(os, "listxattr", attributes):
                        for action in ((menu.install, menu.restore) if managed else (menu.install,)):
                            with self.assertRaisesRegex(RuntimeError, "保留"):
                                action()
                            self.assertEqual(self.snapshot(), before)
                            self.assertTrue(os.path.samestat(icon, self.entry.stat()))

    def test_managed_attributes_survive_update_and_both_restore_entries(self):
        for name in (menu.START, menu.RESTORE, menu.SAVED):
            for attr in ("user.custom", "system.posix_acl_access"):
                with self.subTest(name=name, attr=attr):
                    self.prepare_entry(f"metadata-{name}-{attr}")
                    menu.install()
                    undo = load("undo", self.bin / menu.RESTORE)
                    undo.STOCK = self.stock_entry
                    before = self.snapshot()
                    original = (self.bin / name).stat()

                    def attributes(fd):
                        return [attr] if os.path.samestat(original, os.fstat(fd)) else []

                    with mock.patch.object(os, "listxattr", attributes):
                        for action in (menu.install, menu.restore, undo.restore):
                            with self.assertRaisesRegex(RuntimeError, "保留"):
                                action()
                            self.assertEqual(self.snapshot(), before)
                            self.assertTrue(os.path.samestat(original, (self.bin / name).stat()))
                            self.assertFalse((self.bin / menu.PENDING).exists())
                    menu.restore()
                    self.assertEqual(menu.read_file(self.entry), (ENTRY, 0o640))

    def test_inherited_staging_acl_rolls_back_before_publication(self):
        for name in (menu.START, menu.RESTORE, menu.SAVED, self.entry.name):
            with self.subTest(name=name):
                self.prepare_entry(f"staged-{name}")
                menu.install()
                before = self.snapshot()
                draft = self.bin / menu.PENDING / ("new-" + name)

                def attributes(fd):
                    if draft.exists() and os.path.samestat(draft.stat(), os.fstat(fd)):
                        return ["system.posix_acl_access"]
                    return ["security.selinux"]

                with (
                    mock.patch.object(os, "listxattr", attributes),
                    mock.patch.object(menu, "create_launcher", return_value=b"new launcher"),
                    self.assertRaisesRegex(RuntimeError, "保留"),
                ):
                    menu.install()
                self.assertEqual(self.snapshot(), before)
                self.assertFalse((self.bin / menu.PENDING).exists())

    def test_recovery_keeps_user_metadata_on_unpublished_files(self):
        for prefix in ("new-", "discard-"):
            for name in (menu.START, menu.RESTORE, menu.SAVED, self.entry.name):
                with self.subTest(prefix=prefix, name=name):
                    self.prepare_entry(prefix + name, prior=False)
                    pending = self.bin / menu.PENDING
                    pending.mkdir(mode=0o700, parents=True)
                    draft = pending / (prefix + name)
                    content = (b"fixture", 0o600)
                    menu.stage(draft, *content)
                    files = {menu.SAVED: [None, None], name: [None, menu.signature(content)]}
                    plan = dict(id=menu.ID, files=files, hash=menu.checksum(files))
                    menu.stage(pending / "undo", json.dumps(plan).encode(), 0o600)
                    original = draft.stat()

                    def attributes(fd):
                        self.assertTrue(os.path.samestat(original, os.fstat(fd)))
                        return ["user.custom"]

                    with mock.patch.object(os, "listxattr", attributes), self.assertRaisesRegex(
                        RuntimeError, "保留"
                    ):
                        menu.recover_pending(self.bin, self.entry)
                    self.assertTrue((pending / "undo").is_file())
                    self.assertTrue(os.path.samestat(original, draft.stat()))
                    menu.recover_pending(self.bin, self.entry)
                    self.assertFalse(pending.exists())

    def test_private_folder_required(self):
        self.bin.mkdir(parents=True)
        self.bin.chmod(0o755)
        with self.assertRaises(RuntimeError):
            menu.install()
        self.assertFalse(self.entry.exists())

    def test_failed_update_rolls_back(self):
        menu.install()
        paths = [self.bin / n for n in (menu.START, menu.RESTORE, menu.SAVED)] + [self.entry]
        old = {p: p.read_bytes() for p in paths}
        write = menu.write

        def fail(path, data, mode):
            if path == self.entry:
                raise OSError("fixture: output unavailable")
            write(path, data, mode)

        with (
            mock.patch.object(menu, "write", side_effect=fail),
            mock.patch.object(menu, "create_launcher", return_value=b"changed"),
            self.assertRaises(OSError),
        ):
            menu.install()
        self.assertEqual({p: p.read_bytes() for p in paths}, old)

    def test_concurrent_install_cannot_rollback_another_commit(self):
        write = menu.write
        paused, proceed = threading.Event(), threading.Event()
        errors = []

        def staged(path, data, mode):
            if threading.current_thread() is first and path.name == menu.START:
                paused.set()
                if not proceed.wait(5):
                    raise AssertionError("stalled install")
            write(path, data, mode)

        def install():
            try:
                menu.install()
            except BaseException as exc:
                errors.append(exc)

        first = threading.Thread(target=install)
        second = threading.Thread(target=install)
        # Stop the first install after it reads the previous state. A second
        # successful install must not subsequently lose all its own assets.
        with (
            mock.patch.object(menu, "write", side_effect=staged),
            mock.patch.object(menu, "create_launcher", return_value=b"fixture"),
        ):
            first.start()
            try:
                self.assertTrue(paused.wait(3))
                second.start()
                second.join(0.15)
            finally:
                proceed.set()
                first.join(5)
                if second.ident is not None:
                    second.join(5)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertTrue(self.entry.is_file())
        for name in (menu.START, menu.RESTORE, menu.SAVED):
            self.assertTrue((self.bin / name).is_file(), name)
        self.assertEqual(errors, [])
        menu.restore()
        self.assertFalse(self.entry.exists())

    def test_unknown_system_entry_not_overridden(self):
        self.stock_entry.write_bytes(ENTRY.replace(b"chatgpt %U", b"chatgpt-new %F"))
        with self.assertRaises(RuntimeError):
            menu.install()
        self.assertFalse(self.entry.exists())

    def test_requires_a_unique_active_exec_in_the_main_section(self):
        replacements = (
            b"#Exec=chatgpt %U\nExec=chatgpt --new %U",
            b"TryExec=chatgpt %U\nExec=other",
            b"Exec=other\n[Other]\nExec=chatgpt %U",
            b"Exec=chatgpt %U\nExec=other",
            b"Exec=other\n[Desktop Entry]\nExec=chatgpt %U",
        )
        for index, replacement in enumerate(replacements):
            with self.subTest(replacement=replacement):
                self.prepare_entry(f"bad-exec-{index}", prior=False)
                self.stock_entry.write_bytes(ENTRY.replace(b"Exec=chatgpt %U", replacement))
                with self.assertRaises(RuntimeError):
                    menu.install()
                self.assertFalse(self.entry.exists())
                self.assertFalse(self.bin.exists())

    def test_comment_and_active_main_command_are_distinct(self):
        comment = b"#Exec=chatgpt %U\n"
        self.stock_entry.write_bytes(comment + ENTRY)
        menu.install()
        rendered = self.entry.read_bytes()
        self.assertTrue(rendered.startswith(comment + b"[Desktop Entry]\n"))
        self.assertIn(f"\nExec={self.bin / menu.START} %U\n".encode(), rendered)


class MenuBytecode(unittest.TestCase):
    def test_cli_ignores_stale_timestamp_cache_in_source_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            stock = root / "stock.desktop"
            stock.write_bytes(ENTRY)
            script = root / "menu.py"
            source = (HERE / "menu.py").read_text()
            self.assertEqual(source.count(str(menu.STOCK)), 1)
            script.write_text(source.replace(str(menu.STOCK), str(stock)))
            launch = root / menu.START
            code = (
                f"EDITION = {menu.EDITION!r}\nEMBEDDED = None\n"
                "def check_package(): return {}\ndef unchanged(records): return True\n"
                "def read_sources(): return 'old'\n"
            )
            launch.write_text(code)
            os.utime(launch, (1700000000, 1700000000))
            with mock.patch.object(sys, "pycache_prefix", None):
                py_compile.compile(str(launch), doraise=True,
                                   invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
            launch.write_text(code.replace("'old'", "'new'"))
            os.utime(launch, (1700000000, 1700000000))
            env = dict(HOME=str(root), XDG_DATA_HOME=str(root), XDG_CACHE_HOME=str(root / "cache"))
            subprocess.run([sys.executable, "-IB", script, "install"], env=env, cwd=root,
                           check=True, capture_output=True, timeout=8)
            self.assertIn("EMBEDDED = 'new'", (root / menu.NAME / menu.START).read_text())


class RuntimeTest(Isolated):
    def setUp(self):
        super().setUp()
        self.stub_stock()

    def assert_fallback(self, args):
        self.assertEqual(self.returns, [(self.original, [self.original, *args], [])])

    def test_new_version_falls_back_preserving_argv(self):
        self.metadata.write_text('{"version":"future"}')
        launcher.run(ARGS)
        self.assert_fallback(ARGS)
        self.spawn.assert_not_called()

    def test_bad_metadata_falls_back(self):
        for value in ("{", "null", "[]", "1"):
            with self.subTest(value=value):
                self.returns.clear()
                self.metadata.write_text(value)
                launcher.run(ARGS)
                self.assert_fallback(ARGS)

    def test_system_asset_missing_falls_back(self):
        launcher.run(ARGS)
        self.assert_fallback(ARGS)

    def test_copy_failure_falls_back_and_removes_staging(self):
        def fail(folder):
            (folder / "partial").write_bytes(b"junk")
            raise OSError("fixture: out of space")

        with mock.patch.object(launcher, "materialize", side_effect=fail):
            launcher.run(ARGS)
        self.assert_fallback(ARGS)

    def test_exec_failure_falls_back(self):
        self.stub_materialize()
        self.spawn.side_effect = OSError("fixture: noexec")
        launcher.run(ARGS)
        self.assert_fallback(ARGS)

    def test_early_exit_cleans_before_stock(self):
        self.stub_materialize()
        self.spawn.side_effect = lambda argv, **kw: FakeProcess(1)
        launcher.run([])
        self.assert_fallback([])

    def test_no_replay_after_nonzero_with_links(self):
        self.stub_materialize()
        self.spawn.side_effect = lambda argv, **kw: FakeProcess(1)
        self.assertEqual(launcher.run(ARGS), 1)
        self.assertEqual(self.returns, [])
        self.assertEqual(list(self.cache.glob("run-????????")), [])

    def test_success_forwards_each_argument_once(self):
        self.stub_materialize()
        self.spawn.side_effect = lambda argv, **kw: FakeProcess()
        self.assertEqual(launcher.run(ARGS), 0)
        self.spawn.assert_called_once()
        args = self.spawn.call_args.args[0]
        self.assertEqual(args[1:], ARGS)
        self.assertEqual(Path(args[0]).parent.parent, self.cache)
        self.assertFalse(Path(args[0]).exists())
        self.assertEqual(self.returns, [])

    def test_only_marked_abandoned_directories_removed(self):
        self.cache.mkdir(parents=True, mode=0o700)
        fresh = self.cache / "run-aaaaaaaa"
        live = self.cache / "run-bbbbbbbb"
        wrong = self.cache / "run-cccccccc"
        unknown = self.cache / "run-dddddddd"
        link = self.cache / "run-eeeeeeee"
        victim = self.tmp / "not-the-application"
        for path in [fresh, live, wrong, unknown, victim]:
            path.mkdir(mode=0o700)
        protected = victim / "precious.webm"
        protected.write_bytes(b"keep")
        link.symlink_to(victim, target_is_directory=True)
        (fresh / "jump").symlink_to(victim, target_is_directory=True)
        launcher.mark(fresh, None)
        launcher.mark(live, os.getpid())
        (wrong / ".owner").write_text('{"owner":"other"}')
        launcher.clean_abandoned(self.cache)
        self.assertFalse(fresh.exists())
        for path in (live, wrong, unknown, link, victim):
            self.assertTrue(path.exists())
        self.assertEqual(protected.read_bytes(), b"keep")

    def test_untrusted_cache_falls_back(self):
        self.cache.mkdir(parents=True)
        self.cache.chmod(0o755)
        launcher.run(ARGS)
        self.assert_fallback(ARGS)
        self.spawn.assert_not_called()

    def test_second_launch_does_not_race_first_build(self):
        entered, release, opened, done = (threading.Event() for _ in range(4))
        order = []
        errors = []

        def builder(path):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Stalled fixture")
            return path / "mock-app"

        def launch(argv, **kwargs):
            order.append("custom")
            opened.set()
            return FakeProcess(done=done)

        def fallback(exe, argv):
            order.append("stock")
            return 0

        def run(args):
            try:
                launcher.run(args)
            except BaseException as exc:
                errors.append(exc)

        self.spawn.side_effect = launch
        self.exec.side_effect = fallback
        with mock.patch.object(launcher, "materialize", side_effect=builder):
            first = threading.Thread(target=run, args=([],))
            second = threading.Thread(target=run, args=(ARGS,))
            first.start()
            try:
                self.assertTrue(entered.wait(2))
                second.start()
                second.join(0.15)
                release.set()
                self.assertTrue(opened.wait(3))
                second.join(4)
            finally:
                release.set()
                done.set()
                first.join(5)
                if second.ident is not None:
                    second.join(5)
            self.assertFalse(first.is_alive() or second.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(order, ["custom", "stock"])


class ComposerBridgeTest(unittest.TestCase):
    def test_resolved_local_follow_up_uses_current_composer(self):
        # Exercise the injected expression with the pinned composer's bindings.
        # qX (ly) defaults to local even when the manager is still resolving.
        fixture = """
        const assert = require('node:assert/strict');
        function render({
            kind='thread', ld='thread-A', ly='local', sn='local', sA='local',
            manager='local', host='local', sm=false, lv=false, oO=false, i3=false,
            aD=false, a_=false, oq=false, sy=true
        }={}) {
            const ad={kind}, aW=kind==='home', aK=aW, az=false, t_={fI:'local'};
            const C={sb:'manager',Qk:'host'}, d={L7:x=>x}, l={
                WT:(key,id)=>{ assert.equal(id,ld); return {manager,host}[key]; }
            };
            const rI={}, ow={}, og={}, lA={key:'route'}, fd=JSON.stringify([ld]),
                dV=()=>{}, nC=()=>{}, d3=()=>{}, dj={current:1};
            const rK={formatMessage:msg=>{
                assert.equal(msg.id,'composer.submitButtonTooltip.stop');
                assert.equal(msg.defaultMessage,'Stop');
                return '停止';
            }};
            let opts;
            const $voiceNotes=value=>{ opts=value; };
        """ + launcher.BRIDGE + """
            assert.equal(opts.editor,rI);
            assert.equal(opts.add,dV);
            assert.equal(opts.append,nC);
            assert.equal(opts.submit,undefined);
            return opts;
        }
        function mount(opts, placement, value) {
            const root={dataset:{composerPlacement:placement}};
            opts.editor.view={dom:{closest:selector=>{
                assert.equal(selector,'[data-codex-composer-root]');
                return root;
            }}};
            opts.scope.value=value;
            return composerRoot(opts)===root;
        }
        const home=render({kind:'home',ld:null,manager:null,host:null});
        assert.equal(home.inHome,true);
        assert.equal(home.inThread,false);
        assert.equal(mount(home,'home',{kind:'new',entrypoint:'home'}),true);
        const thread=render();
        assert.equal(thread.inThread,true);
        assert.equal(thread.conversationId,'thread-A');
        assert.equal(thread.stopLabel(),'停止');
        const main={kind:'local',placement:'main',conversationId:'thread-A',
                    routeConversationId:'thread-A'};
        assert.equal(mount(thread,'thread',main),true);
        assert.equal(mount(thread,'thread',{...main,placement:'side'}),false);
        assert.equal(mount(render({ld:'thread-B'}),'thread',main),false);
        assert.equal(mount(render({manager:null}),'thread',main),false);
        assert.equal(render({host:null}).inThread,true);
        assert.equal(render({sy:false}).unavailable,true);
        assert.notEqual(render({ld:'thread-B'}).target,thread.target);
        for (const changed of [
            {kind:'other'}, {ld:null}, {manager:null}, {manager:'ssh'},
            {host:'ssh'}, {ly:'ssh'}, {sA:'cloud'}, {sn:null},
            {sm:true}, {lv:true}, {oO:true}, {i3:true}, {aD:true}, {a_:true}, {oq:true}
        ]) assert.equal(render(changed).inThread,false,JSON.stringify(changed));
        """
        result = subprocess.run(
            ["node", "-"], input=launcher.read_sources()["voice.js"] + "\n" + fixture,
            text=True, capture_output=True, timeout=10
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class ArchiveTest(Isolated):
    def test_synthetic_archive_preserves_deduplicated_files(self):
        base = (launcher.TARGET + launcher.MOUNT).encode()
        a, b = b"prefix", b"after"

        def record(payload, pos):
            return dict(size=len(payload), offset=str(pos), integrity=launcher.integrity(payload))

        member = launcher.MODULE.split("/")[-1]
        head = {
            "files": {
                "webview": {
                    "files": {
                        "assets": {
                            "files": {
                                "first": record(a, 0),
                                "async": {"files": {member: record(base, len(a))}},
                                "after": record(b, len(a) + len(base)),
                                "shared": record(b, len(a) + len(base)),
                            }
                        }
                    }
                }
            }
        }
        header = json.dumps(head).encode()
        padded = (len(header) + 3) // 4 * 4
        original = (
            struct.pack("<4I", 4, padded + 8, padded + 4, len(header))
            + header.ljust(padded, b"\0")
            + a
            + base
            + b
        )
        path = self.tmp / "fixture.asar"
        dest = self.tmp / "result.asar"
        path.write_bytes(original)
        assets = launcher.read_sources()
        launcher.write_view(path, dest, assets)
        result = dest.read_bytes()
        _, size, _, n = struct.unpack("<4I", result[:16])
        index = dict(launcher.archive_entries(json.loads(result[16 : 16 + n])))

        def contents(name):
            info = index[name]
            offset = 8 + size + int(info["offset"])
            data = result[offset : offset + info["size"]]
            self.assertEqual(info["integrity"], launcher.integrity(data))
            return data

        self.assertEqual(contents("webview/assets/first"), a)
        self.assertEqual(contents("webview/assets/shared"), b)
        self.assertEqual(contents("webview/assets/after"), b)
        self.assertIn(b"$voiceNotes", contents(launcher.MODULE))
        self.assertIn(
            f"addModule('/assets/{launcher.PROCESSOR}')".encode(), contents(launcher.MODULE)
        )
        self.assertEqual(
            contents("webview/assets/" + launcher.PROCESSOR), assets["audio-processor.js"].encode()
        )
        self.assertEqual(path.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
