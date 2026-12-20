"""Synthetic-only checks for the maintenance inspector's read boundary."""

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from maintenance import audio  # noqa: E402

storage = audio.storage
CLIP = "af" * 16
THREAD = "synthetic-thread"
SECRET = "must-never-appear"


class InspectAudio(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name).resolve() / "private"
        for override in (
            patch.object(storage, "ROOT", folder),
            patch.dict(os.environ, CODEX_THREAD_ID=THREAD),
        ):
            override.start()
            self.addCleanup(override.stop)

    def save(self, scope=storage.START, *, native=False, **fields):
        with storage.opened(scope, create=True) as s:
            s.save(CLIP, (HERE / "sample.webm").read_bytes(), 2435, profile=False, raw_ms=3555)
            meta, _ = s.metadata(CLIP)
            if native:
                meta.update(landing="", native=True, prepared_at=meta["when"])
            meta.update(fields)
            s.write_meta(meta)
            return s.path / (CLIP + ".webm")

    def denied(self, clip=CLIP):
        with self.assertRaises(ValueError) as ctx:
            audio.inspect_clip(clip)
        for text in (CLIP, THREAD, str(storage.ROOT), SECRET):
            self.assertNotIn(text, str(ctx.exception))

    def test_synthetic_does_not_use_home_or_asr(self):
        with (
            patch.object(storage, "opened", side_effect=AssertionError),
            patch.object(audio.asr, "transcribe", side_effect=AssertionError),
        ):
            result = audio.synthetic_check()
        self.assertTrue(result["ok"])
        self.assertIsNone(result["raw_ms"])
        self.assertFalse(result["flags"])
        self.assertLess(abs(result["decoded_ms"] - 2435), 60)
        self.assertGreater(result["peak_dbfs"], result["rms_dbfs"])
        self.assertEqual(result["bytes"], (HERE / "sample.webm").stat().st_size)

    def test_self_check_rejects_wrong_fixture_and_broken_decoder(self):
        with (
            patch.object(audio.asr, "decode", return_value=[0.0] * 38960),
            self.assertRaises(ValueError),
        ):
            audio.synthetic_check()
        fake = storage.ROOT.parent / "tests"
        fake.mkdir()
        sample = fake / "sample.webm"
        sample.symlink_to(HERE / "sample.webm")
        with (
            patch.object(audio, "ROOT", fake.parent),
            patch.object(audio.asr, "decode", side_effect=AssertionError),
        ):
            with self.assertRaises(ValueError):
                audio.synthetic_check()
            sample.unlink()
            sample.write_bytes((HERE / "another.webm").read_bytes())
            with self.assertRaises(ValueError):
                audio.synthetic_check()

    def test_constant_decoder_output_is_not_speech(self):
        with (
            patch.object(audio.asr, "decode", return_value=[0.25] * 38960),
            self.assertRaises(ValueError),
        ):
            audio.synthetic_check()

    def test_native_no_enumeration_no_claim_or_private_output(self):
        stats = {"removed_ms": 900, "short_ms": 300, "uncertain_ms": 200}
        file = self.save(native=True, filter={**stats, "extra": SECRET}, extra=SECRET)
        side = file.with_name("." + CLIP + ".json")
        before = (side.read_bytes(), file.read_bytes())
        with (
            patch.object(storage.os, "listdir", side_effect=AssertionError),
            patch.object(storage.Store, "write_meta", side_effect=AssertionError),
        ):
            result = audio.inspect_clip(CLIP)
        self.assertEqual((side.read_bytes(), file.read_bytes()), before)
        self.assertEqual(result["filter"], stats)
        self.assertEqual((result["raw_ms"], result["kept_ms"]), (3555, 2435))
        text = json.dumps(result, allow_nan=False)
        for value in (SECRET, CLIP, THREAD, storage.digest(before[1]), str(storage.ROOT)):
            self.assertNotIn(value, text)

    def test_full_capture_is_identifiable_and_inconsistent_modes_are_rejected(self):
        file = self.save(native=True, full=True, rawMs=2435, v=2)
        self.assertIs(audio.inspect_clip(CLIP)["full"], True)
        side = file.with_name("." + CLIP + ".json")
        original = json.loads(side.read_bytes())
        for change in ({"full": "yes"}, {"full": False}, {"rawMs": 3000},
                       {"filter": {"removed_ms": 0}}, {"v": 1}):
            side.write_text(json.dumps({**original, **change}))
            self.denied()
        self.assertTrue(file.exists())

    def test_only_own_thread_or_its_claimed_start_clip(self):
        file = self.save(THREAD, turn="current")
        self.assertTrue(audio.inspect_clip(CLIP)["ok"])
        with patch.dict(os.environ, CODEX_THREAD_ID="other"):
            self.denied()
        self.assertTrue(file.exists())
        self.save(landing=audio.handoff.owner("other"), prepared_at=10, turn="current")
        with patch.dict(os.environ, CODEX_THREAD_ID="other"):
            self.assertTrue(audio.inspect_clip(CLIP)["ok"])
        with patch.dict(os.environ, CODEX_THREAD_ID="third"):
            self.denied()

    def test_bad_clip_or_missing_thread_rejected_before_open(self):
        with patch.object(storage, "opened", side_effect=AssertionError):
            for clip in (None, 123, CLIP.upper(), CLIP + "\n", CLIP + ".webm", "../" + CLIP):
                self.denied(clip)
            for thread in ("", "../", "unsafe path"):
                with patch.dict(os.environ, CODEX_THREAD_ID=thread):
                    self.denied()

    def test_unprepared_or_unclaimed_panel_is_not_native(self):
        self.save()
        self.denied()
        with storage.opened(storage.START) as s:
            meta, _ = s.metadata(CLIP)
            s.write_meta({**meta, "landing": "", "prepared_at": 10})
        self.denied()

    def test_webm_must_be_private_before_and_during_read(self):
        path = self.save(native=True)
        path.chmod(0o644)
        with patch.object(storage.Store, "audio", side_effect=AssertionError):
            self.denied()
        path.chmod(0o600)
        read = storage.Store.audio

        def changed(store, meta):
            data = read(store, meta)
            path.chmod(0o640)
            return data

        with (
            patch.object(storage.Store, "audio", changed),
            patch.object(audio.asr, "decode", side_effect=AssertionError),
        ):
            self.denied()

    def test_index_changed_while_reading_rejects_old_authorization(self):
        path = self.save(native=True)
        index = path.with_name("." + CLIP + ".json")
        read = storage.Store.audio

        def changed(store, meta):
            data = read(store, meta)
            current = json.loads(index.read_bytes())
            current["landing"] = audio.handoff.owner("different")
            index.write_text(json.dumps(current))
            return data

        with (
            patch.object(storage.Store, "audio", changed),
            patch.object(audio.asr, "decode", side_effect=AssertionError),
        ):
            self.denied()

    def test_inspection_never_recovers_an_interrupted_batch(self):
        path = self.save(native=True)
        log = path.parent / ".prepare-v1"
        log.write_bytes(b"uncommitted")
        log.chmod(0o600)
        with (
            patch.object(audio.handoff, "recover_batch", create=True, side_effect=AssertionError),
            patch.object(audio.asr, "decode", side_effect=AssertionError),
        ):
            self.denied()
        self.assertEqual(log.read_bytes(), b"uncommitted")

    def test_unusable_decoder_output_stays_a_sanitized_error(self):
        self.save(native=True)
        for bad in ([], [0.25], [float("nan")] * 32):
            with self.subTest(count=len(bad)), patch.object(audio.asr, "decode", return_value=bad):
                self.denied()
                with self.assertRaises(ValueError):
                    audio.synthetic_check()
        with patch.object(audio.asr, "decode", side_effect=RuntimeError(SECRET)):
            self.denied()

    def test_malformed_stats_do_not_blame_decoder(self):
        self.save(native=True, filter={"removed_ms": SECRET})
        with self.assertRaisesRegex(ValueError, "索引") as ctx:
            audio.inspect_clip(CLIP)
        self.assertNotIn("GStreamer", str(ctx.exception))

    def test_inconsistent_metadata_flags_and_valid_inserted_pauses(self):
        import speech

        # Active verified edges need 100 ms of silence even if the original gap
        # was shorter. Never infer a fault solely from a longer kept_ms.
        pcm = b"\x00\x10" * (1101 * 16)
        cut = speech.trim(pcm, [(0, 8800), (8816, 17616)], verified=True)
        self.assertEqual(len(cut) // 32, 1200)
        stats = {"short_ms": 0, "uncertain_ms": 0, "removed_ms": 0}
        for raw, kept, filt, consistent in (
            (1101, 1200, stats, True),
            (1101, 1200, {}, False),
            (1, 1000, {}, False),
            (1, 1000, stats, False),
            (1500, 1000, {**stats, "short_ms": 500}, False),
            (2200, 150, {**stats, "removed_ms": 2250}, False),
            (1500, 150, {**stats, "removed_ms": 1350}, False),
            (1550, 549, {**stats, "removed_ms": 1000}, False),
            (1550, 550, {**stats, "removed_ms": 1000}, True),
            (1549, 550, {**stats, "removed_ms": 1000}, False),
            # A join needs two retained spans of at least 550 ms each,
            # plus at most 100 ms of silence in the saved recording.
            (2000, 900, {**stats, "removed_ms": 1250}, False),
            (1601, 1150, {**stats, "removed_ms": 500}, True),
            (1601, 1200, {**stats, "removed_ms": 500}, True),
            (1500, 1000, {**stats, "removed_ms": 500, "short_ms": 500}, True),
            (1500, 1000, {**stats, "removed_ms": 500, "uncertain_ms": 1400}, True),
            # A short fragment between rejected windows may itself have an
            # uncertain score. Its duration contributes to both counters.
            (1500, 1000, {"short_ms": 400, "removed_ms": 500, "uncertain_ms": 1400}, True),
            (1500, 1000, {**stats, "uncertain_ms": 1600}, False),
        ):
            meta = {"ms": kept, "rawMs": raw, "filter": filt}
            with (
                self.subTest(meta=meta),
                patch.object(audio.asr, "decode", return_value=[0.25] * (kept * 16)),
            ):
                result = audio._measure(b"\x1aE\xdf\xa3", meta)
                self.assertEqual(result["flags"], [] if consistent else ["metadata_inconsistent"])

    def test_filtered_duration_without_raw_length(self):
        stats = {"short_ms": 0, "uncertain_ms": 0, "removed_ms": 0}
        self.assertTrue(audio._timing({"ms": 549, "filter": stats})[-1])
        self.assertFalse(audio._timing({"ms": 550, "filter": stats})[-1])
        self.assertFalse(audio._timing({"ms": 549})[-1])
        for key in stats:
            with self.subTest(key=key), self.assertRaises(audio._InvalidStats):
                audio._timing({"ms": 550, "filter": {**stats, key: -1}})

    def test_malformed_index_and_untrusted_fields(self):
        path = self.save(native=True)
        side = path.with_name("." + CLIP + ".json")
        raw = side.read_bytes()
        with patch.object(audio.asr, "decode", side_effect=AssertionError):
            for bad in (
                b"{",
                b'{"rawMs":123,' + raw[1:],
                json.dumps({**json.loads(raw), "rawMs": True}).encode(),
                json.dumps({**json.loads(raw), "rawMs": None}).encode(),
                json.dumps({**json.loads(raw), "filter": {"removed_ms": SECRET}}).encode(),
                json.dumps({**json.loads(raw), "ms": 1_000_000}).encode(),
            ):
                side.write_bytes(bad)
                self.denied()
            side.write_bytes(raw)
            side.chmod(0o644)
            self.denied()
            side.chmod(0o600)
            path.write_bytes(b"modified")
            self.denied()

    def test_symlink_at_any_boundary(self):
        path = self.save(native=True)
        side = path.with_name("." + CLIP + ".json")
        for p in (path, side, path.parent, storage.ROOT):
            with self.subTest(part=p.name):
                other = p.rename(p.with_name("renamed"))
                p.symlink_to(other)
                self.denied()
                p.unlink()
                other.rename(p)

    def test_quiet_edges_share_the_longest_run_frame_grid(self):
        quiet = [0.002] * (audio.asr.RATE // 1000)
        loud = [0.25] * (audio.asr.RATE // 1000)
        for pcm, leading, trailing, longest in (
            (quiet * 40 + loud * 20 + quiet * 60 + loud * 20 + quiet * 25, 40, 25, 60),
            # The last 20 ms straddle a loud frame and a 5 ms partial frame.
            (quiet * 15 + loud * 10 + quiet * 20, 0, 5, 5),
            (quiet * 45, 45, 45, 45),
            (loud * 45, 0, 0, 0),
        ):
            with self.subTest(leading=leading), patch.object(audio.asr, "decode", return_value=pcm):
                result = audio._measure(b"\x1aE\xdf\xa3", {"ms": len(pcm) // len(quiet)})
                self.assertEqual(result["leading_quiet_ms"], leading)
                self.assertEqual(result["trailing_quiet_ms"], trailing)
                self.assertEqual(result["longest_quiet_ms"], longest)

    def test_levels_and_flags_are_review_cues_only(self):
        for x, peak, flags in [
            (0, -120.0, ["very_quiet", "long_quiet"]),
            (1, 0.0, ["possible_clipping"]),
            (0.25, -12.0, []),
        ]:
            with patch.object(audio.asr, "decode", return_value=[x] * audio.asr.RATE):
                result = audio._measure(b"\x1aE\xdf\xa3", {"ms": 1000})
            self.assertEqual(result["peak_dbfs"], peak)
            self.assertEqual(result["headroom_db"], -peak)
            self.assertEqual(result["rms_dbfs"], peak)
            self.assertEqual(result["flags"], flags)
        with self.assertRaises(ValueError):
            audio._levels([float("nan")])
        with patch.object(audio.asr, "decode", return_value=[0.25] * audio.asr.RATE):
            mismatch = audio._measure(b"\x1aE\xdf\xa3", {"ms": 2000})
        self.assertEqual(mismatch["flags"], ["duration_mismatch"])


if __name__ == "__main__":
    unittest.main()
