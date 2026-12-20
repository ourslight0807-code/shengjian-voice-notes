"""Storage recovery, ownership and validation with isolated synthetic clips."""

import errno
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "plugins" / "voice-notes"), str(HERE)]
import server  # noqa: E402
import storage  # noqa: E402

A, B = "a1" * 16, "b2" * 16
THREAD = "synthetic"
RAW = b"synthetic-audio"
SOURCE = storage.digest(RAW)
DRAFT = storage.digest(b"synthetic draft")


class StorageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        override = patch.object(storage, "ROOT", self.home / "Documents" / "Codex" / "clips")
        override.start()
        self.addCleanup(override.stop)

    def test_preflight_and_runtime_reject_redirected_ancestors_before_creating_files(self):
        target = self.home / "elsewhere"
        target.mkdir()
        for path in (self.home / "Documents", storage.ROOT.parent, storage.ROOT):
            with self.subTest(path=path.name):
                path.symlink_to(target, target_is_directory=True)
                with self.assertRaises((storage.VoiceError, OSError)):
                    storage.check_root()
                with self.assertRaises((storage.VoiceError, OSError)), storage.opened(THREAD, True):
                    self.fail("redirected storage was opened")
                self.assertEqual(list(target.iterdir()), [])
                path.unlink()
                storage.check_root()
                self.assertFalse(path.exists(), "preflight created a directory")
                path.mkdir(mode=0o700)
        storage.check_root()
        storage.ROOT.chmod(0o750)
        with self.assertRaises(storage.VoiceError):
            storage.check_root()

    def test_filtered_label_is_historical_and_omits_profile_and_claim(self):
        with storage.opened(storage.START, True) as s:
            for i, (fields, filtered) in enumerate((
                ({}, None),
                ({"profile": False}, False),
                ({"profile": "revision", "stats": {"removed_ms": 0}}, True),
                ({"profile": "revision", "full": True, "raw_ms": 200}, False),
            )):
                with self.subTest(i=i):
                    cid = f"{i:032x}"
                    saved = s.save(cid, RAW, 200, **fields)
                    item = s.metadata(cid)[0]
                    for view in (saved, s.public(item)):
                        self.assertIs(view["filtered"], filtered)
                        self.assertNotIn("profile_hash", view)
                        self.assertNotIn("revision", json.dumps(view))

    def test_private_copy_and_orphan_retry_preserve_claim_and_history(self):
        with storage.opened(storage.START, True) as s:
            for full, cid in enumerate((A, B)):
                options = dict(profile_digest=storage.profile_hash("old"), draft_hash=DRAFT,
                               source=SOURCE, raw_ms=200, full=bool(full),
                               stats={} if full else {"removed_ms": 0})
                current = s.save(cid, RAW, 200, **options)
                self.assertIs(current["filtered"], not full)
                self.assertFalse(current["prepared"])
                self.assertNotIn(DRAFT, json.dumps(current))
                row = s.metadata(cid)[0]
                self.assertEqual(row["draft_hash"], DRAFT)
                self.assertEqual(row["profile_hash"], options["profile_digest"])
                row.update(landing="", prepared_at=row["when"])
                s.write_meta(row)
                Path(current["path"]).unlink()
                restored = s.save(cid, RAW, 200, **options)
                self.assertTrue(restored["keep"] and restored["prepared"])
                item = s.metadata(cid)[0]
                self.assertEqual(item["draft_hash"], DRAFT)
                self.assertGreaterEqual(item["reused_at"], row["prepared_at"])
                self.assertNotIn(DRAFT, json.dumps(restored))

    def test_invalid_private_claims_do_not_publish_audio(self):
        for scope, fields in (
            (THREAD, dict(draft_hash=DRAFT)),
            (storage.START, dict(draft_hash="not-a-hash")),
            (storage.START, dict(profile_digest="not-a-hash")),
            (storage.START, dict(profile_digest=storage.profile_hash(False), profile="old")),
        ):
            with self.subTest(fields=fields), storage.opened(scope, True) as s:
                with self.assertRaises(storage.VoiceError):
                    s.save(A, RAW, 200, **fields)
                self.assertEqual(list(s.path.iterdir()), [])

    def test_only_explicit_selection_marks_an_unprepared_draft(self):
        with storage.opened(storage.START, True) as s:
            s.save(A, RAW, 200, source=SOURCE)
            s.save(A, RAW, 200, source=SOURCE)
            row = s.metadata(A)[0]
            self.assertNotIn("selected", row)
            chosen = s.reuse(row, selected=True)
            self.assertNotIn("selected", chosen)
            self.assertTrue(s.metadata(A)[0]["selected"])
            Path(chosen["path"]).unlink()
            s.save(A, RAW, 200, source=SOURCE)
            self.assertTrue(s.metadata(A)[0]["selected"])

    def test_selection_pins_pending_panel_recordings_until_explicit_unpin(self):
        import handoff

        for full in (False, True):
            for unpin in (False, True):
                with self.subTest(full=full, unpin=unpin):
                    storage.ROOT = self.home / f"draft-{full}-{unpin}"
                    with storage.opened(storage.START, True) as s:
                        s.save(A, RAW, 200, raw_ms=200, full=full, profile=False)
                        # A fresh capture joins its original queue without a reuse
                        # call, so even one explicit selection may be a second draft.
                        for _ in range(2):
                            current = s.metadata(A)[0]
                            s.audio(current)
                            chosen = handoff.reuse(s, current, storage.START)
                            self.assertTrue(chosen["keep"])
                            self.assertFalse(chosen["prepared"])
                        if unpin:
                            s.set_keep(s.metadata(A)[0], False)
                    options = dict(full_clips=[A] if full else None)
                    ready = handoff.prepare([A], draft_id=B, **options)[0]
                    self.assertIs(ready["keep"], not unpin)
                    with self.assertRaises(storage.VoiceError):
                        handoff.prepare([A], draft_id="c" * 32, **options)
                    with handoff.resolve(THREAD, A, first_read=True) as (s, m):
                        self.assertEqual(s.audio(m), RAW)
                        m["turn"] = "delivered"
                        s.write_meta(m)
                        self.assertIs(s.delete(A, expected=m), unpin)

    def test_first_explicit_selection_respects_unpin_and_never_consumes_a_draft(self):
        import handoff
        import speech

        for full in (False, True):
            for native in (False, True):
                with self.subTest(full=full, native=native):
                    storage.ROOT = self.home / f"selection-{full}-{native}"
                    options = dict(raw_ms=200, profile=False, full=full, source=SOURCE)
                    with storage.opened(storage.START, True) as s:
                        self.assertFalse(s.save(A, RAW, 200, **options)["keep"])
                        self.assertFalse(s.save(A, RAW, 200, **options)["keep"])
                        self.assertFalse(next(s.list())["keep"])
                        chosen = handoff.reuse(s, s.metadata(A)[0], storage.START)
                        self.assertTrue(chosen["keep"])
                        self.assertFalse(chosen["prepared"] or chosen["reserved"])
                        self.assertFalse(s.set_keep(s.metadata(A)[0], False)["keep"])
                    self.assertFalse(handoff.library(storage.START)[0]["keep"])
                    args = {"native": True} if native else {"draft_id": B}
                    with patch.object(speech, "speaker", return_value=dict(enrolled=False, installed=False)):
                        item = handoff.prepare([A], full_clips=[A] if full else None, **args)[0]
                    self.assertFalse(item["keep"])
                    self.assertTrue(item["prepared"])
                    self.assertIs(item["nativePrepared"], native)

    def test_storage_lock_wraps_recovery_before_any_start_reader(self):
        import handoff

        calls = []
        with patch.object(handoff, "recover_batch", side_effect=calls.append):
            with storage.opened(THREAD, True):
                self.assertFalse(calls)
            with storage.opened(storage.START, True) as s:
                self.assertEqual(calls, [s])
            with storage.opened(storage.START) as s:
                self.assertEqual(calls[-1], s)
        self.assertEqual(len(calls), 2)

    def test_older_readers_cannot_claim_pending_or_reserved_clips(self):
        for full in (False, True):
            cid = A if full else B
            with self.subTest(full=full), storage.opened(storage.START, True) as s:
                saved = s.save(cid, RAW, 200, raw_ms=200, full=full, draft_hash=DRAFT,
                               profile_digest=storage.profile_hash(False))
                self.assertIs(saved["reserved"], True)
                row = s.metadata(cid)[0]
                self.assertEqual(row["v"], 4 if full else 3)
                index = s.path / ("." + cid + ".json")
                for bad in (dict(row, v=2 if full else 1), dict(row, v=3 if full else 4)):
                    index.write_text(json.dumps(bad))
                    with self.assertRaises(storage.VoiceError):
                        s.metadata(cid)
                row.pop("draft_hash")
                row.update(v=2 if full else 1, landing="", prepared_at=row["when"])
                index.write_text(json.dumps(row))
                self.assertEqual(s.metadata(cid)[0], row, "legacy pending clip became unreadable")

    def test_inspection_never_recovers_batches_and_sibling_uses_existing_lock(self):
        import handoff

        with storage.opened(storage.START, True) as s:
            journal = s.path / handoff._JOURNAL
            journal.write_bytes(b"interrupted")
        with patch.object(handoff, "recover_batch") as recover:
            with self.assertRaises(storage.VoiceError), storage.opened(storage.START, inspect_only=True):
                self.fail("opened a half-prepared batch")
            self.assertFalse(recover.called)
            self.assertEqual(journal.read_bytes(), b"interrupted")
            with storage.opened(THREAD, True) as s:
                with s.sibling(storage.START) as drafts:
                    recover.assert_called_once_with(drafts)
                with s.sibling("absent") as other:
                    self.assertIsNone(other)

    def test_explicit_reuse_pins_only_overlapping_unread_thread_drafts(self):
        with storage.opened(THREAD, True) as s:
            for cid, turn in ((A, ""), (B, "already-heard")):
                s.save(cid, RAW, 200)
                row = s.metadata(cid)[0]
                row["turn"] = turn
                s.write_meta(row)
                self.assertIs(s.reuse(row, selected=True)["keep"], not bool(turn))
                self.assertTrue(s.reuse(row, selected=True)["keep"])

    def test_late_read_between_draft_selections_cannot_clear_reuse_protection(self):
        import handoff
        from test_cleanup import RAW as audio, SESSION, cleanup, records

        def claim(turn):
            with handoff.resolve(SESSION, A, first_read=True) as (store, m):
                self.assertEqual(store.audio(m), audio)
                m["turn"] = turn
                store.write_meta(m)

        def select():
            with handoff.resolve(SESSION, A) as (store, m):
                self.assertEqual(store.audio(m), audio)
                return handoff.reuse(store, m, SESSION)["keep"]

        for source in (SESSION, storage.START):
            for full in (False, True):
                with self.subTest(start=source is storage.START, full=full):
                    storage.ROOT = self.home / f"scope-{source is storage.START}-{full}"
                    with storage.opened(source, True) as s:
                        saved = s.save(A, audio, 250, full=full, profile=False, raw_ms=250)
                    path = Path(saved["path"])
                    with patch.object(storage.time, "time_ns", return_value=2_000_000_000):
                        if source is storage.START:
                            handoff.prepare([A], draft_id=B, full_clips=[A] if full else None)
                        claim("old")
                        self.assertFalse(select())
                        claim("old")  # The first turn reads late, before draft two is queued.
                        self.assertTrue(select())
                        claim("new")
                    rows = records(turn="new")
                    rows[1]["timestamp"] = "1970-01-01T00:00:04.000Z"
                    rows[2]["payload"]["content"][0]["text"] += " " + path.as_uri()
                    log = self.home / "synthetic.jsonl"
                    log.write_text("".join(json.dumps(row) + "\n" for row in rows))
                    event = dict(session_id=SESSION, hook_event_name="SessionEnd",
                                 transcript_path=str(log))
                    self.assertEqual(cleanup.cleanup(event), 0)
                    self.assertEqual(path.read_bytes(), audio)
                    with handoff.resolve(SESSION, A) as (store, m):
                        self.assertFalse(store.set_keep(m, False)["keep"])
                    self.assertEqual(cleanup.cleanup(event), 1)
                    self.assertFalse(path.exists())

    def test_sibling_delete_removes_only_its_empty_directory(self):
        with storage.opened(THREAD, True) as s:
            s.save(A, RAW, 200)
        with storage.opened(storage.START, True) as source:
            source.save(B, RAW, 200)
            with source.sibling(THREAD) as other:
                self.assertTrue(other.delete(A))
            self.assertFalse(storage.folder(THREAD).exists())
            self.assertEqual(source.audio(source.metadata(B)[0]), RAW)

    def test_inspection_stays_read_only_across_scopes(self):
        import handoff

        with storage.opened(THREAD, True) as s:
            path = Path(s.save(A, RAW, 200)["path"])
        with storage.opened(storage.START, True) as s:
            journal = s.path / handoff._JOURNAL
            journal.write_bytes(b"incomplete")
        with storage.opened(THREAD, inspect_only=True) as s:
            with patch.object(handoff, "recover_batch") as recover:
                with self.assertRaises(storage.VoiceError), s.sibling(storage.START):
                    self.fail("inspection accepted incomplete batch")
                self.assertFalse(recover.called)
            with self.assertRaises(storage.VoiceError):
                s.set_keep(s.metadata(A)[0], True)
            with self.assertRaises(storage.VoiceError):
                s.delete(A)
            self.assertFalse(s.metadata(A)[0]["keep"])
            self.assertEqual(path.read_bytes(), RAW)

    def test_explicitly_nonprivate_files_are_never_listed_read_or_deleted(self):
        with storage.opened(THREAD, True) as s:
            audio = Path(s.save(A, RAW, 200)["path"])
            index = s.path / ("." + A + ".json")
            for path in (audio, index):
                with self.subTest(name=path.suffix):
                    path.chmod(0o644)
                    self.assertEqual(list(s.list()), [])
                    with self.assertRaises(storage.VoiceError):
                        s.audio(s.metadata(A)[0])
                    with self.assertRaises(storage.VoiceError):
                        s.delete(A)
                    self.assertTrue(index.exists() and audio.exists())
                    path.chmod(0o600)

    def test_equal_encoded_bytes_do_not_authorize_different_sources_or_profiles(self):
        with storage.opened(THREAD, True) as s:
            saved = s.save(A, RAW, 200, profile=False, source=SOURCE)
            before, _ = s.metadata(A)
            for args in (
                dict(source=storage.digest(b"other"), profile=False),
                dict(source=SOURCE, profile="changed", stats={"removed_ms": 0}),
            ):
                with self.subTest(args=args), self.assertRaises(storage.VoiceError):
                    s.save(A, RAW, 200, **args)
            self.assertEqual(s.metadata(A)[0], before)
            self.assertEqual(Path(saved["path"]).read_bytes(), RAW)
            # A retry may re-encode the same source to other bytes.
            s.save(A, RAW + b"-reencoded", 200, source=SOURCE, profile=False)
            self.assertEqual(Path(saved["path"]).read_bytes(), RAW)

    def test_after_link_io_error_does_not_orphan_published_audio(self):
        link = os.link

        def interrupted(src, dst, **kwargs):
            link(src, dst, **kwargs)
            if dst.endswith(".webm"):
                raise OSError(errno.EIO, "post-link error")

        with storage.opened(THREAD, True) as s:
            with patch.object(os, "link", interrupted), self.assertRaises(OSError):
                s.save(A, RAW, 200, source=SOURCE)
            self.assertEqual(s.audio(s.metadata(A)[0]), RAW)
            self.assertEqual(Path(s.save(A, RAW, 200, source=SOURCE)["path"]).read_bytes(), RAW)

    def test_failed_audio_link_cannot_remove_an_externally_replaced_index(self):
        link = os.link
        with storage.opened(THREAD, True) as s:
            index = s.path / ("." + A + ".json")

            def interrupted(src, dst, **kwargs):
                if dst.endswith(".webm"):
                    copy = index.with_suffix(".copy")
                    copy.write_bytes(index.read_bytes())
                    copy.chmod(0o600)
                    copy.replace(index)
                    raise OSError(errno.EIO, "external index")
                return link(src, dst, **kwargs)

            with patch.object(os, "link", interrupted), self.assertRaises(OSError):
                s.save(A, RAW, 200, source=SOURCE)
            self.assertTrue(index.exists())
            self.assertFalse((s.path / (A + ".webm")).exists())

    def test_moved_root_is_not_a_valid_cleanup_target(self):
        with storage.opened(THREAD, True) as s:
            path = Path(s.save(A, RAW, 200)["path"])
            moved = self.home / "moved"

            def move_root():
                storage.ROOT.rename(moved)
                storage.ROOT.mkdir(mode=0o700)
                return True

            with self.assertRaises((OSError, storage.VoiceError)):
                s.delete(A, expected=s.metadata(A)[0], before_unlink=move_root)
            self.assertEqual((moved / s.path.name / path.name).read_bytes(), RAW)

    def test_unavailable_records_only_supply_negative_cleanup_evidence(self):
        for scope in (THREAD, storage.START):
            with self.subTest(start=scope is storage.START), storage.opened(scope, True) as s:
                paths = []
                for i in range(7):
                    cid = f"{i:032x}"
                    audio = Path(s.save(cid, RAW + bytes(i), 200)["path"])
                    paths.append((audio, s.path / ("." + cid + ".json")))
                    m = s.metadata(cid)[0]
                    m["turn"] = "heard"
                    landing = storage.digest(b"owner") if scope is storage.START else None
                    if landing:
                        m.update(landing=landing, prepared_at=m["when"])
                    s.write_meta(m)
                paths[1][0].unlink()
                paths[2][0].write_bytes(b"changed")
                for i, bad in ((3, {"ms": 0}), (4, {"turn": "bad turn"})):
                    index = paths[i][1]
                    index.write_text(json.dumps({**json.loads(index.read_bytes()), **bad}))
                paths[5][1].write_bytes(b"{")
                paths[6][1].unlink()
                (s.path / "unrelated.webm").write_bytes(b"unrelated")
                with patch.object(storage.Store, "audio", side_effect=AssertionError):
                    self.assertEqual([row["clip"] for row in s.list()], ["0" * 32])
                self.assertEqual(s.unavailable_claims, {
                    (f"{i:032x}", landing, "heard", storage.digest(RAW + bytes(i))) for i in (1, 2, 3)
                })
                self.assertEqual(s.unavailable_sizes, {len(RAW) + i for i in (4, 5, 6)})

    def test_set_keep_reports_actual_pin_when_directory_sync_fails(self):
        sync = os.fsync
        with storage.opened(THREAD, True) as s:
            s.save(A, RAW, 200)

            def fail_directory(fd):
                if fd == s.fd:
                    raise OSError(errno.EIO, "directory sync")
                return sync(fd)

            with patch.object(os, "fsync", fail_directory):
                with self.assertRaisesRegex(storage.VoiceError, "已保留"):
                    s.set_keep(s.metadata(A)[0], True)
            self.assertTrue(s.metadata(A)[0]["keep"])

    def test_unconfirmed_unpin_never_restores_over_a_concurrent_change(self):
        sync = os.fsync
        with storage.opened(THREAD, True) as s:
            s.save(A, RAW, 200)
            s.set_keep(s.metadata(A)[0], True)
            row, _ = s.metadata(A)
            index = s.path / ("." + A + ".json")

            def fail_directory(fd):
                if fd == s.fd:
                    index.write_text(json.dumps(dict(row, turn="later-turn")))
                    raise OSError(errno.EIO, "directory sync")
                return sync(fd)

            with patch.object(os, "fsync", fail_directory), self.assertRaises(storage.VoiceError):
                s.set_keep(row, False)
            self.assertEqual(s.metadata(A)[0], dict(row, turn="later-turn"))

    def test_replacement_requires_the_original_index_and_our_own_stage(self):
        with storage.opened(THREAD, True) as s:
            s.save(A, RAW, 200)
            old = s.metadata(A)[0]
        with storage.opened(THREAD) as s:
            with self.assertRaises(storage.VoiceError):
                s.write_meta(dict(old, keep=True))
        with storage.opened(THREAD) as s:
            link = os.link
            staged = []

            def external(src, dst, **kwargs):
                link(src, dst, **kwargs)
                if dst.startswith(".part-"):
                    stage = s.path / dst
                    stage.unlink()
                    stage.write_bytes(b"other file")
                    staged.append(stage)

            with patch.object(os, "link", external), self.assertRaises(storage.VoiceError):
                s.set_keep(s.metadata(A)[0], True)
            self.assertEqual(s.metadata(A)[0], old)
            self.assertEqual([file.read_bytes() for file in staged], [b"other file"])

    def test_audio_changed_during_digest_is_not_a_verified_attachment(self):
        digest = storage.digest
        with storage.opened(THREAD, True) as s:
            path = Path(s.save(A, RAW, 200)["path"])
            row = s.metadata(A)[0]

            def changed(data):
                if data == RAW:
                    path.write_bytes(b"changed")
                return digest(data)

            with patch.object(storage, "digest", changed), self.assertRaises(storage.VoiceError):
                s.audio(row)
            self.assertEqual(path.read_bytes(), b"changed")

    def test_batch_rechecks_first_audio_after_verifying_the_last(self):
        import handoff

        second = b"second recording"
        with storage.opened(storage.START, True) as s:
            path = Path(s.save(A, RAW, 200, profile=False)["path"])
            s.save(B, second, 200, profile=False)
        original = storage.Store.audio

        def switch(current, row):
            data = original(current, row)
            if row["clip"] == B:
                path.write_bytes(b"external")
            return data

        with patch.object(storage.Store, "audio", switch), self.assertRaises(storage.VoiceError):
            handoff.prepare([A, B], draft_id="1" * 32)
        self.assertEqual(path.read_bytes(), b"external")
        with storage.opened(storage.START) as s:
            for cid in (A, B):
                self.assertNotIn("landing", s.metadata(cid)[0])

    def test_checked_audio_can_still_be_rebuilt_if_it_disappears(self):
        with storage.opened(THREAD, True) as s:
            path = Path(s.save(A, RAW, 200, source=SOURCE)["path"])
            self.assertEqual(s.audio(s.metadata(A)[0]), RAW)
            path.unlink()
            s.save(A, RAW, 200, source=SOURCE)
            self.assertEqual(s.audio(s.metadata(A)[0]), RAW)

    def test_audio_change_during_last_index_write_rolls_back_all_claims(self):
        import handoff

        with storage.opened(storage.START, True) as s:
            first = Path(s.save(A, RAW, 200, profile=False)["path"])
            s.save(B, RAW + b"-two", 200, profile=False)
            old = [s.metadata(cid)[0] for cid in (A, B)]
        write = storage.Store.write_meta

        def change(current, row, *args, **kwargs):
            write(current, row, *args, **kwargs)
            if row["clip"] == B and "landing" in row:
                first.write_bytes(b"external")

        with patch.object(storage.Store, "write_meta", change), self.assertRaises(storage.VoiceError):
            handoff.prepare([A, B], draft_id="1" * 32)
        self.assertEqual(first.read_bytes(), b"external")
        with storage.opened(storage.START) as s:
            self.assertEqual([s.metadata(cid)[0] for cid in (A, B)], old)
            self.assertFalse((s.path / handoff._JOURNAL).exists())

    def test_no_change_batch_retry_also_rechecks_verified_audio(self):
        import handoff

        with storage.opened(storage.START, True) as s:
            path = Path(s.save(A, RAW, 200, profile=False)["path"])
        handoff.prepare([A], draft_id="1" * 32)
        original = storage.Store.audio

        def change(current, row):
            data = original(current, row)
            path.write_bytes(b"external")
            return data

        with patch.object(storage.Store, "audio", change), self.assertRaises(storage.VoiceError):
            handoff.prepare([A], draft_id="1" * 32)
        self.assertEqual(path.read_bytes(), b"external")

    def test_restored_copy_index_during_final_write_aborts_whole_batch(self):
        import handoff

        source = "c3" * 16
        with storage.opened(storage.START, True) as s:
            s.save(source, RAW, 200, profile=False)
            s.save(B, RAW + b"-two", 200, profile=False)
        handoff.prepare([source], draft_id=A)
        cid = handoff.copy_for_draft(source, B, False)["clip"]
        with storage.opened(storage.START) as s:
            side = s.path / ("." + cid + ".json")
            before = side.read_bytes()
            originals = [s.metadata(key)[0] for key in (source, cid, B)]
        write = storage.Store.write_meta
        changes = []

        def restore(current, row, *args, **kwargs):
            write(current, row, *args, **kwargs)
            if row["clip"] == B and "landing" in row:
                self.assertNotEqual(side.read_bytes(), before)
                side.write_bytes(before)
                changes.append(True)

        with patch.object(storage.Store, "write_meta", restore), self.assertRaises(storage.VoiceError):
            handoff.prepare([cid, B], draft_id=B)
        self.assertEqual(changes, [True])
        with storage.opened(storage.START) as s:
            self.assertEqual([s.metadata(key)[0] for key in (source, cid, B)], originals)
            self.assertFalse((s.path / handoff._JOURNAL).exists())
        ready = handoff.prepare([cid, B], draft_id=B)
        self.assertTrue(all(row["prepared"] for row in ready))

    def test_index_recheck_covers_unchanged_rows_on_mixed_or_pure_retry(self):
        import handoff

        for mixed in (False, True):
            with self.subTest(mixed=mixed):
                storage.ROOT = self.home / f"batch-{mixed}"
                with storage.opened(storage.START, True) as s:
                    s.save(A, RAW, 200, profile=False)
                    s.save(B, RAW + b"-two", 200, profile=False)
                    side = s.path / ("." + A + ".json")
                    previous = side.read_bytes()
                handoff.prepare([A], draft_id=B)
                ids = [A, B] if mixed else [A]
                read = storage.Store.audio

                def change(current, row):
                    data = read(current, row)
                    if row["clip"] == ids[-1]:
                        side.write_bytes(previous)
                    return data

                with patch.object(storage.Store, "audio", change), self.assertRaises(storage.VoiceError):
                    handoff.prepare(ids, draft_id=B)
                self.assertEqual(side.read_bytes(), previous)
                with storage.opened(storage.START) as s:
                    self.assertNotIn("landing", s.metadata(B)[0])
                    self.assertFalse((s.path / handoff._JOURNAL).exists())

    def test_last_journal_read_cannot_hide_an_audio_change(self):
        import handoff

        with storage.opened(storage.START, True) as s:
            path = Path(s.save(A, RAW, 200, profile=False)["path"])
            original = s.metadata(A)[0]
        read = storage.Store._read

        def change(current, name, limit):
            item = read(current, name, limit)
            if name == handoff._JOURNAL and path.read_bytes() == RAW:
                path.write_bytes(b"external")
            return item

        with patch.object(storage.Store, "_read", change), self.assertRaises(storage.VoiceError):
            handoff.prepare([A], draft_id="1" * 32)
        self.assertEqual(path.read_bytes(), b"external")
        with storage.opened(storage.START) as s:
            self.assertEqual(s.metadata(A)[0], original)
            self.assertFalse((s.path / handoff._JOURNAL).exists())

    def test_prepare_rechecks_that_the_public_path_still_names_the_scope(self):
        import handoff

        with storage.opened(storage.START, True) as s:
            path = Path(s.save(A, RAW, 200, profile=False)["path"])
        moved = self.home / "moved"
        original = storage.Store.audio

        def relocate(current, row):
            data = original(current, row)
            path.parent.rename(moved)
            path.parent.mkdir(mode=0o700)
            path.write_bytes(b"outside")
            return data

        with patch.object(storage.Store, "audio", relocate), self.assertRaises(storage.VoiceError):
            handoff.prepare([A], draft_id=B)
        self.assertEqual(path.read_bytes(), b"outside")
        self.assertEqual((moved / path.name).read_bytes(), RAW)
        self.assertNotIn("landing", json.loads((moved / ("." + A + ".json")).read_bytes()))


