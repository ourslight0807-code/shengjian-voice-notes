"""Synthetic native receipts, failed saves, source changes and stale cleanup."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "plugins" / "voice-notes"), str(HERE)]
import cleanup  # noqa: E402
import handoff  # noqa: E402
import speech  # noqa: E402
import storage  # noqa: E402
from test_cleanup import SESSION, TURN, audio, event, listen_call, response, row  # noqa: E402
from test_cleanup import records as tool_records  # noqa: E402
from test_start import A, B, C, SAMPLE, SECOND, panel  # noqa: E402

MODEL = "local-fixture"
OFF = {"installed": False, "enrolled": False}
ON = {"installed": True, "enrolled": True, "revision": "one"}


def message(turn, role, parts, kinds, sequence, through):
    uid = turn + "-message-" + role
    msg = response("message", turn, role=role, id=uid, content=parts)
    msg["payload"]["internal_chat_message_metadata_passthrough"].update(
        content_item_kinds=kinds,
        content_item_metadata=[{"provenance": {"type": role}} for _ in kinds],
    )
    msg["metadata"] = {
        "history_sequence": sequence,
        "sampled_through_sequence": through,
        "retained_source": {
            "id": {"message_id": uid, "turn_id": turn, "role": role},
            "revision": "revision",
            "complete": role == "assistant",
        },
        "client_authored": False,
    }
    return msg


def records(pairs, turn=TURN, sequence=7):
    content = [{"type": "input_text", "text": "合并执行"}]
    kinds, event_parts = ["user.text"], [{"type": "text", "text": "合并执行"}]
    for i, (path, raw) in enumerate(pairs, 1):
        content.extend(
            [
                {"type": "input_text", "text": f'<audio name=[Audio #{i}] path="{path}">'},
                audio(raw),
                {"type": "input_text", "text": "</audio>"},
            ]
        )
        kinds.extend(["user.text", "user.audio", "user.text"])
        event_parts.append({"type": "local_audio", "path": str(path)})
    started = event("task_started", turn)
    started["timestamp"] = (
        (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat().replace("+00:00", "Z")
    )
    return [
        row("session_meta", id=SESSION),
        started,
        row("turn_context", turn_id=turn, model=MODEL),
        event("thread_settings_applied", turn, thread_id=SESSION, thread_settings={"model": MODEL}),
        message(turn, "user", content, kinds, sequence, 0),
        event(
            "item_completed",
            turn,
            thread_id=SESSION,
            item={"type": "UserMessage", "id": "test", "content": event_parts},
        ),
        message(
            turn,
            "assistant",
            [{"type": "output_text", "text": "收到"}],
            ["unknown"],
            sequence + 1,
            sequence,
        ),
        event("task_complete", turn, last_agent_message="收到"),
    ]


class NativeClose(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for mock in (
            patch.object(storage, "ROOT", self.root / "audio"),
            patch.object(speech, "speaker", return_value=OFF),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        self.log = self.root / "rollout.jsonl"
        self.hook = {
            "hook_event_name": "SessionEnd",
            "session_id": SESSION,
            "transcript_path": str(self.log),
        }
        self.a = self.save(A, SAMPLE)
        self.b = self.save(B, SECOND)
        self.c = self.save(C, SAMPLE)
        handoff.prepare([A, B, C], audio_models=[MODEL])
        self.rows = records([(self.b, SECOND), (self.a, SAMPLE)])

    @staticmethod
    def save(cid, raw):
        with storage.opened(storage.START, create=True) as store:
            return Path(
                store.save(cid, raw, 2400, profile=False, source=storage.digest(raw))["path"]
            )

    @staticmethod
    def serialized(rows):
        return b"".join(json.dumps(r).encode() + b"\n" for r in rows)

    def eligible(self, rows):
        # Inspect several orderings of the same synthetic send without consuming it.
        with storage.opened(storage.START) as store:
            pending = list(store.list())
        log = BytesIO(self.serialized(rows))
        return set(cleanup._proof(log, SESSION, {}, time.monotonic() + 2, pending))

    def run_hook(self, rows):
        self.log.write_bytes(self.serialized(rows))
        return cleanup.cleanup(self.hook)

    def retain(self, rows):
        self.assertEqual(self.run_hook(rows), 0)
        for path, raw in [(self.a, SAMPLE), (self.b, SECOND), (self.c, SAMPLE)]:
            self.assertEqual(path.read_bytes(), raw)

    def test_two_clips_and_unsent_identical_audio(self):
        self.assertEqual(self.run_hook(self.rows), 2)
        self.assertFalse(self.a.exists())
        self.assertFalse(self.b.exists())
        self.assertEqual(self.c.read_bytes(), SAMPLE)
        self.assertEqual(self.run_hook(self.rows), 0)

    def test_identical_native_audio_has_distinct_path_receipts(self):
        self.retain(records([(self.a, SAMPLE), (self.a, SAMPLE)]))
        self.assertEqual(self.run_hook(records([(self.a, SAMPLE), (self.c, SAMPLE)])), 2)
        self.assertFalse(self.a.exists() or self.c.exists())
        self.assertEqual(self.b.read_bytes(), SECOND)

    def test_missing_evidence(self):
        for i in range(len(self.rows)):
            with self.subTest(i=i):
                rows = deepcopy(self.rows)
                rows.pop(i)
                self.retain(rows)

    def test_failed_cancelled_or_superseded(self):
        for code in cleanup.FAILURES:
            self.retain([*self.rows, event(code)])
        for tag in ["history_cleared", "thread_rollback", "compacted", "redacted"]:
            self.retain([*self.rows, event(tag)])
        for field in [
            {"status": "failed"},
            {"error": {"message": "oops"}},
            {"last_agent_message": ""},
            {"last_agent_message": "different"},
            {"interrupted": True},
        ]:
            rows = deepcopy(self.rows)
            rows[-1]["payload"].update(field)
            self.retain(rows)

    def test_unsupported_moved_forged_or_partial(self):
        changes = [
            (1, ["timestamp"], "2000-01-01T01:02:03.000Z"),
            (2, ["payload", "model"], "other"),
            (3, ["payload", "thread_settings", "model"], "other"),
            (4, ["metadata", "retained_source", "id", "turn_id"], "different"),
            (4, ["metadata", "client_authored"], True),
            (4, ["payload", "content", 2], audio(SAMPLE)),
            (4, ["payload", "content", 3, "text"], "invalid"),
            (4, ["payload", "content", 1, "text"], '<audio name=[Audio #1] path="xxx">'),
            (4, ["payload", "content", 2, "redacted"], True),
            (5, ["payload", "turn_id"], "other"),
            (5, ["payload", "item", "content", 1, "path"], str(self.a)),
            (5, ["payload", "item", "content", 1, "path"], str(self.b) + ".bak"),
            (6, ["metadata", "sampled_through_sequence"], 0),
            (6, ["metadata", "deleted"], True),
            (6, ["payload", "role"], "user"),
        ]
        for i, keys, value in changes:
            with self.subTest(i=i, keys=keys):
                rows = deepcopy(self.rows)
                data = rows[i]
                for key in keys[:-1]:
                    data = data[key]
                data[keys[-1]] = value
                self.retain(rows)
        rows = deepcopy(self.rows)
        meta = rows[4]["payload"]["internal_chat_message_metadata_passthrough"]
        meta["content_item_metadata"][2]["provenance"]["type"] = "harness"
        self.retain(rows)

    def test_mixed_tool_audio_or_duplicate_user_event(self):
        output = response("custom_tool_call_output", TURN, output=[audio(SECOND)])
        self.retain(self.rows[:6] + [output] + self.rows[6:])
        self.retain(self.rows[:6] + [event("model_rerouted")] + self.rows[6:])
        self.retain(self.rows[:6] + [self.rows[5]] + self.rows[6:])
        later = deepcopy(self.rows)
        self.retain(self.rows + later[1:])

    def test_complete_source_and_duplicate_mcp_claim_kept(self):
        rows = deepcopy(self.rows)
        rows[4]["metadata"]["retained_source"]["complete"] = True
        output = response("custom_tool_call_output", TURN, output=[audio(SECOND)])
        output["metadata"] = {"history_sequence": 7}
        with handoff.resolve(SESSION, B, first_read=True) as (store, item):
            item["turn"] = TURN
            store.write_meta(item)
        self.retain(rows[:6] + [output] + rows[6:])

    def test_later_interrupted_use(self):
        again = event("task_started", turn="next")
        again["timestamp"] = self.rows[1]["timestamp"]
        item = deepcopy(self.rows[5])
        item["payload"]["turn_id"] = "next"
        self.retain([*self.rows, again, item, event("interrupt", turn="next")])

    def test_failed_listen_fallback_protects_only_the_requested_path(self):
        for wrapper in (False, True):
            kind = "custom_tool_call_output" if wrapper else "function_call_output"
            for i in (5, 6, 7, 8):
                turn = "retry" if i == 8 else TURN
                request = listen_call(A, "fallback", turn, wrapper)
                output = response(kind, turn, call_id="fallback", output="cancelled", isError=True)
                retry = [request, output]
                if turn != TURN:
                    retry = [event("task_started", turn), *retry, event("turn_aborted", turn)]
                with self.subTest(wrapper=wrapper, index=i):
                    self.assertEqual(self.eligible(self.rows[:i] + retry + self.rows[i:]), {("", B)})

    def test_late_failed_confirmation_follows_its_original_turn(self):
        one = records([(self.a, SAMPLE)])
        two = records([(self.b, SECOND)], "next", 12)
        failed = deepcopy(one[5])
        failed["payload"]["item"].update(failed=True, content=[])
        abort = row("event_msg", type="turn_aborted")
        abort["metadata"] = {"turn_id": TURN}
        rerouted = row("event_msg", type="model_changed", model="other")
        rerouted["metadata"] = {"turn_id": TURN}
        for marker in (failed, abort, rerouted):
            with self.subTest(marker=marker["payload"]["type"]):
                self.assertEqual(self.eligible(one + two[1:4] + [marker] + two[4:]), {("", B)})

    def test_empty_redacted_user_replacement_revokes_the_receipt(self):
        change = deepcopy(self.rows[4])
        change["payload"].update(content=[], redacted=True)
        change["payload"]["internal_chat_message_metadata_passthrough"].update(
            content_item_kinds=[], content_item_metadata=[]
        )
        for i in (5, 6, 7, 8):
            with self.subTest(index=i):
                self.assertFalse(self.eligible(self.rows[:i] + [change] + self.rows[i:]))

    def test_start_and_confirmation_cannot_disagree_about_attachment_order(self):
        started = deepcopy(self.rows[5])
        started["payload"]["type"] = "item_started"
        parts = started["payload"]["item"]["content"]
        parts[1:] = reversed(parts[1:])
        self.assertFalse(self.eligible(self.rows[:5] + [started] + self.rows[5:]))
        for change in ({"role": "assistant"}, {"agent_id": "child"}):
            with self.subTest(change=change), patch.dict(self.rows[5]["payload"]["item"], change):
                self.assertFalse(self.eligible(self.rows))

    def test_contradictory_model_or_answer_identity_cannot_confirm_audio(self):
        with patch.dict(self.rows[3]["payload"], model="other"):
            self.assertFalse(self.eligible(self.rows))
        answer = deepcopy(self.rows[6])
        answer["payload"]["content"][0]["text"] = "另一个回复"
        self.assertFalse(self.eligible(self.rows[:6] + [answer] + self.rows[6:]))
        uid = self.rows[4]["payload"]["id"]
        self.rows[6]["payload"]["id"] = uid
        self.rows[6]["metadata"]["retained_source"]["id"]["message_id"] = uid
        self.assertFalse(self.eligible(self.rows))

    def test_retry_can_arrive_before_the_previous_completion(self):
        retry = "retry"
        text = f"重听{self.a.name}这段"
        item = event(
            "item_completed", retry, thread_id=SESSION,
            item={"type": "UserMessage", "content": [{"type": "local_audio", "path": str(self.a)}]},
        )
        started = deepcopy(item)
        started["payload"]["type"] = "item_started"
        aborted = event("turn_aborted", retry)
        for mention in [
            event("user_message", retry, message=text),
            response("message", retry, role="user", content=[{"type": "input_text", "text": text}]),
            started,
            item,
            row("event_msg", type="user_message", message=text),  # partial retry after answer
        ]:
            for index, tail in enumerate((
                [self.rows[-1], mention, aborted],
                [mention, self.rows[-1], aborted],
                [mention, aborted, self.rows[-1]],
            )):
                with self.subTest(kind=mention["payload"]["type"], order=index):
                    self.assertEqual(self.eligible(self.rows[:-1] + tail), {("", B)})

    def test_same_turn_steering_cannot_reuse_the_original_audio_receipt(self):
        text = f"请重听 {self.a.name} 这段。"
        extra = message(TURN, "user", [{"type": "input_text", "text": text}], ["user.text"], 8, 0)
        extra["payload"]["id"] = "steer-1"
        extra["metadata"]["retained_source"]["id"]["message_id"] = "steer-1"
        rows = deepcopy(self.rows)
        rows[6]["metadata"]["history_sequence"] = 9
        item = {"type": "UserMessage", "id": "steer-1", "content": [{"type": "text", "text": text}]}
        for record in (
            extra,
            event("user_message", message=text),
            event("item_started", thread_id=SESSION, item=item),
            event("item_completed", thread_id=SESSION, item=item),
        ):
            with self.subTest(kind=record["payload"]["type"]):
                self.assertEqual(self.eligible(rows[:6] + [record] + rows[6:]), {("", B)})
        # The new message can precede the attachment's separate confirmation.
        self.assertEqual(self.eligible(rows[:5] + [extra] + rows[5:]), {("", B)})
        self.assertEqual(self.eligible(rows[:7] + [extra] + rows[7:]), {("", B)})
        # Sampling the follow-up text alone does not confirm a second audio send.
        sampled = deepcopy(rows)
        sampled[6]["metadata"]["sampled_through_sequence"] = 8
        self.assertEqual(self.eligible(sampled[:6] + [extra] + sampled[6:]), {("", B)})
        self.assertEqual(self.run_hook(rows[:6] + [extra] + rows[6:]), 1)
        self.assertEqual(self.a.read_bytes(), SAMPLE)
        self.assertFalse(self.b.exists())
        self.assertEqual(self.c.read_bytes(), SAMPLE)

    def test_pending_user_item_must_match_the_confirmation(self):
        started = deepcopy(self.rows[5])
        started["payload"]["type"] = "item_started"
        for part in ({"type": "text", "text": f"重听{A}这段"},
                     {"type": "local_audio", "path": str(self.a)}):
            retry = event("item_started", thread_id=SESSION,
                          item={"type": "UserMessage", "id": "steer", "content": [part]})
            for prefix in ([], [started]):
                rows = self.rows[:5] + prefix + [retry] + self.rows[5:]
                self.assertEqual(self.eligible(rows), {("", B)})
        item = started["payload"]["item"]
        for data in (item, item["content"][1]):
            with patch.dict(data, failed=True):
                self.assertFalse(self.eligible(self.rows[:5] + [started] + self.rows[5:]))
        unknown = row("event_msg", type="user_message", message=f"重听{A}这段")
        self.assertEqual(self.eligible(self.rows[:1] + [unknown] + self.rows[1:]), {("", B)})

    def test_late_conflicting_reply_revokes_its_original_turn_only(self):
        other = records([(self.c, SAMPLE)], "next", 12)
        for marker in (4, 6):
            for field in ("interrupted", "failed", "deleted", "redacted"):
                failed = deepcopy(self.rows[marker])
                failed["metadata"]["retained_source"]["id"][field] = True
                with self.subTest(marker=marker, field=field):
                    self.assertFalse(self.eligible(self.rows + [failed]))
                    for pos in (2, 6, 8):
                        rows = self.rows + other[1:pos] + [failed] + other[pos:]
                        self.assertEqual(self.eligible(rows), {("", C)})

    def test_initial_attachment_and_unrelated_followup_keep_normal_receipts(self):
        started = deepcopy(self.rows[5])
        started["payload"]["type"] = "item_started"
        text = f"另一个文件 {self.c.name}"
        unrelated = event("user_message", message=text)
        completed = event(
            "item_completed", thread_id=SESSION,
            item={"type": "UserMessage", "id": "follow-up", "content": [{"type": "text", "text": text}]},
        )
        rows = self.rows[:5] + [started, self.rows[5], unrelated, completed] + self.rows[6:]
        self.assertEqual(self.run_hook(rows), 2)
        self.assertFalse(self.a.exists())
        self.assertFalse(self.b.exists())
        self.assertEqual(self.c.read_bytes(), SAMPLE)

    def test_unknown_rollout_cannot_hide_an_interruption(self):
        self.retain([*self.rows, row("event_msg_v2", type="turn_aborted", turn_id=TURN)])

    def test_partial_failed_use_stays_visible_across_unrelated_turns(self):
        first = records([(self.a, SAMPLE)])
        second = records([(self.b, SECOND)], "second", 9)
        failed = [deepcopy(second[5]), event("turn_aborted", "retry")]
        failed[0]["payload"]["turn_id"] = "retry"
        for tag in ("item_started", "item_completed"):
            failed[0]["payload"]["type"] = tag
            for index in (1, len(first) - 1, len(first)):
                with self.subTest(kind=tag, index=index):
                    rows = first[:index] + failed + first[index:] + second[1:]
                    self.assertEqual(self.eligible(rows), {("", A)})
            with self.subTest(kind=tag, shared=True):
                rows = self.rows[:1] + [event("task_started", "retry")] + failed + self.rows[1:]
                self.assertEqual(self.eligible(rows), {("", A)})
        started = deepcopy(self.rows[5])
        started["payload"]["type"] = "item_started"
        rows = self.rows[:5] + [started] + self.rows[5:]
        self.assertEqual(self.eligible(rows), {("", A), ("", B)})

    def test_previous_failed_text_or_path_reference_protects_just_one_source(self):
        local = {"type": "local_audio", "path": str(self.b)}
        text = {"type": "input_text", "text": self.b.name}
        for mention in (
            event("user_message", "retry", message=f"重听{B}这段"),
            response("message", "retry", role="user", content=[local]),
            response("message", "retry", role="user", content=[text]),
        ):
            for start in ([], [event("task_started", "retry")]):
                with self.subTest(kind=mention["payload"]["type"], started=bool(start)):
                    retry = start + [mention, event("turn_aborted", "retry")]
                    rows = self.rows[:1] + retry + self.rows[1:]
                    self.assertEqual(self.eligible(rows), {("", A)})

    def test_model_changes_follow_the_named_turn_even_after_completion(self):
        first = records([(self.a, SAMPLE)])
        second = records([(self.b, SECOND)], "next", 9)
        rows = first + second[1:]
        self.assertEqual(self.eligible(rows), {("", A), ("", B)})
        changes = [
            event(tag, TURN, thread_id=SESSION, model="other")
            for tag in ("model_changed", "model_rerouted", "model_switch", "model_fallback")
        ]
        changes.extend(
            [
                row("turn_context", turn_id=TURN, model="other"),
                event(
                    "thread_settings_applied", thread_id=SESSION, thread_settings={"model": "other"}
                ),
            ]
        )
        for change in changes:
            tag = change["payload"].get("type", change["type"])
            for index in (len(first) - 1, len(first), len(first) + 3, len(rows)):
                with self.subTest(kind=tag, index=index):
                    changed = rows[:index] + [change] + rows[index:]
                    self.assertEqual(self.eligible(changed), {("", B)})
        self.assertEqual(self.eligible(rows + first[2:4]), {("", A), ("", B)})
        missing = row("turn_context", turn_id=TURN)
        self.assertEqual(self.eligible(rows[:2] + [missing] + rows[2:]), {("", B)})
        for ambiguous in (row("event_msg", type="model_changed"), event("model_changed", True)):
            self.assertFalse(self.eligible([*rows, ambiguous]))

    def test_message_and_turn_identifiers_are_nonblank_strings(self):
        meta = "internal_chat_message_metadata_passthrough"
        for i in (4, 6):
            for requested, retained in ((True, 1), (1, True), (7, 7), ("  ", "  ")):
                with self.subTest(row=i, requested=requested):
                    rows = deepcopy(self.rows)
                    rows[i]["payload"]["id"] = requested
                    rows[i]["metadata"]["retained_source"]["id"]["message_id"] = retained
                    self.assertFalse(self.eligible(rows))
        for turn in (True, " "):
            rows = deepcopy(self.rows)
            for r in rows[1:]:
                p = r["payload"]
                if r["type"] == "response_item":
                    p[meta]["turn_id"] = turn
                    r["metadata"]["retained_source"]["id"]["turn_id"] = turn
                else:
                    p["turn_id"] = turn
            if turn is True:
                rows[5]["payload"]["turn_id"] = 1
            self.assertFalse(self.eligible(rows))

    def test_nested_owners_cannot_contradict_their_message(self):
        rows = deepcopy(self.rows)
        meta = "internal_chat_message_metadata_passthrough"
        details = rows[4]["payload"][meta]["content_item_metadata"][2]
        item = rows[5]["payload"]["item"]
        for owner in (
            rows[3]["payload"]["thread_settings"],
            rows[4]["payload"]["content"][2],
            details,
            details["provenance"],
            item,
            item["content"][1],
            rows[6]["payload"][meta]["content_item_metadata"][0]["provenance"],
        ):
            owner.update(turn_id=TURN, thread_id=SESSION)
            for key in ("thread_id", "turn_id"):
                with self.subTest(owner=list(owner), key=key), patch.dict(owner, {key: "other"}):
                    self.assertFalse(self.eligible(rows))
        for owner in (rows[4]["metadata"], rows[4]["payload"][meta], details["provenance"]):
            with self.subTest(owner=list(owner)), patch.dict(owner, message_id="other"):
                self.assertFalse(self.eligible(rows))
            owner["message_id"] = rows[4]["payload"]["id"]
        self.assertEqual(self.eligible(rows), {("", A), ("", B)})

    def test_ambiguous_event_identity_and_status_keep_sources(self):
        for key, value in (
            ("id", True), ("redacted", ""), ("interrupted", 0), ("deleted", None),
            ("is_interrupted", True), ("isError", True), ("success", False),
            ("failed", True), ("aborted", True), ("cancelled", True), ("canceled", True),
        ):
            with self.subTest(field=key):
                rows = deepcopy(self.rows)
                rows[5]["payload"]["item"][key] = value
                self.assertFalse(self.eligible(rows))
        rows = deepcopy(self.rows)
        del rows[5]["payload"]["item"]["id"]
        self.assertFalse(self.eligible(rows))

    def test_retained_revisions_require_nonblank_strings(self):
        for index in (4, 6):
            for value in (" ", True, 1):
                with self.subTest(index=index, revision=value):
                    rows = deepcopy(self.rows)
                    rows[index]["metadata"]["retained_source"]["revision"] = value
                    self.assertFalse(self.eligible(rows))

    def test_each_followup_needs_its_own_model_settings(self):
        first = records([(self.a, SAMPLE)])
        second = records([(self.b, SECOND)], "second", 9)
        third = records([(self.c, SAMPLE)], "third", 11)
        second.pop(3)  # No thread_settings_applied for the middle turn.
        self.assertEqual(self.run_hook(first + second[1:] + third[1:]), 2)
        self.assertFalse(self.a.exists())
        self.assertEqual(self.b.read_bytes(), SECOND)
        self.assertFalse(self.c.exists())

    def test_later_references_without_a_turn_start_only_revoke_matching_receipts(self):
        # A partial second turn can prove reuse, never successful delivery.
        item = deepcopy(self.rows[5])
        item["payload"]["turn_id"] = "retry"
        aborted = event("turn_aborted", turn="retry")
        names = f"{self.a.name} {self.b.name}"
        for record in [
            item,
            event("user_message", turn="retry", message=names),
            response(
                "message", "retry", role="user", content=[{"type": "input_text", "text": names}]
            ),
        ]:
            self.retain([*self.rows, record, aborted])
        item["payload"]["item"]["content"].pop()  # Only B is referenced again.
        self.assertEqual(self.run_hook([*self.rows, item, aborted]), 1)
        self.assertFalse(self.a.exists())
        self.assertEqual(self.b.read_bytes(), SECOND)
        self.assertEqual(self.c.read_bytes(), SAMPLE)

    def test_chinese_next_to_filenames_and_bare_ids_protects_reuse(self):
        for text in (f"重听{self.a.name}和{self.b.name}这两段", f"重听{A}和{B}这两段"):
            item = event(
                "item_completed",
                turn="retry",
                item={"type": "UserMessage", "content": [{"type": "text", "text": text}]},
            )
            for record in [
                item,
                event("user_message", turn="retry", message=text),
                response(
                    "message", "retry", role="user", content=[{"type": "input_text", "text": text}]
                ),
            ]:
                with self.subTest(text=text, kind=record["payload"]["type"]):
                    self.retain([*self.rows, record, event("turn_aborted", turn="retry")])
        # A longer hash is not the same identifier. Only B is referenced again.
        retry = event("user_message", turn="retry", message=f"重听{B}这段，校验值{A}{A}")
        self.assertEqual(self.run_hook([*self.rows, retry]), 1)
        self.assertFalse(self.a.exists())
        self.assertEqual(self.b.read_bytes(), SECOND)

    def test_failed_or_unknown_start_overrides_a_later_completion(self):
        for status in ("failed", "unknown"):
            rows = deepcopy(self.rows)
            rows[1]["payload"]["status"] = status
            self.retain(rows)

    def test_pinned_reprepared_or_removed(self):
        panel("voice_keep", clip=B, place="start", keep=True)
        future = int((datetime.now(timezone.utc).timestamp() + 5) * 1_000_000_000)
        with patch.object(handoff.time, "time_ns", return_value=future):
            handoff.prepare([A], audio_models=[MODEL])
        self.retain(self.rows)
        self.a.unlink()
        self.a.write_bytes(SAMPLE)
        self.retain(self.rows)

    def test_draft_or_pin_changes_before_delete(self):
        original = cleanup._proof

        def in_flight(*args):
            result = original(*args)
            panel("voice_keep", clip=B, place="start", keep=True)
            handoff.prepare([A], audio_models=[MODEL])
            return result

        with patch.object(cleanup, "_proof", side_effect=in_flight):
            self.retain(self.rows)

    def test_unprepared_and_tool_only_do_not_clean(self):
        handoff.prepare([A, B])
        for cid in (A, B):
            unpinned = panel("voice_keep", clip=cid, place="start", keep=False)
            self.assertFalse(unpinned["structuredContent"]["keep"])
        self.retain(self.rows)
        with storage.opened(storage.START) as store:
            item = store.metadata(A)[0]
            item.pop("landing")
            item.pop("prepared_at")
            store.write_meta(item)
        self.retain(self.rows)

    def test_invalid_capability_list(self):
        for values in [
            None,
            [],
            ["x", "x"],
            [True],
            ["bad name"],
            ["x" * 97],
            [str(i) for i in range(17)],
        ]:
            result = panel("voice_prepare", clips=[A], audioModels=values)
            self.assertTrue(result.get("isError"), "Invalid model names accepted")

    def test_speaker_state_required_for_direct_attachment(self):
        for state in [ON, {}, {**ON, "revision": False}, {**ON, "installed": False}]:
            with patch.object(speech, "speaker", return_value=state):
                with self.assertRaises(storage.VoiceError):
                    handoff.prepare([A], audio_models=[MODEL])
        with storage.opened(storage.START) as store:
            with self.assertRaises(storage.VoiceError):
                store.save("df" * 16, SAMPLE, 2400, profile="revision")
            item = store.save("ef" * 16, SECOND, 2300, profile="one", stats={"removed_ms": 10})
            store.save("de" * 16, SAMPLE, 2200)
        with self.assertRaises(storage.VoiceError):
            handoff.prepare(["de" * 16], audio_models=[MODEL])
        with patch.object(speech, "speaker", return_value=ON):
            self.assertTrue(handoff.prepare([item["clip"]], audio_models=[MODEL])[0]["prepared"])
        with self.assertRaises(storage.VoiceError):
            handoff.prepare([item["clip"]], audio_models=[MODEL])

    def test_desktop_omitted_catalog_checks_the_speaker_and_retains_audio(self):
        # If model/list times out, a desktop file is still a native file.
        for state in [ON, {"enrolled": False}, None]:
            with patch.object(speech, "speaker", return_value=state):
                result = panel("voice_prepare", clips=[B], native=True)
                self.assertTrue(result.get("isError"), "Speaker mismatch accepted")
        for flag in [False, 1, "true", None]:
            result = panel("voice_prepare", clips=[A], native=flag)
            self.assertTrue(result.get("isError"), "Ambiguous native flag accepted")
        result = panel("voice_prepare", clips=[A, B], native=True)["structuredContent"]
        self.assertTrue(all(item["nativePrepared"] for item in result["clips"]))
        with storage.opened(storage.START) as store:
            self.assertNotIn("audio_models", store.metadata(A)[0])
        self.retain(self.rows)
        view = panel("voice_library", place="start")["structuredContent"]["clips"]
        self.assertTrue(all(item["nativePrepared"] for item in view))
        reused = panel("voice_reuse", clip=A, place="start")["structuredContent"]
        self.assertTrue(reused["keep"] and reused["prepared"] and reused["nativePrepared"])
        view = panel("voice_library", place="start")["structuredContent"]["clips"]
        self.assertEqual(next(item for item in view if item["clip"] == A), reused)
        restored = handoff.prepare([A], native=True, recover=True)[0]
        self.assertTrue(restored["keep"] and restored["nativePrepared"])
        # A selection alone leaves recovery available. Explicit handoff still
        # clears native state and protects the original, even for an old panel.
        for switched in handoff.prepare([A, B]):
            self.assertFalse(switched["nativePrepared"])
            self.assertTrue(switched["keep"] and switched["prepared"])
        with self.assertRaises(storage.VoiceError):
            handoff.prepare([A], native=True, recover=True)
        self.retain(self.rows)

    def test_explicit_errors_and_ambiguous_receipt_identity(self):
        meta = "internal_chat_message_metadata_passthrough"
        for i, keys, value in [
            (1, ["payload", "interrupted"], True),
            (2, ["payload", "thread_id"], "elsewhere"),
            (3, ["payload", "turn_id"], "different"),
            (3, ["payload", "error"], "missing settings"),
            (4, ["metadata", "retained_source", "id", "redacted"], True),
            (4, ["metadata", "retained_source", "id", "thread_id"], "different"),
            (4, ["payload", meta, "content_item_metadata", 2, "provenance", "error"], {}),
            (5, ["payload", "status"], "failed"),
            (5, ["payload", "item", "error"], {"message": "file read failure"}),
            (5, ["payload", "item", "redacted"], True),
            (5, ["payload", "item", "content", 1, "is_deleted"], True),
            (6, ["payload", "phase"], "commentary"),
            (6, ["payload", meta, "content_item_metadata", 0, "redacted"], True),
            (7, ["payload", "deleted"], True),
        ]:
            with self.subTest(index=i, field=keys[-1]):
                rows = deepcopy(self.rows)
                data = rows[i]
                for key in keys[:-1]:
                    data = data[key]
                data[keys[-1]] = value
                self.retain(rows)

    def test_later_file_reference_without_native_audio_protects_source(self):
        again = event("task_started", turn="retry")
        again["timestamp"] = self.rows[1]["timestamp"]
        message = f"## 录音 02.webm: {self.b}"
        mention_a = event(
            "item_completed",
            turn="retry",
            thread_id=SESSION,
            item={"type": "UserMessage", "content": [{"type": "text", "text": self.a.name}]},
        )
        mention_b = response(
            "message", "retry", role="user", content=[{"type": "input_text", "text": message}]
        )
        failed = event("turn_aborted", turn="retry")
        self.retain([*self.rows, again, mention_a, mention_b, failed])
        self.assertEqual(self.run_hook([*self.rows, again, mention_b, failed]), 1)
        self.assertFalse(self.a.exists())
        self.assertEqual(self.b.read_bytes(), SECOND)
        self.assertEqual(self.c.read_bytes(), SAMPLE)

    def test_ambiguous_keep_flag_is_never_cleanup_eligible(self):
        path = self.a.with_name("." + A + ".json")
        raw = path.read_bytes()
        changed = raw.replace(b'"keep":false', b'"keep":true,"keep":false')
        self.assertNotEqual(raw, changed)
        path.write_bytes(changed)
        self.assertEqual(self.run_hook(self.rows), 1)
        self.assertEqual(self.a.read_bytes(), SAMPLE)
        self.assertEqual(path.read_bytes(), changed)
        self.assertFalse(self.b.exists())

    def test_native_recovery_pins_existing_file_until_user_unpins(self):
        kwargs = {"clips": [A], "native": True, "audioModels": [MODEL]}
        same_take = panel("voice_prepare", **kwargs)["structuredContent"]["clips"][0]
        self.assertFalse(same_take["keep"], "An ordinary retry is not a recovery")
        before = set(self.a.parent.iterdir())
        restored = panel("voice_prepare", **kwargs, recover=True)["structuredContent"]["clips"][0]
        self.assertEqual(restored["path"], str(self.a))
        self.assertTrue(restored["keep"] and restored["nativePrepared"])
        self.assertEqual(set(self.a.parent.iterdir()), before, "Recovery made an extra file")
        views = panel("voice_library", place="start")["structuredContent"]["clips"]
        self.assertTrue(next(c for c in views if c["clip"] == A)["keep"])
        # The older window can send after the new draft was prepared.
        self.assertEqual(self.run_hook(records([(self.a, SAMPLE)])), 0)
        self.assertEqual(self.a.read_bytes(), SAMPLE)
        unpin = panel("voice_keep", clip=A, place="start", keep=False)["structuredContent"]
        self.assertFalse(unpin["keep"])
        self.assertEqual(self.run_hook(records([(self.a, SAMPLE)])), 1)
        self.assertEqual(self.c.read_bytes(), SAMPLE)

    def test_panel_claim_preserves_unsent_native_drafts(self):
        # A stale panel can reuse A after native preparation. B was already
        # queued in the panel when its native attachment was prepared.
        with storage.opened(storage.START) as store:
            old = store.metadata(B)[0]
            old.pop("native")  # older adapter only supplied the catalog
            store.write_meta(old)
        reused = panel("voice_reuse", clip=A, place="start")["structuredContent"]
        prepared = handoff.prepare([A, B])
        for cid in (A, B):
            with handoff.resolve(SESSION, cid, first_read=True) as (store, item):
                item["turn"] = TURN
                store.write_meta(item)
        rows = tool_records()
        rows[1]["timestamp"] = self.rows[1]["timestamp"]
        rows[2]["payload"]["content"][0]["text"] += f" {A}.webm {B}.webm"
        rows[3]["payload"]["output"] = [audio(SAMPLE), audio(SECOND)]
        self.retain(rows)
        self.assertTrue(reused["keep"])
        self.assertTrue(all(c["keep"] and not c["nativePrepared"] for c in prepared))
        for cid in (A, B):
            panel("voice_keep", SESSION, clip=cid, keep=False)
        self.assertEqual(self.run_hook(rows), 2)

    def test_duplicate_save_and_delayed_native_prepare_protect_pending_drafts(self):
        self.save(A, SAMPLE)  # save retry after desktop had already prepared A
        cid = "ac" * 16
        path = self.save(cid, SECOND)
        self.assertFalse(handoff.prepare([cid])[0]["keep"])  # first panel preparation
        ready = handoff.prepare([A, cid], audio_models=[MODEL])
        self.assertEqual(self.run_hook(records([(self.a, SAMPLE), (path, SECOND)])), 0)
        self.assertTrue(all(c["keep"] and c["nativePrepared"] for c in ready))
        self.assertEqual(self.a.read_bytes(), SAMPLE)
        self.assertEqual(path.read_bytes(), SECOND)

    def test_recovery_requires_one_eligible_native_clip(self):
        handoff.prepare([B])  # regular global-panel draft
        panel("voice_reuse", clip=C, place="start")
        handoff.prepare([C], draft_id="cd" * 16)  # explicit transfer to the panel
        selected = "dc" * 16
        self.save(selected, SAMPLE)
        item = panel("voice_reuse", clip=selected, place="start")["structuredContent"]
        self.assertFalse(item["prepared"] or item["nativePrepared"])
        with storage.opened(storage.START) as store:
            before = {m["clip"]: m for m in store.list()}
        for args in [
            {"clips": [A]},
            {"clips": [A], "audioModels": [MODEL]},
            {"clips": [A, B], "native": True},
            {"clips": [B], "native": True},
            {"clips": [C], "native": True},
            {"clips": [selected], "native": True},
            {"clips": ["ef" * 16], "native": True},
        ]:
            self.assertTrue(panel("voice_prepare", **args, recover=True).get("isError"))
        for flag in [False, None, 0, 1, "true"]:
            result = panel("voice_prepare", clips=[A], native=True, recover=flag)
            self.assertTrue(result.get("isError"))
        with storage.opened(storage.START) as store:
            self.assertEqual({m["clip"]: m for m in store.list()}, before)
        with handoff.resolve(SESSION, A, first_read=True) as (store, current):
            current["turn"] = TURN
            store.write_meta(current)
        self.assertTrue(panel("voice_prepare", clips=[A], native=True, recover=True).get("isError"))

    def test_recovery_without_catalog_still_checks_speaker_and_pins(self):
        result = panel("voice_prepare", clips=[A], native=True)["structuredContent"]["clips"][0]
        self.assertFalse(result["keep"])
        with patch.object(speech, "speaker", return_value=ON):
            failed = panel("voice_prepare", clips=[A], native=True, recover=True)
            self.assertTrue(failed.get("isError"))
        with storage.opened(storage.START) as store:
            self.assertFalse(store.metadata(A)[0]["keep"])
        restored = panel("voice_prepare", clips=[A], native=True, recover=True)
        current = restored["structuredContent"]["clips"][0]
        self.assertTrue(current["keep"] and current["nativePrepared"])
        panel("voice_keep", clip=A, place="start", keep=False)
        self.assertEqual(self.run_hook(records([(self.a, SAMPLE)])), 0)
        self.assertEqual(self.a.read_bytes(), SAMPLE)

    def test_native_recovery_during_cleanup_wins_the_race(self):
        original = cleanup._proof

        def recover_now(*args):
            result = original(*args)
            handoff.prepare([A], native=True, recover=True, audio_models=[MODEL])
            return result

        with patch.object(cleanup, "_proof", side_effect=recover_now):
            self.assertEqual(self.run_hook(self.rows), 1)
        self.assertEqual(self.a.read_bytes(), SAMPLE)
        self.assertFalse(self.b.exists())
        self.assertEqual(self.c.read_bytes(), SAMPLE)


if __name__ == "__main__":
    unittest.main()
