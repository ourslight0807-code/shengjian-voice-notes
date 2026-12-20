"""Local integration tests for media processing, retries and speaker privacy."""

from array import array
import base64
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import wave

HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parent / "plugins" / "voice-notes"
sys.path.insert(0, str(PLUGIN))
import server  # noqa: E402
import speech  # noqa: E402
import storage  # noqa: E402

CLIP = "2f" * 16
THREAD = "test-thread"
SAMPLES = os.environ.get("VOICE_TEST_SAMPLES")
ARCHIVES = os.environ.get("VOICE_TEST_SPEAKER_ARCHIVES")
INVALID_REVISIONS = (None, "", True, 0, [], {}, " ", "-x", "a\n", "a" * 60)


def encode(data):
    return base64.b64encode(data).decode()


def faint_syllable():
    return array("h", (
        round((32 + 22 * math.sin(i * math.tau / 3211)) *
              (math.sin(i * math.tau / 93) + math.sin(i * math.tau / 27)
               + math.sin(i * math.tau / 61) + math.sin(i * math.tau / 17)) / 4)
        for i in range(6400)
    ))


def decode(data):
    return subprocess.run(
        [
            "/usr/bin/gst-launch-1.0",
            "-q",
            "fdsrc",
            "fd=0",
            "!",
            "matroskademux",
            "!",
            "opusdec",
            "!",
            "audioconvert",
            "!",
            "audioresample",
            "!",
            "audio/x-raw,rate=16000,channels=1,format=S16LE",
            "!",
            "fdsink",
            "fd=1",
        ],
        input=data,
        capture_output=True,
        check=True,
    ).stdout


def ui(name, **args):
    return server.call({"name": name, "arguments": args, "_meta": {"threadId": THREAD}})[
        "structuredContent"
    ]


