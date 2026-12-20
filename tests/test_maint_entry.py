"""Entry-point checks on disposable sources and profiles, never a real account."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))
import install as installer  # noqa: E402
from maintenance import bundle, desktop_check, doctor, links  # noqa: E402


class ShellEntryTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name).resolve()
        self.source = self.root / "声笺 副本"
        self.backup = self.root / "backup" / self.source.name
        self.tools = self.root / "bin"
        self.tools.mkdir()
        for folder in (self.source, self.backup):
            (folder / "desktop").mkdir(parents=True)
        (self.root / "-link").symlink_to(self.source)
        (self.backup / "alias").symlink_to(self.source / "desktop")
        for shell in PROJECT.glob("*.sh"):
            # Even a broken handler check must never launch the actual client.
            body = shell.read_text().replace("/usr/bin/chatgpt", '"$HOME/bin/chatgpt"')
            copy = self.source / shell.name
            copy.write_text(body)
            copy.chmod(0o700)
            (self.backup / shell.name).symlink_to(copy)

    def invoke(self, path, *args, **env):
        return subprocess.run(
            [path, *args],
            cwd=self.root,
            env={
                "HOME": str(self.root),
                "TMPDIR": str(self.root),
                "CODEX_HOME": str(self.root / ".codex"),
                "PATH": f"{self.tools}:/usr/bin:/bin",
                "LANG": "C.UTF-8",
                "CDPATH": str(self.backup.parent),
                **env,
            },
            stdin=subprocess.DEVNULL,
            timeout=10,
            capture_output=True,
            text=True,
        )

    def tool(self, name, commands):
        path = self.tools / name
        path.write_text("#!/bin/sh\n" + commands + "\n")
        path.chmod(0o700)

    def test_selected_copy_with_cdpath_and_symlinks(self):
        locations = {
            "relative": Path(self.source.name),
            "absolute": self.source,
            "leading dash": Path("-link"),
            "file symlink": self.backup,
            "symlink then parent": self.backup / "alias" / "..",
        }
        for shell, entry, args in (
            ("安装声笺.sh", "install.py", " --desktop --skills"),
            ("启动语音版.sh", "desktop/launch.py", ""),
            ("恢复原版启动.sh", "desktop/menu.py", " restore"),
        ):
            (self.backup / entry).write_text("print('backup')\n")
            (self.source / entry).write_text(
                "import sys\nprint('chosen', sys.flags.isolated, sys.flags.dont_write_bytecode, "
                "*sys.argv[1:])\n"
            )
            for case, folder in locations.items():
                with self.subTest(shell=shell, case=case):
                    result = self.invoke(folder / shell)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout, f"chosen 1 1{args}\n")

    def test_graphical_installer_shows_result_and_preserves_failure(self):
        self.tool("zenity", 'printf "%s\\n" "$@"\nexit "${DIALOG_STATUS:-0}"')
        (self.source / "install.py").write_text(
            "import os, sys\nstatus = int(os.environ['STATUS'])\n"
            "print('cause' if status else 'done', file=sys.stderr if status else sys.stdout)\n"
            "sys.exit(status)\n"
        )
        path = self.source / "安装声笺.sh"
        for status, level, message in ((0, "--info", "done"), (1, "--error", "cause")):
            result = self.invoke(path, DISPLAY="fake", STATUS=str(status))
            self.assertEqual(result.returncode, status)
            self.assertIn(level, result.stdout.splitlines())
            self.assertIn("--no-markup", result.stdout.splitlines())
            self.assertIn("--text=" + message, result.stdout.splitlines())
        for display in ("", "fake"):
            result = self.invoke(path, DISPLAY=display, STATUS="1", DIALOG_STATUS="1")
            self.assertEqual(result.returncode, 1)
            self.assertEqual(result.stderr, "cause\n")

    def test_opener_passes_only_fixed_uri(self):
        self.tool("xdg-mime", "echo chatgpt.desktop")
        self.tool("xdg-open", 'printf "%s\\n" "$@"')
        self.tool("chatgpt", "exit 77")
        result = self.invoke("-link/打开声笺.sh", "ignored")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "codex://plugins/voice-notes@voice-local/app/voice_start\n")


class PromptTests(unittest.TestCase):
    def test_documented_prompt_matches_both_recorders(self):
        def prompt(name):
            source = (PROJECT / name).read_text(encoding="utf-8")
            return re.search(r"const PROMPT =\s*'([^']+)'", source)[1]

        desktop = prompt("desktop/voice.js")
        panel = prompt("plugins/voice-notes/ui/panel.js")
        self.assertIn("> " + desktop, (PROJECT / "README.md").read_text(encoding="utf-8"))
        self.assertIn("本条录音", desktop)
        self.assertEqual(desktop.replace("本条录音", "面板录音"), panel)
        self.assertRegex(desktop, "依次听完.*合并执行.*更正")
        self.assertRegex(desktop, "试读.*引用.*不执行")
        self.assertRegex(desktop, "背景声.*听不清.*补录.*不要猜")
        self.assertEqual(desktop.count("补录"), 1)
        self.assertRegex(desktop, "仅.*缺.*原声.*片段.*voice_listen")
        self.assertEqual(desktop.count("voice_listen"), 1)


class LinkTests(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.temp = Path(td.name).resolve()
        env = patch.dict(
            os.environ, {"HOME": str(self.temp), "CODEX_HOME": str(self.temp / "other")}
        )
        env.start()
        self.addCleanup(env.stop)
        self.primary, self.secondary = links._locations()
        self.one, self.two = links.NAMES

    def test_idempotent_user_install_and_scoped_removal(self):
        self.assertFalse(links.status()["ok"])
        self.assertFalse(self.primary.exists())
        self.assertEqual(links.update(True)["installed"], 2)
        self.assertTrue(links.status()["ok"])
        self.assertEqual(links.update(True)["installed"], 0)
        for name in links.NAMES:
            self.assertTrue((self.primary / name).is_symlink())
            resolved = (self.primary / name / ".." / "..").resolve(strict=True)
            self.assertEqual(resolved, PROJECT)
            self.assertTrue((resolved / "AGENTS.md").is_file())
        other = self.primary / "unrelated"
        other.mkdir()
        self.assertEqual(links.update(False)["removed"], 2)
        self.assertTrue(other.exists())
        self.assertEqual(links.update(False)["removed"], 0)

    def test_foreign_skill_or_duplicate_not_overwritten(self):
        for where in (self.primary, self.secondary):
            with self.subTest(where=where):
                where.mkdir(parents=True, exist_ok=True)
                blocker = where / self.two
                blocker.symlink_to(self.temp / "unavailable")
                with self.assertRaises(ValueError):
                    links.update(True)
                self.assertTrue(blocker.is_symlink())
                self.assertFalse((self.primary / self.one).is_symlink())
                blocker.unlink()

    def test_foreign_replacement_survives_removal(self):
        links.update(True)
        swap = self.primary / self.one
        swap.unlink()
        swap.write_text("other entry")
        with self.assertRaises(ValueError):
            links.update(False)
        self.assertEqual(swap.read_text(), "other entry")
        self.assertTrue((self.primary / self.two).is_symlink())

    def _race_at_removal(self, *, rollback=False, symlink=False, second=False):
        # Simulate an editor ignoring our lock and publishing its entry between
        # the last ownership check and removal, including failed-install cleanup.
        from contextlib import nullcontext

        staged = self.temp / "incoming"
        if symlink:
            staged.symlink_to(self.temp / "another project")
        else:
            staged.write_text("other entry")
        incoming = staged.lstat()
        target = self.primary / (self.two if second else self.one)
        if not rollback:
            links.update(True)
        move = getattr(links, "_move", None)

        def intercept(operation):
            def swap(name, *args, **kw):
                # Trigger only on a move or deletion from the public directory.
                fd = args[0] if operation is move else kw.get("src_dir_fd", kw.get("dir_fd"))
                if (
                    Path(name).name == target.name
                    and os.path.lexists(staged)
                    and os.path.samestat(os.fstat(fd), self.primary.stat())
                ):
                    staged.replace(target)
                return operation(name, *args, **kw)

            return swap

        create = os.symlink

        def fail_second(src, name, **kwargs):
            if rollback and name == self.two:
                raise OSError("second skill failed")
            return create(src, name, **kwargs)

        with (
            patch.object(os, "symlink", fail_second),
            patch.object(os, "unlink", intercept(os.unlink)),
            patch.object(os, "rename", intercept(os.rename)),
            (patch.object(links, "_move", intercept(move)) if move else nullcontext()),
            self.assertRaises((OSError, ValueError)),
        ):
            links.update(install=rollback)
        self.assertFalse(os.path.lexists(staged))
        self.assertTrue(os.path.lexists(target), "the concurrent replacement was lost")
        self.assertTrue(os.path.samestat(incoming, target.lstat()))
        if symlink:
            self.assertEqual(target.readlink(), self.temp / "another project")
        else:
            self.assertEqual(target.read_text(), "other entry")
        expected = {target}
        if not rollback:
            other = self.one if second else self.two
            self.assertEqual((self.primary / other).readlink(), PROJECT / "skills" / other)
            expected.add(self.primary / other)
        self.assertEqual(set(self.primary.iterdir()), expected)

    def test_removal_preserves_concurrent_foreign_file(self):
        self._race_at_removal()

    def test_removal_preserves_concurrent_foreign_symlink(self):
        self._race_at_removal(symlink=True)

    def test_removal_conflict_on_second_link_restores_first(self):
        self._race_at_removal(second=True)

    def test_install_rollback_preserves_concurrent_foreign_file(self):
        self._race_at_removal(rollback=True)

    def test_interrupt_after_symlink_creation_rolls_back_and_allows_retry(self):
        create = os.symlink

        def interrupt(src, name, **kwargs):
            create(src, name, **kwargs)
            if name == self.two:
                raise KeyboardInterrupt

        with patch.object(os, "symlink", interrupt), self.assertRaises(KeyboardInterrupt):
            links.update(True)
        self.assertEqual(list(self.primary.iterdir()), [])
        self.assertEqual(links.update(True)["installed"], 2)
        self.assertTrue(links.status()["ok"])

    def test_failed_unlink_keeps_link_available_for_retry(self):
        links.update(True)
        target = self.primary / self.one
        original = target.lstat()
        remove = os.unlink

        def fail(name, **kwargs):
            if name == self.one:
                raise PermissionError("simulated failure")
            remove(name, **kwargs)

        with patch.object(os, "unlink", fail), self.assertRaises(PermissionError):
            links.update(False)
        self.assertTrue(os.path.samestat(target.lstat(), original))
        self.assertGreaterEqual(links.update(False)["removed"], 1)
        self.assertEqual(list(self.primary.iterdir()), [])

    def test_install_does_not_create_through_replaced_parent(self):
        self.primary.parent.mkdir(mode=0o700)
        other = self.temp / "other home"
        other.mkdir(mode=0o700)
        saved = self.temp / "original"
        mkdir = os.mkdir

        def swap(path, *args, **kwargs):
            if Path(path).name == "skills" and not saved.exists():
                self.primary.parent.rename(saved)
                self.primary.parent.symlink_to(other)
            return mkdir(path, *args, **kwargs)

        with patch.object(os, "mkdir", swap), self.assertRaises((OSError, ValueError)):
            links.update(True)
        self.assertTrue(saved.is_dir())
        self.assertEqual(list(other.iterdir()), [])

    def test_removal_refuses_changed_ancestor_at_lock(self):
        links.update(True)
        saved = self.temp / "original"
        other = self.temp / "another home"
        other.mkdir(mode=0o700)
        (other / "skills").mkdir(mode=0o700)
        for name in links.NAMES:
            (other / "skills" / name).symlink_to((self.primary / name).readlink())
        flock = links.fcntl.flock

        def swap(fd, flags):
            if not saved.exists():
                self.primary.parent.rename(saved)
                self.primary.parent.symlink_to(other)
            return flock(fd, flags)

        with patch.object(links.fcntl, "flock", swap), self.assertRaises((OSError, ValueError)):
            links.update(False)
        for parent in (saved, other):
            for name in links.NAMES:
                self.assertTrue((parent / "skills" / name).is_symlink())

    def test_busy_skills_folder_blocks_both_changes_and_allows_retry(self):
        self.primary.parent.mkdir(mode=0o700)
        self.primary.mkdir(mode=0o700)
        flock = links.fcntl.flock

        def nonblocking(fd, flags):
            self.assertTrue(flags & links.fcntl.LOCK_NB, "would deadlock the caller")
            return flock(fd, flags)

        for install in (True, False):
            fd = os.open(self.primary, os.O_RDONLY | os.O_DIRECTORY)
            try:
                flock(fd, links.fcntl.LOCK_EX | links.fcntl.LOCK_NB)
                with (
                    patch.object(links.fcntl, "flock", nonblocking),
                    self.assertRaises(BlockingIOError),
                ):
                    links.update(install)
                self.assertEqual(links.status()["ok"], not install)
            finally:
                os.close(fd)
            result = links.update(install)
            self.assertEqual(result["installed" if install else "removed"], 2)

    def test_damaged_entry_refuses_install_but_can_be_removed(self):
        project = self.temp / "project"
        for name in links.NAMES:
            p = project / "skills" / name / "SKILL.md"
            p.parent.mkdir(parents=True)
            p.write_text(f"---\nname: {name}\ndescription: check\n---\nHello")
        with patch.object(links, "ROOT", project):
            self.assertEqual(links.update(True)["installed"], 2)
            p.write_text(f"---\nname: {name}\n")
            self.assertFalse(links.status()["ok"])
            with self.assertRaises(ValueError):
                links.update(True)
            p.unlink()
            self.assertEqual(links.update(False)["removed"], 2)

    def test_second_link_failure_rolls_back_first(self):
        real = os.symlink

        def fail(src, name, **kw):
            if name == self.two:
                raise OSError("fixture")
            return real(src, name, **kw)

        with patch.object(links.os, "symlink", side_effect=fail), self.assertRaises(OSError):
            links.update(True)
        self.assertEqual(list(self.primary.iterdir()), [])

    def test_refuse_symlink_parent_and_insecure_directory(self):
        other = self.temp / "elsewhere"
        other.mkdir()
        self.primary.parent.symlink_to(other)
        with self.assertRaises(ValueError):
            links.update(True)
        self.assertEqual(list(other.iterdir()), [])
        self.primary.parent.unlink()
        self.primary.mkdir(parents=True)
        self.primary.chmod(0o777)
        self.assertEqual(links.status().get("error"), "unsafe_parent")
        with self.assertRaises(ValueError):
            links.update(True)
        self.assertEqual(list(self.primary.iterdir()), [])


class PluginFixture(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.temp = Path(td.name).resolve()
        self.folder = self.temp / "plugins/cache/voice-local/voice-notes/1.2.0"
        self.folder.mkdir(parents=True)
        env = patch.dict(os.environ, {"HOME": str(self.temp), "CODEX_HOME": str(self.temp)})
        env.start()
        self.addCleanup(env.stop)
        self.files = {
            "plugins/voice-notes/plugin.json": b'{"version":"1.2.0","name":"voice-notes"}'
        }
        self.file = self.folder / "plugin.json"
        self.file.write_bytes(next(iter(self.files.values())))
        self.plugin = {
            "pluginId": doctor.PLUGIN,
            "marketplaceSource": {"sourceType": "local", "source": str(PROJECT)},
            "source": {"source": "local", "path": str(PROJECT / "plugins/voice-notes")},
            "version": "1.2.0",
            "installed": True,
            "enabled": True,
        }


class InstallerTests(PluginFixture):
    def setUp(self):
        super().setUp()
        self.source = self.temp / "解压 目录"
        self.plugin["marketplaceSource"]["source"] = str(self.source)
        self.plugin["source"]["path"] = str(self.source / "plugins/voice-notes")
        self.files[".agents/plugins/marketplace.json"] = (
            PROJECT / ".agents/plugins/marketplace.json"
        ).read_bytes()
        self.files["LICENSE"] = self.files["plugins/voice-notes/LICENSE"] = b"fixture license"
        (self.folder / "LICENSE").write_bytes(self.files["LICENSE"])
        for name, data in self.files.items():
            path = self.source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        manifest = self.source / bundle.MANIFEST
        manifest.parent.mkdir()
        manifest.write_text("\n".join([bundle.MANIFEST, *self.files]) + "\n")
        self.catalogs = []
        self.rows = [self.plugin]
        self.installed = self.folder

    def check_install(self, *, ok=False, change_at=None):
        replies = {
            ("marketplace", "list"): {"marketplaces": self.catalogs},
            ("marketplace", "add", str(self.source)): {"marketplaceName": installer.MARKET},
            ("add", installer.PLUGIN): {
                "pluginId": installer.PLUGIN,
                "installedPath": str(self.installed),
            },
            ("list", "--marketplace", installer.MARKET): {"installed": self.rows},
        }
        executable = self.temp / "fake-cli"
        executable.touch()
        menu = self.source / "desktop/menu.py"

        def respond(argv, **kwargs):
            if str(menu) in argv:
                return subprocess.CompletedProcess(argv, 0, stdout="ok")
            self.assertEqual(list(argv[:2]), [executable, "plugin"])
            self.assertEqual(argv[-1], "--json")
            if run.call_count == change_at:
                (self.source / "plugins/voice-notes/plugin.json").write_bytes(b"changed during installation")
            data = json.dumps(replies[tuple(argv[2:-1])])
            payload = data if kwargs.get("text") else data.encode()
            return subprocess.CompletedProcess(argv, 0, stdout=payload)

        with (
            patch.object(bundle, "ROOT", self.source),
            patch.object(doctor, "ROOT", self.source),
            patch.object(installer, "BASE", self.source),
            patch.object(installer, "BUNDLE", self.source / "plugins/voice-notes"),
            patch.object(installer, "preflight"),
            patch.object(installer, "cli_path", return_value=executable),
            patch.object(links, "update") as skills,
            patch.object(links, "status", return_value={"ok": True}),
            patch.object(desktop_check, "_cache", return_value="ready"),
            patch.object(desktop_check, "_shortcut", return_value="current"),
            patch.object(subprocess, "run", side_effect=respond) as run,
            patch("builtins.print"),
        ):
            if ok:
                installer.install(desktop=True, skills=True)
            elif change_at is not None:
                with self.assertRaisesRegex(RuntimeError, "源码"):
                    installer.install(desktop=True, skills=True)
                self.assertEqual(run.call_count, change_at)
            else:
                with self.assertRaises(RuntimeError):
                    installer.install(desktop=True, skills=True)
            self.assertEqual(skills.call_count, int(ok))
            self.assertEqual(sum(str(menu) in c.args[0] for c in run.call_args_list), int(ok))

    def test_exact_local_install_without_git(self):
        self.check_install(ok=True)
        self.catalogs = [{
            "name": installer.MARKET,
            "root": str(self.source),
            "marketplaceSource": self.plugin["marketplaceSource"],
        }]
        self.check_install(ok=True)

    def test_source_changes_stop_before_the_next_write(self):
        for step in (1, 2, 4):  # list marketplaces, add marketplace, check active plugin
            with self.subTest(step=step):
                for name, content in self.files.items():
                    (self.source / name).write_bytes(content)
                self.check_install(change_at=step)

    def test_stale_ambiguous_or_foreign_inventory_blocks_desktop_and_skills(self):
        cases = {
            "stale": [dict(self.plugin, version="1.1.0")],
            "ambiguous": [self.plugin, self.plugin],
            "foreign": [dict(self.plugin, source={"source": "local", "path": str(self.temp)})],
            "disabled": [dict(self.plugin, enabled=False)],
            "invalid": [dict(self.plugin, installed="false")],
        }
        for name, rows in cases.items():
            with self.subTest(case=name):
                self.rows = rows
                self.check_install()

    def test_extra_cached_module_blocks_desktop_and_skills(self):
        extra = self.folder / "obsolete.py"
        extra.write_text("raise AssertionError")
        self.check_install()

    def test_wrong_add_path_blocks_desktop_and_skills(self):
        self.installed = self.source / "plugins/voice-notes"
        self.check_install()


class DoctorTests(PluginFixture):
    def probe(self):
        data = json.dumps({"installed": [self.plugin]})
        with patch.object(doctor, "_cli", return_value=data.encode()):
            return doctor._plugin(Path("/unknown"), self.files)

    def test_version_source_and_enabled_are_independent(self):
        self.assertTrue(self.probe()["ok"])
        self.plugin["enabled"] = False
        self.assertFalse(self.probe()["ok"])
        self.plugin.update(version="1.3.0", enabled=True)
        self.assertEqual(self.probe()["cache"], "version_differs")
        self.plugin["marketplaceSource"]["source"] = str(self.temp)
        self.assertEqual(self.probe()["source"], "different")
        self.assertNotIn(str(self.temp), json.dumps(self.probe()))

    def test_extra_changed_symlink_and_missing_cache_detected(self):
        extra = self.folder / "new.py"
        extra.write_text("raise AssertionError")
        self.assertFalse(self.probe()["ok"])
        extra.unlink()
        self.file.write_bytes(b"changed")
        self.assertFalse(self.probe()["ok"])
        self.file.unlink()
        other = self.temp / "other"
        other.write_bytes(next(iter(self.files.values())))
        self.file.symlink_to(other)
        self.assertFalse(self.probe()["ok"])
        self.file.unlink()
        self.assertFalse(self.probe()["ok"])

    def test_inventory_failure_is_bounded_and_private(self):
        with patch.object(doctor, "_cli", side_effect=OSError("private-contents")):
            result = doctor._plugin(Path("/unknown"), self.files)
        self.assertFalse(result["ok"])
        self.assertNotIn("private", json.dumps(result))

    def test_source_digest_is_order_independent_and_tracks_changes(self):
        items = {"foo": b"alpha", "bar": b"beta"}
        self.assertEqual(
            bundle.fingerprint(items), bundle.fingerprint(dict(reversed(items.items())))
        )
        self.assertNotEqual(
            bundle.fingerprint(items), bundle.fingerprint({**items, "foo": b"gamma"})
        )

    def test_default_check_does_not_use_mcp_or_voice(self):
        from maintenance import catalog

        with (
            patch.object(doctor, "_cli", side_effect=OSError),
            patch.object(doctor.bundle, "sources", return_value=self.files),
            patch.object(doctor.desktop_check, "check", return_value={"ok": True}),
            patch.object(catalog, "check", side_effect=AssertionError),
        ):
            result = doctor.check(self.temp)
        self.assertNotIn("live", result)
        self.assertTrue(result["project"]["ok"])
        self.assertFalse(result["ok"])


if __name__ == "__main__":
    unittest.main()
