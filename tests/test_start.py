"""Isolated tests of draft handoff from the global app to the first real turn.

Run with python3 -I -B tests/test_start.py. Uses packaged synthetic speech,
temporary directories and in-process MCP calls. No device or account access.
"""

import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import errno
import json
import multiprocessing
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "plugins" / "voice-notes"), str(HERE)]
import cleanup  # noqa: E402
import server  # noqa: E402
import speech  # noqa: E402
import storage  # noqa: E402
from test_cleanup import audio, records  # noqa: E402

HOST, FIRST, OTHER = "extension-host", "first-chat", "another-chat"
A, B, C = ("1a" * 16, "2b" * 16, "3c" * 16)
SAMPLE = (HERE / "sample.webm").read_bytes()
SECOND = (HERE / "another.webm").read_bytes()


def request(tool, meta, **args):
    return server.dispatch("tools/call", {"name": tool, "arguments": args, "_meta": meta})


def panel(tool, thread=HOST, **args):
    # Desktop supplies a transient thread ID to global UI calls. Normal chat
    # tools must remain scoped, even if the host and chat IDs happen to match.
    return request(tool, {"threadId": thread, "thread_id": thread, "progressToken": 1}, **args)


def stage(tool, **args):
    return panel(tool, place="start", **args)


def turn_meta(thread, turn="first-turn"):
    return {
        "threadId": thread,
        "x-codex-turn-metadata": {"thread_id": thread, "turn_id": turn},
    }


def listen(clip, thread=FIRST, turn="first-turn"):
    return request("voice_listen", turn_meta(thread, turn), clip=clip)


def _exit_after_index(root, cid):
    """Terminate only the test child, bypassing all in-process rollback."""
    write = storage.Store.write_meta

    def stop(store, data, *args, **kwargs):
        write(store, data, *args, **kwargs)
        if data["clip"] == cid:
            os._exit(75)

    off = {"installed": False, "enrolled": False}
    with patch.object(storage, "ROOT", root), patch.object(speech, "speaker", return_value=off):
        with patch.object(storage.Store, "write_meta", stop):
            panel("voice_prepare", clips=[A, B], fullClips=[A])


