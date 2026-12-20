"""Isolated, no microphone and no download. Optional integration uses named public fixtures."""

from __future__ import annotations

import array
import contextlib
import errno
import fcntl
import hashlib
import io
import json
import math
import os
from pathlib import Path
import random
import signal
import stat
import struct
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import wave

HERE = Path(__file__).resolve().parent
MODULE = (
    HERE / "speaker" if (HERE / "speaker").exists() else HERE.parent / "plugins/voice-notes/speaker"
)
sys.path.insert(0, str(MODULE))
import install_speaker as installer  # noqa: E402
import voiceprint as vp  # noqa: E402

SAMPLES = os.environ.get("VOICE_TEST_SAMPLES")
ARCHIVES = os.environ.get("VOICE_TEST_SPEAKER_ARCHIVES")


def run(root, command, raw=b"", *, module="voiceprint", extra=(), ok=True):
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(MODULE / (module + ".py")),
            command,
            "--root",
            str(root),
            *map(str, extra),
        ],
        input=raw,
        capture_output=True,
        timeout=30,
        env={
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
        },
    )
    result = json.loads(proc.stdout)
    if (result["ok"] is not ok) or proc.returncode != int(not ok):
        raise AssertionError((result, proc.stderr[:200]))
    return result


def vector(first=1):
    return [first] + [0] * (installer.DIMS - 1)


def samples(name):
    with wave.open(str(Path(SAMPLES) / (name + ".wav"))) as f:
        assert f.getframerate() == 16000 and f.getnchannels() == 1 and f.getsampwidth() == 2
        return f.readframes(f.getnframes())


