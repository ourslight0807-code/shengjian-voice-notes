"""Local-only VAD tests. Run with python3 -I -B tests/test_voice_vad.py."""

from array import array
import ctypes as c
import math
from pathlib import Path
import random
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

here = Path(__file__).resolve().parent
plugin = here.parent / "plugins" / "voice-notes"
sys.path.insert(0, str(here if (here / "voice_vad.py").exists() else plugin))
from voice_vad import _detect, _detect_with, _quiet_tail, segments  # noqa: E402


def synthesize(text, lang):
    if not shutil.which("gst-launch-1.0"):
        raise unittest.SkipTest("GStreamer not available for resampling")
    try:
        lib = c.CDLL("libespeak-ng.so.1")
    except OSError:
        raise unittest.SkipTest("eSpeak-NG not available for speech fixtures")
    rate = lib.espeak_Initialize(2, 0, None, 0x8000)  # synchronous, no device
    if rate < 1:
        raise unittest.SkipTest("eSpeak-NG initialization unavailable")
    parts = []

    @c.CFUNCTYPE(c.c_int, c.POINTER(c.c_short), c.c_int, c.c_void_p)
    def consume(data, count, event):
        if count:
            parts.append(c.string_at(data, 2 * count))
        return 0

    try:
        lib.espeak_SetSynthCallback(consume)
        if lib.espeak_SetVoiceByName(lang.encode()) != 0:
            raise unittest.SkipTest("No test synthesizer for " + lang)
        lib.espeak_SetParameter(1, 155, 0)
        encoded = text.encode("utf-8")
        if lib.espeak_Synth(encoded, len(encoded) + 1, 0, 1, 0, 1, None, None) != 0:
            raise AssertionError("Synthetic speech unavailable")
        lib.espeak_Synchronize()
    finally:
        lib.espeak_Terminate()
    return subprocess.check_output(
        [
            "gst-launch-1.0",
            "-q",
            "fdsrc",
            "fd=0",
            "!",
            "rawaudioparse",
            "sample-rate=" + str(rate),
            "num-channels=1",
            "pcm-format=s16le",
            "!",
            "audioconvert",
            "!",
            "audioresample",
            "!",
            "audio/x-raw,format=S16LE,rate=16000,channels=1",
            "!",
            "fdsink",
            "fd=1",
        ],
        input=b"".join(parts),
        timeout=10,
    )


