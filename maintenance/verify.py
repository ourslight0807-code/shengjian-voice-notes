"""Run reviewed synthetic tests in a private copy with a fresh process environment.

The integration fixtures use loopback models and browser fake devices. Only
reviewed code should run here. Proxy settings alone cannot isolate the network.
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time

from .bundle import fingerprint, sources

SUITES = ("quick", "audio", "speaker", "unit", "desktop", "transport", "release", "full")
HOST = "/usr/lib/chatgpt/resources"
PY = ("python3", "-I", "-B")
# Normal print() diagnostics must precede unittest's final stderr summary in
# the combined log. -I ignores PYTHONUNBUFFERED, so set -u on these jobs.
TEST_PY = (*PY, "-u")
JS = (
    ("capture", "node", "tests/test_capture.cjs"),
    ("adapter", "node", "tests/test_local_voice.cjs"),
    ("labels", "node", "tests/test_clip_labels.cjs", "."),
)
BROWSER = (
    ("composer", "node", "tests/test_desktop_inline.cjs", "."),
    ("races", "node", "tests/test_races.cjs", "."),
    ("start", "node", "tests/test_start.cjs", "."),
    ("panel", "node", "tests/test_panel.cjs", ".", "--edges"),
    ("touch", "node", "tests/test_panel.cjs", ".", "--text", "--compact", "--touch", "--noecho"),
    ("faults", "node", "tests/test_panel.cjs", ".", "--faults"),
    ("legacy", "node", "tests/test_panel.cjs", ".", "--legacy"),
)
UNITTEST_JOBS = {"bridge", "codec", "receipts", "speaker", "unittest", "vad"}
# Update these totals when adding/removing PASS lines in integration scripts.
# Both transport jobs run one additional case with --long.
# --faults runs the same capture suite as --capture-only, then three host scenarios.
PANEL_CAPTURE_PHASES = 6
CHECKPOINTS = {
    "quality": 3, "matching": 3, "edges": 2, "adapter": 4, "labels": 5,
    "composer": 241, "races": 102, "start": 12, "panel": 5, "panel_capture": PANEL_CAPTURE_PHASES,
    "touch": 1, "faults": PANEL_CAPTURE_PHASES + 3, "legacy": 1, "release": 4, "windows": 6,
    "discovery": 1, "catalog": 4, "first": 6, "native": 7, "shared": 4,
    "tools": 6, "lifecycle": 11, "privacy": 1,
}
ADAPTER_CHECKS = [
    "PASS local enrollment boundaries and versioned voice removal",
    "PASS full-take negotiation, explicit flags and uncut duration checks",
    "PASS model filtering, unknown or incomplete model fallback, pagination",
    "PASS isolation, status, path, draft guard, owner and app-only protections",
]


def _plan(suite):
    if suite == "speaker":
        yield ("matching", *PY, "tests/measure_audio.py", "--speaker")
    if suite in ("quick", "audio", "full"):
        yield ("quality", *PY, "tests/measure_audio.py")
    if suite in ("audio", "full"):
        yield ("edges", *PY, "tests/measure_audio.py", "--edges")
    if suite == "audio":
        yield JS[0]
        yield ("panel_capture", "node", "tests/test_panel.cjs", ".", "--capture-only")
        yield ("vad", *TEST_PY, "tests/test_voice_vad.py", "-v")
        yield ("codec", *TEST_PY, "tests/test_voice_core.py", "-v", "Engine")
        yield (
            "speaker", *TEST_PY, "tests/test_speaker.py", "-v",
            "VoiceprintState", "VoiceprintPersistence", "SpeakerFileIdentity",
        )
    if suite == "quick":
        yield ("bridge", *TEST_PY, "tests/test_desktop_install.py", "-v", "ComposerBridgeTest")
        yield (
            "speaker",
            *TEST_PY,
            "tests/test_speaker.py",
            "-v",
            "VoiceprintState.test_short_probes_cannot_undo_a_rejected_middle_window",
            "VoiceprintState.test_weak_or_inconclusive_short_probes_preserve_matching_speech",
            "VoiceprintState.test_recovered_words_need_independent_strong_speaker_evidence",
            "VoiceprintState.test_faint_correction_needs_matching_middle_too",
            "VoiceprintState.test_replacement_rejects_stale_forget_and_uninstall",
            "VoiceprintState.test_only_uninstall_accepts_confirmed_absence",
        )
        yield (
            "codec",
            *TEST_PY,
            "tests/test_voice_core.py",
            "-v",
            "Engine.test_pauses_are_trimmed_playable_and_size_limited",
            "Engine.test_full_preserves_pcm_silence_edges_and_short_words_with_a_profile",
            "Engine.test_full_keeps_quiet_takes_and_does_not_retry_as_another_mode",
            "Engine.test_full_signal_warning_checks_every_sample",
            "Engine.test_full_still_rejects_stale_profile_and_non_app_callers",
            "Engine.test_padding_shortens_only_quiet_margins",
            "Engine.test_single_click_does_not_remove_weak_syllable_edges",
            "Engine.test_verified_joins_only_shorten_inserted_silence",
            "Engine.test_all_short_speech_is_distinct_from_a_rejected_speaker",
            "Engine.test_isolated_weak_words_get_bounded_gain_beside_loud_speech",
            "Engine.test_envelope_inside_soft_word_and_noise_guard",
            "Engine.test_padded_bounds_can_start_in_reverse_order",
            "Engine.test_verified_join_never_exceeds_the_file_limit",
            "Engine.test_matcher_receives_marks_in_the_same_order_as_the_audio",
            "Engine.test_denoise_failure_keeps_only_verified_samples",
            "Engine.test_no_audio_file_for_silence_or_invalid_pcm",
            "Engine.test_ui_actions_not_callable_by_model",
        )
        yield (
            "receipts",
            *TEST_PY,
            "tests/test_native_cleanup.py",
            "-v",
            "NativeClose.test_two_clips_and_unsent_identical_audio",
            "NativeClose.test_failed_cancelled_or_superseded",
            "NativeClose.test_each_followup_needs_its_own_model_settings",
        )
    if suite in ("unit", "full"):
        yield ("unittest", *TEST_PY, "-m", "unittest", "discover", "-v", "-s", "tests")
    if suite in ("quick", "unit", "desktop", "full"):
        yield from JS
    if suite in ("desktop", "full"):
        yield from BROWSER
    if suite in ("release", "full"):
        yield ("release", *PY, "tests/test_maint_release.py")
    if suite in ("transport", "full"):
        long = ("--long",) if suite == "full" else ()
        yield ("windows", *PY, "tests/test_maint_windows.py")
        yield ("discovery", *PY, "tests/test_plugin.py", ".", "--tools")
        yield ("catalog", *PY, "tests/test_global_inventory.py", ".")
        yield ("first", *PY, "tests/test_first_message.py", ".")
        yield ("native", *PY, "tests/test_native_audio.py", ".", *long)
        yield ("shared", *PY, "tests/test_shared_drafts.py", ".")
        yield ("tools", *PY, "tests/test_voice_transport.py", ".", "--all", "--fixture-hook", *long)
        yield ("lifecycle", *PY, "tests/test_voice_edges.py", ".", "--pcm")
        yield ("privacy", *PY, "tests/test_voice_privacy.py", ".")


def _environment(directory):
    env = {
        "PATH": f"{HOST}:/usr/local/bin:/usr/bin:/bin",
        "NODE_PATH": f"{HOST}/cua_node/lib/node_modules",
        "LANG": "C.UTF-8",
        "SHELL": "/bin/sh",
        "USER": "voice_fixture",
        "PULSE_SERVER": "unix:" + str(directory / "no-audio-server"),
        "PIPEWIRE_REMOTE": "voice-verify-null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "VOICE_VERIFY_CHILD": "1",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "ALL_PROXY": "http://127.0.0.1:9",
    }
    for key in (
        "HOME",
        "CODEX_HOME",
        "TMPDIR",
        "XDG_RUNTIME_DIR",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
    ):
        target = directory / key
        target.mkdir(mode=0o700)
        env[key] = str(target)
    return env


def _invoke(argv, root, env, timeout):
    # Anonymous log avoids holding a browser trace in memory. No raw log is returned.
    with tempfile.TemporaryFile(dir=env["TMPDIR"]) as log:
        with subprocess.Popen(
            argv,
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        ) as child:
            code = None
            try:
                code = child.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
            finally:
                try:
                    if code is None:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(child.pid, signal.SIGTERM)
                        with contextlib.suppress(subprocess.TimeoutExpired):
                            child.wait(timeout=3)
                finally:
                    # Even a successful group leader may leave descendants.
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(child.pid, signal.SIGKILL)
        log.seek(max(0, log.tell() - 256_000))
        return code, log.read(256_000).decode("utf-8", errors="replace")


def _unittest_summary(row, output, argv):
    runs = list(re.finditer(r"^Ran ([0-9]{1,6}) tests? in [0-9]+(?:\.[0-9]+)?s$", output, re.M))
    if len(runs) != 1:
        return False
    row["tests"] = int(runs[0][1])
    # Failed suites still count skipped cases. Read only the runner's summary,
    # then decide separately whether this is a complete successful result.
    tail = output[runs[0].end():]
    summary = re.match(r"\n+(?:OK|FAILED)(?: \(([^()\n]+)\))?$", tail, re.M)
    if not summary:
        return False
    skipped = re.search(r"(?:^|, )skipped=([0-9]{1,6})(?=$|, )", summary[1] or "")
    if skipped:
        row["skipped"] = int(skipped[1])
        names = re.findall(r"^(test_[a-z0-9_]{1,100}) \(.*?\) \.\.\. skipped", output, re.M)
        row["skip_ids"] = [n for n in names if not re.search("[a-f0-9]{32}", n)][:8]
    if not re.fullmatch(r"\n+OK(?: \(skipped=[0-9]{1,6}\))?\s*", tail):
        return False
    selected = sum(".test_" in arg for arg in argv)
    return row.get("skipped", 0) < row["tests"] and (not selected or row["tests"] == selected)


def _node_summary(row, output):
    # Node's spec and TAP reporters have the same final counters.
    summary = re.search(
        r"^([ℹ#]) tests ([0-9]{1,6})\n\1 suites [0-9]{1,6}\n\1 pass ([0-9]{1,6})\n"
        r"\1 fail ([0-9]{1,6})\n\1 cancelled ([0-9]{1,6})\n\1 skipped ([0-9]{1,6})\n"
        r"\1 todo ([0-9]{1,6})\n\1 duration_ms [0-9]+(?:\.[0-9]+)?$", output, re.M,
    )
    if not summary or len(re.findall(r"^[ℹ#] tests ", output, re.M)) != 1:
        return False
    count, passed, failed, cancelled, skipped, todo = map(int, summary.groups()[1:])
    row.update(tests=count, skipped=skipped)
    # On failure Node can append diagnostics after the otherwise complete totals.
    if output[summary.end():].strip():
        return False
    return passed > 0 and passed + skipped == count and failed == cancelled == todo == 0


def _result(name, code, output, *, argv=()):
    row = {"name": name}
    if name in UNITTEST_JOBS:
        complete = _unittest_summary(row, output, argv)
    elif name == "capture":
        complete = _node_summary(row, output)
    else:
        checks = re.findall(r"^[ \t]*(PASS\b.*)$", output, re.M)
        row["checkpoints"] = len(checks)
        expected = CHECKPOINTS.get(name, 0) + ("--long" in argv)
        # These jobs intentionally repeat phases for different input modes.
        distinct = 3 if name in ("first", "shared", "tools") else expected
        complete = name in CHECKPOINTS and len(checks) == expected and len(set(checks)) >= distinct
        if name == "adapter":
            complete = checks == ADAPTER_CHECKS and output.rstrip().endswith(ADAPTER_CHECKS[-1])
        if re.search(r"^[ \t]*(?:FAIL|FAILED)\b", output, re.M):
            complete = False
    row["ok"] = code == 0 and complete
    if name == "quality" and row["ok"]:
        # Only fixed synthetic case names and bounded numeric fields can
        # leave the isolated run. Never include captured output verbatim.
        matches = re.findall(
            r"^PASS AUDIO (speech|quiet|pause) (\d{1,5}) (\d{1,5}) (\d{1,5}) "
            r"(\d{1,6}) (\d{1,5})$", output, re.M | re.ASCII,
        )
        samples = {}
        for case, raw, kept, decoded, size, similarity in matches:
            if (9700 <= int(similarity) <= 10000 and 0 < int(kept) <= int(raw)
                    and int(decoded) == int(kept) and 0 < int(size) <= 700 + 2.3 * int(kept)):
                samples[case] = {
                    "raw_ms": int(raw),
                    "kept_ms": int(kept),
                    "decoded_ms": int(decoded),
                    "bytes": int(size),
                    "envelope_r": int(similarity) / 10000,
                }
        if len(matches) == len(samples) == row["checkpoints"] == 3:
            row["samples"] = samples
        else:
            row["ok"] = False
    if name == "matching" and row["ok"]:
        matches = re.findall(
            r"^PASS MATCH (own|other|short) (-?\d{1,4})$", output, re.M | re.ASCII
        )
        extra = {label: int(ms) for label, ms in matches}
        if (len(matches) == len(extra) == row["checkpoints"] == 3 and 600 <= extra["own"] <= 1400
                and abs(extra["other"]) <= 100 and abs(extra["short"]) <= 100):
            row["extra_ms"] = extra
        else:
            row["ok"] = False
    if name == "edges":
        matches = re.findall(
            r"^(PASS|FAIL) EDGES (head|tail) 640 (\d{1,3}) (\d{1,3})$", output, re.M | re.ASCII
        )
        energy = {}
        for _, position, high, low in matches:
            if int(high) + int(low) <= 640:
                energy[position] = {
                    "total": 640,
                    "at_least_98pct": int(high),
                    "below_5pct": int(low),
                }
        if len(matches) == len(energy) == 2:
            row["energy"] = energy
            if any(mark != "PASS" or int(high) < 640 for mark, _, high, _ in matches):
                row["ok"] = False
                row["error"] = "edge_energy_regression"
        else:
            row["ok"] = False
    if not row["ok"]:
        # Match only structured test locations. Never forward trace lines,
        # process arguments, user-provided exception messages or WebM data.
        if code is None:
            row["error"] = "timeout"
        elif name == "matching" and code == 4:
            row["error"] = "speaker_component_unavailable"
            row["hint"] = "请检查本机声纹组件是否已安装且完整。无需录入个人声纹。"
        elif not code:
            row.setdefault("error", "no_test_evidence")
        else:
            kinds = (
                r"(?:AssertionError|TimeoutError|ModuleNotFoundError|"
                r"FileNotFoundError|RuntimeError|SyntaxError|TypeError|"
                r"MODULE_NOT_FOUND|ENOENT|PermissionError)"
            )
            # Ignore incidental exception names in the log if the failure
            # itself has an allowlisted class on its own traceback line.
            category = re.search(r"^" + kinds + r"(?=:|$)", output, re.M)
            if not category:
                category = re.search(r"\b" + kinds + r"\b", output)
            row["error"] = category[0] if category else "test_failed"
            row["exit"] = code
        frames = re.findall(
            r'/(test_[a-z0-9_]{1,64}\.(?:py|cjs))(?::|", line )([0-9]{1,6})\b', output
        )
        row["locations"] = [
            f"{file}:{line}" for file, line in frames if not re.search("[a-f0-9]{32}", file)
        ][-3:]
        hint = re.search(
            r"^PANEL_CHECK (no_speech|too_short|detector|draft|other_notice|capturing|"
            r"first_frame|clock_stalled|device_wait|startup_timeout|"
            r"interrupted|starting|permission|missed_click|invalid_clock|unknown)$",
            output,
            re.M,
        )
        if hint:
            row["panel"] = hint[1]
    return row


def _reviewed_identifiers(row, snapshot):
    # Even an exception message can contain a test-shaped filename. Only
    # names that exist in this run's reviewed sources may leave the runner.
    if "locations" in row:
        row["locations"] = [
            loc for loc in row["locations"] if "tests/" + loc.partition(":")[0] in snapshot
        ]
    if "skip_ids" in row:
        tests = [
            data for path, data in snapshot.items()
            if path.startswith("tests/test_") and path.endswith(".py")
        ]
        row["skip_ids"] = [
            name for name in row["skip_ids"]
            if any(f"def {name}(".encode() in data for data in tests)
        ]


def run(suite: str, *, progress=None) -> dict:
    """Counts returned by passed/failed refer to commands. Skips count test cases."""
    if suite not in SUITES:
        raise ValueError("未知测试组。")
    if os.environ.get("VOICE_VERIFY_CHILD"):
        return {"ok": False, "suite": suite, "error": "nested_verification"}
    results = []
    try:
        snapshot = sources()
    except (ValueError, OSError):
        return {
            "ok": False,
            "suite": suite,
            "error": "核对 maintenance/FILES、合成样本及源码目录。",
        }
    # Short paths also fit Chrome's Linux socket limit. Each run starts clean.
    with tempfile.TemporaryDirectory(prefix="vn-", dir="/tmp") as scratch:
        directory = Path(scratch)
        root = directory / "src"
        for name, data in snapshot.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            if name.endswith(".sh") or name in ("desktop/launch.py", "maintain.py"):
                path.chmod(0o755)
        env = _environment(directory)
        if suite == "speaker":
            # Explicit opt-in only. The test copies pinned model files, never
            # the enclosing profile directory or a caller-provided location.
            env["VOICE_VERIFY_COMPONENT"] = str(
                Path.home() / ".local/share/voice-notes-speaker/campplus-v1"
            )
        plan = list(_plan(suite))
        for step, (name, *argv) in enumerate(plan, start=1):
            if progress:
                progress(f"[{step}/{len(plan)}] {name}")
            started = time.monotonic()
            try:
                timeout = 60 if suite == "quick" else 360
                row = _result(name, *_invoke(argv, root, env, timeout), argv=argv)
                _reviewed_identifiers(row, snapshot)
            except OSError as exc:
                row = {"name": name, "ok": False, "error": type(exc).__name__}
            if not row["ok"]:
                row["command"] = " ".join(argv)
                row["rerun"] = (
                    f'python3 -IB "${{root:?请先定位源码根目录}}/maintain.py" verify {suite}'
                )
            row["seconds"] = round(time.monotonic() - started, 2)
            results.append(row)
    passed = sum(r["ok"] for r in results)
    stamp = fingerprint(snapshot)
    try:
        changed = stamp != fingerprint(sources())
    except (ValueError, OSError):
        changed = True
    return {
        "ok": bool(results) and passed == len(results) and not changed,
        "source_changed": changed,
        "suite": suite,
        "fingerprint": stamp,
        "passed": passed,
        "failed": len(results) - passed,
        "skipped": sum(r.get("skipped", 0) for r in results),
        "results": results,
    }
