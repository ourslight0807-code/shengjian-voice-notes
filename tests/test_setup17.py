"""Installer preflight in a temporary HOME, without registering or starting a plugin."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import py_compile
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(PROJECT), str(PROJECT / "plugins/voice-notes")]
import install  # noqa: E402
import speech  # noqa: E402
import storage  # noqa: E402
from maintenance import desktop_check, links  # noqa: E402

WEBM = b"\x1aE\xdf\xa3"


class PreflightTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / "Documents" / "Codex" / "语音提示"
        self.files = {
            "plugins/voice-notes/plugin.json": b'{"name":"voice-notes","version":"1.2.0"}',
            ".agents/plugins/marketplace.json": (
                PROJECT / ".agents/plugins/marketplace.json"
            ).read_bytes(),
        }
        for guard in (
            patch.dict(os.environ, HOME=str(self.home), CODEX_HOME=str(self.home / ".codex")),
            patch.object(storage, "ROOT", self.root),
            patch.object(speech, "segments", return_value=[]),
            patch.object(sys, "path", sys.path.copy()),
            patch.object(sys, "pycache_prefix", sys.pycache_prefix),
            patch.object(install.bundle, "sources", return_value=self.files),
        ):
            guard.start()
            self.addCleanup(guard.stop)

    def test_entry_ignores_stale_local_bytecode(self):
        entry = self.home / "install.py"
        shutil.copyfile(PROJECT / "install.py", entry)
        package = self.home / "maintenance"
        package.mkdir()
        source = package / "__init__.py"
        old = 'raise AssertionError("stale fixture")\n'
        source.write_text(old)
        stamp = 1700000000
        os.utime(source, (stamp, stamp))
        with patch.object(sys, "pycache_prefix", None):
            py_compile.compile(
                str(source), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP
            )
        source.write_text("bundle = doctor = None".ljust(len(old)))
        os.utime(source, (stamp, stamp))
        (package / "catalog.py").write_text("cli_path = _absolute_path = None\n")
        info = subprocess.run(
            [sys.executable, "-IB", entry, "--help"], cwd=self.home,
            stdin=subprocess.DEVNULL, capture_output=True, timeout=5,
        )
        self.assertEqual(info.returncode, 0, info.stderr.decode())
        self.assertIn(b"--desktop", info.stdout)

    def test_missing_encoder_exits_cleanly_before_registration(self):
        with (
            patch.object(sys, "argv", ["install.py", "--desktop", "--skills"]),
            patch.object(subprocess, "run", side_effect=FileNotFoundError("fixture")) as run,
            redirect_stderr(io.StringIO()) as err,
            self.assertRaises(SystemExit) as failed,
        ):
            runpy.run_path(str(PROJECT / "install.py"), run_name="__main__")
        self.assertEqual(failed.exception.code, 1)
        self.assertIn("GStreamer", err.getvalue())
        self.assertIn("Opus", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertNotIn(str(PROJECT), err.getvalue())
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0][0], "/usr/bin/gst-launch-1.0")
        self.assertFalse(list(self.home.iterdir()))

    def test_failed_full_mode_encoder_reports_the_dependency(self):
        with (
            patch.object(speech, "encode", side_effect=[WEBM, storage.VoiceError("fixture")]),
            self.assertRaisesRegex(RuntimeError, "GStreamer.*Opus"),
        ):
            install.preflight()

    def test_unavailable_linux_support_has_an_actionable_error(self):
        with (
            patch.object(os, "memfd_create", None),
            self.assertRaisesRegex(RuntimeError, "memfd_create"),
        ):
            install.preflight()

    def test_preflight_does_not_create_recording_folders(self):
        with patch.object(speech, "encode", return_value=WEBM) as encode:
            install.preflight()
            self.assertFalse(list(self.home.iterdir()))
            self.root.mkdir(mode=0o700, parents=True)
            install.preflight()
            self.assertFalse(list(self.root.iterdir()))
            self.assertEqual([c.kwargs["full"] for c in encode.call_args_list], [False, True] * 2)

    def test_recording_directory_links_are_rejected_before_registration(self):
        target = self.home / "redirect"
        target.mkdir()
        for path in (self.root.parent.parent, self.root.parent, self.root):
            with self.subTest(folder=path.name):
                path.symlink_to(target)
                self.assert_unsafe_path()
                self.assertTrue(path.is_symlink())
                self.assertFalse(list(target.iterdir()))
            path.unlink()
            path.mkdir(mode=0o700)
        start = self.root / "新对话"
        start.symlink_to(target)
        self.assert_unsafe_path()
        self.assertFalse(list(target.iterdir()))
        start.unlink()
        self.root.chmod(0o755)
        self.assert_unsafe_path()
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o755)
        self.assertFalse(list(self.root.iterdir()))

    def assert_unsafe_path(self):
        with (
            patch.object(install, "cli", side_effect=AssertionError("unexpected registration")),
            patch.object(speech, "encode", return_value=WEBM),
            self.assertRaisesRegex(RuntimeError, "录音目录") as err,
        ):
            install.install(desktop=True, skills=True)
        self.assertIn("链接", str(err.exception))
        self.assertNotIn(str(self.home), str(err.exception))

    def test_unverified_existing_marketplace_never_triggers_add(self):
        local = {"name": install.MARKET, "root": str(PROJECT)}
        for rows in (
            None, {}, [None], [dict(local, root=None)], [dict(local, root="")],
            [dict(local, root=".")], [local, local],
            [dict(local, marketplaceSource={"sourceType": "git"})],
        ):
            with (
                self.subTest(rows=rows),
                patch.object(install, "preflight"),
                patch.object(install, "cli", return_value={"marketplaces": rows}) as cli,
            ):
                with self.assertRaisesRegex(RuntimeError, "来源"):
                    install.install()
                cli.assert_called_once_with("marketplace", "list")

    def test_unsafe_cache_path_is_refused_before_invoking_cli(self):
        target = self.home / "other"
        target.mkdir()
        cache = install.doctor._cache_dir("1.2.0")
        with (
            patch.object(install, "preflight"),
            patch.object(install, "cli", side_effect=AssertionError("unexpected CLI")),
        ):
            for profile in ("relative", str(self.home / ".." / "profile")):
                with (
                    self.subTest(profile=profile),
                    patch.dict(os.environ, CODEX_HOME=profile),
                    self.assertRaisesRegex(RuntimeError, "CODEX_HOME"),
                ):
                    install.install()
            for folder in (self.home / ".codex", cache.parent, cache):
                with self.subTest(folder=folder.name):
                    folder.parent.mkdir(parents=True, exist_ok=True)
                    folder.symlink_to(target)
                    with self.assertRaisesRegex(RuntimeError, "缓存"):
                        install.install()
                    self.assertFalse(list(target.iterdir()))
                folder.unlink()
            cache.write_text("foreign file")
            with self.assertRaisesRegex(RuntimeError, "缓存"):
                install.install()
            self.assertEqual(cache.read_text(), "foreign file")

    def test_cache_redirect_during_inventory_stops_the_next_write(self):
        target = self.home / "other"
        target.mkdir()

        def inventory(*args):
            self.assertEqual(args, ("marketplace", "list"))
            (self.home / ".codex").symlink_to(target)
            return {"marketplaces": []}

        with (
            patch.object(install, "preflight"),
            patch.object(install, "cli", side_effect=inventory),
            self.assertRaisesRegex(RuntimeError, "缓存"),
        ):
            install.install()
        self.assertFalse(list(target.iterdir()))

    def test_cli_rejects_duplicate_keys_and_excludes_project_path_entries(self):
        exe = self.home / "fake-cli"
        exe.touch()
        duplicate = '{"marketplaces":[{"name":"voice-local"}],"marketplaces":[]}'
        with (
            patch.object(install, "cli_path", return_value=exe),
            patch.dict(os.environ, PATH=".:/usr/bin::bin:/bin"),
            patch.object(subprocess, "run") as run,
        ):
            run.return_value = subprocess.CompletedProcess([], 0, duplicate)
            with self.assertRaisesRegex(RuntimeError, "来源"):
                install.check_marketplace()
            self.assertEqual(run.call_args.kwargs["env"]["PATH"], "/usr/bin:/bin")
            self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_wrong_local_market_name_never_registers(self):
        valid = json.loads(self.files[".agents/plugins/marketplace.json"])
        for raw in (
            b'{"name":"other"}', b'{"name":"other","name":"voice-local"}', b"[]",
            b'{"name":"voice-local"}', json.dumps(dict(valid, name="other")).encode(),
        ):
            with (
                self.subTest(raw=raw),
                patch.dict(self.files, {".agents/plugins/marketplace.json": raw}),
                patch.object(install, "preflight"),
                patch.object(install, "cli", side_effect=AssertionError("unexpected CLI")),
                self.assertRaisesRegex(RuntimeError, "来源"),
            ):
                install.install()

    def test_unverified_marketplace_plugin_never_registers(self):
        key = ".agents/plugins/marketplace.json"
        local = {"source": "local", "path": "./plugins/voice-notes"}
        row = {"name": "voice-notes", "source": local}
        for plugins in (
            None, [], [row, row], [None], [dict(row, name="other")],
            [dict(row, source=None)], [dict(row, source=dict(local, source="git"))],
            [dict(row, source=dict(local, path="../other/voice-notes"))],
            [dict(row, source=dict(local, path="./plugins/other"))],
        ):
            manifest = json.dumps({"name": "voice-local", "plugins": plugins}).encode()
            with (
                self.subTest(plugins=plugins),
                patch.dict(self.files, {key: manifest}),
                patch.object(install, "preflight") as preflight,
                patch.object(install, "cli", return_value={}) as cli,
            ):
                with self.assertRaisesRegex(RuntimeError, "来源"):
                    install.install()
                preflight.assert_not_called()
                cli.assert_not_called()

    def test_non_executable_desktop_cache_keeps_original_icon(self):
        replies = [
            {"marketplaces": []},
            {"marketplaceName": install.MARKET},
            {"pluginId": install.PLUGIN, "installedPath": str(install.doctor._cache_dir("1.2.0"))},
        ]
        with (
            patch.object(install, "preflight"),
            patch.object(install, "cli", side_effect=replies),
            patch.object(install, "cli_path", return_value=self.home / "fake-cli"),
            patch.object(install.doctor, "_plugin", return_value={"ok": True, "installed": "1.2.0"}),
            patch.object(desktop_check, "_cache", return_value="noexec"),
            patch.object(install, "_run", side_effect=AssertionError("unexpected menu install")),
            self.assertRaisesRegex(RuntimeError, "缓存.*执行"),
        ):
            install.install(desktop=True)

    def test_unusable_cache_keeps_the_icon_but_low_space_only_warns(self):
        blocked = ("noexec", "unsafe", "unavailable")
        cases = [(s, None) for s in blocked] + [("ready", s) for s in blocked]
        cases.extend([
            ("insufficient_space", "insufficient_space"),
            ("insufficient_space", "ready"),
            ("ready", "insufficient_space"),
        ])
        for initial, final in cases:
            replies = [
                {"marketplaces": []},
                {"marketplaceName": install.MARKET},
                {"pluginId": install.PLUGIN, "installedPath": str(install.doctor._cache_dir("1.2.0"))},
            ]
            with (
                self.subTest(initial=initial, final=final),
                patch.object(install, "preflight"),
                patch.object(install, "cli", side_effect=replies),
                patch.object(install, "cli_path", return_value=self.home / "fake-cli"),
                patch.object(install.doctor, "_plugin", return_value={"ok": True, "installed": "1.2.0"}),
                patch.object(desktop_check, "_cache", side_effect=[initial, final]),
                patch.object(desktop_check, "_shortcut", return_value="current"),
                patch.object(install, "_run", return_value=subprocess.CompletedProcess([], 0, "OK")) as menu,
                redirect_stdout(io.StringIO()) as out,
            ):
                if final is None:
                    with self.assertRaisesRegex(RuntimeError, "缓存.*未更改个人图标"):
                        install.install(desktop=True)
                    menu.assert_not_called()
                    self.assertNotIn("绿色麦克风", out.getvalue())
                elif final in blocked:
                    with self.assertRaisesRegex(RuntimeError, "缓存.*核对"):
                        install.install(desktop=True)
                    menu.assert_called_once()
                    self.assertEqual(out.getvalue(), "")
                else:
                    install.install(desktop=True)
                    menu.assert_called_once()
                    self.assertEqual("920 MiB" in out.getvalue(), final == "insufficient_space")
                    self.assertIn("绿色麦克风", out.getvalue())

    def test_recheck_after_skills_and_desktop_before_success(self):
        good = {"ok": True, "enabled": True, "installed": "1.2.0"}
        disabled = dict(good, ok=False, enabled=False)
        missing = dict(good, ok=False, cache="different_or_missing")
        # A simulated installation step changes the result of the next read-only check.
        cases = [
            ("disabled during skills", [good, disabled], False, True, "current"),
            ("missing during skills", [good, missing], False, True, "current"),
            ("disabled during menu", [good, good, disabled], True, True, "current"),
            ("missing during menu", [good, good, missing], True, True, "current"),
            ("skill disappeared", [good] * 3, True, False, "current"),
            ("icon changed", [good] * 3, True, True, "modified"),
            ("script blocked", [good] * 3, True, True, "noexec"),
            ("all current", [good] * 3, True, True, "current"),
        ]
        for fault, checks, called, linked, state in cases:
            replies = [
                {"marketplaces": []},
                {"marketplaceName": install.MARKET},
                {"pluginId": install.PLUGIN, "installedPath": str(install.doctor._cache_dir("1.2.0"))},
            ]
            with (
                self.subTest(fault=fault),
                patch.object(install, "preflight"),
                patch.object(install, "cli", side_effect=replies),
                patch.object(install, "cli_path", return_value=self.home / "fake-cli"),
                patch.object(install.doctor, "_plugin", side_effect=checks) as verify,
                patch.object(links, "update"),
                patch.object(links, "status", return_value={"ok": linked}),
                patch.object(desktop_check, "_cache", return_value="ready"),
                patch.object(desktop_check, "_shortcut", return_value=state),
                patch.object(install, "_run", return_value=subprocess.CompletedProcess([], 0, "OK")) as menu,
                redirect_stdout(io.StringIO()) as out,
            ):
                if fault == "all current":
                    install.install(desktop=True, skills=True)
                    self.assertIn("插件文件已核对", out.getvalue())
                else:
                    with self.assertRaises(RuntimeError):
                        install.install(desktop=True, skills=True)
                    self.assertNotIn("插件文件已核对", out.getvalue())
                    self.assertNotIn("绿色麦克风", out.getvalue())
                self.assertEqual(menu.called, called)
                self.assertEqual(verify.call_count, len(checks))

    def test_partial_skill_failure_preserves_recovery_hint_and_stops_desktop(self):
        replies = [
            {"marketplaces": []},
            {"marketplaceName": install.MARKET},
            {"pluginId": install.PLUGIN, "installedPath": str(self.home)},
        ]
        with (
            patch.object(install, "preflight"),
            patch.object(install, "cli", side_effect=replies),
            patch.object(install, "cli_path", return_value=self.home / "fake-cli"),
            patch.object(install.doctor, "_plugin", return_value={"ok": True, "installed": "1"}),
            patch.object(install.doctor, "_cache_dir", return_value=self.home),
            patch.object(links, "update", side_effect=ValueError("conflict")),
            patch.object(subprocess, "run", side_effect=AssertionError("desktop install")),
            redirect_stdout(io.StringIO()),
            self.assertRaisesRegex(RuntimeError, r"插件已安装.*\.voice-links-") as error,
        ):
            install.install(desktop=True, skills=True)
        self.assertNotIn(str(self.home), str(error.exception))


if __name__ == "__main__":
    unittest.main()