class SpeechActivityTests(unittest.TestCase):
    def test_boundaries(self):
        self.assertEqual([], segments(b""))
        for size in (1, 511, 512, 513, 8192, 131073):
            with self.subTest(samples=size):
                self.assertEqual([], segments(bytes(size * 2)))
        with self.assertRaises(ValueError):
            segments(b"x")
        with self.assertRaises(ValueError):
            segments(bytes(930 * 32000 + 2))

    def test_non_voice(self):
        rng = random.Random(42)
        signals = {
            "silence": lambda i: 0,
            "clicks": lambda i: rng.randint(-12000, 12000) if i % 3600 < 280 else 0,
            "noise": lambda i: rng.randint(-9000, 9000),
            "hum": lambda i: int(5000 * math.sin(i * 2 * math.pi * 50 / 16000))
            + rng.randint(-400, 400),
            "tone": lambda i: int(16000 * math.sin(i * 2 * math.pi * 200 / 16000)),
        }
        for label, fn in signals.items():
            data = array("h", map(fn, range(64000)))
            for scale in (1, 64):
                with self.subTest(label=label, scale=scale):
                    pcm = array("h", (round(x / scale) for x in data))
                    self.assertEqual([], segments(pcm.tobytes()))

    def test_short_words(self):
        for word, lang in [("好", "cmn"), ("不", "cmn"), ("取消", "cmn"), ("stop", "en")]:
            with self.subTest(word=word):
                self.assertTrue(segments(synthesize(word, lang)))

    def test_quiet_first_word(self):
        phrase = synthesize("要删除这个文件。", "cmn")
        word = memoryview(synthesize("不", "cmn")).cast("h")
        for scale in (16, 64, 128):
            with self.subTest(scale=scale):
                quiet = array("h", (round(x / scale) for x in word)).tobytes()
                self.assertTrue(segments(quiet))
                spans = segments(quiet + bytes(8000) + phrase)  # 250 ms pause
                self.assertGreaterEqual(len(spans), 2)
                self.assertLess(spans[0][0], len(word) // 2)
                self.assertGreater(spans[0][1], 3 * len(word) // 4)
                self.assertGreater(spans[1][0], len(word))

    def test_quiet_last_word_keeps_its_own_voice_check(self):
        sentence = synthesize("现在不要做这件事。", "cmn")
        word = memoryview(synthesize("不", "cmn")).cast("h")
        for scale in (16, 32):
            with self.subTest(scale=scale):
                quiet = array("h", (round(x / scale) for x in word)).tobytes()
                before = sentence + bytes(8000)
                spans = segments(before + quiet)
                start = len(before) // 2
                self.assertGreaterEqual(len(spans), 2)
                self.assertLess(spans[-2][1], start)
                self.assertLess(spans[-1][0] - start, len(word) // 2)
                self.assertGreater(spans[-1][1] - start, 3 * len(word) // 4)
                self.assertLessEqual(spans[-1][1], start + len(word))

    def test_faint_negation_just_before_louder_speech(self):
        with patch.object(sys, "path", [str(here), *sys.path]):
            from measure_audio import word_energy

        for voice, scale, gap in (("cmn", 128, 20), ("cmn+f4", 64, 40)):
            body = synthesize("先按这个方案执行。", voice)
            word = memoryview(synthesize("不", voice)).cast("h")
            quiet = array("h", (round(x / scale) for x in word)).tobytes()
            clip = quiet + bytes(gap * 32) + body
            with self.subTest(voice=voice):
                self.assertGreaterEqual(word_energy(clip, segments(clip), 0, len(word)), 0.98)

    def test_close_word_probe_is_limited_to_ordinary_speech(self):
        import voice_vad as vad

        for pause, floor, candidate in ((160, 0, False), (320, 5, False), (320, 4, True)):
            soft = array("h", [100]) * 3200
            data = soft + array("h", [floor]) * pause + array("h", [2000]) * 16000
            initial = [(len(soft) + pause, len(data))]
            with (
                self.subTest(pause=pause, floor=floor),
                patch.object(vad, "voice_dynamics", return_value=True),
                patch.object(vad, "_confirmed", return_value=[]) as confirm,
            ):
                for purpose in ("match", "enroll"):
                    self.assertEqual(vad._recover(data, initial, None, purpose=purpose), initial)
                self.assertEqual(vad._recover(data, [], None, purpose="trim"), [])
                confirm.assert_not_called()
                self.assertEqual(vad._recover(data, initial, None, purpose="trim"), initial)
                self.assertEqual(confirm.call_count, int(candidate))
                if candidate:
                    confirm.assert_called_once_with(soft, 100, None)
                    confirm.return_value = [(0, len(soft))]
                    self.assertEqual(vad._recover(data, initial, None, purpose="trim"),
                                     [(0, len(soft)), *initial])

    def test_faint_stop_between_sentences_at_different_frame_offsets(self):
        with patch.object(sys, "path", [str(here), *sys.path]):
            from measure_audio import word_energy
        body = synthesize("先按这个方案执行。", "cmn+f4")
        word = memoryview(synthesize("停", "cmn+f4")).cast("h")
        weak = array("h", (round(x / 128) for x in word)).tobytes()
        gap = bytes(120 * 32)
        for offset in (0, 1, 10):
            prefix = bytes(32 * offset) + body + gap
            clip = prefix + weak + gap + body
            start = len(prefix) // 2
            with self.subTest(offset=offset):
                self.assertGreaterEqual(word_energy(clip, segments(clip), start, start + len(word)), 0.98)

    def test_shifted_grid_needs_an_original_hint_and_skips_speaker_modes(self):
        import voice_vad as vad

        data = array("h", [90, -90]) * 8192
        anchors = [(8192, len(data))]
        for peak in (0.049, 0.05):
            with (
                self.subTest(peak=peak),
                patch.object(vad, "_quiet_candidates", return_value=[(0, 3200, 90)]),
                patch.object(vad, "_confirmed", return_value=[(0, 4600)]) as check,
            ):
                spans = vad._recover(data, anchors, None, purpose="trim", probs=[peak] * 32,
                                     shifted=True)
                self.assertEqual(spans, [(80, 3280), *anchors] if peak == 0.05 else anchors)
                self.assertEqual(check.call_count, int(peak == 0.05))
        for purpose in ("match", "enroll"):
            with (
                self.subTest(purpose=purpose),
                patch.object(vad, "_probabilities", return_value=[0.91] * 32),
                patch.object(vad, "_pure_tone", return_value=False),
                patch.object(vad, "_quiet_candidates", return_value=[]) as scan,
                patch.object(vad, "_fresh_hum_words", side_effect=AssertionError("hum")),
            ):
                self.assertEqual(_detect_with(data.tobytes(), None, purpose=purpose), [(0, len(data))])
                self.assertFalse(any(call.kwargs.get("lowest_only") for call in scan.call_args_list))

    def test_tail_requires_gap_confirmation_and_changing_level(self):
        # After an existing span, five frames make a real gap. Neither a
        # first-pass hint alone nor a second pass alone can admit the tail.
        rng = random.Random(35)
        active = array("h", (rng.randint(-n, n) for n in (60, 260, 110, 460) for _ in range(1024)))
        stationary = array("h", (round(80 * math.sin(i * math.tau / 40)) for i in range(4096)))
        before = array("h", [0] * (15 * 512))
        probs = [0.9] * 10 + [0.0] * 5 + [0.3] * 8
        for note, samples, first, retry, expected in (
            ("faint", active, probs, 0.9, (15 * 512, 23 * 512)),
            ("no hint", active, probs[:15] + [0.0] * 8, 0.9, None),
            ("unconfirmed", active, probs, 0.5, None),
            ("stationary", stationary, probs, 0.9, None),
            ("loud", array("h", [2800] * len(active)), probs, 0.9, None),
        ):
            with self.subTest(note=note), patch(
                "voice_vad._probabilities", return_value=[0.0] * 4 + [retry] * 8
            ):
                self.assertEqual(_quiet_tail(before + samples, first, 10 * 512, None), expected)

    def test_quiet_tonal_tail_does_not_extend_speech(self):
        first = synthesize("现在不要做这件事。", "cmn")
        noise = array("h", (
            round(100 * math.sin(i * math.tau * (150 + 300 * i / 8320) / 16000))
            for i in range(8320)
        )).tobytes()
        prefix = first + bytes(250 * 32)
        spans = segments(prefix + noise)
        self.assertTrue(spans)
        self.assertLessEqual(spans[-1][1], len(prefix) // 2)

    def test_faint_corrections_around_a_loud_sentence(self):
        # Check real model calls, including the isolated worker and a gap in
        # the middle of the take. Offsets here refer only to original PCM.
        with patch.object(sys, "path", [str(here), *sys.path]):
            from measure_audio import word_energy

        body = synthesize("下周二我们一起去看展览。", "cmn")
        for word, voice, scale, gap in (
            ("不", "cmn", 128, 150),
            ("改", "cmn", 128, 250),
            ("五", "cmn+f4", 128, 320),
            ("不行", "cmn+f4", 96, 660),
        ):
            raw = memoryview(synthesize(word, voice)).cast("h")
            soft = array("h", (round(x / scale) for x in raw)).tobytes()
            space = bytes(gap * 32)
            for left, right in ((b"", space + body), (body + space, b""),
                                (body + space, space + body)):
                with self.subTest(word=word, before=bool(left), after=bool(right)):
                    clip = left + soft + right
                    spans = segments(clip)
                    begin = len(left) // 2
                    share = word_energy(clip, spans, begin, begin + len(raw))
                    self.assertGreaterEqual(share, 0.98)
                    self.assertTrue(all(0 <= a < b <= len(clip) // 2 for a, b in spans))
                    self.assertTrue(all(a[1] <= b[0] for a, b in zip(spans, spans[1:])))

    def test_new_pass_cannot_join_or_widen_a_speaker_interval(self):
        import voice_vad as vad
        data = array("h", [45] * 32000)
        initial = [(1000, 5600), (16000, 24000)]
        # Only an independent hit can be submitted to speaker verification.
        # Even partial overlaps stay completely out of existing windows.
        with (
            patch.object(vad, "_quiet_candidates", return_value=[
                (1200, 12000, 45), (13200, 20500, 45), (26000, 31800, 45)
            ]),
            patch.object(vad, "_confirmed", side_effect=lambda group, peak, ort: [(0, len(group))]),
        ):
            result = vad._recover(data, initial, None, purpose="match")
            self.assertEqual(result, initial + [(26000, 31800)])
            self.assertEqual(vad._recover(data, initial, None, purpose="enroll"), initial)
            self.assertEqual(initial, [(1000, 5600), (16000, 24000)])

    def test_speaker_recovery_fits_one_full_verification_window(self):
        import voice_vad as vad

        for frames in (180, 181):
            data = array("h", [50] * (frames * 160))
            with (
                patch.object(vad, "voice_dynamics", return_value=True),
                patch.object(vad, "_confirmed", return_value=[(0, len(data))]),
            ):
                result = vad._recover(data, [], None, purpose="match")
                self.assertEqual(result, [(0, len(data))] if frames == 180 else [])

    def test_hiss_retry_only_uses_unverified_failed_probes(self):
        import voice_vad as vad

        rng = random.Random(313)
        hiss = array("h", (rng.randint(-10, 10) for _ in range(1280)))
        silent = array("h", [0]) * 1280
        hum = array("h", (round(12 * math.sin(i * math.tau / 320)) for i in range(1280)))
        burst = array("h", (rng.randint(-80, 80) for _ in range(3200)))
        for purpose, edge, hint, accepted, expected in (
            ("trim", hiss, 0.1, False, 2), ("trim", hiss, 0.1, True, 1),
            ("trim", silent, 0.1, False, 1), ("trim", hum, 0.1, False, 1),
            ("trim", hiss, 0.0, False, 1), ("match", hiss, 0.1, False, 1),
            ("enroll", hiss, 0.1, False, 0),
        ):
            data = edge + burst + edge
            original = data.tobytes()
            probs = [0.9] * 2 + [hint] * 7 + [0.9] * 3
            hit = [(0, len(data))]
            with (
                self.subTest(purpose=purpose, calls=expected),
                patch.object(vad, "_quiet_candidates", return_value=[(1280, 4480, 80)]),
                patch.object(vad, "_confirmed", side_effect=[hit if accepted else [], hit]) as confirm,
            ):
                result = vad._recover(data, [], None, purpose=purpose, probs=probs)
                self.assertEqual(confirm.call_count, expected)
                self.assertEqual(result, [(1280, 4480)] if accepted or expected == 2 else [])
                self.assertEqual(data.tobytes(), original)
                if expected == 2:
                    probe = confirm.call_args.args[0]
                    self.assertEqual(len(probe), len(data))
                    self.assertEqual(probe[3:-3], array("h", (
                        round(sum(data[i : i + 7]) / 7) for i in range(len(data) - 6)
                    )))

    def test_recovery_needs_two_supported_overlapping_detections(self):
        import voice_vad as vad
        raw = array("h", [52] * (16 * 512))
        strong = [0.99] * 5
        low = [0.71] * 5
        for name, first, second, expected in [
            ("independent", strong, strong, True),
            ("weak-first", low, strong, False),
            ("weak-second", strong, low, False),
            ("different", strong, [0.0] * 8 + strong, False),
        ]:
            with self.subTest(name=name), patch.object(
                vad, "_probabilities", side_effect=[
                    [0.0] * 4 + first + [0.0] * 15,
                    [0.0] * 4 + second + [0.0] * (20 - len(second)),
                ]
            ):
                pairs = vad._confirmed(raw, 52, None)
                self.assertEqual(bool(pairs), expected)
                self.assertTrue(all(0 <= a < b <= len(raw) for a, b in pairs))

    def test_probe_gain_cap_keeps_the_two_frame_grids_distinct(self):
        import voice_vad as vad

        for peak, gains in ((33, (64, 64)), (64, (64, 64)), (93, (64, 64)),
                            (94, (63, 64)), (188, (31, 63)), (1536, (3, 7))):
            raw = array("h", [peak, -peak, 1, -1] * 768)
            with self.subTest(peak=peak), patch.object(
                vad, "_probabilities", return_value=[0.0] * 4 + [0.95] * 6
            ) as model:
                self.assertTrue(vad._confirmed(raw, peak, None))
                self.assertEqual(model.call_count, 2)
                for call, prefix, gain in zip(model.call_args_list, (2048, 1792), gains):
                    probe = array("h", call.args[0])
                    self.assertEqual(probe[:prefix], array("h", [0]) * prefix)
                    self.assertEqual(probe[prefix:], array("h", (x * gain for x in raw)))

    def test_chimes_and_sweeps_are_not_recovered(self):
        import voice_vad as vad
        n = 11680
        for sound in (
            lambda i: math.sin(i * math.tau * 245 / 16000),
            lambda i: math.sin(i * math.tau * (205 + 200 * i / n) / 16000),
            lambda i: math.sin(i * math.tau * 420 / 16000 + 3 * math.sin(i * math.tau / 71)),
            lambda i: math.sin(i * math.tau / 60) + 0.35 * math.sin(i * math.tau / 24),
        ):
            data = array("h", (
                round(470 * sound(i) * math.exp(-i / 5200)) for i in range(n)
            ))
            # The signal alone must be enough to veto strong false VAD hits.
            with patch.object(vad, "_probabilities", return_value=[0.95] * 64):
                self.assertEqual(vad._recover(data, [], None, purpose="trim"), [])

    def test_rechecks_cover_the_last_word_of_a_busy_take(self):
        import voice_vad as vad
        # Simulate many separate corrections in one take. Earlier bursts
        # must not exhaust a global budget and disable the end of the clip.
        data = array("h", [0] * (80 * 16000))
        candidates = [(i * 16000, i * 16000 + 11200, 90) for i in range(80)]
        with (
            patch.object(vad, "_quiet_candidates", return_value=candidates),
            patch.object(vad, "_confirmed", return_value=[(0, 11200)]),
        ):
            spans = vad._recover(data, [], None, purpose="match")
            self.assertEqual(spans, [(a, b) for a, b, peak in candidates])

    def test_worker_marks_new_speaker_ranges_and_rejects_invalid_metadata(self):
        import voice_vad as vad
        from types import SimpleNamespace

        body = synthesize("现在不要做这件事。", "cmn")
        raw = memoryview(synthesize("不", "cmn")).cast("h")
        quiet = array("h", (round(x / 256) for x in raw)).tobytes()
        pcm = body + bytes(8000) + quiet
        flags = []
        baseline = segments(pcm, purpose="enroll")
        matched = segments(pcm, purpose="match", recovered=flags)
        self.assertTrue(flags)
        self.assertEqual([s for i, s in enumerate(matched) if i not in flags], baseline)
        for payload in (b"[[0,1024]]", b"[[[0,1024]],[1]]",
                        b"[[[0,1024]],[true]]", b"[[[0,1024]],[0,0]]"):
            with self.subTest(payload=payload), patch.object(
                vad.subprocess, "run", return_value=SimpleNamespace(stdout=payload)
            ), self.assertRaises(RuntimeError):
                segments(pcm, purpose="match", recovered=[])

    def test_worker_rejects_oversized_recovery_and_malformed_payload_atomically(self):
        from types import SimpleNamespace
        import voice_vad as vad

        pcm = bytes(64000)
        for payload in (b"[[[0,28801]],[0]]", b"[" * 2000 + b"]" * 2000):
            marks = []
            with self.subTest(size=len(payload)), patch.object(
                vad.subprocess, "run", return_value=SimpleNamespace(stdout=payload)
            ):
                with self.assertRaisesRegex(RuntimeError, "本机人声检测不可用"):
                    segments(pcm, purpose="match", recovered=marks)
                self.assertEqual(marks, [])
        for payload, marks in ((b"[[[0,28800]],[0]]", [0]), (b"[[[0,28801]],[]]", [])):
            output = []
            with patch.object(vad.subprocess, "run", return_value=SimpleNamespace(stdout=payload)):
                self.assertTrue(segments(pcm, purpose="match", recovered=output))
                self.assertEqual(output, marks)

    def test_sweep_and_noisy_tone_do_not_become_spoken_words(self):
        rng = random.Random(109)
        for ms in (180, 520, 1340):
            n = ms * 16
            for signal in (
                lambda i: math.sin(i * math.tau * (150 + 300 * i / n) / 16000),
                lambda i: 0.96 * math.sin(i * math.tau * 220 / 16000) + rng.uniform(-0.04, 0.04),
            ):
                data = array("h", (round(220 * signal(i)) for i in range(n)))
                with self.subTest(ms=ms):
                    self.assertEqual(segments(data.tobytes()), [])

    def test_stationary_chime_and_mixed_speech(self):
        # Stable harmonics can fool neural speech detection at startup.
        # A true syllable over the same background must never be vetoed.
        from voice_vad import _pure_tone

        word = memoryview(synthesize("不", "cmn")).cast("h")
        for hz in (97, 110, 130):
            chime = array("h", (
                round(150 * (0.5 * math.sin(i * math.tau * 2 * hz / 16000)
                             + 0.25 * math.sin(i * math.tau * 3 * hz / 16000)
                             + 0.25 * math.sin(i * math.tau * 4 * hz / 16000)))
                for i in range(8800)
            ))
            mixed = array("h", chime)
            for i, sample in enumerate(word):
                mixed[3000 + i] += round(sample / 128)
            with self.subTest(hz=hz):
                self.assertFalse(_pure_tone(mixed))
                self.assertEqual(segments(chime.tobytes()), [])

    def test_soft_number_in_low_background_noise(self):
        # Hum and low hiss in the pause must not hide a short number.
        with patch.object(sys, "path", [str(here), *sys.path]):
            from measure_audio import word_energy
        spoken = synthesize("这次先核对好日期再做决定。", "cmn+m3")
        word = memoryview(synthesize("六十", "cmn+m3")).cast("h")
        weak = array("h", (round(x / 128) for x in word)).tobytes()
        before = spoken + bytes(403 * 32)
        for head in (True, False):
            for hum in (True, False):
                rng = random.Random(76311)
                clean = weak + bytes(403 * 32) + spoken if head else before + weak
                def noise(i):
                    if hum:
                        return round(25 * math.sin(i * math.tau * 50 / 16000)) + rng.randint(-6, 6)
                    return rng.randint(-26, 26)
                pcm = array("h", (
                    max(-32768, min(32767, x + noise(i)))
                    for i, x in enumerate(memoryview(clean).cast("h"))
                )).tobytes()
                with self.subTest(head=head, hum=hum):
                    start = 0 if head else len(before) // 2
                    ranges = segments(pcm)
                    self.assertGreaterEqual(
                        word_energy(pcm, ranges, start, start + len(word)), 0.98
                    )

    def test_first_syllable_of_a_quiet_negation_in_hiss(self):
        with patch.object(sys, "path", [str(here), *sys.path]):
            from measure_audio import word_energy
        body = synthesize("下周去图书馆。", "cmn+m3")
        word = memoryview(synthesize("不是", "cmn+m3")).cast("h")
        for seed in (133, 763, 1243):
            rng = random.Random(seed)
            quiet = array("h", (round(x / 128) + rng.randint(-26, 26) for x in word))
            gap = array("h", (rng.randint(-26, 26) for _ in range(7200)))
            clip = (quiet + gap).tobytes() + body
            with self.subTest(seed=seed):
                spans = segments(clip)
                self.assertGreaterEqual(word_energy(clip, spans, 0, len(word)), 0.98)

    def test_short_negation_in_low_hum(self):
        with patch.object(sys, "path", [str(here), *sys.path]):
            from measure_audio import word_energy
        body = array("h", synthesize("这次先核对时间。", "cmn"))
        raw = memoryview(synthesize("不", "cmn")).cast("h")
        height = max(map(abs, raw))
        weak = array("h", (round(x * 110 / height) for x in raw))
        pause = array("h", [0]) * (630 * 16)
        empty = array("h")
        for left, right in ((empty, pause + body), (body + pause, empty), (body + pause, pause + body)):
            clean = left + weak + right
            rng = random.Random(1997)
            mixed = array("h", (
                max(-32768, min(32767, x + round(65 * math.sin(i * math.tau * 60 / 16000))
                                + rng.randint(-3, 3)))
                for i, x in enumerate(clean)
            ))
            with self.subTest(before=bool(left), after=bool(right)):
                spans = segments(mixed.tobytes())
                share = word_energy(clean.tobytes(), spans, len(left), len(left) + len(weak))
                self.assertGreaterEqual(share, 0.98)

    def test_hum_retry_requires_a_local_hint_and_preserves_input(self):
        import voice_vad as vad

        gap = array("h", (round(80 * math.sin(i * math.tau / 320)) for i in range(8192)))
        accepted = array("h", [-32768, 32767]) * 1024
        data = accepted + gap + accepted
        original = data.tobytes()
        anchors = [(0, 2048), (10240, 12288)]
        for hint, expected in ((None, []), (5, []), (9, [(4096, 6144)])):
            probs = [0.0] * 24
            if hint is not None:
                probs[hint] = 0.1
            with self.subTest(hint=hint), patch.object(
                vad, "_recover", return_value=[(2048, 4096)]
            ) as recover:
                self.assertEqual(vad._hum_corrections(data, anchors, probs, None), expected)
                if hint is None:
                    recover.assert_not_called()
                else:
                    probe = recover.call_args.args[0]
                    self.assertEqual(len(probe), len(gap))
                    self.assertLess(max(map(abs, probe)), max(map(abs, gap)))
            self.assertEqual(data.tobytes(), original)
        for edge in (array("h", [60]) * 1280, array("h", [-60, 60]) * 640, gap[:639]):
            self.assertFalse(vad._has_hum(edge))

    def test_faint_last_word_after_a_loud_phrase_in_hum(self):
        with patch.object(sys, "path", [str(here), *sys.path]):
            from measure_audio import word_energy
        body = array("h", synthesize("这次先核对时间。", "cmn"))
        raw = memoryview(synthesize("不", "cmn")).cast("h")
        height = max(map(abs, raw))
        weak = array("h", (round(x * 110 / height) for x in raw))
        for phase in (0.25, 0.58):
            ms = 2500
            original = body + array("h", [0]) * (16 * ms) + weak
            rng = random.Random(1997)
            mixed = array("h", (
                max(-32768, min(32767, x + round(165 * math.sin(math.tau * (i / 320 + phase)))
                                + rng.randint(-3, 3)))
                for i, x in enumerate(original)
            ))
            with self.subTest(phase=phase):
                spans = segments(mixed.tobytes())
                start = len(body) + 16 * ms
                self.assertGreaterEqual(word_energy(original.tobytes(), spans, start, len(original)), 0.98)

    def test_hum_reset_rechecks_only_original_unclaimed_audio(self):
        import voice_vad as vad

        gap = array("h", (round(80 * math.sin(i * math.tau / 320)) for i in range(8192)))
        adjacent = array("h", [-32768, 32767]) * 1024
        data = adjacent + gap + adjacent
        anchors = [(0, 2048), (10240, 12288)]
        for prior, fresh, expected in ((0, 0.9, []), (0.03, 0.249, []), (0.03, 0.25, [(4096, 6144)])):
            with (
                self.subTest(prior=prior, fresh=fresh),
                patch.object(vad, "_probabilities", return_value=[fresh] * 16) as detector,
                patch.object(vad, "_recover", return_value=[(2048, 4096)]) as recover,
            ):
                self.assertEqual(vad._fresh_hum_words(data, anchors, [prior] * 24, None), expected)
                if prior:
                    detector.assert_called_once_with(gap.tobytes(), None)
                else:
                    detector.assert_not_called()
                self.assertEqual(recover.call_count, int(bool(expected)))

    def test_faint_corrections_with_hiss_at_the_start(self):
        with patch.object(sys, "path", [str(here), *sys.path]):
            from measure_audio import word_energy
        body = synthesize("今天下午三点，楼下见。不要坐电梯，改走楼梯。", "cmn")
        for word, peak, noise in (("不", 110, 22), ("改", 160, 38)):
            raw = memoryview(synthesize(word, "cmn")).cast("h")
            height = max(map(abs, raw))
            rng = random.Random(1243)
            quiet = array("h", (round(x * peak / height) + rng.randint(-noise, noise) for x in raw))
            gap = array("h", (rng.randint(-noise, noise) for _ in range(4800)))
            clip = (quiet + gap).tobytes() + body
            with self.subTest(word=word):
                self.assertGreaterEqual(word_energy(clip, segments(clip), 0, len(raw)), 0.98)

    def test_faint_chord_in_hiss_is_not_recovered(self):
        rng = random.Random(153)
        chord = array("h")
        for i in range(8000):
            phase = math.tau * 431 * i / 16000
            tone = sum(math.sin(phase * k) for k in (1, 1.23, 1.58, 1.9)) / 4
            decay = (0.6 + 0.4 * math.sin(3 * math.tau * i / 8000)) * math.exp(-1.8 * i / 8000)
            chord.append(round(64 * tone * decay) + rng.randint(-10, 10))
        chord.extend(rng.randint(-10, 10) for _ in range(2080))
        self.assertEqual(segments(chord.tobytes() * 3), [])

    def test_cold_start_recheck_reuses_one_runtime(self):
        # Both passes share the native session, with fresh recurrent state.
        cold = [0.30] * 6 + [0.0] * 6 + [0.90] * 8
        retry = [0.0] * 4 + [0.80] * 6 + [0.0] * 6
        pcm = array("h", [1, -2, 3, -5, 6] * 2048).tobytes()
        with (
            patch("voice_vad._Ort") as runtime,
            patch("voice_vad._probabilities", side_effect=[cold, retry]) as run,
        ):
            self.assertEqual(len(_detect(pcm)), 2)
            runtime.assert_called_once()
            self.assertEqual(run.call_count, 2)
            for call in run.call_args_list:
                self.assertIs(call.args[1], runtime.return_value)

    def test_onset_cannot_extend_a_later_region(self):
        rng = random.Random(12)
        pcm = array("h", (rng.randint(-200, 200) for _ in range(20 * 512))).tobytes()
        cold = [0.3] * 6 + [0.0] * 6 + [0.9] * 8
        later = [(12 * 512, 20 * 512)]
        # Reject any retry that bridges the gap to already detected speech.
        for length, expected in ((6, [(0, 6 * 512)] + later), (12, later)):
            with self.subTest(length=length):
                retry = [0.0] * 4 + [0.8] * length + [0.0] * (12 - length)
                with patch("voice_vad._probabilities", side_effect=[cold, retry]):
                    self.assertEqual(expected, _detect_with(pcm, None))
        # A weak score elsewhere in the prefix cannot corroborate the word.
        cold = [0.0] * 6 + [0.3] * 6 + [0.9] * 8
        retry = [0.0] * 4 + [0.8] * 6 + [0.0] * 6
        with patch("voice_vad._probabilities", side_effect=[cold, retry]):
            self.assertEqual(later, _detect_with(pcm, None))

    def test_english_chinese_and_silence(self):
        cn = synthesize("请帮我把按钮换成蓝色，别改其他东西。", "cmn")
        en = synthesize("Please use Python to create a new file.", "en")
        for scale in (1, 16):
            with self.subTest(amplitude=1 / scale):
                gap = bytes(64000)
                data = bytes(32000) + cn + gap + en + bytes(32000)
                pcm = array("h", [v // scale for v in memoryview(data).cast("h")])
                regions = segments(pcm.tobytes())
                silence = 16000 + len(cn) // 2 + 16000
                self.assertTrue(any(b < silence for a, b in regions))
                self.assertTrue(any(a > silence for a, b in regions))
                self.assertFalse(any(a < silence < b for a, b in regions))
                self.assertLess(max(b for a, b in regions), len(pcm) - 6400)
                self.assertGreater(min(a for a, b in regions), 6400)


if __name__ == "__main__":
    unittest.main()
