"""Regression checks for disposable test profiles. Never run a suite recursively."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from maintenance import verify  # noqa: E402


RELEASE_LOG = "\n".join(f"PASS phase {i}" for i in range(1, 5))


class VerificationTests(unittest.TestCase):
    def test_environment_is_allowlisted_not_inherited(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.dict(
                os.environ,
                {
                    "HOME": "/home/private",
                    "CODEX_HOME": "/secret/profile",
                    "VOICE_TEST_SAMPLES": "/private/recordings",
                    "VOICE_TEST_SPEAKER_ARCHIVES": "/private/reference",
                    "CODEX_THREAD_ID": "sensitive",
                    "NODE_OPTIONS": "--require=unsafe",
                    "PYTHONPATH": "unsafe",
                    "DISPLAY": ":0",
                    "OPENAI_API_KEY": "sensitive",
                },
            ),
        ):
            root = Path(temp)
            env = verify._environment(root)
            for key in ("HOME", "CODEX_HOME", "TMPDIR", "XDG_DATA_HOME", "XDG_RUNTIME_DIR"):
                target = Path(env[key])
                self.assertEqual(target.parent, root)
                self.assertEqual(target.stat().st_mode & 0o777, 0o700)
            self.assertEqual(env["HTTPS_PROXY"], "http://127.0.0.1:9")
            self.assertIn("127.0.0.1", env["NO_PROXY"])
            self.assertIn("node_modules", env["NODE_PATH"])
            self.assertNotRegex(json.dumps(env), "private|unsafe|sensitive|secret|DISPLAY")

    def test_full_plan_includes_browser_transport_and_long_audio(self):
        jobs = {row[0]: row[1:] for row in verify._plan("full")}
        test_dir = Path(__file__).resolve().parent
        required = {"tests/" + path.name for path in test_dir.glob("test_*.cjs")}
        self.assertEqual(required, {job[1] for job in jobs.values() if job[0] == "node"})
        self.assertIn("--long", jobs["native"])
        self.assertIn("--long", jobs["tools"])
        self.assertIn("--fixture-hook", jobs["tools"])
        self.assertIn("--faults", jobs["faults"])
        self.assertIn("--pcm", jobs["lifecycle"])
        self.assertIn("discover", jobs["unittest"])
        self.assertIn("privacy", jobs)
        self.assertIn("tests/test_maint_windows.py", jobs["windows"])
        self.assertIn("tests/test_maint_release.py", jobs["release"])
        self.assertEqual(len(list(verify._plan("release"))), 1)
        quick = {row[0]: row[1:] for row in verify._plan("quick")}
        self.assertNotIn("composer", quick)
        self.assertIn("ComposerBridgeTest", quick["bridge"])
        self.assertIn(
            "VoiceprintState.test_short_probes_cannot_undo_a_rejected_middle_window",
            quick["speaker"],
        )
        self.assertIn(
            "NativeClose.test_each_followup_needs_its_own_model_settings", quick["receipts"]
        )
        self.assertEqual(len(jobs), len(list(verify._plan("full"))))
        for job in jobs.values():
            self.assertIn(job[0], {"python3", "node"})
            self.assertNotIn("--no-sandbox", job)
            self.assertNotIn("--wav", job)

    def test_invalid_nested_or_stale_plan_never_launches_tests(self):
        with patch.object(verify, "_invoke", side_effect=AssertionError):
            with self.assertRaises(ValueError):
                verify.run("full; echo bad")
            with patch.dict(os.environ, VOICE_VERIFY_CHILD="1"):
                self.assertFalse(verify.run("unit")["ok"])
            with (
                patch.dict(os.environ, {}, clear=True),
                patch.object(verify, "sources", side_effect=ValueError("private path")),
            ):
                result = verify.run("quick")
                self.assertFalse(result["ok"])
                self.assertNotIn("private", json.dumps(result))

    def test_each_planned_job_has_one_evidence_format(self):
        planned = {job[0] for suite in verify.SUITES for job in verify._plan(suite)}
        phases = set(verify.CHECKPOINTS)
        self.assertTrue(verify.UNITTEST_JOBS.isdisjoint(phases))
        self.assertNotIn("capture", verify.UNITTEST_JOBS | phases)
        self.assertEqual(planned, verify.UNITTEST_JOBS | phases | {"capture"})
        self.assertTrue(all(count > 0 for count in verify.CHECKPOINTS.values()))

    def test_reviewed_checkpoint_totals_reject_missing_and_extra_phases(self):
        for name, count in verify.CHECKPOINTS.items():
            if name in {"adapter", "quality", "matching", "edges"}:
                continue  # These jobs also require specific labels and metrics.
            with self.subTest(name=name):
                phases = [f"PASS phase {i}" for i in range(count + 1)]
                for size in (count - 1, count, count + 1):
                    result = verify._result(name, 0, "\n".join(phases[:size]))
                    self.assertEqual(result["ok"], size == count)
        self.assertEqual(verify.CHECKPOINTS["lifecycle"], 11)
        self.assertEqual(verify.CHECKPOINTS["composer"], 241)
        self.assertEqual(verify.CHECKPOINTS["races"], 102)
        self.assertEqual(verify.CHECKPOINTS["start"], 12)
        self.assertEqual(verify.CHECKPOINTS["panel_capture"], 6)

    def test_panel_faults_require_all_shared_capture_phases_and_three_host_checks(self):
        capture = [f"PASS capture {i}" for i in range(6)]
        faults = [f"PASS host {i}" for i in range(3)]
        self.assertTrue(verify._result("panel_capture", 0, "\n".join(capture))["ok"])
        complete = capture + faults
        for output in (capture[:2] + faults, complete[:-1], complete + ["PASS extra"],
                       complete[:-1] + [capture[0]], complete + ["FAIL host"]):
            with self.subTest(output=output):
                self.assertFalse(verify._result("faults", 0, "\n".join(output))["ok"])
        self.assertTrue(verify._result("faults", 0, "\n".join(complete))["ok"])

    def test_quick_rejects_success_for_only_one_of_several_selected_tests(self):
        quick = {name: argv for name, *argv in verify._plan("quick")}
        for name in ("speaker", "codec", "receipts"):
            with self.subTest(job=name):
                argv = quick[name]
                count = sum(".test_" in arg for arg in argv)
                self.assertGreater(count, 1)
                partial = "Ran 1 test in 0.01s\n\nOK\n"
                complete = f"Ran {count} tests in 0.01s\n\nOK\n"
                self.assertFalse(verify._result(name, 0, partial, argv=argv)["ok"])
                self.assertTrue(verify._result(name, 0, complete, argv=argv)["ok"])

    def test_long_recording_jobs_require_the_extra_case(self):
        short = {name: argv for name, *argv in verify._plan("transport")}
        full = {name: argv for name, *argv in verify._plan("full")}
        for name, count in (("native", 7), ("tools", 6)):
            with self.subTest(job=name):
                standard = "".join(f"  PASS case {i}\n" for i in range(count))
                extended = standard + "  PASS long\n"
                self.assertTrue(verify._result(name, 0, standard, argv=short[name])["ok"])
                self.assertFalse(verify._result(name, 0, standard, argv=full[name])["ok"])
                self.assertTrue(verify._result(name, 0, extended, argv=full[name])["ok"])

    def test_unit_and_full_discover_new_python_tests(self):
        def discovery(suite):
            return next(argv for name, *argv in verify._plan(suite) if name == "unittest")

        argv = discovery("unit")
        self.assertEqual(argv, discovery("full"))
        for suite in verify.SUITES:
            for name, *args in verify._plan(suite):
                if name in verify.UNITTEST_JOBS:
                    with self.subTest(suite=suite, name=name):
                        self.assertIn("-u", args)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = verify._environment(root)
            tests = root / "tests"
            tests.mkdir()
            fixture = (
                "import unittest\n"
                "class Fixture(unittest.TestCase):\n"
                "    def test_case(self):\n"
                "        print('private diagnostic')\n"
                "        self.assertTrue({})\n"
            )
            for filename, passing, count in (("test_initial.py", True, 1), ("test_new.py", False, 2)):
                (tests / filename).write_text(fixture.format(passing))
                row = verify._result("unittest", *verify._invoke(argv, root, env, 10))
                self.assertEqual(row["tests"], count)
                self.assertEqual(row["ok"], passing)
                self.assertNotIn("private", json.dumps(row))
            self.assertFalse((tests / "__pycache__").exists())

    def test_adapter_must_complete_even_if_an_unresolved_save_lets_node_exit(self):
        project = Path(__file__).resolve().parents[1]
        script = project / "tests/test_local_voice.cjs"
        source = project / "desktop/transport.js"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            env = verify._environment(root)
            stalled = root / "stalled.js"
            stalled.write_text(source.read_text() + """