class HandoffRecoveryTests(unittest.TestCase):
    draft = "d" * 32

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.handoff = server.handoff
        override = patch.object(storage, "ROOT", self.home / "Documents" / "Codex" / "语音提示")
        override.start()
        self.addCleanup(override.stop)
        self.pair()

    def pair(self):
        with storage.opened(storage.START, True) as s:
            self.folder = s.path
            self.journal = s.path / self.handoff._JOURNAL
            self.rows = {}
            for cid in (A, B):
                s.save(cid, cid.encode(), 250, profile=False, raw_ms=250, full=cid == A)
                self.rows[cid] = s.metadata(cid)[0]
        with storage.opened(THREAD, True) as local:
            local.save(self.draft, RAW, 200)

    def index(self, cid):
        return self.folder / ("." + cid + ".json")

    def prepare(self):
        return self.handoff.prepare([A, B], full_clips=[A], draft_id=self.draft)

    def interrupt(self):
        with patch.object(self.handoff, "_remove_journal", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.prepare()
        self.assertTrue(self.journal.is_file())

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.folder.iterdir()}

    def edit(self, cid, *, replace=False, **fields):
        path = self.index(cid)
        dest = path.with_suffix(".new") if replace else path
        dest.write_text(json.dumps({**json.loads(path.read_bytes()), **fields}))
        if replace:
            dest.chmod(0o600)
            dest.replace(path)

    def command(self, *args):
        return subprocess.run(
            [sys.executable, "-IB", self.handoff.__file__, *args],
            env={"HOME": str(self.home)}, text=True, capture_output=True, timeout=5,
        )

    def test_live_pin_cancels_whole_batch_without_blocking_other_windows(self):
        for replace in (False, True):
            with self.subTest(replace=replace):
                if replace:
                    storage.ROOT = self.home / "second"
                    self.pair()
                write = storage.Store.write_meta
                edited = []

                def change(s, row, *args, **kw):
                    write(s, row, *args, **kw)
                    if row["clip"] == B and "landing" in row:
                        self.edit(A, replace=replace, keep=True)
                        edited.append(A)

                with patch.object(storage.Store, "write_meta", change), self.assertRaises(storage.VoiceError):
                    self.prepare()
                self.assertEqual(edited, [A])
                self.assertFalse(self.journal.exists())
                self.assertEqual(json.loads(self.index(A).read_bytes()), dict(self.rows[A], keep=True))
                self.assertEqual(json.loads(self.index(B).read_bytes()), self.rows[B])
                self.assertEqual([row["clip"] for row in self.handoff.library(THREAD)], [self.draft])
                self.assertFalse(any(row["prepared"] for row in self.handoff.library(storage.START)))
                for cid in (A, B):
                    with self.assertRaises(storage.VoiceError), self.handoff.resolve(THREAD, cid, first_read=True):
                        self.fail("uncommitted clip was claimable")
                self.assertEqual([row["keep"] for row in self.prepare()], [True, False])
                with self.assertRaises(storage.VoiceError):
                    self.handoff.prepare([A], full_clips=[A], draft_id=B)

    def test_replay_rechecks_all_rows_after_final_journal_read(self):
        self.interrupt()
        pending = self.index(A).read_bytes()
        undo = self.journal.read_bytes()
        read = storage.Store._read
        restored = []

        def replay(s, name, limit):
            result = read(s, name, limit)
            if name == self.journal.name and "landing" not in json.loads(self.index(B).read_bytes()):
                self.index(A).write_bytes(pending)
                restored.append(A)
            return result

        with patch.object(storage.Store, "_read", replay), self.assertRaises(storage.VoiceError):
            self.handoff.library(storage.START)
        self.assertEqual(restored, [A])
        self.assertEqual(self.journal.read_bytes(), undo)
        self.assertFalse(any(row["prepared"] for row in self.handoff.library(storage.START)))
        self.assertFalse(self.journal.exists())

    def test_replay_restores_its_guard_if_a_pending_row_returns_during_final_sync(self):
        self.interrupt()
        pending, undo = self.index(A).read_bytes(), self.journal.read_bytes()
        sync = os.fsync

        def replay(fd):
            sync(fd)
            if stat.S_ISDIR(os.fstat(fd).st_mode) and not self.journal.exists():
                self.index(A).write_bytes(pending)

        with patch.object(os, "fsync", replay), self.assertRaises(storage.VoiceError):
            self.handoff.library(storage.START)
        self.assertEqual(self.journal.read_bytes(), undo)
        with self.assertRaises(storage.VoiceError), self.handoff.resolve(THREAD, A, first_read=True):
            self.fail("an interrupted batch became claimable")
        self.assertFalse(self.journal.exists())

    def test_live_pin_cannot_cover_another_edit_or_a_changed_recording(self):
        for change in ("draft", "audio", "unpin", "field", "mixed"):
            with self.subTest(change=change):
                storage.ROOT = self.home / change
                self.pair()
                if change == "unpin":
                    self.edit(A, keep=True)
                if change == "mixed":
                    self.edit(B, keep=True)
                write = storage.Store.write_meta
                snapshots = []

                def external(s, row, *args, **kw):
                    write(s, row, *args, **kw)
                    if change == "mixed" and row["clip"] == A and "landing" in row:
                        self.edit(A, keep=True)
                        self.edit(B, keep=False)
                        snapshots.append(self.snapshot())
                        raise storage.VoiceError("interrupted")
                    if row["clip"] == B and "landing" in row:
                        self.edit(A, keep=change != "unpin")
                        if change == "draft":
                            self.edit(B, draft_hash=DRAFT)
                        if change == "audio":
                            path = self.folder / (B + ".webm")
                            before = path.stat()
                            path.write_bytes(b"x" * before.st_size)
                            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                        if change == "field":
                            self.edit(A, extra=True)
                        snapshots.append(self.snapshot())

                with patch.object(storage.Store, "write_meta", external), self.assertRaises(storage.VoiceError):
                    self.prepare()
                self.assertEqual(snapshots, [self.snapshot()])
                self.assertTrue(self.journal.exists())
                with self.assertRaises(storage.VoiceError):
                    self.handoff.library(storage.START)
                self.assertEqual(snapshots, [self.snapshot()])

    def test_commit_rechecks_journal_after_verifying_references(self):
        check = storage.Store.recheck_references

        def replace(s, **kw):
            check(s, **kw)
            if self.journal.exists():
                self.journal.write_bytes(b"changed")

        with patch.object(storage.Store, "recheck_references", replace), self.assertRaises(storage.VoiceError):
            self.prepare()
        self.assertEqual(self.journal.read_bytes(), b"changed")

    def test_reappearing_journal_never_confirms_a_commit_or_retry(self):
        sync, unlink = os.fsync, os.unlink
        saved = []

        def track(name, **kw):
            if name == self.journal.name:
                saved.append(self.journal.read_bytes())
            unlink(name, **kw)

        def replay(fd):
            sync(fd)
            if saved and stat.S_ISDIR(os.fstat(fd).st_mode) and not self.journal.exists():
                self.journal.write_bytes(saved[0])
                self.journal.chmod(0o600)

        with patch.object(os, "unlink", track), patch.object(os, "fsync", replay):
            for _ in range(2):
                with self.assertRaises(storage.VoiceError):
                    self.prepare()
                self.assertEqual(self.journal.read_bytes(), saved[0])
                self.journal.unlink()

    def test_repair_requires_explicit_local_action_and_preserves_draft_identity(self):
        self.interrupt()
        self.edit(B, replace=True, keep=True)
        prior = self.snapshot()
        with self.assertRaises(storage.VoiceError):
            self.handoff.library(storage.START)
        for args in ((), ("--check-pins",)):
            result = self.command(*args)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn(str(self.home), result.stdout)
            self.assertNotIn(B, result.stdout)
            self.assertEqual(self.snapshot(), prior)
        repair = self.command("--repair-pins")
        self.assertEqual(repair.returncode, 0, repair.stderr)
        self.assertFalse(self.journal.exists())
        for cid in (A, B):
            self.assertEqual(json.loads(self.index(cid).read_bytes()), dict(self.rows[cid], keep=cid == B))
            self.assertEqual((self.folder / (cid + ".webm")).read_bytes(), cid.encode())
        self.assertEqual([row["keep"] for row in self.prepare()], [False, True])

    def test_pin_repair_revalidates_entire_batch_and_refuses_unknown_changes(self):
        self.interrupt()
        for fields in (dict(keep=True, when=1), dict(keep=True, draft_hash=DRAFT),
                       dict(keep=True, unexpected=1), dict(keep=1), dict(keep=True, source=DRAFT)):
            with self.subTest(fields=fields):
                pending = self.index(B).read_bytes()
                self.edit(B, **fields)
                prior = self.snapshot()
                self.assertNotEqual(self.command("--repair-pins").returncode, 0)
                self.assertEqual(self.snapshot(), prior)
                self.index(B).write_bytes(pending)
        self.edit(B, keep=True)
        first = self.folder / (A + ".webm")
        before = first.stat()
        first.write_bytes(b"x" * before.st_size)
        os.utime(first, ns=(before.st_atime_ns, before.st_mtime_ns))
        prior = self.snapshot()
        for flag in ("--check-pins", "--repair-pins"):
            self.assertNotEqual(self.command(flag).returncode, 0)
            self.assertEqual(self.snapshot(), prior)

    def test_pin_repair_can_resume_after_a_second_interruption(self):
        reserved = dict(self.rows[A], v=4, draft_hash=self.handoff._draft_hash(self.draft))
        self.index(A).write_bytes(self.handoff._encoded(reserved))
        self.interrupt()
        self.edit(A, keep=True)
        self.edit(B, keep=True)
        undo = self.journal.read_bytes()
        write = storage.Store.write_meta

        def fail_second(s, row, *args, **kw):
            if row["clip"] == B:
                raise SystemExit
            write(s, row, *args, **kw)

        with storage._journal_store(inspect_only=False) as store:
            with patch.object(storage.Store, "write_meta", fail_second), self.assertRaises(SystemExit):
                self.handoff.recover_batch(store, repair=True)
        self.assertEqual(self.journal.read_bytes(), undo)
        with self.assertRaises(storage.VoiceError):
            self.handoff.library(storage.START)
        result = self.command("--repair-pins")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(self.index(A).read_bytes()), dict(reserved, keep=True))
        self.assertEqual(json.loads(self.index(B).read_bytes()), dict(self.rows[B], keep=True))
        self.assertFalse(self.journal.exists())
        with self.assertRaises(storage.VoiceError):
            self.handoff.prepare([A], full_clips=[A], draft_id=B)
        self.assertTrue(all(row["keep"] for row in self.prepare()))

    def test_local_repair_never_applies_to_an_ordinary_interrupted_batch(self):
        self.interrupt()
        prior = self.snapshot()
        for args in (("--repair-pins",), ("--repair",), ("--check-pins", "--repair-pins")):
            result = self.command(*args)
            self.assertEqual(result.returncode, 0 if args == ("--repair-pins",) else 2, result.stderr)
            self.assertEqual(self.snapshot(), prior)
        self.assertFalse(any(row["prepared"] for row in self.handoff.library(storage.START)))

    def test_legacy_unwritten_row_must_not_hide_a_change_in_json_type(self):
        self.edit(B, extension=[1])
        with patch.object(storage.Store, "write_meta", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.prepare()
        for keep in (False, True):
            with self.subTest(keep=keep):
                self.edit(B, keep=keep, extension=[True])
                prior = self.snapshot()
                with self.assertRaises(storage.VoiceError):
                    self.handoff.library(storage.START)
                self.assertEqual(self.snapshot(), prior)

    def test_keep_and_reuse_do_not_confirm_a_moved_recording_or_folder(self):
        sync = os.fsync
        for operation in ("voice_keep", "voice_reuse"):
            for target in ("audio", "folder"):
                with self.subTest(operation=operation, target=target):
                    storage.ROOT = self.home / (operation + target)
                    self.pair()
                    moved = self.folder.parent / "moved"

                    def relocate(fd):
                        sync(fd)
                        if stat.S_ISDIR(os.fstat(fd).st_mode) and not moved.exists():
                            path = self.folder if target == "folder" else self.folder / (B + ".webm")
                            path.rename(moved)

                    args = dict(place="start", clip=B)
                    if operation == "voice_keep":
                        args["keep"] = True
                    with patch.object(os, "fsync", relocate):
                        reply = server.dispatch("tools/call", dict(
                            name=operation, arguments=args, _meta=dict(threadId=THREAD)))
                    self.assertTrue(moved.exists())
                    self.assertTrue(reply.get("isError"))
                    self.assertNotIn("structuredContent", reply)
                    self.assertNotIn("状态为已保留", reply["content"][0]["text"])

    def test_invalid_undo_rows_never_overwrite_a_verified_pair(self):
        self.edit(B, keep=True)
        self.interrupt()
        undo = self.journal.read_bytes()
        for fields in (dict(keep=1), dict(keep=False), dict(ino=False), dict(sha=DRAFT), dict(ms=250.0),
                       dict(landing=DRAFT, prepared_at=1, turn=THREAD)):
            with self.subTest(fields=fields):
                rows = json.loads(undo.partition(b"\n")[2])
                rows[1][0].update(fields)
                data = self.handoff._encoded(rows)
                self.journal.write_bytes(storage.digest(data).encode() + b"\n" + data)
                prior = self.snapshot()
                with self.assertRaises(storage.VoiceError):
                    self.handoff.library(storage.START)
                self.assertEqual(self.snapshot(), prior)

    def test_prepare_never_records_an_undo_row_too_large_to_restore(self):
        before = dict(self.rows[B], v=3, landing="", native=True, prepared_at=1,
                      audio_models=["m" * 88 + str(i) for i in range(12)], extra="录" * 480)
        encoded = json.dumps(before, ensure_ascii=False, separators=(",", ":")).encode()
        self.assertLessEqual(len(encoded), 4096)
        self.assertGreater(len(self.handoff._encoded(before)), 4096)
        self.index(B).write_bytes(encoded)
        prior = self.snapshot()
        with self.assertRaises(storage.VoiceError):
            self.prepare()
        self.assertEqual(self.snapshot(), prior)


class StoreRecoveryTests(unittest.TestCase):
    cid = "3b" * 16
    raw = b"synthetic encoded audio"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        override = patch.object(storage, "ROOT", self.root / "recordings")
        override.start()
        self.addCleanup(override.stop)

    def save(self, store, full=False, source=b"take"):
        return store.save(self.cid, self.raw, 250, source=storage.digest(source),
                          full=full, raw_ms=250, profile=False)

    def test_interruption_at_index_and_audio_publication(self):
        link = os.link
        for phase in ("index", "before-audio", "after-audio"):
            with self.subTest(phase=phase):
                def interrupt(src, dst, **kwargs):
                    if phase == "before-audio" and dst.endswith(".webm"):
                        os._exit(77)
                    link(src, dst, **kwargs)
                    if ((phase == "index" and dst.endswith(".json"))
                            or (phase == "after-audio" and dst.endswith(".webm"))):
                        os._exit(77)

                # A raised exception would let finally remove the temporary link.
                pid = os.fork()
                if pid == 0:
                    try:
                        with patch.object(os, "link", interrupt), storage.opened(phase, True) as s:
                            self.save(s)
                    finally:
                        os._exit(1)
                self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), 77)
                directory = storage.folder(phase)
                self.assertEqual((directory / ("." + self.cid + ".json")).stat().st_nlink, 1)
                self.assertFalse(list(directory.glob(".part-*")))
                published = (directory / (self.cid + ".webm")).exists()
                self.assertEqual(published, phase == "after-audio")
                with storage.opened(phase) as s:
                    for _ in range(2):
                        self.assertFalse(self.save(s)["keep"])
                    row, = s.list()
                    self.assertEqual(s.audio(row), self.raw)

    def test_foreign_index_link_still_blocks_recovery(self):
        with storage.opened("foreign", True) as s:
            path = Path(self.save(s)["path"])
            path.unlink()
            index = s.path / ("." + self.cid + ".json")
            other = s.path / "foreign"
            os.link(index, other)
            before = index.read_bytes()
            with self.assertRaises(storage.VoiceError):
                self.save(s)
            self.assertTrue(index.samefile(other))
            self.assertEqual(index.read_bytes(), before)
            self.assertFalse(path.exists())

    def test_new_index_never_overwrites_a_competing_file(self):
        with storage.opened("competing-index", True) as s:
            index = s.path / ("." + self.cid + ".json")
            link = os.link

            def compete(src, dst, **kwargs):
                if dst == index.name:
                    with index.open("xb") as f:
                        f.write(b"unrelated")
                return link(src, dst, **kwargs)

            with (
                patch.object(os, "link", compete),
                self.assertRaises((FileExistsError, storage.VoiceError)),
            ):
                self.save(s)
            self.assertEqual(index.read_bytes(), b"unrelated")
            self.assertEqual(list(s.path.iterdir()), [index])

    def test_retry_preserves_reuse_barrier_even_if_audio_vanished(self):
        for full in (False, True):
            for missing in (False, True):
                for previous in (1500, 4500):
                    thread = f"retry-{full}-{missing}-{previous}"
                    with self.subTest(thread=thread), storage.opened(thread, True) as s:
                        with patch.object(storage.time, "time_ns", return_value=1_000_000_000):
                            path = Path(self.save(s, full)["path"])
                        ns = previous * 1_000_000
                        with patch.object(storage.time, "time_ns", return_value=ns):
                            s.reuse(s.metadata(self.cid)[0])
                        if missing:
                            path.unlink()
                        with patch.object(storage.time, "time_ns", return_value=3_000_000_000):
                            saved = self.save(s, full)
                        m = s.metadata(self.cid)[0]
                        self.assertEqual(s.audio(m), self.raw)
                        self.assertEqual(saved["full"], full)
                        self.assertGreaterEqual(m.get("reused_at", 0), max(previous, 3000))

    def test_orphaned_drafts_are_pinned_in_both_modes(self):
        link = os.link

        def fail_relink(src, dst, **kwargs):
            if dst == self.cid + ".webm":
                raise OSError(errno.EIO, "audio relink")
            return link(src, dst, **kwargs)

        for full in (False, True):
            for kind in ("panel", "native", "catalog"):
                with self.subTest(full=full, kind=kind):
                    storage.ROOT = self.root / f"draft-{full}-{kind}"
                    with storage.opened(storage.START, True) as s:
                        with patch.object(storage.time, "time_ns", return_value=1_000_000_000):
                            path = Path(self.save(s, full)["path"])
                        old = s.metadata(self.cid)[0]
                        old.update(landing="", prepared_at=4500)
                        if kind == "native":
                            old["native"] = True
                        elif kind == "catalog":  # early native drafts had only a model list
                            old["audio_models"] = ["audio-model"]
                        s.write_meta(old)
                        path.unlink()
                        with self.assertRaises(storage.VoiceError):
                            self.save(s, full, b"different")
                        with self.assertRaises(storage.VoiceError):
                            self.save(s, not full)
                        with patch.object(os, "link", fail_relink):
                            with self.assertRaisesRegex(OSError, "audio relink"):
                                self.save(s, full)
                        self.assertFalse(path.exists())
                        self.assertEqual(s.metadata(self.cid)[0], old)
                        with patch.object(storage.time, "time_ns", return_value=3_000_000_000):
                            saved = self.save(s, full)
                        m = s.metadata(self.cid)[0]
                        self.assertTrue(saved["keep"] and m["keep"])
                        self.assertGreaterEqual(m.get("reused_at", 0), old["prepared_at"])
                        self.assertEqual(s.audio(m), self.raw)

    def test_unpin_sync_errors_reconcile_or_report_unknown_state(self):
        sync, read = os.fsync, storage.Store._read
        for phase in ("file", "directory", "unreadable"):
            with self.subTest(phase=phase):
                with storage.opened(phase, True) as s:
                    self.save(s)

                def keep(value):
                    return server.dispatch("tools/call", dict(
                        name="voice_keep", arguments=dict(clip=self.cid, keep=value),
                        _meta=dict(threadId=phase)))

                pinned = keep(True)
                self.assertFalse(pinned.get("isError"), pinned["content"])
                self.assertIs(pinned["structuredContent"]["keep"], True)
                failed, checked = [], []

                def fail_sync(fd):
                    if not failed and stat.S_ISDIR(os.fstat(fd).st_mode) == (phase != "file"):
                        failed.append(fd)
                        raise OSError(errno.EIO, "fsync")
                    return sync(fd)

                def reread(store, name, limit):
                    if failed and name.endswith(".json"):
                        checked.append(name)
                        if phase == "unreadable":
                            raise OSError(errno.EIO, "read")
                    return read(store, name, limit)

                with (
                    patch.object(os, "fsync", fail_sync),
                    patch.object(storage.Store, "_read", reread),
                ):
                    reply = keep(False)
                self.assertTrue(failed and reply.get("isError"))
                if phase != "file":
                    self.assertTrue(checked)
                if phase == "unreadable":
                    for word in ("保留", "状态", "刷新"):
                        self.assertIn(word, reply["content"][0]["text"])
                with storage.opened(phase) as s:
                    row = s.metadata(self.cid)[0]
                    self.assertTrue(row["keep"])
                    self.assertEqual(s.audio(row), self.raw)
                    self.assertFalse(list(s.path.glob(".part-*")))
                self.assertIs(keep(False)["structuredContent"]["keep"], False)