class VoiceprintPersistence(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.profile = self.root / installer.PROFILE

    def enroll(self):
        audio = array.array("h", [600] * 80000 + [4000] * 80000)
        with installer.locked(self.root, write=True) as root:
            return vp.enroll(root, lambda _: vector(), audio, [(0, len(audio))])

    @staticmethod
    def blob(first=-1, prefix=b"VOICENOTES:CAMPP-V1\0"):
        payload = prefix + struct.pack("<192f", *vector(first))
        return payload + hashlib.sha256(payload).digest()

    def stamp(self, suffix, data=None, mode=0o600):
        path = self.root / (".stamp-" + suffix)
        path.write_bytes(self.blob() if data is None else data)
        path.chmod(mode)
        return path

    def test_kill_after_file_sync_leaves_no_named_vector(self):
        # Only the child dies. Nothing (including a finally block) can clean up for it.
        child = os.fork()
        if child == 0:
            sync = os.fsync

            def stop(fd):
                sync(fd)
                st = os.fstat(fd)
                if stat.S_ISREG(st.st_mode) and st.st_size == len(self.blob()):
                    os.kill(os.getpid(), signal.SIGKILL)

            try:
                with patch.object(os, "fsync", stop):
                    self.enroll()
            finally:
                os._exit(1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), -signal.SIGKILL)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertFalse(run(self.root, "status")["enrolled"])
        self.assertTrue(self.enroll()["enrolled"])
        self.assertEqual(self.profile.read_bytes(), self.blob(1))

    def test_no_named_fallback_or_partial_commit_on_io_failure(self):
        original = os.open

        def unsupported(path, flags, *args, **kwargs):
            if flags & os.O_TMPFILE == os.O_TMPFILE:
                raise OSError(errno.EOPNOTSUPP, "no anonymous files")
            return original(path, flags, *args, **kwargs)

        def broken_sync(_):
            raise OSError(errno.EIO, "flush failed")

        for name, replacement in (("fsync", broken_sync), ("open", unsupported)):
            with self.subTest(name=name), patch.object(os, name, replacement):
                with self.assertRaises((OSError, ValueError)):
                    self.enroll()
                self.assertEqual(list(self.root.iterdir()), [])

    def test_publish_never_replaces_a_late_arrival(self):
        def race(publish):
            def wrapped(src, dst, *args, **kwargs):
                if Path(dst).name == installer.PROFILE:
                    self.profile.write_bytes(b"keep me")
                return publish(src, dst, *args, **kwargs)
            return wrapped

        with patch.object(os, "replace", race(os.replace)), patch.object(os, "link", race(os.link)):
            with self.assertRaises((OSError, ValueError)):
                self.enroll()
        self.assertEqual(list(self.root.iterdir()), [self.profile])
        self.assertEqual(self.profile.read_bytes(), b"keep me")

    def test_only_confirmed_forget_cleans_legacy_stamps(self):
        leftovers = [self.stamp("abc123_4"), self.stamp("01234567")]
        self.assertFalse(run(self.root, "status")["enrolled"])
        revision = self.enroll()["revision"]
        run(self.root, "forget", extra=("--revision", "stale"), ok=False)
        with installer.locked(self.root):
            run(self.root, "forget", extra=("--revision", revision), ok=False)
        self.assertEqual(self.profile.read_bytes(), self.blob(1))
        for path in leftovers:
            self.assertEqual(path.read_bytes(), self.blob())
        self.assertFalse(run(self.root, "forget", extra=("--revision", revision))["enrolled"])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_uninstall_cleans_legacy_stamp_even_without_model_or_profile(self):
        path = self.stamp("abc123_4")
        with installer.locked(self.root):
            run(self.root, "uninstall", module="install_speaker", ok=False)
        damaged = self.root / installer.NAME
        damaged.mkdir(mode=0o700)
        run(self.root, "uninstall", module="install_speaker", ok=False)
        self.assertEqual(path.read_bytes(), self.blob())
        damaged.rmdir()
        self.assertFalse(run(self.root, "uninstall", module="install_speaker")["installed"])
        self.assertEqual(list(self.root.iterdir()), [])

    def test_cleanup_preserves_unowned_lookalikes(self):
        target = self.stamp("abcdefg")
        for suffix in ("abcdefghi", "abcdefgZ", "abcdefg-", "abcdefgh\n"):
            self.stamp(suffix)
        blob = self.blob()
        invalid = (
            b"foreign", blob[:-1], blob + b"!", blob[:-32] + bytes(32),
            self.blob(prefix=b"!" + installer.PREFIX[1:]),
            self.blob(0), self.blob(2), self.blob(math.nan), self.blob(math.inf),
        )
        for i, data in enumerate(invalid):
            self.stamp(f"{i:08d}", data)
        for mode in (0o400, 0o640, 0o700):
            self.stamp(f"{mode:08d}", mode=mode)
        (self.root / ".stamp-symlink1").symlink_to(target)
        os.link(self.stamp("hardlink"), self.root / "other")
        (self.root / ".stamp-folder01").mkdir()
        os.mkfifo(self.root / ".stamp-fifo_123", 0o600)

        def snapshot():
            files = {}
            for p in self.root.iterdir():
                st = p.lstat()
                files[p.name] = (st.st_ino, st.st_mode, st.st_nlink, st.st_ctime_ns)
            return files

        before = snapshot()
        for command in ("forget", "uninstall"):
            with self.subTest(command=command):
                self.stamp("valid123")
                if command == "forget":
                    run(self.root, command, extra=("--revision", self.enroll()["revision"]))
                else:
                    run(self.root, command, module="install_speaker")
                self.assertEqual(snapshot(), before)

    def test_uninstall_skips_another_owners_stamp(self):
        foreign = self.stamp("foreign1")
        inode = foreign.stat().st_ino
        ours = self.stamp("ours_123")

        def foreign_uid(original):
            def wrapped(*args, **kwargs):
                st = original(*args, **kwargs)
                if st.st_ino != inode:
                    return st
                fields = list(st)
                fields[stat.ST_UID] += 1
                return os.stat_result(fields)
            return wrapped

        with (
            patch.object(sys, "argv", ["install_speaker", "uninstall", "--root", str(self.root)]),
            patch.object(os, "stat", foreign_uid(os.stat)),
            patch.object(os, "lstat", foreign_uid(os.lstat)),
            patch.object(os, "fstat", foreign_uid(os.fstat)),
        ):
            installer.main()
        self.assertFalse(ours.exists())
        self.assertEqual(foreign.read_bytes(), self.blob())

    def test_legacy_stamp_changed_after_validation_is_not_removed(self):
        payload = self.blob()
        digest = hashlib.sha256
        other = self.root / "replacement"

        def swap(data):
            result = digest(data)
            if data == payload[:-32]:
                if change == "replace":
                    other.write_bytes(b"keep me")
                    other.replace(path)
                elif change == "rewrite":
                    path.write_bytes(b"keep me")
                else:
                    os.link(path, other)
            return result

        argv = ["install_speaker", "uninstall", "--root", str(self.root)]
        for change in ("replace", "rewrite", "hardlink"):
            path = self.stamp("abc123_4", payload)
            with self.subTest(change=change), patch.object(sys, "argv", argv):
                with patch.object(hashlib, "sha256", swap), self.assertRaises(ValueError):
                    installer.main()
                if change == "hardlink":
                    self.assertTrue(path.samefile(other))
                else:
                    self.assertEqual(path.read_bytes(), b"keep me")