const makeAdapter = localVoice;
localVoice = options => ({
  ...makeAdapter(options),
  save() { return new Promise(() => {}); }
});
""")
            code, log = verify._invoke(["node", script, source], root, env, 10)
            complete = verify._result("adapter", code, log)
            self.assertTrue(complete["ok"])
            self.assertEqual(complete["checkpoints"], 4)
            code, partial = verify._invoke(["node", script, stalled], root, env, 10)
            self.assertIsNotNone(code)
            self.assertEqual(partial.splitlines(), log.splitlines()[:1])
            with self.subTest(check="pending save must set a failing exit code"):
                self.assertNotEqual(code, 0)
            # Neither a repeated initial checkpoint nor the final line alone suffices.
            last = log.splitlines()[-1]
            for bad in (
                partial, partial * 4, partial * 3 + last, last, partial + log,
                "\n".join(reversed(log.splitlines())),
            ):
                with self.subTest(output=bad):
                    self.assertFalse(verify._result("adapter", 0, bad)["ok"])

    def test_incomplete_checkpoints_cannot_pass_as_success(self):
        self.assertFalse(verify._result("release", 0, RELEASE_LOG + "\nFAIL final phase")["ok"])
        for name in ("release", "labels", "first", "panel_capture"):
            with self.subTest(name=name):
                self.assertFalse(verify._result(name, 0, "PASS first phase\n")["ok"])
                self.assertFalse(verify._result(name, 0, "PASS first phase\n" * 6)["ok"])
                self.assertFalse(verify._result(name, 0, "Ran 1 test in 0.01s\nOK\n")["ok"])
        # Live and restarted drafts deliberately repeat three phases.
        draft = "PASS open\nPASS send\nPASS verify\n"
        self.assertTrue(verify._result("first", 0, draft * 2)["ok"])

    def test_isolated_copy_removed_and_summary_does_not_quote_output(self):
        observed = []
        snapshot = {"tests/test_case.py": b"pass", "desktop/launch.py": b"pass"}
        jobs = [job for job in verify._plan("quick") if job[0] in {"bridge", "codec", "labels"}]

        def invoke(argv, root, env, timeout):
            observed.append(root)
            self.assertEqual((root / "tests/test_case.py").read_bytes(), b"pass")
            self.assertTrue(os.access(root / "desktop/launch.py", os.X_OK))
            self.assertFalse((root / ".git").exists())
            self.assertEqual(Path(env["HOME"]).parent, root.parent)
            self.assertGreater(timeout, 0)
            if len(observed) == 1:
                return 1, 'File "/tmp/private/test_case.py", line 3\nAssertionError: secret payload42'
            if len(observed) == 2:
                return None, "sensitive"
            labels = [
                f"PASS: {field} alone preserves clip IDs and order."
                for field in ("text", "uri", "name")
            ]
            labels.append("PASS: library controls and confirmation details are linked to their labels.")
            labels.append("PASS: consistent per-clip audio estimates and first-frame diagnostics.")
            return 0, "\n".join(labels)

        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(verify, "sources", return_value=snapshot),
            patch.object(verify, "_plan", return_value=jobs),
            patch.object(verify, "_invoke", side_effect=invoke),
        ):
            result = verify.run("quick")
        self.assertFalse(observed[0].parent.exists())
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed"], 2)
        self.assertEqual(result["fingerprint"], verify.fingerprint(snapshot))
        self.assertEqual(result["results"][0]["locations"], ["test_case.py:3"])
        for row in result["results"][:2]:
            self.assertEqual(
                row["rerun"],
                'python3 -IB "${root:?请先定位源码根目录}/maintain.py" verify quick',
            )
        self.assertEqual(result["results"][1]["error"], "timeout")
        self.assertNotRegex(json.dumps(result), "private|secret|sensitive|payload42")

    def test_stale_results_are_reported_separately(self):
        calls = []
        jobs = [job for job in verify._plan("unit") if job[0] == "unittest"]
        with (
            patch.dict(os.environ, {}, clear=True),
            patch.object(verify, "sources", side_effect=[{"test.py": b"a"}, {"test.py": b"b"}]),
            patch.object(verify, "_plan", return_value=jobs),
            patch.object(verify, "_invoke", return_value=(0, "Ran 1 test in 0.001s\n\nOK\n")),
        ):
            report = verify.run("unit", progress=calls.append)
        self.assertEqual(len(calls), report["passed"])
        self.assertTrue(report["source_changed"])
        self.assertFalse(report["ok"])
        self.assertEqual(report["failed"], 0)

    def test_audio_suite_measures_only_known_synthetic_cases(self):
        plan = dict((job[0], job[1:]) for job in verify._plan("audio"))
        self.assertIn("audio", verify.SUITES)
        self.assertEqual(
            set(plan), {"capture", "panel_capture", "vad", "codec", "speaker", "quality", "edges"}
        )
        self.assertIn("--edges", plan["edges"])
        self.assertIn("edges", {job[0] for job in verify._plan("full")})
        self.assertNotIn("edges", {job[0] for job in verify._plan("quick")})
        self.assertIn("--capture-only", plan["panel_capture"])
        for group in ("VoiceprintState", "VoiceprintPersistence", "SpeakerFileIdentity"):
            self.assertIn(group, plan["speaker"])
        self.assertNotIn("VoiceprintIntegration", plan["speaker"])
        for suite in ("quick", "full"):
            names = [job[0] for job in verify._plan(suite)]
            self.assertIn("quality", names)
        rows = [f"PASS AUDIO {case} 4435 2180 2180 4176 9980" for case in ("speech", "quiet", "pause")]
        log = "private arbitrary phrase\n" + "\n".join(rows)
        measured = verify._result("quality", 0, log)
        self.assertTrue(measured["ok"])
        self.assertNotIn("private", json.dumps(measured))
        self.assertEqual(measured["samples"]["speech"]["bytes"], 4176)
        self.assertEqual(measured["samples"]["quiet"]["envelope_r"], 0.998)
        self.assertFalse(verify._result("quality", 0, "PASS")["ok"])
        self.assertFalse(verify._result("quality", 0, log + "\n" + rows[1])["ok"])
        self.assertFalse(verify._result("quality", 0, log.replace("9980", "10001"))["ok"])
        for metrics in (
            "0 0 0 0 0",
            "4435 2180 2180 4176 9699",
            "2179 2180 2180 4176 9980",
            "4435 2180 2181 4176 9980",
            "4435 2180 2180 0 9980",
        ):
            with self.subTest(metrics=metrics):
                bad = log.replace("4435 2180 2180 4176 9980", metrics, 1)
                self.assertFalse(verify._result("quality", 0, bad)["ok"])

    def test_model_fixture_copies_only_pinned_binaries_and_checks_ownership(self):
        from hashlib import sha256

        with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
            import measure_audio
            from test_speaker import installer

        names = {"test-model": (4, sha256(b"test").hexdigest())}
        with tempfile.TemporaryDirectory() as base, patch.object(installer, "FILES", names):
            root = Path(base)
            source = root / installer.NAME
            source.mkdir(mode=0o700)
            marker = root / installer.PROFILE
            marker.write_bytes(b"never copy")
            fixture = source / "test-model"
            fixture.write_bytes(b"test")
            fixture.chmod(0o600)

            def stage(name):
                dest = root / name
                dest.mkdir(mode=0o700)
                measure_audio._stage_model(source, dest, installer)
                return dest

            copied = stage("good")
            self.assertEqual(list(copied.iterdir()), [copied / installer.NAME])
            self.assertEqual((copied / installer.NAME / fixture.name).read_bytes(), b"test")
            fixture.write_bytes(b"bad!")
            with self.assertRaises(ValueError):
                stage("wrong-hash")
            fixture.write_bytes(b"test")
            (root / "link").hardlink_to(fixture)
            with self.assertRaises(ValueError):
                stage("hard-link")
            fixture.unlink()
            fixture.symlink_to(marker)
            with self.assertRaises(OSError):
                stage("sym-link")
            self.assertEqual(marker.read_bytes(), b"never copy")

    def test_component_check_is_explicit_and_summary_is_bounded(self):
        self.assertIn("speaker", verify.SUITES)
        jobs = {row[0]: row[1:] for row in verify._plan("speaker")}
        self.assertEqual(set(jobs), {"matching"})
        self.assertIn("--speaker", jobs["matching"])
        for suite in ("full", "quick", "audio"):
            self.assertNotIn("matching", {row[0] for row in verify._plan(suite)})
        log = "private text\nPASS MATCH own 913\nPASS MATCH other 19\nPASS MATCH short 19"
        row = verify._result("matching", 0, log)
        self.assertTrue(row["ok"])
        self.assertEqual(row["extra_ms"], {"own": 913, "other": 19, "short": 19})
        self.assertNotIn("private", json.dumps(row))
        for bad in (log.replace("913", "30"), log.replace("19", "680"), log + "\nPASS MATCH short 1"):
            self.assertFalse(verify._result("matching", 0, bad)["ok"])
        missing = verify._result("matching", 4, "private text")
        self.assertEqual(missing["error"], "speaker_component_unavailable")
        self.assertNotIn("private", json.dumps(missing))

    def test_only_explicit_matching_job_gets_the_fixed_component_location(self):
        def invoke(argv, root, env, timeout):
            if "--speaker" in argv:
                self.assertEqual(
                    Path(env["VOICE_VERIFY_COMPONENT"]),
                    Path.home() / ".local/share/voice-notes-speaker/campplus-v1",
                )
                self.assertNotEqual(env["HOME"], str(Path.home()))
                return 0, "PASS MATCH own 913\nPASS MATCH other 9\nPASS MATCH short 5"
            self.assertNotIn("VOICE_VERIFY_COMPONENT", env)
            return 0, RELEASE_LOG

        with (
            patch.dict(os.environ, {"VOICE_VERIFY_COMPONENT": "ignored", "VOICE_VERIFY_CHILD": ""}),
            patch.object(verify, "sources", return_value={"tests/test_case.py": b"pass"}),
            patch.object(verify, "_invoke", side_effect=invoke),
        ):
            self.assertTrue(verify.run("speaker")["ok"])
            self.assertTrue(verify.run("release")["ok"])

    def test_word_energy_report_requires_both_positions_and_consistent_counts(self):
        prefix = "PASS EDGES head 640 640 0"
        suffix = "PASS EDGES tail 640 640 0"
        report = verify._result("edges", 0, "\n".join([prefix, "private text", suffix]))
        self.assertTrue(report["ok"])
        self.assertNotIn("private", json.dumps(report))
        self.assertEqual(report["energy"]["head"]["total"], 640)
        self.assertEqual(report["energy"]["tail"]["at_least_98pct"], 640)
        self.assertEqual(report["energy"]["tail"]["below_5pct"], 0)
        for other in (prefix, "", suffix.replace("640 0", "640 1"), suffix.replace("640", "600")):
            self.assertFalse(verify._result("edges", 0, prefix + "\n" + other)["ok"])
        self.assertFalse(verify._result("edges", 0, "\n".join([prefix, suffix, suffix]))["ok"])

    def test_word_loss_fails_release_and_exposes_only_the_fixed_numeric_results(self):
        for code in (0, 1):
            row = verify._result(
                "edges", code,
                "PASS EDGES head 640 639 0\nFAIL EDGES tail 640 548 41\n"
                "AssertionError: private content",
            )
            self.assertFalse(row["ok"])
            self.assertEqual(row["energy"]["head"]["at_least_98pct"], 639)
            self.assertEqual(row["energy"]["tail"]["below_5pct"], 41)
            self.assertNotIn("private", json.dumps(row))
        old = verify._result("edges", 0, "PASS EDGES head 640 640 0\nPASS EDGES tail 640 639 0")
        self.assertFalse(old["ok"])
        self.assertEqual(old["error"], "edge_energy_regression")

    def test_quick_checks_recovered_audio_and_speaker_limits(self):
        quick = {row[0]: row[1:] for row in verify._plan("quick")}
        for name in (
            "recovered_words_need_independent_strong_speaker_evidence",
            "replacement_rejects_stale_forget_and_uninstall",
            "only_uninstall_accepts_confirmed_absence",
        ):
            self.assertIn("VoiceprintState.test_" + name, quick["speaker"])
        for name in (
            "envelope_inside_soft_word_and_noise_guard",
            "padded_bounds_can_start_in_reverse_order",
            "verified_join_never_exceeds_the_file_limit",
            "matcher_receives_marks_in_the_same_order_as_the_audio",
        ):
            self.assertIn("Engine.test_" + name, quick["codec"])

    def test_failure_type_comes_from_the_exception_line(self):
        log = ("diagnostic example FileNotFoundError\n"
               '  File "/private/test_voice_core.py", line 135, in test_fixture\n'
               "AssertionError: private content\nFAILED (failures=1)\n")
        row = verify._result("unittest", 1, log)
        self.assertEqual(row["error"], "AssertionError")
        self.assertEqual(row["locations"], ["test_voice_core.py:135"])
        self.assertNotIn("private", json.dumps(row))

    def test_traceback_and_skip_identifiers_do_not_echo_clip_ids(self):
        token = "a1" * 16
        trace = (
            'File "/tmp/test_voice_core.py", line 135\n'
            f'File "/tmp/test_{token}.py", line 2\n'
            f"    at /tmp/test_{token}.cjs:3:1\n"
            "AssertionError"
        )
        failure = verify._result("unittest", 1, trace)
        self.assertIn("test_voice_core.py:135", failure["locations"])
        with self.subTest(report="traceback"):
            self.assertNotIn(token, json.dumps(failure))
        skipped = (
            f"test_{token} (test_case.Helper) ... skipped 'private'\n"
            "test_fixture (test_case.Helper) ... skipped 'private'\n"
            "Ran 3 tests in 1s\nOK (skipped=2)"
        )
        result = verify._result("unittest", 0, skipped)
        self.assertTrue(result["ok"])
        self.assertEqual(result["skipped"], 2)
        self.assertIn("test_fixture", result["skip_ids"])
        self.assertNotIn(token, json.dumps(result))

    def test_report_exposes_only_names_from_the_reviewed_test_sources(self):
        snapshot = {"tests/test_case.py": b"class Helper:\n    def test_fixture(self):\n        pass"}
        report = (
            "test_fixture (test_case.Helper) ... skipped 'synthetic'\n"
            "test_private_content (test_case.Helper) ... skipped 'synthetic'\n"
            "Ran 3 tests in 1s\nOK (skipped=2)"
        )
        failure = (
            'File "/tmp/test_case.py", line 3\n'
            "RuntimeError: /tmp/test_private_content.cjs:2:1"
        )
        with (
            patch.dict(os.environ, VOICE_VERIFY_CHILD=""),
            patch.object(verify, "sources", return_value=snapshot),
            patch.object(verify, "_plan", return_value=[("unittest", "python3"), ("labels", "node")]),
            patch.object(verify, "_invoke", side_effect=[(0, report), (1, failure)]),
        ):
            result = verify.run("unit")
        self.assertEqual(result["skipped"], 2)
        self.assertEqual(result["results"][0]["skip_ids"], ["test_fixture"])
        self.assertEqual(result["results"][1]["locations"], ["test_case.py:3"])
        self.assertNotIn("private_content", json.dumps(result))

    def test_invalid_large_counts_are_reported_without_raising(self):
        huge = "3" * 5000
        for name, output in (
            ("unittest", f"Ran {huge} tests in 1s\nOK"),
            ("unittest", f"Ran 3 tests in 1s\nOK (skipped={huge})"),
            ("capture", f"# tests {huge}\n# skipped 0"),
        ):
            with self.subTest(name=name):
                result = verify._result(name, 0, output)
                self.assertFalse(result["ok"])
                self.assertNotIn(huge, json.dumps(result))

    def test_panel_hint_is_allowlisted(self):
        report = verify._result("panel", 1, "PANEL_CHECK too_short\nother private message")
        self.assertFalse(report["ok"])
        self.assertEqual(report["panel"], "too_short")
        self.assertNotIn("private", json.dumps(report))
        other = verify._result("panel", 1, "PANEL_CHECK nobody_should_see_this")
        self.assertNotIn("panel", other)

    def test_start_uses_first_known_failure_and_hides_diagnostics(self):
        for code in ("missed_click", "permission", "starting", "interrupted", "invalid_clock",
                     "first_frame", "clock_stalled", "device_wait", "startup_timeout"):
            with self.subTest(code=code):
                report = verify._result(
                    "start", 1, f"PANEL_CHECK {code}\nPANEL_CHECK unknown\nprivate notice"
                )
                self.assertEqual(report["panel"], code)
                self.assertNotIn("private", json.dumps(report))

    def test_no_silent_pass_and_skip_reporting(self):
        self.assertFalse(verify._result("unittest", 0, "finished")["ok"])
        report = (
            "test_fixture (test_case.Helper) ... skipped 'private'\n"
            "Ran 2 tests in 1s\nOK (skipped=1)"
        )
        result = verify._result("unittest", 0, report)
        self.assertTrue(result["ok"])
        self.assertEqual(result["tests"], 2)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["skip_ids"], ["test_fixture"])
        self.assertNotIn("private", json.dumps(result))
        for bad in (
            "PASS setup complete",
            "Ran 1 test in 1s",
            "Ran 1 test in .s\nOK",
            "Ran 1 test in 0.1s\nOK\nunexpected trailing output",
            "Ran 1 test in 1s\nFAILED (failures=1)",
            "Ran 0 tests in 1s\nOK",
            "Ran 9 tests in 1s\nOK\nRan 0 tests in 1s\nOK",
            report.replace("skipped=1", "skipped=2"),
        ):
            with self.subTest(output=bad):
                self.assertFalse(verify._result("unittest", 0, bad)["ok"])

    def test_failed_jobs_keep_test_and_skip_totals_in_the_suite(self):
        snapshot = {
            "tests/test_fixture.py": (
                b"import unittest\n"
                b"class Fixture(unittest.TestCase):\n"
                b"    @unittest.skip('private reason')\n"
                b"    def test_optional(self): pass\n"
                b"    def test_required(self): self.fail('private reason')\n"
            ),
            "tests/test_capture.cjs": (
                b"const test = require('node:test');\n"
                b"test.skip('optional', () => {});\n"
                b"test('required', () => { throw Error('private reason'); });\n"
            ),
        }
        jobs = [job for job in verify._plan("unit") if job[0] in ("unittest", "capture")]
        with (
            patch.dict(os.environ, VOICE_VERIFY_CHILD=""),
            patch.object(verify, "sources", return_value=snapshot),
            patch.object(verify, "_plan", return_value=jobs),
        ):
            report = verify.run("unit")
        self.assertFalse(report["ok"])
        self.assertEqual(report["failed"], 2)
        self.assertEqual(report["skipped"], 2)
        self.assertNotIn("private", json.dumps(report))
        for row in report["results"]:
            self.assertEqual(row["tests"], 2)
            self.assertEqual(row["skipped"], 1)
            if row["name"] == "unittest":
                self.assertEqual(row["skip_ids"], ["test_optional"])

    def test_failure_details_do_not_turn_into_success_even_at_exit_zero(self):
        # Node's spec reporter prints failing-test details after the counters.
        cases = (
            ("unittest", "Ran 3 tests in 1s\n\nFAILED (errors=1, skipped=1)\n"),
            ("capture", "ℹ tests 3\nℹ suites 0\nℹ pass 1\nℹ fail 1\nℹ cancelled 0\n"
                        "ℹ skipped 1\nℹ todo 0\nℹ duration_ms 5.2\n\n✖ failing tests:\nprivate"),
        )
        for name, output in cases:
            with self.subTest(name=name):
                result = verify._result(name, 0, output)
                self.assertFalse(result["ok"])
                self.assertEqual(result.get("tests"), 3)
                self.assertEqual(result.get("skipped"), 1)
                self.assertNotIn("private", json.dumps(result))

    def test_node_needs_complete_consistent_totals_in_both_reporters(self):
        summary = (
            "# tests 2\n# suites 0\n# pass 2\n# fail 0\n# cancelled 0\n"
            "# skipped 0\n# todo 0\n# duration_ms 2.51\n"
        )
        for prefix in ("#", "ℹ"):
            log = summary.replace("#", prefix)
            complete = verify._result("capture", 0, log)
            self.assertTrue(complete["ok"])
            self.assertEqual(complete["tests"], 2)
            self.assertEqual(complete["skipped"], 0)
            mixed = log.replace("pass 2", "pass 1").replace("skipped 0", "skipped 1")
            self.assertTrue(verify._result("capture", 0, mixed)["ok"])
            # Tests and skipped counts alone cannot establish successful completion.
            for bad in (
                "PASS partial",
                log + log,
                log + "\n✖ failing tests:\n",
                f"{prefix} tests 2\n{prefix} skipped 0",
                log.replace("pass 2", "pass 0").replace("skipped 0", "skipped 2"),
                log.replace("pass 2", "pass 1"),
                log.replace("pass 2", "pass 1").replace("fail 0", "fail 1"),
                log.replace("pass 2", "pass 1").replace("cancelled 0", "cancelled 1"),
                log.replace("pass 2", "pass 1").replace("todo 0", "todo 1"),
                log.replace("2.51", ".."),
                log.split(prefix + " duration")[0],
            ):
                with self.subTest(output=bad):
                    self.assertFalse(verify._result("capture", 0, bad)["ok"])

    def test_release_timeout_removes_fixture_with_the_verification_directory(self):
        # Redirect even a hard-coded /tmp to our disposable fixture. Stop at
        # the first dependency, before any installer, app or CLI can start.
        child = """