class Engine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pcm = decode((HERE / "sample.webm").read_bytes())

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        for module, name, leaf in [
            (storage, "ROOT", "files"),
            (speech, "PROFILE_DIR", "speaker"),
            (server, "ASR_ROOT", "transcription"),
        ]:
            mock = patch.object(module, name, self.root / leaf)
            mock.start()
            self.addCleanup(mock.stop)

    def save(self, raw, key=CLIP, profile=False):
        return ui("voice_save", pcm=encode(raw), clip=key, profile=profile)

    def test_full_preserves_pcm_silence_edges_and_short_words_with_a_profile(self):
        # The profile is a freshness check only. No voice matching or DSP, even
        # when an isolated word would be shorter than the matcher's minimum.
        word = array("h", (x // 32 for x in array("h", self.pcm)[2400:6400])).tobytes()
        raw = word + bytes(64000) + self.pcm + bytes(96000) + word + bytes(86)
        state = {"installed": True, "enrolled": True, "revision": "test-rev"}
        with (
            patch.object(speech, "speaker", return_value=state) as speaker,
            patch.object(speech, "detect", side_effect=AssertionError("detector")),
            patch.object(speech, "trim", side_effect=AssertionError("trim")),
            patch.object(speech, "denoise", side_effect=AssertionError("DSP")),
            patch.object(speech, "_boost", side_effect=AssertionError("gain")),
            patch.object(speech, "encode", wraps=speech.encode) as encoder,
        ):
            item = ui("voice_save", pcm=encode(raw), clip=CLIP, profile="test-rev", full=True)
        speaker.assert_called_once_with("status")
        self.assertEqual(encoder.call_count, 1)
        self.assertEqual(encoder.call_args.args[0], raw)
        self.assertIs(item["full"], True)
        self.assertEqual(item["filter"], {})
        self.assertEqual(item["ms"], item["rawMs"])
        self.assertEqual(item["ms"], round(len(raw) / 32))
        self.assertEqual(len(item["wave"]), 56)
        actual = decode(Path(item["path"]).read_bytes())
        self.assertEqual(len(actual), len(raw))
        for part in (actual[:len(word)], actual[-len(word)-86:-86]):
            self.assertGreater(max(map(abs, array("h", part))), 20)
        self.assertTrue(ui("voice_library")["clips"][0]["full"])
        self.assertFalse(list(self.root.rglob("*.pcm")))

    def test_full_keeps_quiet_takes_and_does_not_retry_as_another_mode(self):
        raw = bytes(150 * 32)
        request = dict(pcm=encode(raw), clip=CLIP, profile=False)
        one = ui("voice_save", **request, full=True)
        self.assertEqual(one["ms"], 150)
        self.assertEqual(one["wave"], [0] * 56)
        self.assertEqual(len(decode(Path(one["path"]).read_bytes())), len(raw))
        self.assertEqual(ui("voice_save", **request, full=True)["path"], one["path"])
        for wrong in (1, 0, "true", False, None, [], {}):
            with self.assertRaises(storage.VoiceError):
                ui("voice_save", **request, full=wrong)
        with self.assertRaises(storage.VoiceError):
            ui("voice_save", clip="7a"*16, profile=False, pcm=encode(bytes(149 * 32)), full=True)
        ordinary = self.save(self.pcm, key="3a"*16)
        self.assertFalse(ordinary.get("full"))
        with self.assertRaises(storage.VoiceError):
            ui("voice_save", clip=ordinary["clip"], pcm=encode(self.pcm), profile=False, full=True)
        with self.assertRaises(storage.VoiceError):
            ui("voice_reuse", clip=CLIP)
        self.assertTrue(ui("voice_reuse", clip=CLIP, full=True)["full"])

    def test_full_signal_warning_checks_every_sample(self):
        # A single nonzero input that falls between the old preview samples
        # is enough to rule out digital silence, even at the minimum duration.
        raw = bytearray(150 * 32)
        raw[2] = 1
        with patch.object(speech, "speaker", return_value={"enrolled": False}):
            _, _, _, wave = speech.process(bytes(raw), False, full=True)
        self.assertTrue(any(wave))

    def test_full_still_rejects_stale_profile_and_non_app_callers(self):
        req = dict(clip=CLIP, pcm=encode(self.pcm), profile=False, full=True)
        state = {"installed": True, "enrolled": True, "revision": "new"}
        with patch.object(speech, "speaker", return_value=state):
            with self.assertRaisesRegex(storage.VoiceError, "声纹设置"):
                ui("voice_save", **req)
        with self.assertRaises(storage.VoiceError):
            server.call({"name": "voice_save", "arguments": req,
                         "_meta": {"threadId": THREAD, "callId": "model"}})
        self.assertFalse(storage.ROOT.exists())

    def test_no_audio_file_for_silence_or_invalid_pcm(self):
        for data in (b"x", b"\x00" * 64000, b"\x00" * 7001):
            with self.assertRaises(storage.VoiceError):
                self.save(data)
        self.assertFalse(storage.ROOT.exists())

    def test_pauses_are_trimmed_playable_and_size_limited(self):
        segment = self.pcm
        raw = bytes(64000) + segment + bytes(128000) + segment + bytes(64000)
        item = self.save(raw)
        self.assertLess(item["ms"], item["rawMs"] - 6000)
        self.assertGreater(item["ms"], len(segment) / 16 - 600)
        self.assertLess(item["ms"], len(segment) / 16)
        self.assertLess(item["size"], 9400)
        self.assertEqual(len(item["wave"]), 56)
        audio = Path(item["path"]).read_bytes()
        self.assertLess(abs(len(decode(audio)) / 32 - item["ms"]), 65)
        self.assertEqual(base64.b64decode(ui("voice_preview", clip=CLIP)["data"]), audio)

    def test_padding_shortens_only_quiet_margins(self):
        main = array("h", [8000] * 6400)
        blank = array("h", [0] * 4000)
        spans = [(4000, 10400)]
        quiet = (blank + main + blank).tobytes()
        self.assertEqual(len(speech.trim(quiet, spans)) // 32, 560)
        # 150 ms before and 130 ms after the detected word, at 1% of peak.
        edges = array("h", quiet)
        edges[1600:1760] = array("h", [80] * 160)
        edges[12480:12640] = array("h", [-80] * 160)
        kept = array("h", speech.trim(edges.tobytes(), spans))
        self.assertEqual((kept.count(80), kept.count(-80)), (160, 160))
        self.assertEqual(speech.trim(edges.tobytes(), spans, True), speech.trim(quiet, spans, True))

    def test_single_click_does_not_remove_weak_syllable_edges(self):
        samples = array("h", [0] * 4000 + [8000] * 6400 + [0] * 4000)
        samples[1600:1760] = array("h", [80] * 160)
        samples[12480:12640] = array("h", [-80] * 160)
        for index in (None, 7200):
            if index is not None:
                samples[index] = 24000
            kept = array("h", speech.trim(samples.tobytes(), [(4000, 10400)]))
            self.assertEqual((kept.count(80), kept.count(-80)), (160, 160))

    def test_verified_joins_only_shorten_inserted_silence(self):
        # Two accepted regions with 50 ms of genuine quiet at either side of
        # the join. Never import the excluded middle or remove verified PCM.
        samples = array("h", [7800] * 11200 + [0] * 800 + [-10500] * 6000)
        samples.extend(array("h", [0] * 800 + [7800] * 11200))
        spans = [(0, 12000), (18000, 30000)]
        kept = array("h", speech.trim(samples.tobytes(), spans, True))
        self.assertEqual(len(kept), 24000)
        self.assertEqual(kept, samples[:12000] + samples[18000:])
        samples[11200:12000] = array("h", [200] * 800)
        samples[18000:18800] = array("h", [200] * 800)
        kept = array("h", speech.trim(samples.tobytes(), spans, True))
        self.assertEqual(len(kept), 25600)
        self.assertNotIn(-10500, kept)

    def test_isolated_weak_words_get_bounded_gain_beside_loud_speech(self):
        # The rejected gaps must stay out. A full-scale transient in a loud
        # segment must neither clip nor suppress the separate soft words.
        weak = array("h", [-240, 240] * 4800)
        loud = array("h", [-11000, 24000] * 4800)
        loud[250] = -32768
        rejected = array("h", [30000] * 6400)
        pcm = (weak + rejected + loud + rejected + weak).tobytes()
        spans = [(0, 9600), (16000, 25600), (32000, 41600)]
        with (
            patch.object(speech, "speaker", side_effect=[
                {"enrolled": True, "revision": "fixture"}, {"segments": spans}
            ]),
            patch.object(speech, "detect", return_value=[(0, 41600)]),
            patch.object(speech, "denoise", side_effect=lambda raw: raw),
            patch.object(speech, "encode", side_effect=lambda raw: raw),
        ):
            data, ms, _, _ = speech.process(pcm, "fixture")
        out = array("h", data)
        self.assertEqual(ms, 2000)
        self.assertEqual(out[:2], array("h", [-960, 960]))
        self.assertEqual(out[-2:], array("h", [-960, 960]))
        self.assertEqual(out[11200 + 64 : 20800 - 64], loud[64:-64])
        self.assertNotIn(30000, out)
        self.assertEqual(out[9600:11200], array("h", [0] * 1600))

    def test_gain_stays_constant_through_brief_gaps_and_ordinary_speech(self):
        weak = array("h", [-200, 200] * 1600)
        loud = array("h", [-15000, 15000] * 1600)
        # 70 ms is below the minimum. Even a quiet part of a word must
        # not result in a level jump or a second application of the gain.
        continuous = weak.tobytes() + bytes(70 * 32) + loud.tobytes()
        self.assertEqual(speech._boost(continuous), continuous)
        paused = weak.tobytes() + bytes(80 * 32) + loud.tobytes()
        out = array("h", speech._boost(paused))
        self.assertEqual(out[:len(weak)], array("h", (4 * x for x in weak)))
        self.assertEqual(out[-len(loud):], loud)
        self.assertEqual(len(out) * 2, len(paused))
        self.assertEqual(speech._boost(bytes(322)), bytes(322))
        moderate = array("h", [5000] * 1600)
        padded = (weak + array("h", [0] * 1600) + moderate).tobytes()
        gain = array("h", speech._boost(padded))
        self.assertEqual((gain[0], gain[-1]), (-800, 15000))

    def test_gain_does_not_split_a_subthreshold_noise_floor(self):
        for level in (5, 16, 17, -5, -16, -17):
            with self.subTest(level=level):
                take = array("h", [level] * 320 + [0] * 1280 + [240] * 320)
                out = array("h", speech._boost(take.tobytes()))
                head = level * 4 if abs(level) <= 16 else level
                self.assertEqual(out, array("h", [head] * 320 + [0] * 1280 + [960] * 320))

    def test_gain_uses_eighty_ms_at_every_sample_offset(self):
        # Both neighbours end above the quiet peak limit. Even one sample
        # less than 80 ms cannot separate them, regardless of frame phase.
        weak = array("h", [-240, 240] * 160).tobytes()
        loud = array("h", [-32768, 32767] * 160).tobytes()
        boosted = array("h", [-960, 960] * 160).tobytes()
        for samples in (1279, 1280, 1360):
            with self.subTest(samples=samples):
                expected = (boosted if samples >= 1280 else weak) + bytes(samples * 2) + loud
                take = weak + bytes(samples * 2) + loud
                failures = []
                for offset in range(160):
                    lead = bytes(offset * 2)
                    if speech._boost(lead + take) != lead + expected:
                        failures.append(offset)
                self.assertEqual(failures, [], f"Unexpected gain at {len(failures)}/160 offsets")

    def test_gain_requires_both_quiet_peak_and_rms(self):
        # The unaligned 80 ms pause is the only possible split. A lone
        # sample above the peak limit or a steady RMS above 4 rules it out.
        loud = array("h", [-32768, 32767] * 160 + [-32768])
        weak = array("h", [-240, 240] * 160)
        # Four samples at 32 must straddle a frame boundary evenly. Three
        # in one frame exceed the RMS limit even with 79 ms of zeroes.
        for level, start, pulses, gain in (
            (4, 640, [4], 4), (5, 640, [5], 1),
            (0, 640, [-32], 4), (0, 640, [-33], 1),
            (0, 638, [32] * 4, 4), (0, 639, [32] * 4, 1),
        ):
            with self.subTest(level=level, start=start, pulses=pulses):
                gap = array("h", [level] * 1280)
                gap[start:start + len(pulses)] = array("h", pulses)
                take = loud + gap + weak
                out = array("h", speech._boost(take.tobytes()))
                self.assertEqual(len(out), len(take))
                self.assertEqual(out[:len(loud)], loud)
                self.assertEqual(out[-len(weak):], array("h", (gain * x for x in weak)))

    def test_dynamic_gain_limits_beside_full_scale_audio(self):
        syllable = faint_syllable()
        peak = max(map(abs, syllable))
        for size, gain in ((32000, 16), (32001, 4)):
            with self.subTest(size=size):
                take = (syllable * 6)[:size]
                out = array("h", speech._boost(take.tobytes()))
                self.assertEqual(out, array("h", (x * gain for x in take)))

        # A full-scale neighbour must not suppress the independent word or
        # borrow its gain. Check both sides of the 16x cap and 2,000 target.
        loud = array("h", [-32768, 32767] * 160 + [-32768])
        gap = array("h", [0] * 1280)
        for level, gain in ((50, 16), (125, 16), (126, 2000 / 126), (499, 2000 / 499), (500, 4)):
            with self.subTest(peak=level):
                word = array("h", (round(x * level / peak) for x in syllable))
                word[0] = level
                take = loud + gap + word
                out = array("h", speech._boost(take.tobytes()))
                expected = array("h", (round(x * gain) for x in word))
                self.assertEqual(out, loud + gap + expected)

    def test_faint_edges_survive_the_final_webm(self):
        # Check the word itself after denoise/gain/Opus. A louder sentence
        # can give an excellent whole-file score even when the word vanished.
        from statistics import correlation
        with patch.object(sys, "path", [str(HERE), *sys.path]):
            from test_voice_vad import synthesize
            from measure_audio import envelope

        sentence = synthesize("我们再核对一下会议时间。", "cmn")
        for word, voice in (("不", "cmn"), ("五", "cmn+f4")):
            src = memoryview(synthesize(word, voice)).cast("h")
            soft = array("h", (round(x / 128) for x in src)).tobytes()
            gap = bytes(350 * 32)
            for first in (True, False):
                with self.subTest(word=word, first=first):
                    pcm = soft + gap + sentence if first else sentence + gap + soft
                    start = 0 if first else (len(pcm) - len(soft)) // 2
                    spans = speech.detect(pcm)
                    ranges = speech._trim_ranges(memoryview(pcm).cast("h"), spans, False)
                    # A single contiguous output interval must contain the
                    # active part of this word, including its weak consonants.
                    a, b = ranges[0 if first else -1]
                    left = max(a, start)
                    right = min(b, start + len(src))
                    self.assertGreaterEqual(right - left, len(src) * 0.90)
                    with patch.object(speech, "detect", return_value=spans):
                        webm, kept, _, _ = speech.process(pcm, False)
                    body = decode(webm)
                    self.assertEqual(round(len(body) / 32), kept)
                    offset = 0 if first else len(body) // 2 - (b - a)
                    decoded = body[(offset + left - a) * 2 : (offset + right - a) * 2]
                    self.assertGreater(correlation(envelope(pcm[left*2:right*2]),
                                                   envelope(decoded)), 0.82)
                    data = memoryview(decoded).cast("h")
                    self.assertGreater(sum(x*x for x in data) / len(data), 100**2)

    def test_envelope_inside_soft_word_and_noise_guard(self):
        # Kept PCM only. A separate quiet syllable must be uniformly audible
        # even if many of its samples are below the old silence threshold.
        syllable = faint_syllable()
        loud = array("h", [-24000, 16000] * 4800)
        gap = array("h", [0] * 1600)
        for lead in (True, False):
            with self.subTest(lead=lead):
                data = syllable + gap + loud if lead else loud + gap + syllable
                out = array("h", speech._boost(data.tobytes()))
                part = out[:len(syllable)] if lead else out[-len(syllable):]
                self.assertEqual(len(data), len(out))
                self.assertEqual(loud, out[-len(loud):] if lead else out[:len(loud)])
                self.assertEqual(part, array("h", (16 * x for x in syllable)))
        # Stationary low tones and impulses keep the existing 4x cap.
        tone = array("h", (round(85 * math.sin(i * math.tau / 40)) for i in range(6400)))
        click = array("h", [0] * 5000)
        click[2120] = 90
        for noise in (tone, click):
            boosted = array("h", speech._boost((noise + gap + loud).tobytes()))
            self.assertLessEqual(max(map(abs, boosted[:len(noise)])), 4 * max(map(abs, noise)))

    def test_padded_bounds_can_start_in_reverse_order(self):
        # The first span qualifies for 80 ms of padding, the second for
        # 200 ms. Their union must not lose the earlier start of the latter.
        data = array("h", [0] * 4000 + [16000] * 1600 + [640] * 1600)
        data[2570:2670] = array("h", [70] * 100)
        spans = [(4000, 5600), (5600, 7200)]
        self.assertEqual(speech._padded(data, *spans[0])[0], 2720)
        self.assertEqual(speech._padded(data, *spans[1])[0], 2400)
        raw = data.tobytes()
        out = array("h", speech.trim(raw, spans))
        self.assertEqual(len(out), 4800)
        self.assertEqual(out.count(70), 100)
        self.assertNotIn(70, array("h", speech.trim(raw, spans, True)))

    def test_separate_vad_policies_for_enrollment_and_matching(self):
        with (
            patch.object(speech, "segments", return_value=[(0, 16000)]) as vad,
            patch.object(speech, "speaker", side_effect=[
                {"enrolled": True, "revision": "v"}, {"segments": [(0, 16000)]}, {},
            ]),
            patch.object(speech, "denoise", side_effect=lambda raw: raw),
            patch.object(speech, "encode", side_effect=lambda raw: raw),
        ):
            sample = bytes(32000)
            speech.process(sample, "v")
            vad.assert_called_once_with(sample, purpose="match", recovered=[])
            vad.reset_mock()
            speech.enroll(sample * 10)
            vad.assert_called_once_with(sample * 10, purpose="enroll", recovered=None)

    def test_verified_join_never_exceeds_the_file_limit(self):
        # Preserve the normal 100 ms join unless it would push a recording
        # past the duration limit. Never sacrifice verified samples for it.
        gap = array("h", [27000] * 480)
        voice = array("h", [8000] * 10000)
        signals = voice + gap + voice
        spans = [(0, 10000), (10480, 20480)]
        self.assertEqual(len(speech.trim(signals.tobytes(), spans, True)) // 2, 21600)
        with patch.object(speech, "PCM_SIZE", 2 * len(signals)):
            out = array("h", speech.trim(signals.tobytes(), spans, True))
        self.assertEqual(len(out), len(signals))
        self.assertNotIn(27000, out)
        self.assertEqual(out[10000:10480], array("h", [0] * 480))

    def test_matcher_receives_marks_in_the_same_order_as_the_audio(self):
        def identify(pcm, *, purpose, recovered):
            self.assertEqual(purpose, "match")
            recovered.append(0)
            return [(0, 16000), (20000, 36000)]

        with (
            patch.object(speech, "segments", side_effect=identify),
            patch.object(speech, "speaker", side_effect=[
                {"enrolled": True, "revision": "test"},
                {"segments": [[20000, 36000]], "removed_ms": 1000},
            ]) as matcher,
            patch.object(speech, "denoise", side_effect=lambda raw: raw),
            patch.object(speech, "encode", side_effect=lambda raw: raw),
        ):
            pcm = array("h", [-1000] * 20000 + [15000] * 16000).tobytes()
            out, ms, stats, _ = speech.process(pcm, "test")
            matcher.assert_called_with("match", pcm, [(0, 16000), (20000, 36000)],
                                       "test", recovered=[0])
            self.assertEqual(ms, 1000)
            self.assertGreaterEqual(min(array("h", out)), 0)
            self.assertEqual(stats["removed_ms"], 1000)

    def test_match_reply_cannot_restore_unsubmitted_or_unverified_audio(self):
        # Accepted neighbours may be joined. The 500-sample gap between
        # the second and third windows was never submitted for matching.
        spans = [(0, 9000), (9000, 18000), (18500, 27500)]
        pcm = bytes(27500 * 2)

        def match(segments, **fields):
            reply = dict(ok=True, installed=True, enrolled=True, segments=segments)
            reply.update(fields)
            result = subprocess.CompletedProcess([], 0, json.dumps(reply).encode())
            with patch.object(subprocess, "run", return_value=result):
                return speech.speaker("match", pcm, spans, "fixture")

        for valid in ([[0, 18000], [18500, 27500]], [[200, 17800]], [[0, 8800]], []):
            with self.subTest(valid=valid):
                self.assertEqual(match(valid)["segments"], valid)
        for invalid in (
            [[0, 27500]], [[18500, 27500], [0, 9000]], [[0, 9000], [8999, 18000]],
            [[1000, 18000]], [[0, 17799]],  # Sub-550 ms contributions cannot be pooled.
            [[0, 8799]], [[18500, 27501]], [[False, 9000]], [[0]], None,
        ):
            with self.subTest(invalid=invalid), self.assertRaises(storage.VoiceError):
                match(invalid)
        for field in ("installed", "enrolled"):
            for value in (False, 1, None):
                with self.subTest(field=field, value=value), self.assertRaises(storage.VoiceError):
                    match([[0, 9000]], **{field: value})

    def test_match_requires_windows_and_confirmed_profile_before_invoking_helper(self):
        pcm = bytes(9000 * 2)
        with patch.object(subprocess, "run") as helper:
            reply = b'{"ok":true,"installed":true,"enrolled":true,"segments":[]}'
            helper.return_value = subprocess.CompletedProcess([], 0, reply)
            for args in ({"spans": [(0, 9000)]}, {"revision": "fixture"}):
                with self.subTest(args=args), self.assertRaises(storage.VoiceError):
                    speech.speaker("match", pcm, **args)
            self.assertEqual(helper.call_count, 0)

    def test_match_rejects_conflicting_segments_and_durations(self):
        spans = [(0, 16000)]
        base = b'{"ok":true,"installed":true,"enrolled":true,"segments":[[0,16000]],'
        for suffix in (
            b'"segments":[[0,8800]]}', b'"removed_ms":1000}', b'"short_ms":1}',
            b'"kept_ms":false}', b'"uncertain_ms":1001}', b'"speech_ms":999}',
        ):
            reply = subprocess.CompletedProcess([], 0, base + suffix)
            with self.subTest(suffix=suffix), patch.object(subprocess, "run", return_value=reply):
                with self.assertRaises(storage.VoiceError):
                    speech.speaker("match", bytes(32000), spans, "fixture")

    def test_invalid_profile_cannot_reach_status_or_encoding(self):
        with patch.object(speech, "speaker") as speaker, patch.object(speech, "encode") as encoder:
            # False disables filtering. "none" belongs only to uninstall.
            for profile in (*INVALID_REVISIONS, "none"):
                for full in (False, True):
                    with self.subTest(profile=profile, full=full):
                        with self.assertRaises(storage.VoiceError):
                            speech.process(self.pcm, profile, full=full)
            speaker.assert_not_called()
            encoder.assert_not_called()

    def test_all_short_speech_is_distinct_from_a_rejected_speaker(self):
        spans = [(0, 8704), (11264, 19968)]
        with (
            patch.object(speech, "speaker", return_value={"enrolled": True, "revision": "r"}) as sp,
            patch.object(speech, "detect", return_value=spans),
            self.assertRaisesRegex(storage.VoiceError, "太短.*声纹"),
        ):
            speech.process(bytes(39936), "r")
        sp.assert_called_once_with("status")

    def test_opus_container_saves_bytes_without_changing_decoded_audio(self):
        original = subprocess.run
        def old_command(args, **kwargs):
            args = [x for x in args if not x.startswith("writing-app=")]
            for i, arg in enumerate(args):
                if arg.startswith(("min-index-interval=", "min-cluster-duration=")):
                    args[i] = arg.split("=")[0] + "=2000000000"
            return original(args, **kwargs)
        raw = self.pcm * 5 + self.pcm[:86]
        with patch.object(subprocess, "run", side_effect=old_command):
            legacy = speech.encode(raw)
        current = speech.encode(raw)
        self.assertLess(len(current), len(legacy))
        self.assertEqual(decode(current), decode(legacy))
        self.assertEqual(len(decode(current)), len(raw))

    def test_noise_reduction_and_odd_length_tail(self):
        # Optional on systems with the base Opus tools but without webrtcdsp.
        inspect = Path("/usr/bin/gst-inspect-1.0")
        if not inspect.is_file() or subprocess.run(
            [str(inspect), "--exists", "webrtcdsp"], timeout=5
        ).returncode:
            self.skipTest("Optional local WebRTC noise reduction is unavailable")
        signal = array(
            "h", (round(1000 * math.sin(math.tau * 50 * i / 16000)) for i in range(16159))
        )
        signal[0] = signal[-1] = 15000
        cleaned = array("h", speech.denoise(signal.tobytes()))
        self.assertEqual(len(cleaned), len(signal))
        self.assertGreater(cleaned[0], 2000)
        self.assertGreater(cleaned[-1], 2000)
        self.assertLess(max(map(abs, cleaned[8000:14000])), 500)

    def test_denoise_failure_keeps_only_verified_samples(self):
        original = array("h", [10000] * 4000 + [-12000] * 8000 + [10000] * 4000).tobytes()
        spans = [(0, 4000), (12000, 16000)]
        selected = speech.trim(original, spans, True)
        with patch.object(subprocess, "run", side_effect=OSError):
            self.assertEqual(speech.denoise(selected), selected)
        # An incomplete DSP response must not restore a rejected speaker.
        status = {"enrolled": True, "revision": "known"}
        with (
            patch.object(speech, "speaker", side_effect=[status, {"segments": spans}]),
            patch.object(speech, "detect", return_value=[(0, 16000)]),
            patch.object(speech, "encode", side_effect=lambda raw: raw),
            patch.object(subprocess, "run") as run,
        ):
            run.return_value.stdout = bytes(100)
            data, ms, _, _ = speech.process(original, "known")
            self.assertTrue(run.call_args.kwargs["input"].startswith(selected))
            self.assertEqual(ms, 600)
            # One bounded gain for the entire take, including the 100 ms join.
            expected = array("h", (round(x * 1.5) for x in array("h", selected)))
            self.assertEqual(data, expected.tobytes())

    def test_retry_and_reuse_do_not_inherit_cleanup(self):
        m = self.save(self.pcm)
        first = Path(m["path"]).read_bytes()
        server.call(
            {
                "name": "voice_listen",
                "arguments": {"clip": CLIP},
                "_meta": {
                    "threadId": THREAD,
                    "x-codex-turn-metadata": {"thread_id": THREAD, "turn_id": "old-turn"},
                },
            }
        )
        self.assertTrue(ui("voice_library")["clips"][0]["read"])
        self.assertFalse(self.save(self.pcm)["read"])
        self.assertEqual(Path(m["path"]).read_bytes(), first)
        with self.assertRaises(storage.VoiceError):
            self.save(self.pcm * 2)
        self.assertEqual(Path(m["path"]).read_bytes(), first)

    def test_failed_commit_does_not_publish_audio(self):
        with patch.object(storage.Store, "write_meta", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.save(self.pcm)
        self.assertEqual(list(storage.folder(THREAD).iterdir()), [])
        self.save(self.pcm)
        self.assertEqual(len(ui("voice_library")["clips"]), 1)

    def test_orphan_index_recovery_requires_identical_source(self):
        m = self.save(self.pcm)
        ui("voice_keep", clip=CLIP, keep=True)
        Path(m["path"]).unlink()
        with self.assertRaises(storage.VoiceError):
            self.save(self.pcm * 2)
        restored = self.save(self.pcm)
        self.assertTrue(Path(restored["path"]).is_file())
        self.assertTrue(restored["keep"])

    def test_no_adoption_of_foreign_file(self):
        path = storage.folder(THREAD) / (CLIP + ".webm")
        with storage.opened(THREAD, create=True):
            path.write_bytes(b"foreign")
        with self.assertRaises(storage.VoiceError):
            self.save(self.pcm)
        self.assertEqual(path.read_bytes(), b"foreign")

    def test_ui_actions_not_callable_by_model(self):
        for t in server.TOOLS:
            if t["name"] in {"voice_panel", "voice_listen"}:
                continue
            with self.assertRaises(storage.VoiceError):
                server.call(
                    {
                        "name": t["name"],
                        "arguments": {k: "" for k in t["inputSchema"]["properties"]},
                        "_meta": {"threadId": THREAD, "callId": "function"},
                    }
                )
        self.assertFalse(storage.ROOT.exists())

    def test_voice_forget_requires_confirmed_revision_for_both_actions(self):
        # An unversioned request from an older window could erase a profile
        # enrolled after the confirmation was shown, including on uninstall.
        schema = server.INDEX["voice_forget"]["inputSchema"]
        self.assertIn("revision", schema["required"])
        self.assertEqual(schema["properties"]["revision"]["type"], "string")
        with patch.object(speech, "speaker", return_value={"enrolled": False}) as speaker:
            for action in ("forget", "uninstall"):
                with self.assertRaises(storage.VoiceError):
                    ui("voice_forget", action=action)
                for revision in (*INVALID_REVISIONS, False):
                    with self.subTest(action=action, revision=revision):
                        with self.assertRaises(storage.VoiceError):
                            ui("voice_forget", action=action, revision=revision)
            with self.assertRaises(storage.VoiceError):
                ui("voice_forget", action="forget", revision="none")
            for invalid in ("status", None, 0, []):
                with self.subTest(action=invalid), self.assertRaises(storage.VoiceError):
                    ui("voice_forget", action=invalid, revision="a-b")
            speaker.assert_not_called()
            for action, revision in (("forget", "a-b"), ("uninstall", "a-b"), ("uninstall", "none")):
                ui("voice_forget", action=action, revision=revision)
                speaker.assert_called_once_with(action, revision=revision)
                speaker.reset_mock()

    def test_speaker_rejects_unconfirmed_removal_before_invoking_helper(self):
        with patch.object(subprocess, "run") as helper:
            helper.return_value = subprocess.CompletedProcess([], 0, b'{"ok":true}')
            for action in ("forget", "uninstall"):
                for revision in (*INVALID_REVISIONS, False):
                    with self.subTest(action=action, revision=revision):
                        with self.assertRaises(storage.VoiceError):
                            speech.speaker(action, revision=revision)
            with self.assertRaises(storage.VoiceError):
                speech.speaker("forget", revision="none")
            helper.assert_not_called()

    def test_dangling_speaker_directory_is_not_an_empty_profile(self):
        speech.PROFILE_DIR.symlink_to(self.root / "missing", target_is_directory=True)
        with self.assertRaises(storage.VoiceError):
            speech.speaker("status")
        with patch.object(speech, "encode") as encoder, patch.object(speech, "detect") as detector:
            for full in (False, True):
                with self.subTest(full=full), self.assertRaises(storage.VoiceError):
                    speech.process(self.pcm, False, full=full)
            detector.assert_not_called()
            encoder.assert_not_called()

    def test_malformed_speaker_status_is_rejected(self):
        speech.PROFILE_DIR.mkdir(mode=0o700)
        replies = (
            b'[]',
            b'{"ok":"0","installed":false,"enrolled":false}',
            b'{"ok":true,"installed":false,"enrolled":0}',
            b'{"ok":true,"enrolled":false}',
            b'{"ok":true,"installed":true,"enrolled":true,"revision":"none"}',
            b'{"ok":true,"installed":true,"enrolled":false,"revision":"stale"}',
            b'{"ok":false,"ok":true,"installed":false,"enrolled":false}',
            b'{"ok":true,"installed":true,"enrolled":false,"bytes":NaN}',
        )
        with patch.object(subprocess, "run") as helper:
            for reply in replies:
                helper.return_value = subprocess.CompletedProcess([], 0, reply)
                with self.subTest(reply=reply), self.assertRaises(storage.VoiceError):
                    speech.speaker("status")

    def test_conflicting_profile_cannot_disable_matching(self):
        raw = (b'{"ok":true,"installed":true,"enrolled":true,"revision":"active",'
               b'"enrolled":false,"revision":""}')
        with (
            patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, raw)),
            patch.object(speech, "_selected_speech", side_effect=AssertionError("selection")),
            patch.object(speech, "encode", side_effect=AssertionError("encoding")),
        ):
            for full in (False, True):
                with self.subTest(full=full), self.assertRaises(storage.VoiceError):
                    speech.process(self.pcm, False, full=full)

    def test_speaker_actions_require_a_consistent_result(self):
        off = dict(installed=False, enrolled=False, revision="")
        ready = dict(installed=True, enrolled=False, revision="")
        active = dict(installed=True, enrolled=True, revision="saved")
        repair = dict(installed=False, enrolled=True, revision="saved")
        with patch.object(subprocess, "run") as helper:
            for command, good, bad in (
                ("install", (ready, active), (off, repair)),
                ("enroll", (active,), (off, ready, repair)),
                ("forget", (off, ready), (active, repair)),
                ("uninstall", (off,), (active, ready, repair)),
            ):
                for state in (*good, *bad, {}):
                    response = json.dumps(dict(ok=True, **state)).encode()
                    helper.return_value = subprocess.CompletedProcess([], 0, response)
                    args = {"revision": "saved"} if command in ("forget", "uninstall") else {}
                    with self.subTest(command=command, state=state):
                        if state in good:
                            self.assertEqual(speech.speaker(command, **args), state)
                        else:
                            with self.assertRaises(storage.VoiceError):
                                speech.speaker(command, **args)

    def test_missing_component_blocks_both_save_modes_but_allows_repair(self):
        # Components may disappear after the UI checked the recording mode.
        import hashlib
        import struct

        speech.PROFILE_DIR.mkdir(mode=0o700)
        profile = speech.PROFILE_DIR / "voiceprint-v1.bin"
        payload = b"VOICENOTES:CAMPP-V1\0" + struct.pack("<f", 1.0) + bytes(191 * 4)
        data = payload + hashlib.sha256(payload).digest()
        profile.write_bytes(data)
        profile.chmod(0o600)
        status = ui("voice_profile", action="status", pcm="")
        self.assertFalse(status["installed"])
        self.assertTrue(status["enrolled"])
        for options in ({}, {"full": True}):
            with self.subTest(options=options), self.assertRaisesRegex(storage.VoiceError, "恢复声纹组件"):
                ui("voice_save", pcm=encode(self.pcm), clip=CLIP,
                   profile=status["revision"], **options)
        self.assertEqual(profile.read_bytes(), data)
        self.assertFalse(storage.ROOT.exists())

    def test_old_window_cannot_clear_a_replaced_voiceprint(self):
        import hashlib
        import struct

        root = speech.PROFILE_DIR
        root.mkdir(mode=0o700)
        profile = root / "voiceprint-v1.bin"

        def register(first):
            payload = b"VOICENOTES:CAMPP-V1\0" + struct.pack("<f", first) + bytes(191 * 4)
            profile.write_bytes(payload + hashlib.sha256(payload).digest())
            profile.chmod(0o600)
            return ui("voice_profile", action="status", pcm="")["revision"]

        old = register(1.0)
        self.assertFalse(ui("voice_forget", action="forget", revision=old)["enrolled"])
        with self.assertRaisesRegex(storage.VoiceError, "声纹已变化"):
            ui("voice_forget", action="forget", revision=old)
        new = register(-1.0)
        self.assertNotEqual(old, new)
        original = profile.read_bytes()
        with self.assertRaisesRegex(storage.VoiceError, "声纹已变化"):
            ui("voice_forget", action="forget", revision=old)
        for revision in (old, "none"):
            with self.subTest(revision=revision):
                with self.assertRaisesRegex(storage.VoiceError, "声纹已变化"):
                    ui("voice_forget", action="uninstall", revision=revision)
        self.assertEqual(profile.read_bytes(), original)
        self.assertTrue(ui("voice_profile", action="status", pcm="")["enrolled"])
        self.assertFalse(ui("voice_forget", action="forget", revision=new)["enrolled"])
        self.assertFalse(profile.exists())
        self.assertFalse(ui("voice_forget", action="uninstall", revision="none")["installed"])
        current = register(1.0)
        self.assertFalse(ui("voice_forget", action="uninstall", revision=current)["enrolled"])
        self.assertFalse(profile.exists())

    def test_clip_reference_must_be_scoped_to_current_chat(self):
        for key in ("../" + CLIP, "/etc/hosts", "x" * 32, 1, None, CLIP.upper()):
            with self.assertRaises(storage.VoiceError):
                ui("voice_preview", clip=key)
        with self.assertRaises(storage.VoiceError):
            server.call(
                {
                    "name": "voice_listen",
                    "arguments": {"clip": CLIP},
                    "_meta": {
                        "threadId": THREAD,
                        "x-codex-turn-metadata": {"thread_id": "elsewhere"},
                    },
                }
            )

    def test_keep_delete_and_permissions(self):
        saved = self.save(self.pcm)
        path = Path(saved["path"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertTrue(ui("voice_keep", clip=CLIP, keep=True)["keep"])
        with self.assertRaises(storage.VoiceError):
            ui("voice_delete", clip=CLIP, confirm="wrong")
        self.assertTrue(path.exists())
        self.assertTrue(ui("voice_delete", clip=CLIP, confirm=CLIP)["removed"])
        self.assertFalse(path.parent.exists())

    @unittest.skipUnless(SAMPLES and ARCHIVES, "Optional reference speaker samples and models")
    def test_cross_speaker_and_reenrollment(self):
        def sample(name):
            with wave.open(str(Path(SAMPLES) / (name + ".wav"))) as w:
                return w.readframes(w.getnframes())

        a, b, c = [sample(n) for n in ("speaker1_a", "speaker1_b", "speaker2_a")]
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(PLUGIN / "speaker/install_speaker.py"),
                "install",
                "--root",
                str(speech.PROFILE_DIR),
                "--archive-dir",
                ARCHIVES,
            ],
            capture_output=True,
            check=True,
        )
        rev = ui("voice_register", pcm=encode(a * 3))["revision"]
        self.assertEqual(ui("voice_profile", action="status", pcm="")["revision"], rev)
        with self.assertRaises(storage.VoiceError):
            ui("voice_register", pcm=encode(c * 2))
        with self.assertRaises(storage.VoiceError):
            self.save(c, profile=rev)
        with self.assertRaises(storage.VoiceError):
            self.save(c, profile=False)
        mixed = b + c + b
        item = self.save(mixed, profile=rev)
        self.assertGreater(item["filter"]["removed_ms"], 2500)
        self.assertTrue(4800 < item["ms"] < 11300)
        self.assertFalse(ui("voice_forget", action="forget", revision=rev)["enrolled"])
        newrev = ui("voice_register", pcm=encode(a * 3))["revision"]
        self.assertNotEqual(newrev, rev)
        with self.assertRaises(storage.VoiceError):
            self.save(b, "3c" * 16, rev)
        self.assertFalse(ui("voice_forget", action="uninstall", revision=newrev)["installed"])
        self.assertFalse(list(speech.PROFILE_DIR.iterdir()))


if __name__ == "__main__":
    unittest.main()
