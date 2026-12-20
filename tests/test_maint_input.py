"""Check private terminal input and synthetic plugin inventory without a real profile."""

from __future__ import annotations

import json
import os
from pathlib import Path
import pty
import py_compile
import select
import signal
import subprocess
import sys
import tempfile
import termios
import unittest
from unittest.mock import patch

ENTRY = Path(__file__).resolve().parents[1] / "maintain.py"
sys.path.insert(0, str(ENTRY.parent))
from maintenance import doctor  # noqa: E402


class CacheInputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        env = patch.dict(os.environ, {"HOME": str(self.home), "CODEX_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.folder = doctor._cache_dir("1.2.0")
        self.folder.mkdir(parents=True)
        self.files = {
            "plugins/voice-notes/plugin.json": b'{"name":"voice-notes","version":"1.2.0"}',
            "plugins/voice-notes/example.py": b"value = 2\n",
        }
        for name, data in self.files.items():
            (self.folder / Path(name).name).write_bytes(data)
        self.module = self.folder / "example.py"
        self.row = {
            "pluginId": doctor.PLUGIN,
            "marketplaceSource": {"sourceType": "local", "source": str(doctor.ROOT)},
            "source": {"source": "local", "path": str(doctor.ROOT / "plugins/voice-notes")},
            "version": "1.2.0",
            "installed": True,
            "enabled": True,
        }

    def probe(self, raw=None):
        inventory = raw or json.dumps({"installed": [self.row]}).encode()
        with patch.object(doctor, "_cli", return_value=inventory):
            report = doctor._plugin(Path("/fixture"), self.files)
        self.assertNotIn("private", json.dumps(report))
        return report

    def test_stale_loadable_bytecode_is_not_current(self):
        self.assertTrue(self.probe()["ok"])
        self.module.write_bytes(b"value = 1\n")
        stamp = self.module.stat().st_mtime_ns
        compiled = py_compile.compile(
            str(self.module),
            doraise=True,
            invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP,
        )
        self.module.write_bytes(b"value = 2\n")
        os.utime(self.module, ns=(stamp, stamp))
        # -B suppresses writes, but still reads timestamp-matching bytecode.
        code = "import sys; sys.path.insert(0, sys.argv[1]); import example; print(example.value)"
        loaded = subprocess.check_output(
            [sys.executable, "-IB", "-c", code, self.folder], cwd=self.home, timeout=5
        )
        self.assertEqual(loaded.strip(), b"1")
        report = self.probe()
        self.assertFalse(report["ok"])
        self.assertNotEqual(report["cache"], "current")
        self.assertTrue(Path(compiled).is_file())
        Path(compiled).unlink()
        self.assertTrue(self.probe()["ok"])  # Empty __pycache__ has no loadable code.

    def test_cache_addition_during_enumeration_is_not_current(self):
        original = os.fwalk

        def add_after_listing(*args, **kwargs):
            for listing in original(*args, **kwargs):
                (self.folder / "private.py").write_bytes(b"value = 1\n")
                yield listing

        with patch.object(doctor.os, "fwalk", side_effect=add_after_listing):
            self.assertFalse(self.probe()["ok"])

    def test_missing_registration_component_cannot_cancel_out(self):
        for key, field in (("marketplaceSource", "source"), ("source", "path")):
            with self.subTest(key=key), patch.dict(
                self.row[key], {field: self.row[key][field] + "/private-missing/.."}
            ):
                self.assertFalse(self.probe()["ok"])

    def test_ambiguous_inventory_is_not_current(self):
        raw = json.dumps({"installed": [self.row]}).encode()
        raw = raw.replace(b'"enabled": true', b'"enabled": false, "enabled": true')
        self.assertFalse(self.probe(raw)["ok"])

    def test_cli_drops_relative_search_paths_before_changing_directory(self):
        with (
            patch.dict(os.environ, {"PATH": ".:private-bin::/usr/bin:/bin"}),
            patch.object(doctor.subprocess, "run") as run,
        ):
            doctor._cli(Path("/fixture"), "--version")
            env = run.call_args.kwargs.get("env", os.environ)
            self.assertEqual(env["PATH"], "/usr/bin:/bin")

    def test_cache_rejects_shared_file_and_linked_ancestor(self):
        alternate = self.home / "private-copy"
        os.link(self.module, alternate)
        self.assertFalse(self.probe()["ok"])
        alternate.unlink()
        self.assertTrue(self.probe()["ok"])
        parent = self.folder.parent
        parent.rename(alternate)
        parent.symlink_to(alternate)
        self.assertFalse(self.probe()["ok"])

    def test_cache_replacement_during_check_is_not_current(self):
        original = os.fdopen

        def replace_after_open(fd, *args, **kwargs):
            stream = original(fd, *args, **kwargs)
            if os.path.samestat(os.fstat(fd), self.module.stat()):
                alternate = self.home / "private-copy"
                alternate.write_bytes(b"value = 3\n")
                alternate.replace(self.module)
            return stream

        with patch.object(doctor.os, "fdopen", side_effect=replace_after_open):
            report = self.probe()
        self.assertEqual(self.module.read_bytes(), b"value = 3\n")
        self.assertFalse(report["ok"])

    def check(self, final_source, live_check, link_probe=None, *, live=True):
        def inventory(*args):
            return json.dumps({"installed": [self.row]}).encode()

        with (
            patch.object(doctor.bundle, "sources", side_effect=[self.files, final_source]),
            patch.object(doctor.catalog, "cli_path", return_value=Path("/fixture")),
            patch.object(doctor, "_cli_version", return_value=doctor.TESTED_CLI),
            patch.object(doctor, "_cli", side_effect=inventory),
            patch.object(doctor.links, "status", return_value={"ok": True}, side_effect=link_probe),
            patch.object(doctor.desktop_check, "check", return_value={"ok": True}),
            patch.object(doctor.catalog, "check", side_effect=live_check),
        ):
            return doctor.check(self.home, live=live)

    def ready(self, *args):
        return {
            "ok": True,
            "cleanup": {"ok": True, "ready": True, "command_current": True, "trust": "trusted"},
        }

    def assert_not_ready(self, report):
        self.assertFalse(report["ok"])
        self.assertFalse(report["plugin"]["ok"])
        self.assertFalse(report["live"]["ok"])
        self.assertFalse(report["live"]["cleanup"]["ready"])
        self.assertFalse(report["live"]["cleanup"]["command_current"])
        self.assertTrue(any("清理" in item for item in report["notices"]))

    def test_source_changed_or_missing_during_check(self):
        current = self.check(self.files, self.ready)
        self.assertTrue(current["ok"])
        self.assertTrue(current["live"]["cleanup"]["ready"])
        self.assertTrue(current["live"]["cleanup"]["command_current"])
        changed = {**self.files, "plugins/voice-notes/example.py": b"value = 3\n"}
        for final in (changed, FileNotFoundError("private")):
            with self.subTest(missing=isinstance(final, Exception)):
                report = self.check(final, self.ready)
                self.assert_not_ready(report)
                self.assertFalse(report["project"]["ok"])
                self.assertTrue(report["project"]["source_changed"])
                self.assertNotEqual(report["plugin"]["cache"], "current")
                self.assertNotIn("private", json.dumps(report))

    def test_cache_changed_during_live_check(self):
        def mutate(cwd, expected_cache):
            self.assertEqual(expected_cache, self.folder)
            self.module.write_bytes(b"value = 3\n")
            return self.ready()

        report = self.check(self.files, mutate)
        self.assert_not_ready(report)
        self.assertNotEqual(report["plugin"]["cache"], "current")

    def test_plugin_recheck_invalidates_only_its_prompt_skill(self):
        name = "skills/voice-prompts/SKILL.md"
        prompt = self.folder / name
        prompt.parent.mkdir(parents=True)
        self.files["plugins/voice-notes/" + name] = b"synthetic"
        for change in ("missing", "disabled", "unchanged"):
            with self.subTest(change=change), patch.dict(self.row):
                prompt.write_bytes(b"synthetic")

                def discover(cwd, expected_cache):
                    self.assertEqual(expected_cache, self.folder)
                    data = self.ready()
                    data["skills"] = dict(ok=True, maintenance="ready", test="ready", prompts="ready")
                    if change == "missing":
                        prompt.unlink()
                    elif change == "disabled":
                        self.row["enabled"] = False
                    return data

                report = self.check(self.files, discover)
                skills = report["live"]["skills"]
                self.assertEqual(skills["maintenance"], "ready")
                self.assertEqual(skills["test"], "ready")
                if change == "unchanged":
                    self.assertTrue(report["ok"])
                    self.assertTrue(skills["ok"])
                    self.assertEqual(skills["prompts"], "ready")
                else:
                    self.assert_not_ready(report)
                    self.assertFalse(skills["ok"])
                    self.assertEqual(skills["prompts"], "changed")
                    self.assertTrue(any("提示技能" in item for item in report["notices"]))

    def test_skill_link_moved_during_discovery_invalidates_only_its_result(self):
        folder = self.home / ".agents/skills"
        folder.parent.mkdir(mode=0o700)
        folder.mkdir(mode=0o700)
        for name in doctor.links.NAMES:
            (folder / name).symlink_to(doctor.links.ROOT / "skills" / name)
        self.assertTrue(doctor.links.status()["ok"])
        for name, key, other in (
            ("maintain-voice-notes", "maintenance", "test"),
            ("test-voice-notes", "test", "maintenance"),
        ):
            with self.subTest(skill=key):
                entry, moved = folder / name, self.home / "private-location"

                def migrate(*args):
                    data = self.ready()
                    data["skills"] = dict(ok=True, maintenance="ready", test="ready", prompts="ready")
                    entry.rename(moved)
                    return data

                report = self.check(self.files, migrate, doctor.links.status)
                self.assertEqual(report["links"][name], "absent")
                self.assertFalse(report["ok"])
                self.assertFalse(report["links"]["ok"])
                self.assertFalse(report["live"]["ok"])
                skills = report["live"]["skills"]
                self.assertFalse(skills["ok"])
                self.assertEqual(skills[key], "missing")
                self.assertEqual(skills[other], "ready")
                self.assertEqual(skills["prompts"], "ready")
                self.assertTrue(any("技能" in notice and "重新" in notice for notice in report["notices"]))
                self.assertNotIn("private", json.dumps(report))
                self.assertTrue(moved.is_symlink())
                moved.rename(entry)

    def test_link_recheck_respects_stable_status_and_reports_uncertain_changes(self):
        # A stationary advisory state must not be promoted to a blocking change.
        stable = {"ok": True, "other": "absent"}
        report = self.check(self.files, self.ready, [stable, stable])
        self.assertTrue(report["ok"])
        self.assertEqual(report["links"], stable)
        for change in ({"ok": False, "error": "unsafe_parent"}, OSError("private")):
            with self.subTest(unavailable=isinstance(change, OSError)):
                report = self.check(self.files, self.ready, [stable, change])
                self.assertFalse(report["ok"])
                self.assertFalse(report["links"]["ok"])
                self.assertNotIn("private", json.dumps(report))

    def test_static_doctor_rechecks_each_link_without_starting_services(self):
        name = "maintain-voice-notes"
        for before, after in (("linked", "absent"), ("absent", "linked")):
            with self.subTest(before=before, after=after):
                states = [{"ok": state == "linked", name: state} for state in (before, after)]
                report = self.check(self.files, AssertionError, states, live=False)
                self.assertFalse(report["ok"])
                self.assertNotIn("live", report)
                self.assertEqual(report["links"][name], after)
                self.assertTrue(report["links"]["changed"])
                self.assertTrue(report["plugin"]["ok"])

    def test_cache_change_with_untrusted_hook_withdraws_review_hint(self):
        def untrusted(*args):
            data = self.ready()
            data["cleanup"].update(ready=False, trust="untrusted")
            data["notices"] = [doctor.catalog.HINTS["cleanup"]]
            self.module.unlink()
            return data

        report = self.check(self.files, untrusted)
        self.assert_not_ready(report)
        self.assertEqual(report["live"]["cleanup"]["trust"], "untrusted")
        self.assertNotIn(doctor.catalog.HINTS["cleanup"], report["notices"])
        self.assertTrue(any("暂勿批准" in item for item in report["notices"]))

    def test_disabled_or_rolled_back_during_live_check(self):
        for update in ({"enabled": False}, {"version": "1.1.0"}):
            with self.subTest(update=update), patch.dict(self.row):
                def mutate(*args):
                    self.row.update(update)
                    return self.ready()

                self.assert_not_ready(self.check(self.files, mutate))


class EntryPointTests(unittest.TestCase):
    def test_bootstrap_keeps_diagnostics_private_and_uses_current_sources(self):
        # Only a stub doctor exists in this checkout. Never run a real service.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            entry = root / ENTRY.name
            entry.write_bytes(ENTRY.read_bytes())
            package = root / "maintenance"
            package.mkdir()
            (package / "__init__.py").touch()

            def invoke(*args, status=0):
                result = subprocess.run(
                    [sys.executable, "-IB", entry, "doctor", *args],
                    cwd=root,
                    env={"HOME": temp, "LANG": "C.UTF-8", "PATH": os.defpath},
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=8,
                )
                self.assertEqual(result.returncode, status)
                self.assertFalse(result.stderr)
                self.assertNotIn(temp.encode(), result.stdout)
                return json.loads(result.stdout)

            self.assertFalse(invoke(status=1)["ok"])  # Missing maintenance.verify
            (package / "verify.py").write_text("SUITES = ('quick',)\n")
            module = package / "doctor.py"
            code = 'def check(cwd, live): return {"ok": True, "live": live, "revision": 1}\n'
            module.write_text(code)
            stamp = module.stat().st_mtime_ns
            py_compile.compile(
                str(module), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP
            )
            module.write_text(code.replace("1", "2"))
            os.utime(module, ns=(stamp, stamp))
            self.assertEqual(invoke(), {"ok": True, "live": False, "revision": 2})
            self.assertTrue(invoke("--live")["live"])
            self.assertFalse(invoke("--l", status=2)["ok"])


class PrivateInputTests(unittest.TestCase):
    def tty(self, command, payload, *, prefix=b"", interrupt=None):
        with tempfile.TemporaryDirectory() as home:
            master, slave = pty.openpty()
            try:
                before = termios.tcgetattr(slave)
                with subprocess.Popen(
                    [sys.executable, "-IB", ENTRY, command],
                    env={"HOME": home, "LANG": "C.UTF-8", "PATH": os.defpath},
                    cwd=home,
                    stdin=slave,
                    stdout=slave,
                    stderr=slave,
                ) as child:
                    try:
                        self.assertTrue(select.select([master], [], [], 5)[0])
                        notice = os.read(master, 2000)
                        self.assertIn("已关闭回显".encode(), notice)
                        self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
                        if prefix:
                            self.assertEqual(os.write(master, prefix), len(prefix))
                            # A pasted line may arrive in several writes. Even past
                            # the limit the terminal must stay quiet until Enter.
                            self.assertFalse(select.select([master], [], [], 0.3)[0])
                            self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
                        if interrupt:
                            child.send_signal(interrupt)
                        else:
                            os.write(master, payload + b"\n")
                        code = child.wait(timeout=7)
                    finally:
                        if child.poll() is None:
                            child.kill()
                self.assertEqual(termios.tcgetattr(slave), before)
                self.assertTrue(select.select([master], [], [], 3)[0])
                output = os.read(master, 10000)
                self.assertNotIn(payload, output)
                return code, output
            finally:
                os.close(master)
                os.close(slave)

    def test_text_not_echoed(self):
        secret = "sample-only-123"
        data = json.dumps({"reference": secret, "hypothesis": secret + "x"}).encode()
        code, output = self.tty("compare", data)
        self.assertNotIn(secret.encode(), output)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)["insertions"], 1)

    def test_identifier_not_echoed_even_on_failure(self):
        code, output = self.tty("sample", b"c1" * 16)
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(output)["ok"])

    def test_oversize_paste_hides_tail_until_enter(self):
        for command, size in (("sample", 35), ("compare", 65537)):
            with self.subTest(command=command):
                code, output = self.tty(command, b"private-tail", prefix=b"x" * size)
                self.assertEqual(code, 1)
                self.assertFalse(json.loads(output)["ok"])

    def test_oversize_paste_restores_terminal_on_cancel(self):
        for interrupt in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(interrupt=interrupt):
                prefix = b"private" * 5
                code, output = self.tty("sample", prefix, prefix=prefix, interrupt=interrupt)
                self.assertNotEqual(code, 0)
                self.assertFalse(json.loads(output)["ok"])

    def test_invalid_arguments_never_echo_private_values(self):
        identifier = "c1" * 16
        text = "synthetic-private-text"
        for argv in ([identifier], ["sample", identifier], ["compare", text], ["verify", text]):
            with self.subTest(command=argv[0]), tempfile.TemporaryDirectory() as home:
                result = subprocess.run(
                    [sys.executable, "-IB", ENTRY, *argv],
                    cwd=home,
                    env={"HOME": home, "LANG": "C.UTF-8", "PATH": os.defpath},
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    timeout=8,
                )
                self.assertEqual(result.returncode, 2)
                self.assertNotIn(argv[-1].encode(), result.stdout + result.stderr)
                report = json.loads(result.stdout)
                self.assertFalse(report["ok"])
                self.assertIn("标准输入", report["hint"])
                self.assertIn("--help", report["hint"])

    def test_short_circuit_bad_input_and_non_echo(self):
        payload = b"private-placeholder" * 3
        for command in ("sample", "compare"):
            with tempfile.TemporaryDirectory() as home:
                result = subprocess.run(
                    [sys.executable, "-IB", ENTRY, command],
                    cwd=home,
                    env={"HOME": home, "LANG": "C.UTF-8", "PATH": os.defpath},
                    input=payload,
                    capture_output=True,
                    timeout=8,
                )
            self.assertNotIn(b"private", result.stdout + result.stderr)
            self.assertEqual(result.returncode, 1)
            self.assertFalse(json.loads(result.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()
