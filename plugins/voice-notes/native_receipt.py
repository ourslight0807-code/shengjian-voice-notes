"""Conservative receipts for native localAudio on Codex Desktop 0.177.

The already-open SessionEnd rollout is read once. No transcript search, file
discovery or content logging. A native send has two independent records:
a user response item with the exact audio bytes and an item_completed user
event with the ordered local paths. Only a matching audio-capable model and
a final assistant sample through that user item can make them disposable.
"""

from __future__ import annotations

import re

import storage

_OPEN = re.compile(r'<audio name=\[Audio #([1-9][0-9]*)\] path="([^"\r\n]+)">')
_BAD = (
    "deleted", "is_deleted", "redacted", "is_redacted",
    "interrupted", "is_interrupted", "isError", "is_error",
    "failed", "aborted", "cancelled", "canceled",
)


def failed(*objects):
    """A supplied flag must be unambiguous. JSON zero is not false."""
    return any(
        not isinstance(obj, dict)
        or any(obj.get(k, False) is not False for k in _BAD)
        or obj.get("error") is not None
        or obj.get("success", True) is not True
        for obj in objects
    )


def _identifier(value):
    return isinstance(value, str) and bool(value.strip())


def foreign_owner(session, obj):
    """A receipt must belong to this main session, never to one of its agents."""
    return (
        obj.get("thread_id", session) != session
        or obj.get("session_id", session) != session
        or any(obj.get(k) is not None for k in (
            "agent_id", "agent_type", "agent_transcript_path", "parent_thread_id",
        ))
    )


def _uncertain(session, turn, *objects):
    return (
        not _identifier(session)
        or not _identifier(turn)
        or failed(*objects)
        or any(
            foreign_owner(session, obj)
            or obj.get("turn_id", turn) != turn
            or obj.get("status", "completed") != "completed"
            for obj in objects
        )
    )


def uncertain_response(session, payload, history, meta, source, content):
    """Explicit failures invalidate evidence even inside a block or its provenance."""
    details = meta.get("content_item_metadata", [])
    if (
        not isinstance(content, list)
        or not isinstance(details, list)
        or any(not isinstance(d, dict) for d in details)
    ):
        return True
    identity = source.get("id", {})
    owners = (
        payload, history, meta, source, identity, *content, *details,
        *(d["provenance"] for d in details if d.get("provenance") is not None),
    )
    if _uncertain(session, meta.get("turn_id"), *owners):
        return True
    message = payload.get("id")
    if "id" in payload and not _identifier(message):
        return True
    if "role" in identity and "role" in payload and identity["role"] != payload["role"]:
        return True
    if payload.get("type") in ("function_call_output", "custom_tool_call_output"):
        if any(obj.get("role") in ("user", "assistant", "system", "developer")
               for obj in (identity, payload)):
            return True
        if any("call_id" in obj and obj["call_id"] != payload.get("call_id") for obj in owners):
            return True
    for obj in owners:
        if "message_id" in obj:
            other = obj["message_id"]
            if not _identifier(other) or (message is not None and other != message):
                return True
            message = other
    return False


