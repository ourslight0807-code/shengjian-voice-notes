"""Run with python3 -I -B -m unittest discover -s tests. Synthetic data only."""

import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "voice-notes"
sys.path.insert(0, str(PLUGIN))
import cleanup  # noqa: E402
import storage  # noqa: E402

SESSION = "chat-1"
TURN = "turn-1"
CLIP = "a" * 32
RAW = b"\x1aE\xdf\xa3webmOpusHead" + b"\x01" * 700


def row(kind, **payload):
    return {"type": kind, "payload": payload}


def event(name, turn=TURN, **fields):
    return row("event_msg", type=name, turn_id=turn, **fields)


def response(kind, turn, **fields):
    return row(
        "response_item",
        type=kind,
        internal_chat_message_metadata_passthrough={"turn_id": turn},
        **fields,
    )


def audio(raw=RAW):
    return {"type": "input_audio", "audio_url": cleanup.PREFIX + base64.b64encode(raw).decode("ascii")}


def listen_call(clip, call_id, turn=TURN, wrapper=False):
    args = json.dumps({"clip": clip})
    if wrapper:
        return response(
            "custom_tool_call", turn, name="exec", call_id=call_id,
            input=f"tools.mcp__voicenotes__voice_listen({args})",
        )
    return response("function_call", turn, name="voice_listen", call_id=call_id, arguments=args)


def records(turn=TURN, kind="function_call_output"):
    prompt = response(
        "message", turn, role="user", content=[{"type": "input_text", "text": "请按顺序听录音。"}]
    )
    output = response(kind, turn, output=[audio()])
    output["metadata"] = {"history_sequence": 9}
    answer = response(
        "message", turn, role="assistant", content=[{"type": "output_text", "text": "收到"}]
    )
    answer["metadata"] = {"sampled_through_sequence": 9}
    return [
        row("session_meta", id=SESSION, source="vscode"),
        event("task_started", turn),
        prompt,
        output,
        answer,
        event("task_complete", turn, last_agent_message="收到"),
    ]


class SessionEndTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name).resolve()
        root = self.home / "Documents" / "Codex" / "语音提示"
        override = patch.object(storage, "ROOT", root)
        override.start()
        self.addCleanup(override.stop)
        self.log = self.home / "rollout.jsonl"
        self.hook = {
            "session_id": SESSION,
            "hook_event_name": "SessionEnd",
            "transcript_path": str(self.log),
            "reason": "other",
        }
        self.path = self.save()
        self.write(records())

    def save(self, clip=CLIP, raw=RAW, turn=TURN, keep=False, session=SESSION):
        with storage.opened(session, create=True) as store:
            result = store.save(clip, raw, 250)
            m, _ = store.metadata(clip)
            m.update(turn=turn, keep=keep)
            store.write_meta(m)
            return Path(result["path"])

    def write(self, rows):
        self.log.write_bytes(b"".join(json.dumps(r).encode() + b"\n" for r in rows))

    def retain(self, **overrides):
        self.assertEqual(cleanup.cleanup({**self.hook, **overrides}), 0)
        self.assertEqual(self.path.read_bytes(), RAW)

    def reject_receipt(self, rows, **overrides):
        # Keep negative cases independent even if a regression deletes one copy.
        with tempfile.TemporaryDirectory(dir=self.home) as directory, patch.object(
            storage, "ROOT", Path(directory) / "audio"
        ):
            path = self.save()
            index = path.with_name("." + path.stem + ".json")
            before = index.read_bytes()
            self.write(rows)
            self.assertEqual(cleanup.cleanup({**self.hook, **overrides}), 0)
            self.assertEqual(path.read_bytes(), RAW)
            self.assertEqual(index.read_bytes(), before)

    def test_success_idempotent_no_edit_to_log_or_other_files(self):
        unknown = self.path.with_name("other.webm")
        unknown.write_bytes(RAW)
        other = self.save(session="unrelated")
        before = self.log.read_bytes()
        self.assertEqual(cleanup.cleanup(self.hook), 1)
        self.assertFalse(self.path.exists())
        self.assertEqual(cleanup.cleanup(self.hook), 0)
        self.assertEqual(self.log.read_bytes(), before)
        self.assertEqual(unknown.read_bytes(), RAW)
        self.assertEqual(other.read_bytes(), RAW)

    def test_multiple_clips_keep_pin_unheard_other_turn_or_missing_copy(self):
        second = self.save(clip="b" * 32, raw=RAW + b"x")
        left = [
            self.save(clip="c" * 32, raw=RAW + b"pinned", keep=True),
            self.save(clip="d" * 32, turn="", raw=RAW + b"not yet heard"),
            self.save(clip="e" * 32, turn="other", raw=RAW + b"other turn"),
            self.save(clip="f" * 32, raw=RAW + b"y"),
        ]
        rows = records(kind="custom_tool_call_output")
        # Prove delivery of the pinned clip independently of the first two.
        rows[3]["payload"]["output"].extend([audio(RAW + b"x"), audio(RAW + b"pinned")])
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 2)
        self.assertFalse(self.path.exists())
        self.assertFalse(second.exists())
        self.assertTrue(all(p.exists() for p in left))

    def test_one_tool_hash_cannot_authorize_two_distinct_source_files(self):
        duplicate = self.save(clip="b" * 32)
        unique = self.save(clip="c" * 32, raw=RAW + b"x")
        rows = records()
        rows[3]["payload"]["output"].append(audio(RAW + b"x"))
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 1)
        self.assertFalse(unique.exists())
        for path in self.path, duplicate:
            self.assertEqual(path.read_bytes(), RAW)
            self.assertTrue(path.with_name("." + path.stem + ".json").exists())
        # The single output could belong to the pinned source as well.
        with storage.opened(SESSION) as store:
            store.set_keep(store.metadata(duplicate.stem)[0], True)
        self.retain()
        self.assertEqual(duplicate.read_bytes(), RAW)

    def test_other_source_can_lose_its_turn_but_not_lend_its_receipt(self):
        # A's only receipt cannot belong to B just because A was selected
        # again or read in a later turn. Test both direct and aggregate outputs.
        other = "b" * 32
        for latest in ("", "next"):
            for kind in ("function_call_output", "custom_tool_call_output"):
                with self.subTest(latest=latest, kind=kind), patch.object(
                    storage, "ROOT", self.home / (kind + latest)
                ):
                    self.save()
                    self.save(clip=other, turn=latest)
                    rows = records(kind=kind)
                    rows[2]["payload"]["content"][0]["text"] = f"听 {CLIP}.webm 和 {other}.webm"
                    self.write(rows)
                    self.assertEqual(cleanup.cleanup(self.hook), 0)
                    if latest:
                        follow = records(turn=latest, kind=kind)[1:]
                        follow[1]["payload"]["content"][0]["text"] = f"听 {other}.webm"
                        self.write(rows + follow)
                        self.assertEqual(cleanup.cleanup(self.hook), 1)
                        self.assertTrue((storage.folder(SESSION) / (CLIP + ".webm")).exists())

    def test_direct_call_ownership_and_empty_or_missing_retry(self):
        def listen(cid, call_id):
            return response(
                "function_call", TURN, name="voice_listen", call_id=call_id,
                arguments=json.dumps({"clip": cid}),
            )

        for cid, call_id in (("b" * 32, "first"), (CLIP, "unrelated")):
            rows = records()
            rows[3]["payload"]["call_id"] = call_id
            rows.insert(3, listen(cid, "first"))
            self.reject_receipt(rows)
        for retry in ("missing", "failed", "text"):
            rows = records()
            rows[3]["payload"]["call_id"] = "first"
            rows.insert(3, listen(CLIP, "first"))
            rows.insert(-1, listen(CLIP, "again"))
            if retry != "missing":
                rows.insert(-1, response(
                    "function_call_output", TURN, call_id="again",
                    output="no audio", isError=retry == "failed",
                ))
            with self.subTest(retry=retry):
                self.reject_receipt(rows)
        rows = records()
        rows[3]["payload"]["call_id"] = "first"
        rows.insert(3, listen(CLIP, "first"))
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 1)

    def test_retry_cannot_be_confirmed_by_an_older_call(self):
        for wrapper in (False, True):
            kind = "custom_tool_call_output" if wrapper else "function_call_output"
            first = listen_call(CLIP, "one", wrapper=wrapper)
            retry = listen_call(CLIP, "two", wrapper=wrapper)
            rows = records(kind=kind)
            result = rows[3]
            result["payload"]["call_id"] = "one"
            failed = response(kind, TURN, call_id="two", output="cancelled", isError=True)
            other = response(kind, TURN, call_id="one", output="cancelled", isError=True)
            for n, actions in enumerate((
                [first, retry, result],
                [first, retry, failed, result],
                [first, result, retry, failed, result],
                [first, other, result],
            )):
                with self.subTest(wrapper=wrapper, order=n):
                    self.reject_receipt(rows[:3] + actions + rows[4:])
            recent = records(kind=kind)[3]
            recent["payload"]["call_id"] = "two"
            self.write(rows[:3] + [first, retry, result, recent] + rows[4:])
            with patch.object(storage.Store, "delete", return_value=True) as delete:
                self.assertEqual(cleanup.cleanup(self.hook), 1)
                self.assertEqual(delete.call_args.args, (CLIP,))

    def test_late_listen_request_revokes_just_its_own_source(self):
        second = "b" * 32
        self.save(clip=second, raw=RAW + b"second")
        rows = records()
        rows[3]["payload"]["output"].append(audio(RAW + b"second"))
        for wrapper in (False, True):
            request = listen_call(CLIP, "again", "retry", wrapper)
            abort = event("turn_aborted", "retry")
            for n, changed in enumerate((
                rows + [listen_call(CLIP, "again", TURN, wrapper)],
                rows + [request, abort],
                rows + [event("task_started", "retry"), request, abort],
                rows[:-1] + [request, abort, rows[-1]],
            )):
                with self.subTest(wrapper=wrapper, order=n), patch.object(
                    storage.Store, "delete", return_value=True
                ) as delete:
                    self.write(changed)
                    self.assertEqual(cleanup.cleanup(self.hook), 1)
                    self.assertEqual(delete.call_args.args, (second,))

    def test_foreign_or_malformed_call_identity_never_proves_delivery(self):
        for call_id in ("", True, 1, None, " "):
            rows = records()
            rows[3]["payload"]["call_id"] = call_id
            with self.subTest(call_id=call_id):
                self.reject_receipt(rows)
        rows = records()
        rows[3]["payload"]["call_id"] = "first"
        for invalid in (
            {"name": "other_tool"}, {"namespace": "other_server"}, {"status": "incomplete"},
            {"internal_chat_message_metadata_passthrough": {"turn_id": TURN, "status": "failed"}},
        ):
            call = listen_call(CLIP, "first")
            call["payload"].update(invalid)
            with self.subTest(invalid=invalid):
                self.reject_receipt(rows[:3] + [call] + rows[3:])
        call = listen_call(CLIP, "first")
        call["metadata"] = {"retained_source": {"id": {"interrupted": True}}}
        self.reject_receipt(rows[:3] + [call] + rows[3:])
        old = [event("task_started", "old"), listen_call("b" * 32, "first", "old"),
               event("turn_aborted", "old")]
        self.reject_receipt(rows[:1] + old + rows[1:])

    def test_conflicting_call_owner_or_result_keeps_the_clip(self):
        for field in ("row", "metadata", "retained", "part"):
            rows = records()
            output = rows[3]
            output["payload"]["call_id"] = "listen"
            history = output["metadata"]
            retained = history.setdefault("retained_source", {"id": {}})["id"]
            owner = dict(row=output, metadata=history, retained=retained,
                         part=output["payload"]["output"][0])[field]
            owner["call_id"] = "other"
            with self.subTest(field=field):
                self.reject_receipt(rows)
        for kind in ("function_call_output", "custom_tool_call_output"):
            rows = records(kind=kind)
            rows[3]["payload"]["call_id"] = "listen"
            empty = response(kind, TURN, call_id="listen", output=[], isError=True)
            with self.subTest(kind=kind):
                self.reject_receipt(rows[:-1] + [empty, rows[-1]])

    def test_late_failed_result_with_only_a_call_id_revokes_the_original_turn(self):
        second = "b" * 32
        self.save(clip=second, raw=RAW + b"second", turn="next")
        later = records("next")[1:]
        later[2]["payload"]["output"] = [audio(RAW + b"second")]
        for kind in ("function_call_output", "custom_tool_call_output"):
            first = records(kind=kind)
            first[3]["payload"]["call_id"] = "first"
            failed = row("response_item", type=kind, call_id="first", output=[], isError=True)
            for i in (0, 2, 4, 5):
                self.write(first + later[:i] + [failed] + later[i:])
                with self.subTest(kind=kind, index=i), patch.object(
                    storage.Store, "delete", return_value=True
                ) as delete:
                    self.assertEqual(cleanup.cleanup(self.hook), 1)
                    self.assertEqual(delete.call_args.args, (second,))

    def test_native_audio_veto_survives_missing_or_conflicting_metadata(self):
        for wrapper in (False, True):
            kind = "custom_tool_call_output" if wrapper else "function_call_output"
            rows = records(kind=kind)
            rows[3]["payload"]["call_id"] = "listen"
            call = listen_call(CLIP, "listen", wrapper=wrapper)
            for meta in (None, {}, {"turn_id": TURN, "thread_id": "other"}):
                native = response("message", TURN, role="user", content=[audio(RAW + b"x")])
                key = "internal_chat_message_metadata_passthrough"
                if meta is None:
                    del native["payload"][key]
                else:
                    native["payload"][key] = meta
                with self.subTest(wrapper=wrapper, meta=meta):
                    self.reject_receipt(rows[:3] + [native, call] + rows[3:])
        extra = row("response_item", type="message", role="user", failed=True,
                    content=[{"type": "input_text", "text": "补充说明"}])
        self.reject_receipt(rows[:3] + [extra, call] + rows[3:])

    def test_replayed_old_sequence_cannot_override_a_later_output(self):
        for kind in ("function_call_output", "custom_tool_call_output"):
            rows = records(kind=kind)
            later = records(kind=kind)[3]
            later["metadata"]["history_sequence"] = 11
            for failed in (False, True):
                with self.subTest(kind=kind, failed=failed):
                    later["payload"]["isError"] = failed
                    self.reject_receipt(rows[:4] + [later] + rows[3:])

    def test_distinct_outputs_cannot_occupy_one_history_position(self):
        second = "b" * 32
        self.save(clip=second, raw=RAW + b"second")
        rows = records()
        rows[3]["payload"]["call_id"] = "first"
        other = response("function_call_output", TURN, call_id="other", output=[audio(RAW + b"second")])
        other["metadata"] = {"history_sequence": 9}
        rows[4]["metadata"].update(history_sequence=11, sampled_through_sequence=10)
        log = rows[:3] + [listen_call(CLIP, "first"), listen_call(second, "other"),
                          rows[3], other] + rows[4:]
        for seq, count in ((9, 0), (10, 2)):
            with self.subTest(seq=seq), patch.object(storage.Store, "delete", return_value=True):
                other["metadata"]["history_sequence"] = seq
                self.write(log)
                self.assertEqual(cleanup.cleanup(self.hook), count)

    def test_explicitly_older_turn_cannot_consume_a_fresh_local_source(self):
        rows = records()
        rows[1]["timestamp"] = "2000-01-01T00:00:01.000Z"
        self.write(rows)
        with patch.object(storage.Store, "delete", return_value=True):
            self.retain()

    def test_anonymous_receipt_cannot_disambiguate_a_missing_copy(self):
        for kind in ("function_call_output", "custom_tool_call_output"):
            rows = records(kind=kind)
            rows[2]["payload"]["content"][0]["text"] = f"听 {CLIP}.webm 和 {'b' * 32}.webm"
            self.reject_receipt(rows)
        rows[3]["payload"]["call_id"] = "direct"
        rows[3]["payload"]["type"] = "function_call_output"
        self.write(rows[:3] + [listen_call(CLIP, "direct")] + rows[3:])
        with patch.object(storage.Store, "delete", return_value=True):
            self.assertEqual(cleanup.cleanup(self.hook), 1)

    def test_conflicting_clip_id_in_both_scopes_cannot_prove_a_tool_read(self):
        with storage.opened(storage.START, create=True) as store:
            store.save(CLIP, RAW + b"second", 250)
            item = store.metadata(CLIP)[0]
            item.update(landing="", prepared_at=item["when"])
            store.write_meta(item)
        rows = records()
        rows[3]["payload"]["call_id"] = "read"
        self.write(rows[:3] + [listen_call(CLIP, "read")] + rows[3:])
        with patch.object(storage.Store, "delete", return_value=True):
            self.retain()

    def test_failed_user_repeat_overrides_success_at_any_depth(self):
        for change in ({"interrupted": True}, {"status": "failed"}):
            for field in ("meta", "provenance", "detail", "source", "part"):
                with self.subTest(change=change, field=field):
                    rows = records()
                    repeat = records()[2]
                    detail = {"provenance": {"type": "user"}}
                    meta = repeat["payload"]["internal_chat_message_metadata_passthrough"]
                    meta["content_item_metadata"] = [detail]
                    source = {}
                    repeat["metadata"] = {"retained_source": source}
                    owners = dict(meta=meta, provenance=detail["provenance"], detail=detail,
                                  source=source, part=repeat["payload"]["content"][0])
                    owners[field].update(change)
                    self.reject_receipt(rows[:-1] + [repeat, rows[-1]])

    def test_late_abort_follows_its_envelope_turn(self):
        second = "b" * 32
        self.save(clip=second, raw=RAW + b"second", turn="next")
        following = records("next")
        following[3]["payload"]["output"] = [audio(RAW + b"second")]
        for key in ("row", "metadata"):
            marker = row("event_msg", type="turn_aborted")
            (marker if key == "row" else marker.setdefault(key, {}))["turn_id"] = TURN
            self.write(records() + following[1:3] + [marker] + following[3:])
            with self.subTest(key=key), patch.object(storage.Store, "delete", return_value=True) as d:
                self.assertEqual(cleanup.cleanup(self.hook), 1)
                self.assertEqual(d.call_args.args, (second,))
        for index in (3, 4):
            late = records()[index]
            del late["payload"]["internal_chat_message_metadata_passthrough"]
            late["payload"]["failed"] = True
            late["metadata"]["retained_source"] = {"id": {"turn_id": TURN}}
            self.write(records() + following[1:3] + [late] + following[3:])
            with self.subTest(index=index), patch.object(storage.Store, "delete", return_value=True) as d:
                self.assertEqual(cleanup.cleanup(self.hook), 1)
                self.assertEqual(d.call_args.args, (second,))

    def test_secondary_session_identity_cannot_override_main_session(self):
        for change in (
            {"session_id": "other"}, {"parent_thread_id": "another"},
            {"source": {"sub_agent": {"thread_spawn": {"parent_thread_id": "another"}}}},
            {"thread_source": "mcp_extension_host"},
        ):
            with self.subTest(change=change):
                rows = records()
                rows[0]["payload"].update(change)
                self.reject_receipt(rows)
        for index in range(1, 6):
            for change in ({"agent_id": "child"}, {"session_id": "other"}):
                with self.subTest(index=index, change=change):
                    rows = records()
                    rows[index]["payload"].update(change)
                    self.reject_receipt(rows)

    def test_nested_and_versioned_failure_events(self):
        for marker in (
            event("turn_timed_out_v2"), event("task_timed_out_v2"), event("interrupt_v2"),
            event("item_completed", item={"type": "MessageRemoved"}),
            event("item_completed", item={"type": "HistoryReplaced"}),
            event("item_completed", item={"type": "AgentMessage", "interrupted": True}),
            event("item_completed", item={"type": "AgentMessage", "status": "failed"}),
        ):
            with self.subTest(marker=marker):
                self.reject_receipt(records() + [marker])

    def test_aggregate_with_unknown_competitor_cannot_identify_known_copy(self):
        other = "b" * 32
        for ids in ([other], [CLIP, other]):
            rows = records(kind="custom_tool_call_output")
            rows[2]["payload"]["content"][0]["text"] = f"听 {CLIP}.webm 和 {other}.webm"
            rows[3]["payload"]["call_id"] = "batch"
            rows.insert(3, response(
                "custom_tool_call", TURN, name="exec", call_id="batch",
                input=f"for (const clip of {json.dumps(ids)}) tools.mcp__voicenotes__voice_listen({{clip}})",
            ))
            self.write(rows)
            self.retain()

    def test_anonymous_legacy_receipts_need_a_unique_copy_or_exact_user_reference(self):
        other = self.save(clip="b" * 32, turn="next")
        for kind in ("function_call_output", "custom_tool_call_output"):
            rows = records(kind=kind)
            self.write(rows)
            self.retain()
            self.assertTrue(other.exists())
        rows[2]["payload"]["content"][0]["text"] = f"听 {CLIP}.webm"
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 1)
        self.assertTrue(other.exists())

    def test_identified_aggregate_output_needs_unambiguous_inputs(self):
        other = "b" * 32
        self.save(clip=other, turn="next")
        rows = records(kind="custom_tool_call_output")
        rows[3]["payload"]["call_id"] = "batch"
        self.write(rows)
        self.retain()
        # The wrapper can be missing, use dynamic IDs or read both files while
        # forwarding only one. A hash alone does not identify the actual input.
        call = response("custom_tool_call", TURN, name="exec", call_id="batch")
        rows.insert(3, call)
        for args in ("variable", json.dumps([CLIP, other])):
            call["payload"]["input"] = f"tools.mcp__voicenotes__voice_listen({args})"
            self.write(rows)
            self.retain()
        rows[2]["payload"]["content"][0]["text"] = f"听 {CLIP}.webm"
        call["payload"]["input"] = "tools.mcp__voicenotes__voice_listen({clip})"
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 1)

    def test_session_origin_must_agree_across_layers(self):
        for conflict in ({"thread_id": "other"}, {"source": {"subagent": "worker"}},
                         {"agent_id": "child"}):
            self.reject_receipt(records(), **conflict)
            for layer in ("metadata", "payload"):
                rows = records()
                rows[0].setdefault(layer, {}).update(conflict)
                self.reject_receipt(rows)

    def test_late_failure_cannot_be_hidden_by_a_reference_or_turn_boundary(self):
        for status in ("interrupted", "failed", "cancelled"):
            for marker in (
                row("turn_context", turn_id=TURN, status=status),
                event("user_message", message="other " + "d" * 32, status=status),
                event("task_timed_out"),
            ):
                for pos in (2, 6):
                    rows = records()
                    rows.insert(pos, marker)
                    self.reject_receipt(rows)
        for i in (2, 3, 4):
            for field in ("interrupted", "failed", "deleted", "redacted"):
                rows = records()
                retry = records()[i]
                retry["payload"][field] = True
                self.reject_receipt(rows[:-1] + [retry, rows[-1]])
                self.reject_receipt(rows + [retry])
        # A failed late answer for the old turn must not consume the new one.
        other = self.save(clip="b" * 32, raw=RAW + b"next", turn="next")
        late = records()[4]
        late["payload"]["interrupted"] = True
        following = records("next")
        following[3]["payload"]["output"] = [audio(RAW + b"next")]
        self.write(records() + following[1:4] + [late] + following[4:])
        self.assertEqual(cleanup.cleanup(self.hook), 1)
        self.assertTrue(self.path.exists())
        self.assertFalse(other.exists())

    def test_late_unmentioned_competitor_cannot_borrow_a_tool_receipt(self):
        original_proof = cleanup._proof
        unique = self.save(clip="c" * 32, raw=RAW + b"unique")
        rows = records()
        rows[3]["payload"]["output"].append(audio(RAW + b"unique"))
        self.write(rows)

        def race(*args):
            proof = original_proof(*args)
            # Another reader acquired the same turn and hash since enumeration.
            self.save(clip="b" * 32)
            return proof

        with patch.object(cleanup, "_proof", race):
            self.assertEqual(cleanup.cleanup(self.hook), 1)
        self.assertTrue(self.path.exists())
        self.assertFalse(unique.exists())

    def test_final_inventory_and_delete_keep_the_same_root_lock(self):
        # Simulate a second panel adding an identical source immediately
        # after the final enumeration. Its write must wait until cleanup ends.
        scan = cleanup._inventory
        for source in (SESSION, storage.START):
            with self.subTest(staging=source is storage.START), patch.object(
                storage, "ROOT", self.home / ("staging" if source is storage.START else "local")
            ):
                self.save()
                self.save(clip="c" * 32, raw=RAW + b"unique")
                rows = records()
                rows[3]["payload"]["output"].append(audio(RAW + b"unique"))
                self.write(rows)
                attempts, removed = [], []

                def after_scan(*args, **kwargs):
                    result = scan(*args, **kwargs)
                    try:
                        with storage.opened(source, create=True, timeout=0) as other:
                            attempts.append("entered")
                            if len(attempts) == 2:
                                cid = "b" * 32
                                other.save(cid, RAW, 250)
                                item = other.metadata(cid)[0]
                                item.update(turn=TURN, keep=True)
                                if source is storage.START:
                                    item.update(landing=storage.digest(SESSION.encode()),
                                                prepared_at=item["when"])
                                other.write_meta(item)
                    except storage.VoiceError:
                        attempts.append("locked")
                    return result

                def observe(store, cid, **kwargs):
                    removed.append(cid)
                    return True

                with patch.object(cleanup, "_inventory", after_scan), patch.object(
                    storage.Store, "delete", observe
                ):
                    self.assertEqual(cleanup.cleanup(self.hook), 2)
                self.assertEqual(attempts, ["locked", "locked"])
                self.assertCountEqual(removed, [CLIP, "c" * 32])
                with storage.opened(source, create=True, timeout=0):
                    pass  # The lock is released promptly after cleanup.

    def test_replaced_index_after_final_inventory_cannot_renew_its_own_stamp(self):
        scan = cleanup._inventory
        calls = []

        def after_scan(*args, **kwargs):
            result = scan(*args, **kwargs)
            calls.append(None)
            if len(calls) == 2:
                index = self.path.with_name("." + CLIP + ".json")
                replacement = self.home / "duplicate"
                replacement.write_bytes(index.read_bytes())
                replacement.chmod(0o600)
                os.replace(replacement, index)
            return result

        with patch.object(cleanup, "_inventory", after_scan):
            self.retain()
        self.assertEqual(len(calls), 2)

    def test_external_restore_after_inventory_or_during_hashing_stops_cleanup(self):
        scan, read = cleanup._inventory, storage.Store.audio
        for scope in ("local", "staging", "absent"):
            for phase in ("inventory", "audio"):
                with self.subTest(scope=scope, phase=phase), patch.object(
                    storage, "ROOT", self.home / (scope + phase)
                ):
                    path = self.save()
                    folder = storage.folder(SESSION if scope == "local" else storage.START)
                    if scope == "staging":
                        folder.mkdir(mode=0o700)
                    # A sync client can restore even an unindexed duplicate
                    # without participating in the application's root lock.
                    duplicate = folder / ("b" * 32 + ".webm")
                    calls = []

                    def restore():
                        folder.mkdir(mode=0o700, exist_ok=True)
                        duplicate.write_bytes(RAW)

                    def after_scan(*args, **kwargs):
                        result = scan(*args, **kwargs)
                        calls.append(None)
                        if phase == "inventory" and len(calls) == 2:
                            restore()
                        return result

                    def after_read(store, meta):
                        data = read(store, meta)
                        if phase == "audio":
                            restore()
                        return data

                    with patch.object(cleanup, "_inventory", after_scan), patch.object(
                        storage.Store, "audio", after_read
                    ):
                        self.assertEqual(cleanup.cleanup(self.hook), 0)
                    self.assertEqual(len(calls), 2)
                    self.assertEqual(duplicate.read_bytes(), RAW)
                    self.assertEqual(path.read_bytes(), RAW)

    def test_own_deletions_do_not_invalidate_other_receipts_in_either_scope(self):
        rows = records()
        rows[1]["timestamp"] = "2100-01-01T00:00:00.000Z"
        local = self.save(clip="b" * 32, raw=RAW + b"second")
        rows[3]["payload"]["output"].append(audio(RAW + b"second"))
        staged = []
        with storage.opened(storage.START, create=True) as store:
            for prefix in ("c", "d"):
                cid = prefix * 32
                data = RAW + prefix.encode()
                staged.append(Path(store.save(cid, data, 250)["path"]))
                item = store.metadata(cid)[0]
                item.update(landing=storage.digest(SESSION.encode()), turn=TURN,
                            prepared_at=item["when"])
                store.write_meta(item)
                rows[2]["payload"]["content"][0]["text"] += " " + cid + ".webm"
                rows[3]["payload"]["output"].append(audio(data))
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 4)
        self.assertFalse(any(p.exists() for p in (self.path, local, *staged)))

    def test_in_place_competing_claim_can_change_without_a_directory_update(self):
        sibling = self.save(clip="b" * 32, turn="another", keep=True)
        index = sibling.with_name("." + sibling.stem + ".json")
        rows = records()
        rows[2]["payload"]["content"][0]["text"] = f"听 {CLIP}.webm"
        self.write(rows)
        before = index.parent.stat().st_mtime_ns
        read = storage.Store.audio
        changes = []

        def change(store, meta):
            data = read(store, meta)
            if meta["clip"] == CLIP:
                item = json.loads(index.read_bytes())
                item["turn"] = TURN
                index.write_text(json.dumps(item))
                changes.append(index.parent.stat().st_mtime_ns)
            return data

        with patch.object(storage.Store, "audio", change):
            self.retain()
        self.assertEqual(changes, [before])
        self.assertEqual(sibling.read_bytes(), RAW)

    def test_in_place_index_change_during_log_scan_requires_a_fresh_receipt(self):
        index = self.path.with_name("." + CLIP + ".json")
        item = json.loads(index.read_bytes())
        index.write_text(json.dumps({**item, "extra": [1]}))
        proof = cleanup._proof

        def change(*args):
            result = proof(*args)
            index.write_text(json.dumps({**item, "extra": [True]}))
            return result

        with patch.object(cleanup, "_proof", change):
            self.retain()

    def test_broken_sibling_index_cannot_lend_its_receipt_to_another_file(self):
        for case in ("bad_duration", "bad_json", "missing_audio", "missing_index", "different_size"):
            with self.subTest(case=case), patch.object(storage, "ROOT", self.home / case):
                first = self.save()
                raw = RAW + b"x" if case == "different_size" else RAW
                second = self.save(clip="b" * 32, raw=raw)
                index = second.with_name("." + second.stem + ".json")
                if case == "missing_audio":
                    second.unlink()
                elif case == "missing_index":
                    index.unlink()
                elif case == "bad_duration":
                    invalid = {**json.loads(index.read_bytes()), "ms": 0}
                    index.write_bytes(json.dumps(invalid).encode())
                else:
                    index.write_bytes(b"{")
                before = index.read_bytes() if index.exists() else None
                permitted = case == "different_size"
                self.assertEqual(cleanup.cleanup(self.hook), int(permitted))
                self.assertEqual(first.exists(), not permitted)
                self.assertEqual(index.read_bytes() if index.exists() else None, before)
                if case != "missing_audio":
                    self.assertEqual(second.read_bytes(), raw)

    def test_reuse_requires_a_strictly_newer_turn(self):
        with storage.opened(SESSION) as store:
            clip = store.metadata(CLIP)[0]
            with patch.object(storage.time, "time_ns", return_value=1_000_500_000):
                store.reuse(clip)
            clip["turn"] = TURN  # an older request reading the clip late
            store.write_meta(clip)
        rows = records()
        rows[2]["payload"]["content"][0]["text"] += " " + CLIP + ".webm"
        for stamp in (None, "malformed", "1970-01-01T00:00:00.995Z", "1970-01-01T00:00:01.000Z"):
            rows[1]["timestamp"] = stamp
            self.write(rows)
            self.retain()
        rows[1]["timestamp"] = "1970-01-01T00:00:01.001Z"
        # A broad match can revoke a receipt but must not grant a new one.
        for text in (
            "请复述上一条消息", f"重听{CLIP}这段", f"重听{CLIP}.webm这段",
            f"{CLIP}.webm.bak", f"{CLIP}.webm/readme", f"backup-{CLIP}.webm",
            f"z{CLIP}.webm", f"{CLIP}.webm-final.webm", f"copy+{CLIP}.webm",
        ):
            rows[2]["payload"]["content"][0]["text"] = text
            self.write(rows)
            self.retain()
        rows[2]["payload"]["content"][0]["text"] = "请听这一条 file:///test/" + CLIP + ".webm"
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 1)
        self.assertFalse(self.path.exists())

    def test_unrelated_or_subagent_hook(self):
        for overrides in [
            {"session_id": "other"},
            {"session_id": "../chat-1"},
            {"agent_id": "child"},
            {"agent_id": False},
            {"agent_type": "subagent"},
            {"agent_type": 0},
            {"agent_transcript_path": []},
            {"interrupted": True},
            {"status": "failed"},
            {"transcript_path": None},
            {"transcript_path": "rollout.jsonl"},
            {"reason": "unknown"},
            {"hook_event_name": "Stop"},
            {"hook_event_name": "SubagentStop"},
            {"hook_event_name": "Interrupt"},
        ]:
            with self.subTest(**overrides):
                self.reject_receipt(records(), **overrides)
        for bad in [
            dict(id="other"),
            dict(id=SESSION, source={"subagent": "child"}),
            dict(id=SESSION, agent_type=False),
            dict(id=SESSION, status="aborted"),
        ]:
            with self.subTest(**bad):
                self.reject_receipt([row("session_meta", **bad)] + records()[1:])

    def test_missing_any_required_step(self):
        for index in range(6):
            with self.subTest(index=index):
                rows = records()
                rows.pop(index)
                self.write(rows)
                self.retain()

    def test_user_environment_is_not_a_voice_prompt(self):
        rows = records()
        meta = rows[2]["payload"]["internal_chat_message_metadata_passthrough"]
        meta.update(
            content_item_kinds=["environments.environment_context"],
            content_item_metadata=[{"provenance": {"type": "harness"}}],
        )
        self.write(rows)
        self.retain()

    def test_deleted_redacted_or_incomplete_history(self):
        for index in (2, 3, 4):
            for field in (
                {"deleted": True},
                {"redacted": True},
                {"retained_source": {"complete": False}},
                {"retained_source": {"id": {"redacted": True}}},
                {"retained_source": {"id": {"turn_id": "different"}}},
                {"retained_source": {"error": {}}},
                {"thread_id": "different"},
                {"client_authored": 0},
                {"status": "failed"},
                {"interrupted": True},
            ):
                with self.subTest(index=index, field=field):
                    rows = records()
                    rows[index].setdefault("metadata", {}).update(field)
                    self.write(rows)
                    self.retain()

    def test_nested_failures_cannot_prove_tool_delivery(self):
        for index, field in [(2, "content"), (3, "output"), (4, "content")]:
            for change in [
                {"redacted": True},
                {"is_deleted": True},
                {"error": {}},
                {"status": "failed"},
                {"interrupted": True},
            ]:
                with self.subTest(index=index, change=change):
                    rows = records()
                    rows[index]["payload"][field][0].update(change)
                    self.write(rows)
                    self.retain()
            rows = records()
            meta = rows[index]["payload"]["internal_chat_message_metadata_passthrough"]
            meta["status"] = "failed"
            self.write(rows)
            self.retain()

    def test_user_provenance_must_match_the_same_text_part(self):
        rows = records()
        prompt = rows[2]["payload"]
        prompt["content"].append({"type": "input_text", "text": "合成环境"})
        meta = prompt["internal_chat_message_metadata_passthrough"]
        meta.update(
            content_item_kinds=["user.text", "environments.environment_context"],
            content_item_metadata=[
                {"provenance": {"type": "harness"}},
                {"provenance": {"type": "user"}},
            ],
        )
        self.write(rows)
        self.retain()
        meta["content_item_metadata"].reverse()
        meta["content_item_metadata"][0]["redacted"] = True
        self.write(rows)
        self.retain()
        del meta["content_item_metadata"][0]["redacted"]
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 1)

    def test_conflicting_or_non_string_message_identity(self):
        for index, wrong_role in [(2, "assistant"), (4, "user")]:
            for invalid in (True, 1, None, " "):
                with self.subTest(index=index, invalid=invalid):
                    rows = records()
                    rows[index]["payload"]["id"] = invalid
                    self.reject_receipt(rows)
            with self.subTest(index=index, wrong_role=wrong_role):
                rows = records()
                rows[index]["payload"]["id"] = "one"
                rows[index].setdefault("metadata", {})["retained_source"] = {
                    "id": {"message_id": "one", "role": wrong_role}
                }
                self.reject_receipt(rows)
        for user_id, source_id in [(True, 1), (1, True), ("one", "two"), (" ", " ")]:
            with self.subTest(user_id=user_id, source_id=source_id):
                rows = records()
                rows[2]["payload"]["id"] = user_id
                rows[2]["metadata"] = {"retained_source": {"id": {"message_id": source_id}}}
                self.reject_receipt(rows)
        rows = records()
        rows[2]["payload"]["id"] = "one"
        rows[2]["metadata"] = {"retained_source": {"id": {"message_id": "one", "role": "user"}}}
        rows[3]["metadata"]["retained_source"] = {"id": {"role": "tool"}}
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 1)

    def test_conflicting_user_content_ownership(self):
        for key in ("thread_id", "turn_id"):
            for place in ("part", "detail", "provenance"):
                with self.subTest(key=key, place=place):
                    rows = records()
                    user = rows[2]["payload"]
                    detail = {"provenance": {"type": "user"}}
                    meta = user["internal_chat_message_metadata_passthrough"]
                    meta["content_item_metadata"] = [detail]
                    owners = dict(
                        part=user["content"][0], detail=detail, provenance=detail["provenance"]
                    )
                    owners[place][key] = "different"
                    self.reject_receipt(rows)

    def test_prompt_must_precede_tool_sequence(self):
        for seq in (9, 10, True):
            with self.subTest(seq=seq):
                rows = records()
                rows[2]["metadata"] = {"history_sequence": seq}
                self.reject_receipt(rows)
        rows = records()
        rows[2]["metadata"] = {"history_sequence": 8}
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 1)

    def test_same_turn_reference_after_output_requires_a_new_delivery(self):
        extra = response(
            "message", TURN, role="user", content=[{"type": "input_text", "text": self.path.name}]
        )
        for index in (4, 5):
            with self.subTest(index=index):
                rows = records()
                rows.insert(index, extra)
                self.reject_receipt(rows)
        rows = records()
        rows.insert(3, extra)
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 1)

    def test_repeated_audio_after_final_answer_needs_a_new_sample(self):
        rows = records()
        rows[4]["metadata"]["history_sequence"] = 10
        # Even a failed repeat revokes the old answer for these bytes.
        for problem in ("failed", "redacted", "incomplete", "missing_turn"):
            with self.subTest(problem=problem):
                retry = records()[3]
                retry["metadata"]["history_sequence"] = 11
                if problem == "failed":
                    retry["payload"]["isError"] = True
                elif problem == "redacted":
                    retry["payload"]["output"][0]["redacted"] = True
                elif problem == "incomplete":
                    retry["metadata"]["retained_source"] = {"complete": False}
                else:
                    del retry["payload"]["internal_chat_message_metadata_passthrough"]
                self.reject_receipt([*rows[:-1], retry, rows[-1]])
        repeated = records()[3]
        repeated["metadata"]["history_sequence"] = 11
        rows.insert(-1, repeated)
        self.reject_receipt(rows)
        answer = records()[4]
        answer["metadata"].update(history_sequence=12, sampled_through_sequence=11)
        rows.insert(-1, answer)
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 1)

    def test_missing_or_contradictory_sampling_and_final_answer(self):
        for case in ("absent", "null", "future", "commentary", "mismatched"):
            with self.subTest(case=case):
                rows = records()
                if case == "absent":
                    del rows[3]["metadata"], rows[4]["metadata"]
                elif case == "null":
                    rows[3]["metadata"]["history_sequence"] = None
                    rows[4]["metadata"]["sampled_through_sequence"] = None
                elif case == "future":
                    rows[4]["metadata"]["history_sequence"] = 9
                elif case == "commentary":
                    rows[4]["payload"]["phase"] = "commentary"
                else:
                    rows[5]["payload"]["last_agent_message"] = "另一段回复"
                self.write(rows)
                self.retain()

    def test_later_user_reference_revokes_only_the_matching_delivery(self):
        for text in (f"请重听{CLIP}.webm这段", f"请重听{CLIP}这段"):
            for mention in (
                event("user_message", "retry", message=text),
                response(
                    "message", "retry", role="user", content=[{"type": "input_text", "text": text}]
                ),
                event(
                    "item_completed",
                    "retry",
                    item={"type": "UserMessage", "content": [{"type": "text", "text": text}]},
                ),
            ):
                for before_complete in (True, False):
                    with self.subTest(
                        text=text, kind=mention["payload"]["type"], early=before_complete
                    ):
                        # A retry can precede the previous turn's completion.
                        rows = records()
                        rows.insert(-1 if before_complete else len(rows), mention)
                        self.reject_receipt([*rows, event("turn_aborted", "retry")])
        for part in (
            {"type": "local_audio", "path": str(self.path)},
            {"type": "localAudio", "path": str(self.path)},
            {"type": "resource_link", "uri": self.path.as_uri()},
        ):
            with self.subTest(kind=part["type"]):
                local = response("message", "retry", role="user", content=[part])
                self.reject_receipt([*records(), local, event("turn_aborted", "retry")])
        other = self.save(clip="b" * 32, raw=RAW + b"x")
        rows = records()
        rows[3]["payload"]["output"].append(audio(RAW + b"x"))
        retry = event("user_message", "retry", message=f"重听{CLIP}这段")
        self.write([*rows, event("task_started", "retry"), retry])
        self.assertEqual(cleanup.cleanup(self.hook), 1)
        self.assertFalse(other.exists())
        self.assertEqual(self.path.read_bytes(), RAW)

    def test_misfiled_thread_record(self):
        for index in range(1, 6):
            with self.subTest(index=index):
                rows = records()
                rows[index]["payload"]["thread_id"] = "different-thread"
                self.write(rows)
                self.retain()

    def test_event_only_text_only_unsampled_or_mismatched(self):
        for change in [
            "event",
            "text",
            "missing_turn",
            "other_turn",
            "other_hash",
            "base64",
            "unsampled",
            "missing_progress",
            "client",
            "reordered",
        ]:
            with self.subTest(change=change):
                rows = records()
                tool = rows[3]["payload"]
                if change == "event":
                    rows[3] = event("item_completed", item={"result": tool["output"]})
                elif change == "text":
                    tool["output"] = [{"type": "input_text", "text": audio()["audio_url"]}]
                elif change == "missing_turn":
                    tool.pop("internal_chat_message_metadata_passthrough")
                elif change == "other_turn":
                    tool["internal_chat_message_metadata_passthrough"]["turn_id"] = "other"
                elif change == "other_hash":
                    tool["output"] = [audio(RAW + b"x")]
                elif change == "base64":
                    tool["output"][0]["audio_url"] += "!"
                elif change == "unsampled":
                    rows[4]["metadata"]["sampled_through_sequence"] = 8
                elif change == "missing_progress":
                    del rows[4]["metadata"]
                elif change == "client":
                    rows[3]["metadata"]["client_authored"] = True
                elif change == "reordered":
                    rows[3], rows[4] = rows[4], rows[3]
                self.write(rows)
                self.retain()

    def test_failure_can_still_have_task_complete(self):
        for changes in [
            dict(error={}),
            dict(error={"message": "failure"}),
            dict(last_agent_message=None),
            dict(last_agent_message=" "),
            dict(turn_id="other"),
            dict(status="failed"),
            dict(interrupted=True),
        ]:
            with self.subTest(**changes):
                rows = records()
                rows[-1]["payload"].update(changes)
                self.write(rows)
                self.retain()

    def test_failure_flags_and_event_metadata_override_success(self):
        for index, field, change in [
            (0, "metadata", {"error": {}}),
            (1, "metadata", {"error": {}}),
            (-1, "metadata", {"error": {}}),
            (-1, "payload", {"is_interrupted": True}),
            (3, "payload", {"isError": True}),
            (3, "payload", {"status": "completed", "success": False}),
        ]:
            with self.subTest(index=index, field=field, change=change):
                rows = records()
                rows[index].setdefault(field, {}).update(change)
                self.reject_receipt(rows)

    def test_aborts_late_errors_reverts_and_ambiguous_session(self):
        for tail in [
            event("turn_aborted"),
            event("error"),
            event("task_failed"),
            event("thread_rolled_back", "later"),
            event("thread_reverted", "later"),
            event("message_deleted", "later"),
            row("compacted", message="summary"),
            row("session_meta", id=SESSION),
        ]:
            with self.subTest(tail=tail):
                self.write(records() + [tail])
                self.retain()
        rows = records()
        rows.insert(-1, event("turn_aborted"))
        self.write(rows)
        self.retain()

    def test_unknown_rollout_or_interruption_after_completion(self):
        for tail in [
            row(""),
            {**event("turn_aborted"), "type": "event_msg_v2"},
            {**event("turn_aborted"), "type": "response_item"},
            event("turn_aborted", True),
            event("token_count", count=float("nan")),
            event(""),
            event("turn_cancelled"),
            event("task_canceled"),
            event("interrupted"),
            event("session_aborted"),
            event("turn_aborted_v2"),
            event("turn_cancelled", error={"code": "cancelled"}),
            event("future_event", interrupted=True),
        ]:
            with self.subTest(tail=tail):
                self.reject_receipt([*records(), tail])

    def test_nonessential_rollout_details_do_not_replace_or_block_tool_evidence(self):
        rows = records()
        rows[2:2] = [
            row("world_state"),
            row("turn_context", turn_id=TURN),
            event("token_count"),
            response("additional_tools", TURN),
        ]
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 1)

    def test_explicit_failed_envelope_cannot_be_rescued_by_a_completed_payload(self):
        for index in range(6):
            for field in ({"interrupted": 0}, {"deleted": True}, {"thread_id": "other"}):
                with self.subTest(index=index, field=field):
                    rows = records()
                    rows[index].update(field)
                    self.reject_receipt(rows)
        rows = records()
        rows.insert(2, row("turn_context", turn_id=TURN, interrupted=True))
        self.reject_receipt(rows)

    def test_only_matching_successful_turn_qualifies(self):
        other = self.save(clip="b" * 32, turn="other", raw=RAW + b"failed turn")
        rows = records() + records(turn="other")[1:]
        rows[-3]["payload"]["output"] = [audio(RAW + b"failed turn")]
        rows[-1]["payload"]["error"] = {"message": "failed"}
        self.write(rows)
        self.assertEqual(cleanup.cleanup(self.hook), 1)
        self.assertFalse(self.path.exists())
        self.assertTrue(other.exists())

    def test_partial_corrupt_or_ambiguous_log(self):
        original = self.log.read_bytes()
        for data in [
            original[:-1],
            original + b"{\n",
            original + b"{}\n",
            original + b'{"type":"x","type":"y","payload":{}}\n',
        ]:
            self.log.write_bytes(data)
            self.retain()

    def test_symlink_or_hardlink_transcript(self):
        alias = self.home / "link.jsonl"
        alias.symlink_to(self.log)
        self.retain(transcript_path=str(alias))
        alias.unlink()
        os.link(self.log, alias)
        self.retain()

    def test_no_history_read_for_empty_thread_or_draft(self):
        self.save(turn="")
        with patch.object(cleanup, "_proof") as read:
            self.retain()
            self.retain(session_id="no-recordings")
            self.save(keep=True)
            self.retain()
            read.assert_not_called()

    def test_replaced_source(self):
        replacement = self.path.with_name("other.webm")
        replacement.write_bytes(RAW)
        os.replace(replacement, self.path)
        self.retain()
        self.path.unlink()
        self.path.symlink_to(self.log)
        self.assertEqual(cleanup.cleanup(self.hook), 0)
        self.assertTrue(self.path.is_symlink())
        self.assertTrue(self.log.exists())

    def test_replaced_metadata(self):
        index = self.path.with_name("." + CLIP + ".json")
        original = index.with_name("alias.json")
        index.rename(original)
        index.symlink_to(original)
        self.retain()
        self.assertTrue(index.is_symlink())
        self.assertTrue(original.exists())

    def test_same_inode_same_size_tamper_is_rehashed(self):
        st = self.path.stat()
        tampered = RAW[:-1] + b"\x00"
        self.path.write_bytes(tampered)
        os.utime(self.path, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(cleanup.cleanup(self.hook), 0)
        self.assertEqual(self.path.read_bytes(), tampered)

    def test_transcript_or_clip_changed_during_scan(self):
        original_proof = cleanup._proof
        for change in ["append", "replace", "pin", "new_turn"]:
            with self.subTest(change=change):
                self.write(records())
                self.save()

                def race(*args):
                    proof = original_proof(*args)
                    if change == "append":
                        with self.log.open("ab") as stream:
                            stream.write(b'{"type":"event_msg","payload":{"type":"rollback"}}\n')
                    elif change == "replace":
                        replacement = self.home / "new.jsonl"
                        replacement.write_bytes(self.log.read_bytes())
                        os.replace(replacement, self.log)
                    elif change == "pin":
                        self.save(keep=True)
                    else:
                        self.save(turn="new")
                    return proof

                with patch.object(cleanup, "_proof", race):
                    self.retain()

    def test_proof_and_deadline_rechecked_after_reading_source_audio(self):
        original_audio = storage.Store.audio
        for i, change in enumerate(("abort", "rollback", "retry", "replace", "timeout"), 1):
            with self.subTest(change=change):
                # Give each case a fresh clip, with its own hash and valid receipt.
                raw = RAW + bytes([i])
                path = self.save(clip=str(i) * 32, raw=raw)
                index = path.with_name("." + path.stem + ".json")
                before = index.read_bytes()
                rows = records()
                rows[3]["payload"]["output"] = [audio(raw)]
                self.write(rows)
                clock = 1.0
                checked = []

                def recheck(store, meta):
                    nonlocal clock
                    data = original_audio(store, meta)
                    checked.append(meta["clip"])
                    if change == "timeout":
                        clock += cleanup.BUDGET
                    elif change == "replace":
                        new = self.home / "other.jsonl"
                        new.write_bytes(self.log.read_bytes())
                        os.replace(new, self.log)
                    else:
                        tail = {
                            "abort": [event("turn_aborted")],
                            "rollback": [event("thread_rolled_back")],
                            "retry": [
                                event("task_started", "retry"),
                                event("user_message", "retry", message=path.name),
                                event("turn_aborted", "retry"),
                            ],
                        }[change]
                        with self.log.open("ab") as log:
                            for item in tail:
                                log.write(json.dumps(item).encode() + b"\n")
                    return data

                with patch.object(storage.Store, "audio", recheck), patch.object(
                    cleanup.time, "monotonic", lambda: clock
                ):
                    count = cleanup.cleanup(self.hook)
                self.assertEqual(checked, [path.stem])
                self.assertEqual(count, 0)
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(index.read_bytes(), before)

    def test_lock_budget_and_line_cap(self):
        with storage.opened(SESSION):
            self.retain()
        with patch.object(cleanup, "BUDGET", 0):
            self.retain()
        with patch.object(cleanup, "MAX_LINE", 128):
            self.retain()

    def test_entrypoint_private_silent_and_isolated(self):
        for data in [b"broken private text", b"[]", json.dumps(self.hook).encode()]:
            result = subprocess.run(
                [sys.executable, "-I", "-B", str(PLUGIN / "cleanup.py")],
                env={**os.environ, "HOME": str(self.home)},
                cwd=self.home,
                input=data,
                capture_output=True,
                timeout=3,
                check=True,
            )
            self.assertEqual((result.stdout, result.stderr), (b"", b""))
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