class StorageMetadata(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        root = patch.object(storage, "ROOT", Path(home.name) / "library")
        root.start()
        self.addCleanup(root.stop)
        opened = storage.opened(storage.START, create=True)
        self.store = opened.__enter__()
        self.addCleanup(opened.__exit__, None, None, None)
        self.ordinary, self.full = ("a" * 32, "b" * 32)
        for cid in (self.ordinary, self.full):
            self.store.save(cid, b"test", 550, raw_ms=550, full=cid == self.full,
                            wave=[0, 100] * 28, profile=False)
            row, _ = self.store.metadata(cid)
            row.update(native=True, prepared_at=row["when"], landing="")
            self.store.write_meta(row)

    def assert_isolated(self, cid, raw):
        side = self.store.path / ("." + cid + ".json")
        side.write_bytes(raw)
        with self.assertRaises(storage.VoiceError):
            self.store.metadata(cid)
        clips = [self.store.public(row) for row in self.store.list()]
        self.assertEqual({x["clip"] for x in clips}, {self.full, self.ordinary} - {cid})
        json.dumps(clips, allow_nan=False, ensure_ascii=False).encode()
        self.assertEqual(side.read_bytes(), raw)
        self.assertEqual((self.store.path / (cid + ".webm")).read_bytes(), b"test")

    def test_malformed_fields_do_not_hide_other_clips(self):
        cid = self.ordinary
        ordinary, _ = self.store.metadata(cid)
        for field, values in (
            ("ms", [0, -1, storage.MAX_MS + 1, True]),
            ("rawMs", [0, storage.MAX_MS + 1, True, None, "550"]),
            ("when", [0, 10**18]),
            ("prepared_at", [10**18]),
            ("reused_at", [10**18]),
            ("size", [0, storage.MAX_BYTES + 1]),
            ("wave", ["bad", [True] * 56, [-1] * 56, [101] * 56, [1.5] * 56, [0] * 57]),
            ("filter", [False, [], {"removed_ms": "20"}, {"short_ms": -1},
                        {"uncertain_ms": True}, {"short_ms": storage.MAX_MS + 1}]),
        ):
            for value in values:
                with self.subTest(field=field, value=value):
                    self.assert_isolated(cid, json.dumps({**ordinary, field: value}).encode())

    def test_invalid_turn_is_omitted_from_directory_scan(self):
        row = self.store.metadata(self.ordinary)[0]
        row.pop("native")
        row.update(v=1, landing=storage.digest(b"test-thread"), turn="valid-turn")
        self.store.write_meta(row)
        self.assertEqual(self.store.metadata(self.ordinary)[0]["turn"], "valid-turn")
        self.assert_isolated(self.ordinary, json.dumps({**row, "turn": "bad id"}).encode())

    def test_nonfinite_and_deep_json_are_isolated(self):
        cid = self.full
        raw = json.dumps(self.store.metadata(cid)[0]).encode()
        for value in (b"NaN", b"Infinity", b"-Infinity", b"1e309", b"-1e999"):
            with self.subTest(value=value):
                self.assert_isolated(cid, raw.replace(b"[0, 100", b"[" + value + b", 100"))
                self.assert_isolated(cid, b'{"extra":' + value + b',' + raw[1:])
        self.assert_isolated(cid, b"[" * 1500 + b"]" * 1500)
        self.assert_isolated(cid, b"{")
        self.assert_isolated(cid, b'{"wave":[],' + raw[1:])

    def test_nonfinite_write_cannot_replace_a_valid_index(self):
        row, _ = self.store.metadata(self.full)
        with self.assertRaises(storage.VoiceError):
            self.store.write_meta({**row, "extra": [float("inf")]})
        self.assertEqual(self.store.metadata(self.full)[0], row)

    def test_legacy_indexes_and_padded_joins(self):
        row, _ = self.store.metadata(self.ordinary)
        for key in ("wave", "filter", "rawMs", "profile_hash", "source", "landing",
                    "prepared_at", "native"):
            row.pop(key)
        row["ms"] = 1
        self.store.write_meta(row)
        item = self.store.public(self.store.metadata(self.ordinary)[0])
        self.assertEqual((item["rawMs"], item["wave"], item["filter"]), (1, [], {}))
        # Verified joins can add silence. Only recognized statistics are public.
        row.update(ms=1200, rawMs=1101, wave=[], audio_models=["mock"],
                   profile_hash=storage.profile_hash("revision"), landing="", prepared_at=1,
                   filter={"removed_ms": 0, "extra": "\ud800"})
        # Restore legacy bytes directly. Current writers may upgrade pending indexes.
        side = self.store.path / ("." + self.ordinary + ".json")
        side.write_bytes(json.dumps(row).encode())
        old, _ = self.store.metadata(self.ordinary)
        self.assertEqual(old["v"], 1)
        item = self.store.public(old)
        self.assertTrue(item["nativePrepared"])
        self.assertEqual(item["filter"], {"removed_ms": 0})
        json.dumps(item, ensure_ascii=False, allow_nan=False).encode()

    def test_invalid_measurements_never_publish_a_new_file(self):
        for i, changes in enumerate((
            {"ms": 0}, {"raw_ms": False}, {"wave": "bad"}, {"wave": [False] * 56},
            {"stats": {"removed_ms": float("nan")}}, {"raw": b""},
        )):
            cid = f"{i:032x}"
            with self.subTest(changes=changes):
                with self.assertRaises(storage.VoiceError):
                    self.store.save(cid, **{"raw": b"test", "ms": 550, **changes})
                for name in (cid + ".webm", "." + cid + ".json"):
                    self.assertFalse((self.store.path / name).exists())


class StoreMutationTests(unittest.TestCase):
    CID = 'e3' * 16
    RAW = b'synthetic sample' * 32

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = patch.object(storage, 'ROOT', Path(temp.name, 'clips'))
        root.start()
        self.addCleanup(root.stop)
        self.source = storage.digest(self.RAW)

    def sample(self, label):
        opened = storage.opened(label, create=True)
        store = opened.__enter__()
        self.addCleanup(opened.__exit__, None, None, None)
        saved = store.save(self.CID, self.RAW, 300, source=self.source, profile=False)
        path = Path(saved['path'])
        index = path.with_name('.' + self.CID + '.json')
        return store, path, index, store.metadata(self.CID)[0]

    @staticmethod
    def pin(index):
        before = index.stat()
        data = index.read_bytes().replace(b'"keep":false', b'"keep":true ')
        index.write_bytes(data)
        os.utime(index, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert json.loads(index.read_bytes())['keep'] is True

    def verify_preserved(self, s, expected, **kwargs):
        try:
            removed = s.delete(self.CID, expected=expected, **kwargs)
        except storage.VoiceError:
            return
        self.assertFalse(removed)

    def test_external_pin_during_audio_verification(self):
        s, path, index, expected = self.sample('external_pin')
        original = s.audio

        def verify(item):
            data = original(item)
            self.pin(index)
            return data

        with patch.object(s, 'audio', verify):
            self.verify_preserved(s, expected)
        self.assertTrue(json.loads(index.read_bytes())['keep'])
        self.assertEqual(path.read_bytes(), self.RAW)

    def test_preserved_mtime_during_audio_verification(self):
        s, path, index, expected = self.sample('external_audio')
        original = s.audio
        altered = self.RAW[::-1]

        def verify(item):
            data = original(item)
            st = path.stat()
            path.write_bytes(altered)
            os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
            return data

        with patch.object(s, 'audio', verify):
            self.verify_preserved(s, expected)
        self.assertTrue(index.exists())
        self.assertEqual(path.read_bytes(), altered)

    def test_pre_unlink_callback_follows_hash_and_can_veto(self):
        s, path, index, expected = self.sample('receipt')
        original = s.audio
        seen = []

        def verify(item):
            data = original(item)
            seen.append('verified')
            return data

        def veto():
            self.assertTrue(path.exists() and index.exists())
            seen.append('veto')
            return False

        with patch.object(s, 'audio', verify):
            self.assertFalse(s.delete(self.CID, expected=expected, before_unlink=veto))
        self.assertEqual(seen, ['verified', 'veto'])
        self.assertEqual(path.read_bytes(), self.RAW)
        self.assertTrue(index.exists())
        self.assertTrue(s.delete(self.CID, expected=expected, before_unlink=lambda: True))
        self.assertFalse(path.exists() or index.exists())

    def test_pin_during_final_callback(self):
        s, path, index, expected = self.sample('pin_during_callback')

        def callback():
            self.pin(index)
            return True

        self.verify_preserved(s, expected, before_unlink=callback)
        self.assertTrue(json.loads(index.read_bytes())['keep'])
        self.assertEqual(path.read_bytes(), self.RAW)

    def test_audio_changed_during_final_callback(self):
        s, path, index, expected = self.sample('audio_during_callback')

        def callback():
            path.write_bytes(b'changed')
            return True

        self.verify_preserved(s, expected, before_unlink=callback)
        self.assertTrue(index.exists())
        self.assertEqual(path.read_bytes(), b'changed')

    def test_new_index_content_after_audio_unlink_is_not_removed(self):
        s, path, index, expected = self.sample('index_after_unlink')
        unlink = os.unlink

        def external_write(name, **kwargs):
            unlink(name, **kwargs)
            if name == path.name:
                self.pin(index)

        with patch.object(storage.os, 'unlink', external_write):
            self.assertTrue(s.delete(self.CID, expected=expected))
        self.assertFalse(path.exists())
        self.assertTrue(index.exists(), 'The index now belongs to a newer revision.')
        self.assertTrue(json.loads(index.read_bytes())['keep'])

    def test_duplicate_save_does_not_clear_newer_pin(self):
        s, path, index, expected = self.sample('retry_pin')
        original = s.audio

        def verify(item):
            data = original(item)
            self.pin(index)
            return data

        with patch.object(s, 'audio', verify):
            try:
                s.save(self.CID, self.RAW, 300, source=self.source, profile=False)
            except storage.VoiceError:
                pass
        self.assertTrue(json.loads(index.read_bytes())['keep'])
        self.assertEqual(path.read_bytes(), self.RAW)

    def test_directory_scan_cannot_refresh_a_stale_write(self):
        s, path, index, expected = self.sample('stale')
        self.pin(index)
        list(s.list())
        with self.assertRaises(storage.VoiceError):
            s.write_meta(dict(expected, turn='old-turn'))
        self.assertTrue(json.loads(index.read_bytes())['keep'])
        self.assertEqual(path.read_bytes(), self.RAW)

    def test_explicit_delete_rechecks_resolved_index(self):
        s, path, index, expected = self.sample('confirm')
        self.pin(index)
        self.verify_preserved(s, None)
        self.assertTrue(json.loads(index.read_bytes())['keep'])
        self.assertEqual(path.read_bytes(), self.RAW)

    def test_internal_updates_and_rollback_are_allowed(self):
        s, path, index, expected = self.sample('updates')
        s.write_meta(dict(expected, keep=True))
        self.assertTrue(s.metadata(self.CID)[0]['keep'])
        s.write_meta(expected)
        self.assertEqual(s.metadata(self.CID)[0], expected)
        self.assertTrue(s.delete(self.CID))
        s.save(self.CID, self.RAW, 300, source=self.source, profile=False)
        self.assertTrue(s.delete(self.CID))

    def test_user_delete_accepts_initial_pin(self):
        s, path, index, expected = self.sample('explicit')
        s.write_meta(dict(expected, keep=True))
        self.assertFalse(s.delete(self.CID, expected=expected))
        self.assertTrue(s.delete(self.CID))
        self.assertFalse(path.exists() or index.exists())


class MovedStoreTests(unittest.TestCase):
    def test_moved_scope_on_final_callback(self):
        cid, raw = 'ec' * 16, b'synthetic' * 32
        with tempfile.TemporaryDirectory() as tmp, patch.object(storage, 'ROOT', Path(tmp, 'library')):
            with storage.opened('moved', create=True) as store:
                path = Path(store.save(cid, raw, 300, profile=False)['path'])
                expected = store.metadata(cid)[0]
                moved = Path(tmp, 'moved')

                def move_folder():
                    store.path.rename(moved)
                    store.path.mkdir(mode=0o700)
                    return True

                try:
                    removed = store.delete(cid, expected=expected, before_unlink=move_folder)
                except storage.VoiceError:
                    removed = False
                self.assertFalse(removed)
                self.assertEqual((moved / path.name).read_bytes(), raw)
                self.assertTrue((moved / ('.' + cid + '.json')).exists())


if __name__ == "__main__":
    unittest.main()