class VoiceprintState(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_absent_status_creates_nothing(self):
        root = self.root / "not-yet-created"
        self.assertFalse(run(root, "status")["enrolled"])
        self.assertFalse(run(root, "status", module="install_speaker")["installed"])
        self.assertFalse(run(root, "forget")["enrolled"])
        self.assertFalse(root.exists())

    def test_replacement_rejects_stale_forget_and_uninstall(self):
        path = self.root / installer.PROFILE

        def register(first):
            payload = installer.PREFIX + struct.pack("<192f", *vector(first))
            incoming = self.root / "incoming"
            incoming.write_bytes(payload + hashlib.sha256(payload).digest())
            incoming.chmod(0o600)
            incoming.replace(path)
            return run(self.root, "status")["revision"]

        for command, module in (("forget", "voiceprint"), ("uninstall", "install_speaker")):
            with self.subTest(command=command):
                old = register(1)
                current = register(-1)
                self.assertNotEqual(old, current)
                saved = path.read_bytes()
                for token in (old, "none", ""):
                    info = run(
                        self.root, command, module=module, extra=("--revision", token), ok=False
                    )
                    self.assertIn("声纹已变化", info["error"])
                    self.assertEqual(path.read_bytes(), saved)
                args = ("--revision", current)
                self.assertFalse(run(self.root, command, module=module, extra=args)["enrolled"])
                self.assertFalse(path.exists())
                run(self.root, command, module=module, extra=args, ok=False)

    def test_only_uninstall_accepts_confirmed_absence(self):
        for root in (self.root, self.root / "absent"):
            with self.subTest(missing=root != self.root):
                run(root, "forget", extra=("--revision", "none"), ok=False)
                for token in ("", "1-ab"):
                    run(
                        root, "uninstall", module="install_speaker",
                        extra=("--revision", token), ok=False,
                    )
                info = run(root, "uninstall", module="install_speaker", extra=("--revision", "none"))
                self.assertFalse(info["enrolled"])
                self.assertFalse(info["installed"])
        self.assertFalse((self.root / "absent").exists())

    def test_uninstall_checks_absence_under_lock_before_removing_components(self):
        def unreadable(_root):
            with self.assertRaisesRegex(ValueError, "正在使用"):
                with installer.locked(self.root):
                    self.fail("revision read without an exclusive lock")
            raise PermissionError

        base = self.root / installer.NAME
        base.mkdir(mode=0o700)
        part = base / installer.MODEL
        part.write_bytes(b"model")
        part.chmod(0o600)
        files = {part.name: (5, hashlib.sha256(b"model").hexdigest())}
        args = ["install_speaker.py", "uninstall", "--root", str(self.root), "--revision", "none"]
        with patch.object(installer, "FILES", files), patch.object(sys, "argv", args):
            with installer.locked(self.root):
                with self.assertRaisesRegex(ValueError, "正在使用"):
                    installer.main()
            with patch.object(installer, "revision", side_effect=unreadable):
                with self.assertRaises(PermissionError):
                    installer.main()
            self.assertEqual(part.read_bytes(), b"model")
            self.assertFalse(installer.main()["installed"])
            self.assertFalse(base.exists())

    def test_inaccessible_parent_is_not_a_confirmed_absence(self):
        root = self.root / "speaker"
        root.mkdir(mode=0o700)
        path = root / installer.PROFILE
        path.write_bytes(b"unknown profile")
        path.chmod(0o600)
        self.root.chmod(0o600)
        try:
            run(root, "status", module="install_speaker", ok=False)
            run(root, "uninstall", module="install_speaker", extra=("--revision", "none"), ok=False)
        finally:
            self.root.chmod(0o700)
        self.assertEqual(path.read_bytes(), b"unknown profile")

    def test_bad_audio_or_parameters(self):
        for data in (b"", b"x", b"a" * (32000 * 30 + 2)):
            run(self.root, "enroll", data, ok=False)
        for cut in (
            "not JSON",
            "[[5,2]]",
            "[[1,7],[6,8]]",
            "[[-1,4]]",
            "[[0,true]]",
            "[[0,100]]",
            "42",
            "{}",
            "[0]",
        ):
            with self.assertRaises(ValueError):
                vp.parse_segments(cut, 10)
        for value in (0.18, 0.89, "nan", "inf"):
            run(self.root, "match", b"xx", extra=("--threshold", value), ok=False)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_silence_stationary_noise_tone_and_clipping(self):
        rng = random.Random(42)
        for sound in (
            array.array("h", [0] * 160000),
            array.array("h", [32767] * 160000),
            array.array("h", (rng.randint(-3000, 3000) for _ in range(160000))),
            array.array("h", (int(1200 * math.sin(i * math.pi / 20)) for i in range(160000))),
        ):
            with self.assertRaises(ValueError):
                vp.quality(sound)

    def test_profile_only_not_pcm_and_forget(self):
        rng = random.Random(8)
        audio = array.array("h", (rng.randint(-n, n) for n in [600, 4000] for _ in range(80000)))
        vp.enroll(self.root, lambda pcm: vector(), audio, [[0, len(audio)]])
        path = self.root / installer.PROFILE
        self.assertEqual(list(self.root.iterdir()), [path])
        self.assertEqual(path.stat().st_size, 820)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertNotIn(audio[:20].tobytes(), path.read_bytes())
        self.assertTrue(run(self.root, "status")["enrolled"])
        self.assertFalse(run(self.root, "forget")["enrolled"])
        self.assertFalse(path.exists())

    def test_foreign_files_links_and_permissions(self):
        profile = self.root / installer.PROFILE
        other = self.root / "unrelated"
        other.write_text("keep me")
        other.chmod(0o600)
        for kind in ("symlink", "hardlink", "regular"):
            if kind == "symlink":
                profile.symlink_to(other)
            elif kind == "hardlink":
                os.link(other, profile)
            else:
                profile.write_text("other content")
                profile.chmod(0o600)
            run(self.root, "forget", ok=False)
            run(self.root, "uninstall", module="install_speaker", ok=False)
            self.assertTrue(profile.exists())
            self.assertEqual(other.read_text(), "keep me")
            profile.unlink()
        alias = self.root / "alias"
        alias.symlink_to(self.root)
        run(alias, "status", ok=False)
        self.root.chmod(0o755)
        run(self.root, "status", ok=False)
        self.root.chmod(0o700)

    def test_concurrent_write_blocked(self):
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH)
            run(self.root, "status")
            run(self.root, "forget", ok=False)
        finally:
            os.close(fd)

    def test_never_load_tampered_component(self):
        folder = self.root / installer.NAME
        folder.mkdir(mode=0o700)
        for name in installer.FILES:
            (folder / name).write_bytes(b"foreign")
            (folder / name).chmod(0o600)
        run(self.root, "status", ok=False)
        run(self.root, "match", bytes(64000), ok=False)
        run(self.root, "uninstall", module="install_speaker", ok=False)
        self.assertEqual(len(list(folder.iterdir())), len(installer.FILES))

    def test_broken_archives_leave_no_install(self):
        temp = self.root / "incoming"
        temp.mkdir()
        (temp / installer.WHEEL.rsplit("/", 1)[-1]).write_bytes(b"corrupt")
        run(self.root, "install", module="install_speaker", extra=("--archive-dir", temp), ok=False)
        self.assertEqual(list(self.root.iterdir()), [temp])

    def test_windows_cover_input_once(self):
        rng = random.Random(70)
        for _ in range(200):
            offset = rng.randrange(16000)
            stop = offset + rng.randrange(9000, 20 * vp.SR)
            previous = offset
            for a, b, left, right in vp.windows(offset, stop):
                self.assertTrue(offset <= a <= left < right <= b <= stop)
                self.assertEqual(left, previous)
                previous = right
            self.assertEqual(previous, stop)

    def test_filter_preserves_ranges_and_does_not_join_foreign_voice(self):
        raw = array.array("h", [100] * 16000 + [-200] * 32000 + [100] * 18000)
        profile = struct.pack("<192f", *vector())
        info = vp.match(
            lambda clip: vector(1 if sum(clip) > 0 else -1),
            raw,
            [[0, 16000], [16000, 48000], [48000, 64000], [64000, 66000]],
            profile,
            0.42,
        )
        self.assertEqual(info["segments"], [[0, 16000], [48000, 64000]])
        self.assertEqual(info["short_ms"], 125)
        self.assertEqual(info["removed_ms"], 2125)
        self.assertNotIn("vector", json.dumps(info))

    def test_recovered_words_need_independent_strong_speaker_evidence(self):
        profile = struct.pack("<192f", *vector())
        # The same moderate score is enough for the original window but
        # must not admit a faint word recovered from the background.
        raw = array.array("h", [40] * 16000 + [0] * 3200 + [90] * 16000)
        ranges = [(0, 16000), (19200, len(raw))]
        for full, edge, expected in (
            (0.60, 0.60, [list(ranges[0])]),
            (0.88, 0.10, [list(ranges[0])]),
            (0.88, 0.78, [list(r) for r in ranges]),
        ):
            with self.subTest(full=full, edge=edge):
                def extract(clip):
                    self.assertNotIn(0, clip)
                    self.assertEqual(min(clip), max(clip))
                    if clip[0] == 40:
                        return vector(0.60)
                    return vector(edge if len(clip) == vp.MIN_SPEECH else full)

                result = vp.match(extract, raw, ranges, profile, vp.DEFAULT, recovered={1})
                self.assertEqual(result["segments"], expected)
        self.assertEqual(vp.parse_recovered("[1]", ranges), {1})
        for marks in ('"0"', "null", "[true]", "[1,1]", "[-1]", "[2]", "[[0]]"):
            with self.assertRaises(ValueError):
                vp.parse_recovered(marks, ranges)
        with patch.object(json, "loads", side_effect=RecursionError), self.assertRaises(ValueError):
            vp.parse_recovered("[0]", ranges)
        with self.assertRaises(ValueError):
            vp.parse_recovered("[0]", [[0, 2 * vp.SR]])

    def test_faint_correction_needs_matching_middle_too(self):
        # The complete window and both ends match. A different voice at
        # its center must still prevent recovery of this entire candidate.
        profile = struct.pack("<192f", *vector())
        raw = array.array("h", [1] * 10000 + [-1] * 8800 + [1] * 10000)
        ranges = [(0, len(raw))]
        self.assertEqual(len(raw), vp.WIDTH)

        def extract(clip):
            if len(clip) in (vp.STEP, vp.WIDTH):
                return vector()
            self.assertEqual(len(clip), vp.MIN_SPEECH)
            return vector(1 if sum(clip) > 0 else -1)

        result = vp.match(extract, raw, ranges, profile, vp.DEFAULT, recovered={0})
        self.assertEqual(result["segments"], [])
        self.assertEqual(vp.parse_recovered("[0]", ranges), {0})
        with self.assertRaises(ValueError):
            vp.parse_recovered("[0]", [(0, vp.WIDTH + 1)])
        same = vp.match(extract, array.array("h", [1]) * vp.WIDTH, ranges,
                        profile, vp.DEFAULT, recovered={0})
        self.assertEqual(same["segments"], [[0, vp.WIDTH]])

    def test_short_probes_cannot_undo_a_rejected_middle_window(self):
        # The 1.8 s windows disagree on a 400 ms strip. Even if every
        # shorter probe matches, neither neighbor may reclaim that strip.
        pcm = array.array("h", [1] * 16000 + [-1] * 9600 + [1] * 16000)

        def extract(clip):
            return vector(clip[len(clip) // 2] if len(clip) == vp.WIDTH else 1)

        profile = struct.pack("<192f", *vector())
        result = vp.match(extract, pcm, [(0, len(pcm))], profile, vp.DEFAULT)
        self.assertEqual(result["segments"], [[0, 17600], [24000, 41600]])
        self.assertEqual(result["removed_ms"], 400)
        self.assertEqual(result["kept_ms"], 2200)

    def test_short_foreign_edges_hidden_by_long_matching_windows(self):
        # A majority detector accepts every full-length context. Independent
        # edge tests should still catch a speaker change without a VAD pause.
        pcm = array.array("h", [0] * 4000 + [-1] * 12000 + [1] * 32000 + [-1] * 12000)
        profile = struct.pack("<192f", *vector())

        def extract(clip):
            self.assertNotIn(0, clip)
            return vector(1 if sum(clip) > 0 else -1)

        result = vp.match(extract, pcm, [(4000, len(pcm))], profile, vp.DEFAULT)
        self.assertEqual(result["segments"], [[16000, 48000]])
        self.assertEqual(result["removed_ms"], 1500)
        self.assertEqual(result["kept_ms"], 2000)

    def test_weak_or_inconclusive_short_probes_preserve_matching_speech(self):
        profile = struct.pack("<192f", *vector())
        for edge, inner in [(0.40, 0.75), (0.20, 0.45), (0.20, 0.15)]:
            pcm = array.array("h", [1] * 12000 + [2] * 24000 + [1] * 12000)

            def extract(clip):
                if len(clip) != vp.STEP:
                    return vector()
                score = edge if clip[0] == 1 else inner
                return [score, math.sqrt(1 - score**2)] + [0] * (installer.DIMS - 2)

            with self.subTest(edge=edge, inner=inner):
                result = vp.match(extract, pcm, [(0, len(pcm))], profile, vp.DEFAULT)
                self.assertEqual(result["segments"], [[0, len(pcm)]])

    def test_two_foreign_edge_probes_need_confirmation_inside_accepted_speech(self):
        profile = struct.pack("<192f", *vector())
        pcm = array.array("h", [-1] * 24000 + [1] * 36000)

        def extract(clip):
            return vector(1 if len(clip) == vp.WIDTH else clip[0])

        for flip in (False, True):
            with self.subTest(flip=flip):
                data = pcm[::-1] if flip else pcm
                result = vp.match(extract, data, [(0, len(data))], profile, vp.DEFAULT)
                self.assertEqual(result["segments"], [[0, 36000]] if flip else [[24000, 60000]])
                self.assertEqual(result["removed_ms"], 1500)

    def test_quiet_edge_can_score_low_without_a_speaker_change(self):
        # Same speaker fading in or out over stationary noise. The short
        # probe can score much lower than the full context at low SNR.
        profile = struct.pack("<192f", *vector())
        for blocks in (1, 2):
            for amplitude in (100, 200):
                pcm = array.array("h", [amplitude] * (blocks * vp.STEP) + [1000] * 36000)

                def extract(clip):
                    score = 0.20 if len(clip) == vp.STEP and clip[0] < 1000 else 0.70
                    return [score, math.sqrt(1 - score**2)] + [0] * (installer.DIMS - 2)

                for data in (pcm, pcm[::-1]):
                    result = vp.match(extract, data, [(0, len(data))], profile, vp.DEFAULT)
                    self.assertEqual(result["segments"], [[0, len(data)]])

    def test_rejected_neighbors_leave_no_subminimum_island(self):
        # The sole accepted center has just 400 ms left after refinement.
        pcm = array.array("h", [-1] * 16000 + [1] * 9600 + [-1] * 16000)
        profile = struct.pack("<192f", *vector())
        result = vp.match(
            lambda clip: vector(clip[len(clip) // 2]), pcm, [(0, len(pcm))], profile, vp.DEFAULT
        )
        self.assertEqual(result["segments"], [])
        self.assertEqual(result["short_ms"], 400)
        self.assertEqual(result["removed_ms"], 2600)

    def test_short_matching_clip_needs_no_subminimum_probes(self):
        profile = struct.pack("<192f", *vector())
        for n in [vp.MIN_SPEECH, vp.STEP, 2 * vp.STEP - 1]:
            pcm = array.array("h", [1]) * n
            probes = []

            def extract(clip):
                probes.append(len(clip))
                return vector()

            result = vp.match(extract, pcm, [(0, n)], profile, vp.DEFAULT)
            self.assertEqual(result["segments"], [[0, n]])
            self.assertEqual(probes, [n])


class SpeakerFileIdentity(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.base = self.root / installer.NAME
        self.base.mkdir(mode=0o700)
        self.parts = {name: name.encode() for name in installer.FILES}
        files = {}
        for name, data in self.parts.items():
            part = self.base / name
            part.write_bytes(data)
            part.chmod(0o600)
            files[name] = (len(data), hashlib.sha256(data).hexdigest())
        replacement = patch.object(installer, "FILES", files)
        replacement.start()
        self.addCleanup(replacement.stop)

    def check_changed_component(self, inplace):
        # Swap the already checked model while the next component is hashed.
        model = self.base / installer.MODEL
        before = model.stat()
        foreign = b"*" * before.st_size
        sha = hashlib.sha256

        def digest(data):
            if data == self.parts[installer.LIB]:
                if inplace:
                    model.write_bytes(foreign)
                    os.utime(model, ns=(before.st_atime_ns, before.st_mtime_ns))
                else:
                    other = self.root / "new"
                    other.write_bytes(foreign)
                    other.replace(model)
            return sha(data)

        with patch.object(hashlib, "sha256", digest), self.assertRaises(ValueError):
            installer.verify(self.base, remove=True)
        self.assertEqual(model.read_bytes(), foreign)
        self.assertEqual({p.name for p in self.base.iterdir()}, set(self.parts))

    def test_component_replaced_during_digest_is_preserved(self):
        self.check_changed_component(False)

    def test_component_rewritten_during_digest_is_preserved(self):
        self.check_changed_component(True)

    def test_profile_changed_in_place_while_reading_is_preserved(self):
        profile = self.root / installer.PROFILE
        payload = installer.PREFIX + struct.pack("<192f", *vector())
        sha = hashlib.sha256
        profile.write_bytes(payload + sha(payload).digest())
        profile.chmod(0o600)
        args = [
            "voiceprint", "forget", "--root", str(self.root), "--revision",
            installer.revision(self.root),
        ]

        def digest(data):
            if data == payload:
                profile.write_bytes(b"new data")
            return sha(data)

        with patch.object(sys, "argv", args), patch.object(hashlib, "sha256", digest):
            with self.assertRaises(ValueError):
                vp.main()
        self.assertEqual(profile.read_bytes(), b"new data")

    def test_unsearchable_profile_directory_is_not_an_empty_profile(self):
        self.root.chmod(0o400)
        try:
            run(self.root, "status", module="install_speaker", ok=False)
        finally:
            self.root.chmod(0o700)

    def test_readonly_root_rejects_uninstall_before_removing_components(self):
        self.root.chmod(0o500)
        args = ["installer", "uninstall", "--root", str(self.root)]
        try:
            with patch.object(sys, "argv", args), self.assertRaises((ValueError, OSError)):
                installer.main()
            self.assertEqual({p.name: p.read_bytes() for p in self.base.iterdir()}, self.parts)
        finally:
            self.root.chmod(0o700)

    def test_matching_requires_the_same_profile_throughout(self):
        profile = self.root / installer.PROFILE
        profile.write_bytes(VoiceprintPersistence.blob(1))
        profile.chmod(0o600)
        args = [
            "voiceprint", "match", "--root", str(self.root), "--revision",
            installer.revision(self.root),
        ]

        def extract(_):
            other = self.root / "new"
            other.write_bytes(VoiceprintPersistence.blob(-1))
            other.replace(profile)
            return vector()

        with (
            patch.object(sys, "argv", args),
            patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(bytes(32000)))),
            patch.object(vp, "Extractor", return_value=contextlib.nullcontext(extract)),
            self.assertRaises(ValueError),
        ):
            vp.main()
        self.assertEqual(profile.read_bytes(), VoiceprintPersistence.blob(-1))


@unittest.skipUnless(
    ARCHIVES and SAMPLES,
    "set VOICE_TEST_SPEAKER_ARCHIVES and VOICE_TEST_SAMPLES to local public fixtures",
)
class VoiceprintIntegration(unittest.TestCase):
    def test_lifecycle(self):
        with TemporaryDirectory() as t:
            root = Path(t)
            a, b, c = map(samples, ("speaker1_a", "speaker1_b", "speaker2_a"))
            info = run(root, "install", module="install_speaker", extra=("--archive-dir", ARCHIVES))
            self.assertTrue(info["installed"])
            self.assertFalse(info["enrolled"])
            run(root, "match", b, ok=False)
            run(root, "enroll", bytes(320000), ok=False)
            self.assertTrue(run(root, "enroll", a * 3)["enrolled"])
            stamp = (root / installer.PROFILE).read_bytes()
            run(root, "enroll", b + c, ok=False)
            self.assertEqual((root / installer.PROFILE).read_bytes(), stamp)
            self.assertEqual(run(root, "match", c)["segments"], [])
            self.assertEqual(run(root, "match", b)["segments"], [[0, len(b) // 2]])
            n, m = len(b) // 2, len(c) // 2
            regions = [[0, n], [n, n + m], [n + m, n + m + n]]
            passed = run(root, "match", b + c + b, extra=("--segments", json.dumps(regions)))
            self.assertEqual(passed["segments"], [regions[0], regions[2]])
            self.assertEqual(run(root, "match", b, extra=("--threshold", 0.75))["segments"], [])
            self.assertFalse(run(root, "forget")["enrolled"])
            run(root, "match", c, ok=False)
            run(root, "enroll", a * 3)
            other = root / "unrelated"
            other.write_bytes(b"keep me")
            self.assertFalse(run(root, "uninstall", module="install_speaker")["installed"])
            self.assertEqual(list(root.iterdir()), [other])
            self.assertEqual(other.read_bytes(), b"keep me")


if __name__ == "__main__":
    unittest.main()