import os, runpy, signal, sys, tempfile, types
def stall(base, verbose):
    (base / 'marker').touch()
    print('managed' if base.is_relative_to(os.environ['TMPDIR']) else 'outside', flush=True)
    signal.pause()
temporary = tempfile.TemporaryDirectory
def redirect(*args, **kwargs):
    if str(kwargs.get('dir')) == '/tmp':
        kwargs['dir'] = sys.argv[2]
    return temporary(*args, **kwargs)
tempfile.TemporaryDirectory = redirect
sys.modules['test_plugin'] = types.SimpleNamespace(IsolatedServer=stall, require=None)
runpy.run_path(sys.argv[1], run_name='__main__')
"""
        invoke = verify._invoke
        project = Path(__file__).resolve().parents[1]
        files = ("tests/test_maint_release.py", "maintenance/__init__.py", "maintenance/bundle.py")
        snapshot = {name: (project / name).read_bytes() for name in files}
        markers = []

        def timeout(argv, root, env, limit):
            cmd = [sys.executable, "-IB", "-c", child, root / argv[-1], outside]
            code, log = invoke(cmd, root, env, 1)
            self.assertIsNone(code)
            markers.append(log.strip())
            return code, log

        with (
            tempfile.TemporaryDirectory() as outside,
            patch.dict(os.environ, VOICE_VERIFY_CHILD=""),
            patch.object(verify, "sources", return_value=snapshot),
            patch.object(verify, "_invoke", side_effect=timeout),
        ):
            report = verify.run("release")
            self.assertEqual(report["results"][0]["error"], "timeout")
            self.assertFalse(any(Path(outside).iterdir()))
            self.assertEqual(markers, ["managed"])

    def test_real_subprocess_timeout_uses_only_its_own_process_group(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            code, _ = verify._invoke(
                [sys.executable, "-IB", "-c", "import time; time.sleep(10)"],
                root,
                verify._environment(root),
                0.1,
            )
            self.assertIsNone(code)

    def test_timeout_stops_remaining_group_after_leader_exits_on_term(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch.object(subprocess, "Popen") as start,
            patch.object(os, "killpg") as kill_group,
        ):
            child = start.return_value.__enter__.return_value
            child.pid = 2**31 - 1
            child.poll.side_effect = lambda: -signal.SIGTERM if kill_group.called else None

            def wait(timeout=None):
                if kill_group.called:
                    return -signal.SIGTERM
                raise subprocess.TimeoutExpired("fixture", timeout)

            child.wait.side_effect = wait
            root = Path(temp)
            code, _ = verify._invoke(["fixture"], root, verify._environment(root), 1)
            self.assertIsNone(code)
            self.assertTrue(start.call_args.kwargs["start_new_session"])
            self.assertEqual({call.args[0] for call in kill_group.call_args_list}, {child.pid})
            kill_group.assert_any_call(child.pid, signal.SIGKILL)

    def test_completed_leader_cannot_leave_its_test_processes_running(self):
        for status in (0, 1):
            with (
                self.subTest(status=status),
                tempfile.TemporaryDirectory() as temp,
                patch.object(subprocess, "Popen") as start,
                patch.object(os, "killpg") as kill_group,
            ):
                child = start.return_value.__enter__.return_value
                child.pid = 1234
                child.wait.return_value = status
                root = Path(temp)
                code, _ = verify._invoke(["fixture"], root, verify._environment(root), 1)
                self.assertEqual(code, status)
                self.assertTrue(start.call_args.kwargs["start_new_session"])
                kill_group.assert_called_once_with(child.pid, signal.SIGKILL)


if __name__ == "__main__":
    unittest.main()