class NativeReceipt:
    def __init__(self, session, pending):
        self.session = session
        directory = storage.folder(storage.START)
        self.pending = {str(directory / (m["clip"] + ".webm")): m for m in pending}
        self.by_id = {m["clip"]: path for path, m in self.pending.items()}
        self.seen = {}
        self.receipts = {}
        self.revoked = set()
        self.rerouted = set()
        self.models = {}
        self.answer = None

    def _reference(self, path, turn):
        if path not in self.pending:
            return
        self.receipts.pop(path, None)
        # Several user records can describe the same attachment in one turn.
        # A different turn, even a failed one, makes this path ambiguous.
        if not _identifier(turn) or self.seen.setdefault(path, turn) != turn:
            self.seen[path] = None

    def revoke(self, cid, *, turn, active, kind, payload):
        path = self.by_id.get(cid)
        self._reference(path, turn)
        if not path or not active:
            return
        if turn == active and kind == "event_msg" and payload.get("type") == "item_started":
            item_id = (payload.get("item") or {}).get("id")
            if _identifier(item_id):
                self.started.setdefault(path, set()).add(item_id)
            else:
                self.revoked.add(path)
        # Initial item events echo the input paths. After confirmation any
        # new reference is a reuse, even before an answer. A second user
        # response is distinct even if the first confirmation is still due.
        if (
            turn != active
            or self.confirmed_id
            or payload.get("type") in ("function_call", "custom_tool_call")
            or (kind == "response_item" and self.sequence is not None)
        ):
            self.revoked.add(path)

    def start(self, timestamp):
        self.revoked.clear()
        self.started = {}
        self.started_paths = {}
        self.timestamp = timestamp
        self.model = self.settings = None
        self.invalid = not timestamp
        self.paths = ()
        self.confirmed_id = None
        self.sequence = None
        self.user_id = None
        self.answer_sequence = -1
        self.answer = None

    def _current_model(self, turn, payload, settings=None):
        # A delayed context or settings record may contradict a completed
        # turn. Only the active turn can gain evidence from this record.
        target = payload.get("turn_id", turn)
        if not _identifier(target):
            if turn:
                self.invalid = True
            return False
        records = (payload,) if settings is None else (payload, settings)
        model = records[-1].get("model")
        if (
            not _identifier(model)
            or payload.get("model", model) != model
            or _uncertain(self.session, target, *records)
            or self.models.setdefault(target, model) != model
        ):
            self.rerouted.add(target)
            return False
        return target == turn

    def context(self, turn, payload):
        if not self._current_model(turn, payload):
            return
        if payload.get("turn_id") != turn or self.model is not None:
            self.invalid = True
        self.model = payload["model"]

    def event(self, turn, payload):
        tag = payload.get("type")
        if tag in ("model_rerouted", "model_changed", "model_switch", "model_fallback"):
            # A late reroute can target an already completed turn. Without
            # any identifiable turn we cannot tell which model handled audio.
            affected = payload.get("turn_id", turn)
            self.rerouted.add(affected if _identifier(affected) else None)
            return
        if tag == "thread_settings_applied":
            settings = payload.get("thread_settings") or {}
            if self._current_model(turn, payload, settings):
                if payload.get("thread_id") != self.session:
                    self.invalid = True
                self.settings = settings["model"]
            return
        if tag not in ("item_started", "item_completed"):
            return
        item = payload.get("item") or {}
        if item.get("type") != "UserMessage":
            return
        content = item.get("content", [])
        paths = tuple(p.get("path") for p in content if p.get("type") == "local_audio")
        for path in paths:
            self._reference(path, payload.get("turn_id", turn))
        if not turn:
            return
        if item.get("role", "user") != "user":
            self.invalid = True
            return
        if tag == "item_started":
            if _uncertain(self.session, turn, payload, item, *content):
                self.invalid = True
            if paths and self.started_paths.setdefault(item.get("id"), paths) != paths:
                self.invalid = True
            return
        if (
            payload.get("thread_id") != self.session
            or payload.get("turn_id") != turn
            or not _identifier(item.get("id"))
            or self.started_paths.get(item["id"], paths) != paths
            or _uncertain(self.session, turn, payload, item, *content)
        ):
            self.invalid = True
            return
        if self.confirmed_id:
            # A separate text-only follow-up has already revoked just the
            # paths it names. A duplicate or conflicting attachment is unsafe.
            if item["id"] == self.confirmed_id or not content or not all(
                p.get("type") == "text" and isinstance(p.get("text"), str) for p in content
            ):
                self.invalid = True
            return
        if not paths or len(set(paths)) != len(paths) or paths != self.paths:
            self.invalid = True
            return
        self.confirmed_id = item["id"]
        # Only an echo of this exact user item is covered by confirmation.
        # An unfinished second item can already depend on one of its paths.
        for path, ids in self.started.items():
            if ids != {self.confirmed_id}:
                self.revoked.add(path)

    def response(self, turn, row, get_audio):
        payload = row["payload"]
        tag = payload.get("type")
        if tag in ("function_call_output", "custom_tool_call_output"):
            # An explicit second copy as tool output is not a native-only
            # receipt. In particular, don't treat a fallback as direct input.
            output = payload.get("output")
            if isinstance(output, list) and any(
                isinstance(p, dict) and p.get("type") == "input_audio" for p in output
            ):
                self.invalid = True
            return
        if tag != "message":
            return
        role = payload.get("role")
        content = payload.get("content", [])
        if role == "user":
            if not any(p.get("type") == "input_audio" for p in content):
                # A replacement of the very same item can drop the audio
                # content entirely, including when it has been redacted.
                if self.user_id and payload.get("id") == self.user_id:
                    self.invalid = True
                return
            if self.paths or self.confirmed_id:
                self.invalid = True
        elif role != "assistant" or not self.confirmed_id:
            return
        if self.invalid:
            return
        meta = payload.get("internal_chat_message_metadata_passthrough") or {}
        history = row.get("metadata") or {}
        source = history.get("retained_source") or {}
        identity = source.get("id") or {}
        seq = history.get("history_sequence")
        if (
            meta.get("turn_id") != turn
            or history.get("client_authored") is not False
            or type(seq) is not int
            or seq < 0
            or not _identifier(payload.get("id"))
            or identity.get("turn_id") != turn
            or identity.get("message_id") != payload["id"]
            or identity.get("role") != role
            or not _identifier(source.get("revision"))
            or type(source.get("complete")) is not bool
            or uncertain_response(self.session, payload, history, meta, source, content)
        ):
            self.invalid = True
            return
        if role == "assistant":
            if payload["id"] == self.user_id or seq <= self.answer_sequence:
                self.invalid = True
                return
            self.answer_sequence = seq
            # A truncated assistant summary can occur for long answers.
            # Require exact answer text in the rollout and completion event.
            through = history.get("sampled_through_sequence")
            if (
                payload.get("phase") in (None, "final_answer")
                and type(through) is int
                and self.sequence <= through < seq
            ):
                self.answer = "".join(
                    p.get("text", "") for p in content if p.get("type") == "output_text"
                ).strip()
            else:
                self.answer = None
            return

        # A separate short source summary often has complete=false even if
        # Codex retained and replayed every user byte. Never use the summary
        # itself as proof. Validate full block, wrapper, provenance and event.
        kinds = meta.get("content_item_kinds", [])
        details = meta.get("content_item_metadata", [])
        if (
            len(kinds) != len(content)
            or len(details) != len(content)
            or not self.model
            or self.model != self.settings
        ):
            self.invalid = True
            return
        paths = []
        for i, part in enumerate(content):
            if part.get("type") != "input_audio":
                continue
            if (
                not 0 < i < len(content) - 1
                or kinds[i - 1 : i + 2] != ["user.text", "user.audio", "user.text"]
                or any(
                    (x.get("provenance") or {}).get("type") != "user"
                    for x in details[i - 1 : i + 2]
                )
                or content[i - 1].get("type") != "input_text"
                or content[i + 1] != {"type": "input_text", "text": "</audio>"}
            ):
                self.invalid = True
                return
            match = _OPEN.fullmatch(content[i - 1].get("text", ""))
            if not match or int(match[1]) != len(paths) + 1:
                self.invalid = True
                return
            path = match[2]
            paths.append(path)
            m = self.pending.get(path)
            if m and (
                self.model not in m["audio_models"]
                or self.timestamp <= max(m["when"], m["prepared_at"], m.get("reused_at", 0))
                or list(get_audio([part])) != [m["sha"]]
                or not m.get("source")
            ):
                self.invalid = True
                return
        self.paths, self.sequence, self.user_id = tuple(paths), seq, payload["id"]

    def complete(self, turn, message):
        if not self.invalid and self.confirmed_id and self.answer and self.answer == message.strip():
            for path in self.paths:
                if self.seen.get(path) == turn and path not in self.revoked:
                    self.receipts[path] = (turn, self.timestamp)

    def proof(self, excluded):
        result = {}
        if None in self.rerouted:
            return result
        for path, (turn, started) in self.receipts.items():
            if turn not in excluded and turn not in self.rerouted:
                cid = self.pending[path]["clip"]
                result[("", cid)] = (started, {cid})
        return result