class FirstMessage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        for module, name, value in [
            (storage, "ROOT", self.home / "audio"),
            (server, "ASR_ROOT", self.home / "asr"),
            (speech, "PROFILE_DIR", self.home / "speaker"),
            # The codec has its own tests. Keep these tests deterministic so a
            # wrong clip or an unexpected reread is detectable byte for byte.
            (speech, "process", lambda pcm, _, full=False: (SAMPLE if pcm[0] == 1 else SECOND, 2400, {}, [])),
        ]:
            guard = patch.object(module, name, value)
            guard.start()
            self.addCleanup(guard.stop)

    def ok(self, result):
        self.assertFalse(result.get("isError"), str(result.get("content"))[:180])
        return result["structuredContent"]

    def denied(self, result):
        self.assertTrue(result.get("isError"))
        self.assertNotIn("structuredContent", result)
        self.assertFalse(any(b.get("type") == "audio" for b in result.get("content", [])))

    def sound(self, result, expected=SAMPLE):
        self.assertFalse(result.get("isError"), str(result.get("content"))[:180])
        items = [b for b in result["content"] if b.get("type") == "audio"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["mimeType"], "audio/webm")
        self.assertTrue(base64.b64decode(items[0]["data"], validate=True) == expected)

    @staticmethod
    def payload(cid):
        pcm = (b"\x01" if cid == A else b"\x02") * (32 * 2400)
        return {"clip": cid, "pcm": base64.b64encode(pcm).decode(), "profile": False}

    def save(self, cid=A):
        result = self.ok(stage("voice_save", **self.payload(cid)))
        path = Path(result["path"])
        self.assertTrue(path.is_relative_to(self.home))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(path.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.as_uri(), result["uri"])
        self.assertEqual(path.name, cid + ".webm")
        return path

    def ids(self, thread=None):
        data = stage("voice_library") if thread is None else panel("voice_library", thread)
        return [item["clip"] for item in self.ok(data)["clips"]]

    def prepare(self, *cids):
        result = self.ok(panel("voice_prepare", clips=list(cids)))
        self.assertEqual([item["clip"] for item in result["clips"]], list(cids))
        return result["clips"]

    def test_malformed_auxiliary_transcript_cannot_hide_verified_audio(self):
        self.save()
        self.prepare(A)
        (server.ASR_ROOT / "sensevoice-v1").mkdir(parents=True)
        with patch.object(subprocess, "run") as run:
            run.return_value.returncode = 0
            for payload in (
                b"[]",
                b'{"ok":true,"text":1}',
                b'{"ok":"false","text":"bad"}',
                b'{"ok":true,"text":" "}',
                br'{"ok":true,"text":"\ud800"}',
                b"[" * 2000,
                b"invalid",
            ):
                with self.subTest(payload=payload[:40]):
                    run.return_value.stdout = payload
                    result = listen(A)
                    self.sound(result)
                    self.assertEqual(len(result["content"]), 2)
                    self.assertIn("转写未完成", result["content"][1]["text"])
            run.return_value.stdout = json.dumps({"ok": True, "text": "好" * 30001}).encode()
            result = listen(A)
            self.sound(result)
            self.assertEqual(result["content"][1]["text"].splitlines()[-1], "好" * 30000)

    def test_save_preserves_retry_hash_and_callers_input(self):
        pcm = bytes(range(256)) * 50
        encoded = base64.b64encode(pcm).decode()
        for cid, profile in ((A, False), (B, "fixture-revision")):
            args = {"clip": cid, "pcm": encoded, "profile": profile}
            params = {"name": "voice_save", "arguments": args, "_meta": {"threadId": FIRST}}
            with patch.object(speech, "process", return_value=(SAMPLE, 300, {"removed_ms": 0}, [])):
                saved = self.ok(server.dispatch("tools/call", params))
            self.assertEqual(args, {"clip": cid, "pcm": encoded, "profile": profile})
            self.assertEqual(saved["rawMs"], 400)
            with storage.opened(FIRST) as store:
                metadata, _ = store.metadata(cid)
            self.assertEqual(metadata["source"], storage.digest(pcm + str(profile).encode()))

    def test_mixed_modes_need_an_explicit_full_list_and_cannot_swap_on_retry(self):
        self.save(A)
        with patch.object(speech, "process", return_value=(SECOND, 2400, {}, [])):
            item = self.ok(stage("voice_save", **self.payload(B), full=True))
            self.assertIs(item["full"], True)
            self.denied(stage("voice_save", **self.payload(B)))
            self.denied(stage("voice_save", **self.payload(A), full=True))
        for bad in ([], [A], [A,B], [B,B], [C], "all", None):
            self.denied(panel("voice_prepare", clips=[B,A], fullClips=bad))
        self.denied(panel("voice_prepare", clips=[A,B]))
        self.assertFalse(any(c["prepared"] for c in self.ok(stage("voice_library"))["clips"]))
        ordered = self.ok(panel("voice_prepare", clips=[B,A], fullClips=[B]))["clips"]
        self.assertEqual([(r["clip"], bool(r.get("full"))) for r in ordered], [(B, True), (A, False)])
        self.sound(listen(B), SECOND)
        self.sound(listen(A))

    def test_native_full_mode_still_checks_profile_before_attachment(self):
        with patch.object(speech, "process", return_value=(SAMPLE, 2400, {}, [])):
            self.ok(stage("voice_save", **self.payload(A), full=True))
        req = {"clips": [A], "native": True, "fullClips": [A]}
        state = dict(installed=True, enrolled=True, revision="changed")
        with patch.object(speech, "speaker", return_value=state):
            self.denied(panel("voice_prepare", **req))
        self.ok(panel("voice_prepare", **req))
        self.denied(panel("voice_prepare", clips=[A], native=True, recover=True))
        item = self.ok(panel("voice_prepare", **req, recover=True))["clips"][0]
        self.assertTrue(item["full"] and item["keep"])

    def test_native_prepare_rechecks_speaker_after_verifying_audio(self):
        self.save(A)
        self.ok(stage("voice_save", **self.payload(B), full=True))
        audio = storage.Store.audio

        def switched(store, row):
            data = audio(store, row)
            if row["clip"] == B:
                state.update(enrolled=True, revision="changed")
            return data

        def metadata():
            with storage.opened(storage.START) as store:
                return {cid: store.metadata(cid)[0] for cid in (A, B)}

        for options in (
            {"clips": [A, B], "native": True},
            {"clips": [A, B], "audioModels": ["fixture"]},
            {"clips": [B], "native": True, "recover": True},
        ):
            with self.subTest(options=options):
                if options.get("recover"):
                    self.ok(panel("voice_prepare", clips=[B], fullClips=[B], native=True))
                before = metadata()
                state = {"installed": True, "enrolled": False}
                with (
                    patch.object(speech, "speaker", side_effect=lambda command: state.copy()),
                    patch.object(storage.Store, "audio", switched),
                ):
                    self.denied(panel("voice_prepare", **options, fullClips=[B]))
                self.assertTrue(state["enrolled"])
                self.assertEqual(metadata(), before)

    def test_restored_v1_thread_never_becomes_a_launcher(self):
        old = "ui://voicenotes/panel-v1.html"
        self.assertNotIn(old, [r["uri"] for r in server.dispatch("resources/list", {})["resources"]])
        view = server.dispatch("resources/read", {"uri": old})["contents"][0]
        self.assertEqual(view["uri"], old)
        self.assertIn('data-place="thread"', view["text"])
        self.assertNotIn('data-place="start"', view["text"].split("<head>")[0])
        self.assertIn("microphone", view["_meta"]["ui"]["permissions"])

    def test_discovery_is_app_only_and_does_not_record(self):
        start = server.INDEX["voice_start"]["_meta"]
        self.assertEqual(start["ui"]["visibility"], ["app"])
        for key in ["ui", "openai/ui"]:
            self.assertIn("global", [item["type"] for item in start[key]["entrypoints"]])
        self.assertNotEqual(
            start["ui"]["resourceUri"], server.INDEX["voice_panel"]["_meta"]["ui"]["resourceUri"]
        )
        self.assertEqual(server.INDEX["voice_prepare"]["_meta"]["ui"]["visibility"], ["app"])
        self.assertFalse(panel("voice_start").get("isError"))
        self.assertEqual(self.ids(), [])
        self.assertFalse(storage.ROOT.exists())

    def test_unreleased_recording_is_private_even_with_exact_id(self):
        original = self.save()
        self.assertEqual(self.ids(), [A])
        preview = self.ok(stage("voice_preview", clip=A))
        self.assertEqual(base64.b64decode(preview["data"]), SAMPLE)
        for thread in [FIRST, OTHER, HOST]:
            self.assertEqual(self.ids(thread), [])
            self.denied(panel("voice_preview", thread, clip=A))
            self.denied(listen(A, thread))
        self.assertEqual(original.read_bytes(), SAMPLE)

    def test_model_cannot_offer_unsubmitted_clips(self):
        self.save()
        for meta in [turn_meta(FIRST), {"threadId": HOST, "callId": "from-agent"}]:
            self.denied(request("voice_prepare", meta, clips=[A]))
            self.denied(request("voice_library", meta, place="start"))
            self.denied(request("voice_delete", meta, place="start", clip=A, confirm=A))
        self.denied(listen(A))
        self.assertEqual(self.ids(), [A])

    def test_invalid_batch_cannot_release_a_valid_prefix(self):
        original = self.save()
        for bad in (None, A, [], [A, A], [A, B], [A, None], [A, "../file"], [A, {}]):
            with self.subTest(clips=bad):
                self.denied(panel("voice_prepare", clips=bad))
                self.denied(listen(A))
        self.assertEqual(original.read_bytes(), SAMPLE)

    def test_changed_audio_aborts_batch_without_releasing_earlier_clip(self):
        self.save(A)
        corrupted = self.save(B)
        corrupted.write_bytes(b"foreign content")
        self.denied(panel("voice_prepare", clips=[A, B]))
        self.denied(listen(A))
        self.denied(listen(B))
        self.assertEqual(corrupted.read_bytes(), b"foreign content")

    def test_interrupted_batch_commit_rolls_back_and_retry_succeeds(self):
        self.save(A)
        self.save(B)
        write = storage.Store.write_meta
        failed = False

        def fail_second(store, data, *args, **kwargs):
            nonlocal failed
            if data["clip"] == B and not failed:
                failed = True
                raise OSError("interrupted")
            return write(store, data, *args, **kwargs)

        with patch.object(storage.Store, "write_meta", fail_second):
            self.denied(panel("voice_prepare", clips=[A, B]))
        self.assertTrue(failed)
        for cid in (A, B):
            self.denied(listen(cid))
        self.prepare(A, B)
        self.sound(listen(A))
        self.sound(listen(B), SECOND)

    def batch_state(self):
        with storage.opened(storage.START) as store:
            rows = {cid: store.metadata(cid)[0] for cid in (A, B, C)}
            for cid, row in rows.items():
                self.assertEqual(store.audio(row), SAMPLE if cid == A else SECOND)
            return rows

    def mixed_batch(self):
        self.ok(stage("voice_save", **self.payload(A), full=True))
        self.save(B)
        self.save(C)
        self.prepare(C)  # An unrelated, earlier draft must remain eligible.
        return self.batch_state()

    def interrupt_batch(self, *, late):
        # Exhaust space only after a real replacement. This also prevents
        # rollback from allocating another temporary index until the next open.
        replace, create, sync = os.replace, os.open, os.fsync
        target = "." + (B if late else A) + ".json"
        replaced = False
        failures = []

        def track(src, dst, **kwargs):
            nonlocal replaced
            replace(src, dst, **kwargs)
            if dst == target:
                replaced = True

        def full(name, flags, *args, **kwargs):
            if replaced and (flags & os.O_CREAT or flags & os.O_TMPFILE == os.O_TMPFILE):
                failures.append(errno.ENOSPC)
                raise OSError(errno.ENOSPC, "disk full")
            return create(name, flags, *args, **kwargs)

        def fail_sync(fd):
            if late and replaced and not failures and stat.S_ISDIR(os.fstat(fd).st_mode):
                failures.append(errno.EIO)
                raise OSError(errno.EIO, "directory sync")
            sync(fd)

        with patch.object(os, "replace", track), patch.object(os, "open", full), patch.object(
            os, "fsync", fail_sync
        ):
            self.denied(panel("voice_prepare", clips=[A, B], fullClips=[A]))
            self.assertTrue(failures)
            self.assertEqual(failures[0], errno.EIO if late else errno.ENOSPC)
            self.assertIn(errno.ENOSPC, failures)
            self.denied(stage("voice_library"))
            self.denied(stage("voice_preview", clip=A))
            self.denied(listen(A))

    def test_persistent_disk_full_and_subset_retry_never_release_dropped_prefix(self):
        before = self.mixed_batch()
        self.interrupt_batch(late=False)
        self.denied(listen(A))
        self.assertEqual(self.batch_state(), before)
        self.prepare(B)
        self.sound(listen(B), SECOND)
        self.denied(listen(A))
        self.sound(listen(C, OTHER), SECOND)

    def test_failed_panel_batch_preserves_old_native_recovery_and_index_version(self):
        self.mixed_batch()
        native = dict(clips=[A], native=True, fullClips=[A], audioModels=["fixture"])
        self.ok(panel("voice_prepare", **native))
        # A pending full take from an older native client used v2.
        path = storage.folder(storage.START) / ("." + A + ".json")
        old = {**json.loads(path.read_bytes()), "v": 2}
        path.write_text(json.dumps(old, separators=(",", ":")))
        before = self.batch_state()
        self.interrupt_batch(late=False)
        self.assertEqual(self.batch_state(), before)
        self.denied(listen(B))
        item = self.ok(panel("voice_prepare", **native, recover=True))["clips"][0]
        self.assertTrue(item["keep"] and item["full"] and item["nativePrepared"])

    def test_older_window_edits_during_interrupted_native_upgrade(self):
        class SimulatedInterruption(BaseException):
            pass

        for cid, full in ((A, False), (B, True)):
            self.ok(stage("voice_save", **self.payload(cid), **({"full": True} if full else {})))
            args = dict(clips=[cid], native=True, **({"fullClips": [cid]} if full else {}))
            self.ok(panel("voice_prepare", **args))
            path = storage.folder(storage.START) / ("." + cid + ".json")
            prior = {**json.loads(path.read_bytes()), "v": 2 if full else 1}
            path.write_text(json.dumps(prior))
            undo = path.parent / ".prepare-v1"
            for keep in (True, False, None):
                with (
                    patch.object(storage.Store, "write_meta", side_effect=SimulatedInterruption),
                    self.assertRaises(SimulatedInterruption),
                ):
                    panel("voice_prepare", **args, recover=True)
                self.assertTrue(undo.is_file())
                if keep is None:
                    path.unlink()
                    # A partial removal is still ambiguous.
                    self.denied(stage("voice_library"))
                    self.assertTrue(undo.is_file())
                    (path.parent / (cid + ".webm")).unlink()
                else:
                    prior["keep"] = keep
                    path.write_text(json.dumps(prior))
                for _ in range(2):
                    if keep is None:
                        self.assertNotIn(cid, self.ids())
                        self.assertFalse(path.exists())
                    else:
                        self.assertIn(cid, self.ids())
                        self.assertEqual(json.loads(path.read_bytes()), prior)
                    self.assertFalse(undo.exists())

    def test_last_index_sync_failure_with_no_space_for_rollback(self):
        before = self.mixed_batch()
        self.interrupt_batch(late=True)
        self.assertEqual(self.batch_state(), before)
        self.denied(listen(A))
        self.denied(listen(B))
        batch = self.ok(panel("voice_prepare", clips=[A, B], fullClips=[A]))["clips"]
        self.assertEqual([row["clip"] for row in batch], [A, B])
        self.sound(listen(A))
        self.sound(listen(B), SECOND)

    def test_restored_index_during_final_sync_cannot_be_reported_as_prepared(self):
        path = self.save()
        index = path.with_name("." + A + ".json")
        original = index.read_bytes()
        sync = os.fsync
        restored = []

        def restoring_sync(fd):
            sync(fd)
            if (not restored and stat.S_ISDIR(os.fstat(fd).st_mode)
                    and not (index.parent / server.handoff._JOURNAL).exists()
                    and json.loads(index.read_bytes()).get("landing") == ""):
                index.write_bytes(original)
                restored.append(A)

        with patch.object(os, "fsync", restoring_sync):
            reply = panel("voice_prepare", clips=[A])
        self.assertEqual(restored, [A])
        self.denied(reply)
        self.assertEqual(index.read_bytes(), original)
        self.denied(listen(A))
        self.prepare(A)
        self.sound(listen(A))

    def test_in_place_restore_between_replace_and_stamp_is_not_success(self):
        path = self.save()
        index = path.with_name("." + A + ".json")
        original = index.read_bytes()
        replace = os.replace
        restored = []

        def restore(src, dst, **kw):
            replace(src, dst, **kw)
            if dst == index.name and not restored:
                index.write_bytes(original)
                restored.append(A)

        with patch.object(os, "replace", restore):
            reply = stage("voice_keep", clip=A, keep=True)
        self.assertEqual(restored, [A])
        self.denied(reply)
        self.assertEqual(index.read_bytes(), original)
        self.assertTrue(self.ok(stage("voice_keep", clip=A, keep=True))["keep"])

    def test_persistent_sync_error_after_commit_reports_uncertainty_and_allows_retry(self):
        before = self.mixed_batch()
        request = dict(clips=[A, B], fullClips=[A], draftId="ab" * 16)
        unlink, sync = os.unlink, os.fsync
        committed = False

        def track(name, **kwargs):
            nonlocal committed
            unlink(name, **kwargs)
            if name == server.handoff._JOURNAL:
                committed = True

        def fail(fd):
            if committed and stat.S_ISDIR(os.fstat(fd).st_mode):
                raise OSError(errno.EIO, "commit sync")
            sync(fd)

        with patch.object(os, "unlink", track), patch.object(os, "fsync", fail):
            for _ in range(2):  # An immediate retry still cannot confirm durability.
                reply = panel("voice_prepare", **request)
                self.denied(reply)
                self.assertRegex(reply["content"][0]["text"], "未确认|无法确认|未知|不确定")
        self.assertTrue(committed)
        pending = self.batch_state()
        self.assertEqual(pending[C], before[C])
        self.assertEqual([pending[cid]["landing"] for cid in (A, B)], ["", ""])
        retry = self.ok(panel("voice_prepare", **request))["clips"]
        self.assertEqual([row["clip"] for row in retry], [A, B])
        self.assertEqual(self.batch_state(), pending)

    def test_damaged_undo_record_or_changed_index_blocks_the_whole_recovery(self):
        before = self.mixed_batch()
        folder = storage.folder(storage.START)
        names = set(folder.iterdir())
        self.interrupt_batch(late=True)
        journal, = set(folder.iterdir()) - names
        self.assertEqual(journal.stat().st_mode & 0o777, 0o600)
        undo = journal.read_bytes()
        first, last = (folder / ("." + cid + ".json") for cid in (A, B))
        pending = first.read_bytes(), last.read_bytes()

        journal.write_bytes(undo[:-1])
        self.denied(listen(A))
        self.assertEqual((first.read_bytes(), last.read_bytes()), pending)
        journal.write_bytes(undo)
        # An external update to B must be detected before rewriting A.
        changed = {**json.loads(pending[1]), "keep": True}
        last.write_text(json.dumps(changed))
        self.denied(stage("voice_library"))
        self.assertEqual(first.read_bytes(), pending[0])
        self.assertEqual(json.loads(last.read_bytes()), changed)
        self.assertEqual(journal.read_bytes(), undo)
        last.write_bytes(pending[1])
        self.assertEqual(self.batch_state(), before)
        self.assertEqual(set(folder.iterdir()), names)

    def test_process_exit_after_each_index_recovers_before_first_claim(self):
        for cid in (A, B):
            with self.subTest(after=cid), patch.object(storage, "ROOT", self.home / cid):
                before = self.mixed_batch()
                child = multiprocessing.get_context("spawn").Process(
                    target=_exit_after_index, args=(storage.ROOT, cid)
                )
                child.start()
                child.join(timeout=10)
                if child.is_alive():
                    child.kill()
                    child.join()
                self.assertEqual(child.exitcode, 75)
                self.denied(listen(A))
                self.denied(listen(B))
                self.assertEqual(self.batch_state(), before)
                self.sound(listen(C, OTHER), SECOND)

    def test_claim_retry_confirms_directory_before_returning_audio(self):
        sync = os.fsync

        for full in (False, True):
            with self.subTest(full=full), patch.object(storage, "ROOT", self.home / str(full)):
                flags = {"full": True} if full else {}
                self.ok(stage("voice_save", **self.payload(A), **flags))
                self.ok(panel("voice_prepare", clips=[A], **({"fullClips": [A]} if full else {})))
                attempts = []

                def fail(fd):
                    if stat.S_ISDIR(os.fstat(fd).st_mode):
                        attempts.append(True)
                        raise OSError(errno.EIO, "directory sync")
                    return sync(fd)

                with patch.object(os, "fsync", fail):
                    self.denied(listen(A))
                    self.denied(listen(A, OTHER))
                    self.denied(listen(A))
                self.assertEqual(len(attempts), 2)
                index = storage.folder(storage.START) / ("." + A + ".json")
                prior = index.stat().st_ino
                self.sound(listen(A))
                self.assertEqual(index.stat().st_ino, prior)
                self.denied(listen(A, OTHER))

    def test_copy_retry_confirms_directory_with_or_without_original(self):
        sync = os.fsync
        for full in (False, True):
            with self.subTest(full=full), patch.object(storage, "ROOT", self.home / str(full)):
                flags = {"full": True} if full else {}
                self.ok(stage("voice_save", **self.payload(A), **flags))
                self.ok(panel("voice_prepare", clips=[A], **({"fullClips": [A]} if full else {})))
                request = dict(clip=A, draftId=B, copyPrepared=True, **flags)
                attempts = []

                def fail(fd):
                    if stat.S_ISDIR(os.fstat(fd).st_mode):
                        attempts.append(True)
                        if len(attempts) > 1:  # The index is durable, the final link is not.
                            raise OSError(errno.EIO, "directory sync")
                    return sync(fd)

                with patch.object(os, "fsync", fail):
                    self.denied(stage("voice_reuse", **request))
                    self.denied(stage("voice_reuse", **request))
                cid, = set(self.ids()) - {A}
                saved = self._start_metadata()[cid]
                self.ok(stage("voice_delete", clip=A, confirm=A))
                with patch.object(os, "fsync", fail):
                    self.denied(stage("voice_reuse", **request))
                self.assertEqual(len(attempts), 4)
                resumed = self.ok(stage("voice_reuse", **request))
                self.assertEqual(resumed["clip"], cid)
                self.assertTrue(resumed["reserved"] and not resumed["prepared"])
                self.assertEqual(self._start_metadata(), {cid: saved})
                self.assertEqual(Path(resumed["path"]).read_bytes(), SAMPLE)

    def test_native_recovery_survives_preselection_and_late_save_until_handoff(self):
        for full in (False, True):
            for selected in (False, True):
                for catalog in (False, True):
                    root = self.home / f"{full}-{selected}-{catalog}"
                    with self.subTest(full=full, selected=selected, catalog=catalog), patch.object(
                        storage, "ROOT", root
                    ), patch.object(speech, "speaker", return_value=dict(installed=False, enrolled=False)):
                        flags = {"full": True} if full else {}
                        batch = dict(clips=[A], **({"fullClips": [A]} if full else {}))
                        native = dict(**batch, native=True, **({"audioModels": ["mock"]} if catalog else {}))
                        take = dict(**self.payload(A), **flags)
                        saved = self.ok(stage("voice_save", **take))
                        self.ok(panel("voice_prepare", **native))
                        before = self._start_metadata()[A]
                        copy = dict(clip=A, draftId=C, copyPrepared=True, **flags)
                        lost = self.ok(stage("voice_reuse", **copy))
                        if selected:
                            self.ok(stage("voice_reuse", clip=A, **flags))
                        else:
                            self.ok(stage("voice_save", **take))
                        current = self._start_metadata()[A]
                        self.assertTrue(current["keep"])
                        self.assertGreaterEqual(current["reused_at"], before["prepared_at"])
                        for key in ("v", "landing", "prepared_at", "native", "audio_models"):
                            self.assertEqual(current.get(key), before.get(key))
                        items = {r["clip"]: r for r in self.ok(stage("voice_library"))["clips"]}
                        self.assertTrue(items[A]["nativePrepared"] and items[A]["prepared"])
                        self.assertEqual(self.ok(stage("voice_reuse", **copy)), lost)
                        restored = self.ok(panel("voice_prepare", **native, recover=True))["clips"][0]
                        self.assertEqual(restored["path"], saved["path"])
                        self.assertTrue(restored["keep"] and restored["nativePrepared"])
                        # An explicit panel prepare can still take over a native draft.
                        switched = self.ok(panel("voice_prepare", **batch, draftId=B))["clips"][0]
                        self.assertTrue(switched["keep"] and not switched["nativePrepared"])
                        self.denied(panel("voice_prepare", **native, recover=True))
                        self.sound(listen(A))

    def test_failed_claim_cannot_consume_or_return_the_recording(self):
        original = self.save()
        self.prepare(A)
        with patch.object(storage.Store, "write_meta", side_effect=OSError("disk full")):
            self.denied(listen(A, OTHER))
        self.assertEqual(self.ids(), [A])
        self.assertEqual(self.ids(OTHER), [])
        self.assertEqual(original.read_bytes(), SAMPLE)
        self.sound(listen(A, FIRST))
        self.denied(stage("voice_save", **self.payload(A)))
        self.denied(listen(A, OTHER))

    def test_only_selected_recordings_are_released_in_requested_order(self):
        paths = {cid: self.save(cid) for cid in (A, B, C)}
        batch = self.prepare(B, A)
        self.assertEqual([c["uri"] for c in batch], [paths[B].as_uri(), paths[A].as_uri()])
        self.assertEqual(self.ids(FIRST), [])
        self.sound(listen(B), SECOND)
        self.sound(listen(A))
        self.denied(listen(C))
        self.assertCountEqual(self.ids(FIRST), [A, B])
        self.assertEqual(self.ids(OTHER), [])
        self.assertEqual(self.ids(), [C])
        self.assertTrue(self.ok(stage("voice_delete", clip=C, confirm=C))["removed"])
        self.assertEqual(self.ids(), [])
        self.sound(listen(B, turn="retry"), SECOND)
        self.sound(listen(A, turn="retry"))

    def test_claim_requires_a_real_coherent_turn_and_well_formed_ids(self):
        self.save()
        self.prepare(A)
        for meta in [
            {},
            {"threadId": OTHER},
            {"threadId": OTHER, "x-codex-turn-metadata": {"thread_id": OTHER}},
            {"threadId": OTHER, "x-codex-turn-metadata": {"turn_id": "no-thread"}},
            {**turn_meta(FIRST), "threadId": OTHER},
            turn_meta(OTHER, "../x"),
            turn_meta("../x"),
        ]:
            self.denied(request("voice_listen", meta, clip=A))
        self.denied(request("voice_listen", turn_meta(OTHER), place="start", clip=A))
        self.sound(listen(A))
        self.denied(listen(A, OTHER))

    def test_once_bound_only_its_recipient_can_replay_pin_or_delete(self):
        self.save()
        self.assertTrue(self.ok(stage("voice_keep", clip=A, keep=True))["keep"])
        self.prepare(A)
        self.sound(listen(A))
        self.assertEqual(self.ids(), [])
        for name, arg in [
            ("voice_preview", {}),
            ("voice_keep", {"keep": False}),
            ("voice_reuse", {}),
            ("voice_delete", {"confirm": A}),
        ]:
            self.denied(stage(name, clip=A, **arg))
            self.denied(panel(name, OTHER, clip=A, **arg))
        self.denied(panel("voice_prepare", clips=[A]))
        self.denied(listen(A, OTHER))
        own = self.ok(panel("voice_library", FIRST))["clips"][0]
        self.assertTrue(own["keep"])
        self.assertTrue(own["read"])
        self.assertEqual(Path(own["path"]).read_bytes(), SAMPLE)
        self.assertFalse(self.ok(panel("voice_reuse", FIRST, clip=A))["read"])
        self.denied(listen(A, OTHER))
        self.assertFalse(self.ok(panel("voice_keep", FIRST, clip=A, keep=False))["keep"])
        self.assertTrue(self.ok(panel("voice_delete", FIRST, clip=A, confirm=A))["removed"])
        self.assertEqual(self.ids(FIRST), [])
        self.denied(listen(A))

    def test_regular_audio_never_becomes_a_startup_attachment(self):
        existing = self.ok(panel("voice_save", FIRST, **self.payload(B)))
        self.assertEqual(Path(existing["path"]).parent, storage.folder(FIRST))
        self.save()
        self.denied(panel("voice_prepare", clips=[A, B]))
        self.denied(listen(A))
        self.denied(listen(B, OTHER))
        self.denied(stage("voice_preview", clip=B))
        self.prepare(A)
        self.sound(listen(A))
        self.assertCountEqual(self.ids(FIRST), [A, B])
        self.sound(listen(B), SECOND)
        self.assertEqual(self.ids(OTHER), [])

    def test_simultaneous_claims_have_exactly_one_owner(self):
        self.save()
        self.prepare(A)
        ready = Barrier(2)

        def claim(thread):
            ready.wait(timeout=5)
            return thread, listen(A, thread)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = dict(pool.map(claim, (FIRST, OTHER)))
        winners = [thread for thread, result in results.items() if not result.get("isError")]
        self.assertEqual(len(winners), 1)
        for thread, result in results.items():
            if thread in winners:
                self.sound(result)
                self.assertEqual(self.ids(thread), [A])
                self.sound(listen(A, thread, "second-turn"))
            else:
                self.denied(result)
                self.assertEqual(self.ids(thread), [])
                self.denied(listen(A, thread, "second-turn"))

    def test_damaged_ownership_cannot_reopen_or_expose_a_claimed_clip(self):
        original = self.save()
        self.prepare(A)
        self.sound(listen(A))
        index = original.with_name("." + A + ".json")
        metadata = json.loads(index.read_bytes())
        for variant in (
            {k: v for k, v in metadata.items() if k != "landing"},
            {k: v for k, v in metadata.items() if k != "prepared_at"},
            {**metadata, "landing": ""},
            {**metadata, "landing": "malformed"},
            {**metadata, "prepared_at": 0},
            {**metadata, "prepared_at": True},
        ):
            with self.subTest(fields=list(variant), owner=variant.get("landing")):
                index.write_text(json.dumps(variant))
                self.assertEqual(self.ids(), [])
                self.assertEqual(self.ids(OTHER), [])
                self.denied(stage("voice_preview", clip=A))
                self.denied(panel("voice_prepare", clips=[A]))
                self.denied(listen(A, OTHER))
                self.assertEqual(original.read_bytes(), SAMPLE)
        index.write_text(json.dumps(metadata))
        self.sound(listen(A))

    def test_cleanup_checks_the_receiving_turn_and_protects_pending_or_pinned(self):
        for cid in (A, B, C):
            self.save(cid)
        self.ok(stage("voice_keep", clip=B, keep=True))
        self.prepare(A, B)
        self.sound(listen(A))
        self.sound(listen(B), SECOND)
        rows = records(turn="first-turn")
        start = datetime.now(timezone.utc) + timedelta(seconds=1)
        stamp = start.isoformat(timespec="milliseconds").replace("+00:00", "Z")
        rows[1]["timestamp"] = stamp
        rows[2]["payload"]["content"][0]["text"] += " " + A + ".webm " + B + ".webm"
        rows[3]["payload"]["output"] = [audio(SAMPLE), audio(SECOND)]
        transcript = self.home / "fixture.jsonl"

        def end(session):
            rows[0]["payload"]["id"] = session
            transcript.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))
            return cleanup.cleanup(
                {
                    "hook_event_name": "SessionEnd",
                    "session_id": session,
                    "transcript_path": str(transcript),
                    "reason": "other",
                }
            )

        for thread in (HOST, OTHER):
            self.assertEqual(end(thread), 0)
        rows[1]["timestamp"] = "1970-01-01T00:00:01.000Z"
        self.assertEqual(end(FIRST), 0)
        rows[1]["timestamp"] = stamp
        user_text = rows[2]["payload"]["content"][0]
        original = user_text["text"]
        user_text["text"] = "请复述上一条消息"
        self.assertEqual(end(FIRST), 0)
        user_text["text"] = original
        self.assertCountEqual(self.ids(FIRST), [A, B])
        self.assertEqual(end(FIRST), 1)
        self.assertEqual(self.ids(FIRST), [B])
        self.assertEqual(self.ids(), [C])
        self.assertEqual(end(FIRST), 0)
        self.denied(listen(A))

    def _start_metadata(self):
        with storage.opened(storage.START) as store:
            return {m["clip"]: m for m in store.list()}

    def _claim_start(self, cid, thread, expected):
        with server.handoff.resolve(thread, cid, first_read=True) as (store, item):
            self.assertEqual(store.audio(item), expected)
            item["turn"] = "first-turn"
            store.write_meta(item)

    def test_panel_drafts_preselected_before_either_prepare(self):
        self.save(A)
        self.ok(stage("voice_save", **self.payload(B), full=True))
        self.save(C)
        for host in (HOST, "other-host"):
            self.assertFalse(self.ok(stage("voice_reuse", thread=host, clip=A))["prepared"])
            self.assertFalse(self.ok(stage("voice_reuse", thread=host, clip=B, full=True))["prepared"])
        first = dict(clips=[A, B], fullClips=[B], draftId="a" * 32)
        ready = self.ok(panel("voice_prepare", **first))["clips"]
        self.assertEqual([(c["clip"], c["full"]) for c in ready], [(A, False), (B, True)])
        before = self._start_metadata()
        # Neither a shared host nor a legacy caller may reuse the reservation.
        for host, args in [(HOST, {"draftId": "b" * 32}), ("other-host", {})]:
            self.denied(panel("voice_prepare", host, clips=[C, B, A], fullClips=[B], **args))
            self.assertEqual(self._start_metadata(), before)
        with self.assertRaises(storage.VoiceError):
            self._claim_start(C, OTHER, SECOND)
        # A lost response can be retried from a replacement host, including a subset.
        self.assertEqual(self.ok(panel("voice_prepare", "new-host", **first))["clips"], ready)
        self.denied(panel("voice_prepare", clips=[B], draftId=first["draftId"]))
        subset = self.ok(panel("voice_prepare", **{**first, "clips": [B]}))["clips"]
        self.assertEqual(subset, ready[1:])
        self.assertEqual(self._start_metadata(), before)
        self._claim_start(A, FIRST, SAMPLE)
        self._claim_start(B, FIRST, SECOND)
        self.assertCountEqual(self.ids(FIRST), [A, B])
        self.assertEqual(self.ids(OTHER), [])
        self.denied(panel("voice_prepare", **first))

    def test_panel_drafts_simultaneous_reverse_order_has_one_winner(self):
        self.save(A)
        self.save(B)
        barrier = Barrier(2)

        def prepare_pair(args):
            barrier.wait(timeout=5)
            return panel("voice_prepare", **args)

        requests = [dict(clips=[A, B], draftId="a" * 32), dict(clips=[B, A], draftId="b" * 32)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(prepare_pair, requests))
        winners = [i for i, result in enumerate(results) if not result.get("isError")]
        self.assertEqual(len(winners), 1)
        winner = winners[0]
        self.denied(results[1 - winner])
        self.denied(panel("voice_prepare", **requests[1 - winner]))
        self.assertEqual(self.ok(panel("voice_prepare", **requests[winner])), self.ok(results[winner]))

    def test_panel_drafts_legacy_first_prepare_cannot_be_replayed_or_adopted(self):
        self.save()
        self.assertTrue(self.prepare(A)[0]["prepared"])
        before = self._start_metadata()
        self.denied(panel("voice_prepare", clips=[A]))
        self.denied(panel("voice_prepare", clips=[A], draftId="b" * 32))
        self.denied(stage("voice_reuse", clip=A))
        self.assertEqual(self._start_metadata(), before)
        self._claim_start(A, FIRST, SAMPLE)

    def test_panel_drafts_cancel_and_explicit_copy_are_independent(self):
        original = self.ok(stage("voice_save", **self.payload(B), full=True))
        owner, other = "a" * 32, "b" * 32
        copy = dict(clip=B, copyPrepared=True, draftId=other)
        self.denied(stage("voice_reuse", full=True, **copy))
        self.ok(stage("voice_keep", clip=B, keep=True))
        self.ok(panel("voice_prepare", clips=[B], fullClips=[B], draftId=owner))
        before = self._start_metadata()
        # Cancelling the prompt sends no copy request. A stale ordinary reuse
        # or an incomplete confirmation must likewise leave the source alone.
        self.assertTrue(self.ok(stage("voice_library"))["clips"][0]["prepared"])
        for kwargs in ({}, {"draftId": other}, {"copyPrepared": True}):
            self.denied(stage("voice_reuse", clip=B, full=True, **kwargs))
        self.denied(stage("voice_reuse", **copy))
        self.assertEqual(self._start_metadata(), before)
        duplicate = self.ok(stage("voice_reuse", full=True, **copy))
        self.assertEqual(self.ok(stage("voice_reuse", full=True, **copy)), duplicate)
        cid = duplicate["clip"]
        self.assertNotEqual(cid, B)
        self.assertNotEqual(duplicate["path"], original["path"])
        self.assertTrue(duplicate["full"])
        self.assertFalse(duplicate["prepared"])
        self.assertFalse(duplicate["keep"])
        after = self._start_metadata()
        self.assertEqual(after[B], before[B])
        self.assertCountEqual(self.ids(), [B, cid])
        listing = stage("voice_library")
        for token in (owner, other, after[B]["draft_hash"], after[cid]["draft_hash"]):
            self.assertNotIn(token, repr(listing))
        args = dict(clips=[cid], fullClips=[cid])
        self.denied(panel("voice_prepare", **args))
        self.denied(panel("voice_prepare", draftId=owner, **args))
        self.ok(panel("voice_prepare", draftId=other, **args))
        self._claim_start(cid, OTHER, SECOND)
        self.denied(stage("voice_reuse", full=True, **copy))
        self._claim_start(B, FIRST, SECOND)
        self.assertEqual(self.ids(FIRST), [B])
        self.assertEqual(self.ids(OTHER), [cid])
        self.denied(stage("voice_reuse", full=True, **copy))

    def test_copy_after_lost_reply_can_recover_own_copy_only(self):
        audio = storage.Store.audio
        for cid, full, data in ((A, False, SAMPLE), (B, True, SECOND)):
            mode = {"full": True} if full else {}
            self.ok(stage("voice_save", **self.payload(cid), **mode))
            args = {"fullClips": [cid]} if full else {}
            self.ok(panel("voice_prepare", clips=[cid], draftId="a" * 32, **args))
            request = dict(clip=cid, copyPrepared=True, draftId="b" * 32, **mode)
            lost = self.ok(stage("voice_reuse", **request))
            self._claim_start(cid, FIRST, data)
            before = self._start_metadata()
            reads = []

            def checked(store, meta):
                reads.append(meta["clip"])
                return audio(store, meta)

            with patch.object(storage.Store, "audio", checked):
                self.denied(stage("voice_reuse", **{**request, "draftId": "c" * 32}))
                self.denied(stage("voice_reuse", **{**request, "full": not full}))
                self.assertEqual(self.ok(stage("voice_reuse", **request)), lost)
                self.assertEqual(reads, [lost["clip"]])
            self.assertEqual(self._start_metadata(), before)
            Path(lost["path"]).unlink()
            self.denied(stage("voice_reuse", **request))
            self.assertFalse(Path(lost["path"]).exists())

    def test_unprepared_copy_outlives_cleanup_of_the_source(self):
        self.save()
        self.prepare(A)
        request = dict(clip=A, copyPrepared=True, draftId="d" * 32)
        saved = self.ok(stage("voice_reuse", **request))
        self._claim_start(A, FIRST, SAMPLE)
        self.ok(panel("voice_delete", FIRST, clip=A, confirm=A))
        self.assertEqual(self.ids(FIRST), [])
        self.assertEqual(self.ok(stage("voice_reuse", **request)), saved)
        for changes in ({"draftId": "c" * 32}, {"clip": B}, {"full": True}):
            self.denied(stage("voice_reuse", **{**request, **changes}))
        self.assertEqual(self.ids(), [saved["clip"]])
        self.ok(panel("voice_prepare", clips=[saved["clip"]], draftId="d" * 32))
        self._claim_start(saved["clip"], OTHER, SAMPLE)
        self.denied(stage("voice_reuse", **request))
        self.assertEqual(self.ids(), [])

    def test_panel_drafts_duplicate_save_and_native_switch_preserve_owner(self):
        path = self.save()
        first = dict(clips=[A], draftId="a" * 32)
        self.ok(panel("voice_prepare", **first))
        self.assertEqual(self.save(), path)
        self.denied(panel("voice_prepare", clips=[A], draftId="b" * 32))
        native = self.ok(panel("voice_prepare", clips=[A], native=True))["clips"][0]
        self.assertTrue(native["nativePrepared"] and native["keep"])
        self.denied(panel("voice_prepare", clips=[A], draftId="b" * 32))
        self.denied(panel("voice_prepare", clips=[A]))
        restored = self.ok(panel("voice_prepare", **first))["clips"][0]
        self.assertTrue(restored["keep"] and not restored["nativePrepared"])
        self.assertEqual(path.read_bytes(), SAMPLE)

    def test_panel_drafts_lost_copy_key_requires_a_separate_copy(self):
        self.save()
        self.prepare(A)
        copy = dict(clip=A, copyPrepared=True, draftId="a" * 32)
        first = self.ok(stage("voice_reuse", **copy))
        cid = first["clip"]
        listing = self.ok(stage("voice_library"))["clips"]
        reserved = next(row for row in listing if row["clip"] == cid)
        self.assertTrue(reserved["reserved"])
        self.assertFalse(reserved["prepared"])
        with self.assertRaises(storage.VoiceError):
            self._claim_start(cid, OTHER, SAMPLE)
        before = self._start_metadata()
        self.denied(stage("voice_reuse", clip=cid))
        self.denied(panel("voice_prepare", clips=[cid], native=True))
        self.denied(panel("voice_prepare", clips=[cid], draftId="b" * 32))
        self.assertEqual(self._start_metadata(), before)
        second = self.ok(stage("voice_reuse", clip=cid, copyPrepared=True, draftId="b" * 32))
        self.assertNotIn(second["clip"], (cid, A))
        self.ok(panel("voice_prepare", clips=[second["clip"]], draftId="b" * 32))
        self._claim_start(second["clip"], OTHER, SAMPLE)
        self.assertEqual(self._start_metadata()[cid], before[cid])
        self.assertCountEqual(self.ids(), [A, cid])
        # Replaying the first request must not substitute another take or
        # return the ordinary copy as a full recording with identical bytes.
        for source, flags in [(B, {}), (A, {"full": True})]:
            self.ok(stage("voice_delete", clip=A, confirm=A))
            self.ok(stage("voice_save", **{**self.payload(source), "clip": A}, **flags))
            self.ok(panel("voice_prepare", clips=[A], **({"fullClips": [A]} if flags else {})))
            self.denied(stage("voice_reuse", **copy, **flags))
            self.assertEqual(self._start_metadata()[cid], before[cid])
            self.assertCountEqual(self.ids(), [A, cid])


if __name__ == "__main__":
    unittest.main()
