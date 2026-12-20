"""SessionEnd only. Remove a source copy if a completed turn retained the audio.

The rollout format is not a public contract. Unknown or incomplete evidence
leaves the source available in the panel. Never write to a Codex transcript.
"""

from __future__ import annotations

import base64
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

# Hook runs with python3 -I -B. Import only from the installed bundle.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import storage
from native_receipt import NativeReceipt, failed, foreign_owner, uncertain_response

PREFIX = "data:audio/webm;base64,"
# Only a whole filename or path component can establish a fresh attachment.
ATTACHMENT = re.compile(
    r"""(?:^|[\s/\\=:"'(<\[“‘：])([a-f0-9]{32})\.webm"""
    r"""(?=$|[\s)"'\]>,;?!。，；？！’”]|\.(?=\s|$))"""
)
# Revocation can use a bare ID surrounded by Chinese text. Never use this
# broader match to authorize deletion of a reattached file.
REFERENCE = re.compile(r"(?<![a-f0-9])[a-f0-9]{32}(?![a-f0-9])")
MAX_LINE = 32 * 1024 * 1024
BUDGET = 2.25  # leave time for process startup and shutdown in a 3s hook
ROLLOUT_TYPES = {"event_msg", "response_item", "turn_context", "world_state", "compacted"}
FAILURE_STATUS = {"error", "failed", "aborted", "interrupted", "cancelled", "canceled", "timeout"}
TOOL_OUTPUTS = ("function_call_output", "custom_tool_call_output")
FAILURES = {
    "error",
    "turn_aborted",
    "turn_interrupted",
    "task_failed",
    "task_aborted",
    "task_interrupted",
    "turn_failed",
    "task_cancelled",
    "task_canceled",
    "turn_cancelled",
    "turn_canceled",
    "interrupt",
    "task_timed_out",
    "turn_timed_out",
}
UNDO = (
    "rollback",
    "rolled_back",
    "revert",
    "delet",
    "redact",
    "truncat",
    "message_removed",
    "history_replaced",
    "history_cleared",
    "compact",
)


def _object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("ambiguous JSON")
    return value


def _bad_number(_):
    raise ValueError("non-JSON number")


def _read_log(stream, deadline):
    while time.monotonic() < deadline:
        line = stream.readline(MAX_LINE + 1)
        if not line:
            return
        if len(line) > MAX_LINE or not line.endswith(b"\n"):
            raise ValueError("incomplete rollout")
        row = json.loads(line, object_pairs_hook=_object, parse_constant=_bad_number)
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("type"), str)
            or not isinstance(row.get("payload"), dict)
        ):
            raise ValueError("unknown rollout record")
        yield row
    raise TimeoutError


def _audio(output):
    if not isinstance(output, list):
        return
    for part in output:
        if not isinstance(part, dict) or part.get("type") != "input_audio":
            continue
        url = part.get("audio_url")
        if (
            isinstance(url, str)
            and url.startswith(PREFIX)
            and len(url) <= len(PREFIX) + storage.MAX_BYTES * 4 // 3
        ):
            data = base64.b64decode(url[len(PREFIX) :], validate=True)
            if data:
                yield storage.digest(data)


def _references(kind, payload):
    """A partial user record can revoke delivery even without a new turn start."""
    tag = payload.get("type")
    if kind == "response_item" and tag == "message" and payload.get("role") == "user":
        parts = payload.get("content", [])
    elif kind == "event_msg" and tag == "user_message":
        parts = [dict(text=payload.get("message"))]
    elif kind == "event_msg" and tag in ("item_started", "item_completed"):
        item = payload.get("item") or {}
        if item.get("type") != "UserMessage":
            return
        parts = item.get("content", [])
    else:
        return
    for part in parts:
        # A retry may still be a resource_link or a local audio attachment.
        for field in ("text", "path", "uri", "name"):
            text = part.get(field)
            if isinstance(text, str):
                for match in REFERENCE.finditer(text):
                    yield match[0]


def _user_text(content, meta):
    # Codex also emits synthetic role=user messages, e.g. environment context.
    # They cannot stand in for a user message removed from history.
    kinds = meta.get("content_item_kinds")
    details = meta.get("content_item_metadata")
    for items in (kinds, details):
        if items is not None and (not isinstance(items, list) or len(items) != len(content)):
            return
    for i, part in enumerate(content):
        text = part.get("text")
        if part.get("type") != "input_text" or not isinstance(text, str) or not text.strip():
            continue
        if kinds is not None and kinds[i] != "user.text":
            continue
        if details is not None and (details[i].get("provenance") or {}).get("type") != "user":
            continue
        yield text


def _started_ms(row):
    """An absent timestamp cannot prove a turn started after reattachment."""
    raw = row.get("timestamp")
    if not isinstance(raw, str) or not raw.endswith("Z") or "T" not in raw:
        return 0
    try:
        stamp = datetime.fromisoformat(raw[:-1] + "+00:00")
        return int(stamp.timestamp()) * 1000 + stamp.microsecond // 1000
    except (ValueError, OSError, OverflowError):
        return 0


def _uncertain_record(row, session, turn):
    """A successful payload cannot override a conflicting rollout envelope."""
    owners = (row, row.get("metadata", {}))
    return failed(*owners) or any(
        foreign_owner(session, owner)
        or owner.get("turn_id", turn) != turn
        or owner.get("status", "completed") != "completed"
        for owner in owners
    )


def _uncertain_session(info, session):
    origins = str((info.get("source"), info.get("thread_source"), info.get("threadSource")))
    origins = origins.lower().replace("_", "").replace("-", "")
    return (
        failed(info)
        or foreign_owner(session, info)
        or info.get("agent_role") not in (None, "main", "root")
        or info.get("agent_path") not in (None, "/root")
        or any(tag in origins for tag in ("subagent", "threadspawn", "mcpextensionhost"))
        or info.get("status", "completed") != "completed"
    )


def _normalized(tag):
    return re.sub(r"([a-z])([A-Z])", r"\1_\2", tag).lower()


def _failed_message(item):
    if not isinstance(item, dict) or item.get("type") not in ("UserMessage", "AgentMessage"):
        return False
    parts = [part for part in item.get("content", []) if isinstance(part, dict)]
    return failed(item, *parts) or any(
        owner.get("status") in FAILURE_STATUS for owner in (item, *parts)
    )


def _listen_request(payload):
    """Recover direct invocation IDs. Code text can veto, never prove, a receipt."""
    if payload["type"] == "function_call" and payload.get("name") in (
        "voice_listen", "mcp__voicenotes__voice_listen"
    ):
        if payload.get("namespace") not in (None, "mcp__voicenotes"):
            return None
        args = payload["arguments"]
        if isinstance(args, str):
            args = json.loads(args, object_pairs_hook=_object, parse_constant=_bad_number)
        return {storage.clip_id(args["clip"])}
    if payload["type"] == "custom_tool_call":
        text = payload.get("input", "")
        if isinstance(text, str) and "voice_listen" in text:
            return set(REFERENCE.findall(text))
    return None


def _proof(stream, session, wanted, deadline, pending=(), claims=None):
    """Match each proven (turn, hash) to its start and explicit user references."""

    rows = _read_log(stream, deadline)
    first = next(rows, None)
    if not first or first["type"] != "session_meta":
        return {}
    info = first["payload"]
    if (
        info.get("id") != session
        or _uncertain_record(first, session, None)
        or any(_uncertain_session(obj, session) for obj in (first, info, first.get("metadata", {})))
    ):
        return {}

    active, prompt_seq = None, None
    claims = claims or {}
    native = NativeReceipt(session, pending) if pending else None
    seen, excluded, proven = {}, set(), set()
    # A tool output proves which bytes arrived, but does not distinguish
    # identical files read in one turn. Even a pinned copy may own that output.
    sources = Counter(key for keys in claims.values() for key in keys)
    revoked = {key for key, count in sources.items() if count > 1}
    # A tool read by ID is ambiguous if both scopes claim the same ID.
    revoked.update(key for keys in claims.values() if len(keys) > 1 for key in keys)
    copies = Counter(sha for keys in claims.values() for _, sha in keys)
    mentions = {}
    heard, answered = {}, set()
    calls, latest, last_sequence, positions = {}, {}, {}, {}
    # Keep call identities across turns. A stale or unrelated output with
    # a known ID must not fall back to anonymous legacy evidence.
    declared, returned = {}, {}
    answer = None
    for row in rows:
        kind, payload = row["type"], row["payload"]
        tag = payload.get("type", "")
        if kind not in ROLLOUT_TYPES:
            return {}
        if not isinstance(tag, str) or len(tag) > 128:
            return {}
        if kind in ("event_msg", "response_item") and (not tag or tag.strip() != tag):
            return {}
        # A new prefix or version suffix must not hide a known failure.
        normalized = _normalized(tag)
        failure = (
            normalized in FAILURES or not FAILURE_STATUS.isdisjoint(normalized.split("_"))
            or re.search(r"(?:^|_)(?:timed_out|interrupt)(?:_|$)", normalized)
        )
        if failure and kind != "event_msg":
            return {}
        # A rollback can remove several earlier turns. Never guess its range.
        item = payload.get("item") if kind == "event_msg" else None
        item_tag = _normalized(item.get("type", "")) if isinstance(item, dict) else ""
        if any(word in kind or word in normalized or word in item_tag for word in UNDO):
            proven.clear()
            if native:
                native.receipts.clear()
            active = None
            continue
        meta = payload.get("internal_chat_message_metadata_passthrough") or {}
        history = row.get("metadata", {})
        retained = history.get("retained_source", {})
        # Late negative evidence can name its turn only in the envelope or
        # retained identity. Never fill missing fields in positive evidence.
        owners = (payload, meta, row, history, retained, retained.get("id", {}))
        turns = [obj["turn_id"] for obj in owners if "turn_id" in obj]
        if any(not isinstance(t, str) or not t.strip() for t in turns):
            return {}
        turn = turns[0] if turns else active
        call_id = payload.get("call_id")
        if not turns and kind == "response_item" and tag in TOOL_OUTPUTS and call_id in returned:
            # A duplicate result can lose every turn field and keep just
            # the call ID. It still contradicts its earlier receipt.
            turn = returned[call_id][0]
        if any(t != turn for t in turns):
            excluded.update(turns)
        # Failure flags belong to the named turn even when a user reference
        # in this same event is routed away from the current turn below.
        if kind in ("event_msg", "turn_context") and (
            failure
            or failed(payload)
            or _failed_message(item)
            or _uncertain_record(row, session, turn)
            or payload.get("status") in FAILURE_STATUS
            or (kind == "turn_context" and payload.get("status", "completed") != "completed")
        ):
            if not turn:
                return {}
            excluded.add(turn)
        if kind == "response_item" and turn in seen and turn != active:
            # A result appended after its own task_complete was not covered by
            # that completion. Never attribute its failure to the next task.
            if (
                tag in TOOL_OUTPUTS
                or (tag == "message" and payload.get("role") == "assistant")
                or _uncertain_record(row, session, turn)
                or (tag == "message" and uncertain_response(
                    session, payload, history, meta, retained, payload.get("content", [])
                ))
            ):
                excluded.add(turn)
        request = _listen_request(payload) if kind == "response_item" else None
        if kind == "response_item" and tag in ("function_call", "custom_tool_call"):
            if isinstance(call_id, str):
                declared[call_id] = turn if request is not None and call_id not in declared else None
        if active or proven or native:
            # A partial retry can arrive before the original task_complete.
            # Revoke only the named recording, including its pending receipt.
            foreign = False
            references = request if request is not None else _references(kind, payload)
            for cid in references:
                foreign = turn != active
                for key in claims.get(cid, ()):
                    proven.discard(key)
                    # A later read can replace the only persisted turn ID.
                    # Remember every competing filename in the original turn.
                    if key[0] != turn and key[1] in wanted.get(turn, ()):
                        revoked.add((turn, key[1]))
                    if key[0] == active and (foreign or (request is None and key[1] in heard)):
                        revoked.add(key)
                if native:
                    native.revoke(cid, turn=turn, active=active, kind=kind, payload=payload)
            if foreign:
                # Remember a failed native use without attributing it to
                # the active turn, even when no start event was retained.
                if native and kind == "event_msg" and tag in ("item_started", "item_completed"):
                    native.event(None, payload)
                continue
        if kind == "event_msg":
            if tag in ("task_started", "task_complete") and (
                not payload.get("turn_id") or foreign_owner(session, payload)
            ):
                return {}
            if tag == "task_started":
                active = payload.get("turn_id")
                # The verified start record has no status field. A failed
                # or unfamiliar start cannot be rescued by a later answer.
                if active in seen or "status" in payload:
                    excluded.add(active)
                seen[active] = _started_ms(row)
                if native:
                    native.start(seen[active])
                if active in wanted:
                    mentions[active] = set()
                prompt_seq, heard, answered, answer = None, {}, set(), None
                calls.clear()
                latest.clear()
                last_sequence.clear()
                positions.clear()
            elif tag == "task_complete":
                message = payload.get("last_agent_message")
                if (
                    not active
                    or payload.get("turn_id") != active
                    or payload.get("status", "completed") != "completed"
                    or not isinstance(message, str)
                    or not message.strip()
                ):
                    excluded.update((turn, active))
                else:
                    if answer == message.strip():
                        proven.update((active, sha) for sha in answered)
                    if native:
                        native.complete(active, message)
                active = None
            elif native:
                if turn != active:
                    native.event(None, dict(payload, turn_id=turn))
                else:
                    native.event(active, payload)
            continue
        if kind == "turn_context":
            if native:
                if turn != active:
                    native.context(None, dict(payload, turn_id=turn))
                else:
                    native.context(active, payload)
            continue
        if kind != "response_item" or not active or (turn != active and turn in seen):
            continue
        if _uncertain_record(row, session, active):
            excluded.add(active)
        if tag == "message" and payload.get("role") == "user":
            # A native attachment can disprove a tool-only turn even if
            # its metadata is too incomplete to prove native delivery.
            content = payload.get("content", [])
            if (
                (active in wanted and any(p.get("type") == "input_audio" for p in content))
                or failed(*owners, *content)
                or any(obj.get("status") in FAILURE_STATUS for obj in (*owners, *content))
            ):
                excluded.add(active)
        if native:
            native.response(active, row, _audio)
        if active not in wanted or active in excluded:
            continue
        content = payload.get("content" if tag == "message" else "output", [])
        if tag == "message" and payload.get("role") == "assistant":
            answer = None
            answered.clear()
        output = set()
        if request is not None:
            if (
                not isinstance(call_id, str) or not call_id.strip() or call_id in calls
                or turn != active or any(obj.get("call_id", call_id) != call_id for obj in owners)
                or uncertain_response(
                    session, payload, history, {"turn_id": active, **meta}, retained, []
                )
            ):
                excluded.add(active)
                continue
            expected = set()
            for cid in request:
                for owner, sha in claims.get(cid, ()):
                    if owner != active:
                        revoked.add((active, sha))
                    else:
                        expected.add(sha)
            # A retry that never returns audio cannot inherit the old answer.
            for sha in expected:
                latest[sha] = call_id
                answered.discard(sha)
                heard.pop(sha, None)
            # An explicit ID missing from today's inventory may have held
            # the same bytes. A wrapper output cannot tell which input it used.
            unknown = any(not claims.get(cid) for cid in request)
            calls[call_id] = (tag + "_output", expected, unknown)
            continue
        if prompt_seq is not None and tag in TOOL_OUTPUTS:
            # A failed, partial or unsampled retry supersedes earlier evidence
            # for these same bytes. Rebuild it only from this output onward.
            output = {sha for sha in _audio(content) if sha in wanted[active]}
            kind_expected, expected, unknown = calls.get(call_id, (None, set(), False))
            previous = returned[call_id][1] if call_id in returned else set()
            seq = history.get("history_sequence")
            for sha in output | expected | previous:
                answered.discard(sha)
                heard.pop(sha, None)
                # Even a failed output can supersede an older legacy result.
                if type(seq) is int:
                    if seq < last_sequence.get(sha, seq):
                        output.discard(sha)
                    else:
                        last_sequence[sha] = seq
            if "call_id" in payload:
                if (
                    not isinstance(call_id, str) or not call_id.strip()
                    or declared.get(call_id, active) != active or call_id in returned
                ):
                    continue
                returned[call_id] = (active, output.copy())
            if any(obj.get("call_id", call_id) != call_id for obj in owners):
                continue
            # A delayed result from the first call cannot satisfy a newer
            # retry, even if it carries exactly the bytes that were requested.
            output = {sha for sha in output if latest.get(sha, call_id) == call_id}
            if calls and kind_expected != tag:
                continue
            if kind_expected == "function_call_output":
                output.intersection_update(expected)
            else:
                if unknown or any(cid not in claims for cid in mentions[active]):
                    continue
                if expected:
                    output.intersection_update(expected)
                # An old result without a call ID is no stronger than a
                # wrapper. Require evidence for the exact copy in both cases.
                named = {
                    sha for cid in mentions[active] for owner, sha in claims.get(cid, ())
                    if owner == active
                }
                output = {sha for sha in output if copies[sha] <= 1 or sha in named}
        if (
            meta.get("turn_id") != active
            or meta.get("thread_id", session) != session
            or payload.get("thread_id", session) != session
        ):
            continue
        uncertain = uncertain_response(session, payload, history, meta, retained, content)
        if (
            history.get("client_authored", False) is not False
            or retained.get("complete", True) is not True
            or uncertain
        ):
            # A failed repeat of the user message overrides earlier evidence.
            if uncertain and tag == "message" and payload.get("role") == "user":
                excluded.add(active)
            continue
        if tag == "message" and payload.get("role") == "user":
            seq = history.get("history_sequence", -1)
            if type(seq) is not int or ("history_sequence" in history and seq < 0):
                continue
            for text in _user_text(content, meta):
                prompt_seq = seq if prompt_seq is None else max(prompt_seq, seq)
                mentions[active].update(ATTACHMENT.findall(text))
        elif output:
            seq = history.get("history_sequence")
            if type(seq) is int and seq > prompt_seq:
                # One history slot may hold a batch, but cannot prove two
                # different sets of results in separate records.
                prior = positions.setdefault(seq, output)
                if prior != output:
                    revoked.update((active, sha) for sha in prior | output)
                    continue
                heard.update(dict.fromkeys(output, seq))
        elif (
            heard
            and tag == "message"
            and payload.get("role") == "assistant"
            and payload.get("phase") in (None, "final_answer")
        ):
            # Require a final answer sampled through the actual tool output.
            through = history.get("sampled_through_sequence")
            if type(through) is not int:
                continue
            if "history_sequence" in history:
                current = history["history_sequence"]
                if type(current) is not int or current <= through:
                    continue
            answer = "".join(
                p.get("text", "") for p in content if p.get("type") == "output_text"
            ).strip()
            for sha, seq in heard.items():
                if through >= seq:
                    answered.add(sha)
    result = {
        (turn, sha): (seen[turn], mentions[turn])
        for turn, sha in proven - revoked
        if turn not in excluded
    }
    if native:
        result.update(native.proof(excluded))
    return result


def _stamp(info):
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or not info.st_size
    ):
        raise ValueError("no stable regular file")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _locked_scopes(session, deadline):
    """Lock the root once for both scopes, even if only one exists."""
    for source, sibling in ((session, storage.START), (storage.START, session)):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        with storage.opened(source, timeout=min(0.2, remaining)) as store:
            if store is None:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError
            with store.sibling(sibling) as other:
                yield {source: store, sibling: other}
                return
    yield {}


def _directory_stamps(stores):
    """Detect a sync client replacing a directory or restoring a missing sibling."""
    stamps = {None: storage._stamp(storage.ROOT.lstat())}
    for source, store in stores.items():
        try:
            info = storage.folder(source).lstat()
        except FileNotFoundError:
            if store is None:
                continue
            raise
        if store is None or not os.path.samestat(info, os.fstat(store.fd)):
            raise ValueError("recording directory changed")
        stamps[source] = storage._stamp(info)
    return stamps


def _inventory(session, stores, deadline):
    """Read both locked scopes, including negative evidence from protected sources."""
    groups, claims, uncertain_sizes, indices = {}, {}, set(), {}
    owner = storage.digest(session.encode())
    for source in (session, storage.START):
        store = stores.get(source)
        if not store:
            continue
        for m in store.list():
            if time.monotonic() >= deadline:
                raise TimeoutError
            # An in-place pin or change of turn need not touch the directory.
            # Keep the stamp from the validated read, not a later stat.
            index = "." + m["clip"] + ".json"
            indices.setdefault(m["sha"], {})[source, index] = store._indices[index]
            # Even an unread, reselected or differently bound copy may
            # have been named in a tool turn. It can only veto eligibility.
            if source is not storage.START or m.get("landing") in ("", owner):
                claims.setdefault(m["clip"], []).append((m["turn"], m["sha"]))
            if m["turn"]:
                if source is storage.START and m.get("landing") != owner:
                    continue
            elif not (
                source is storage.START and m.get("landing") == "" and m.get("audio_models")
            ):
                continue
            if not m["keep"]:
                groups.setdefault(source, []).append(m)
        # Broken records cannot support deletion. They can still make a
        # tool receipt ambiguous, even when only a file size survives.
        for cid, landing, turn, sha in store.unavailable_claims:
            if source is not storage.START or landing == owner:
                claims.setdefault(cid, []).append((turn, sha))
        uncertain_sizes.update(store.unavailable_sizes)
    return groups, claims, uncertain_sizes, indices


def _run(event, deadline):
    if (
        not isinstance(event, dict)
        or event.get("hook_event_name") != "SessionEnd"
        or event.get("reason", "other") != "other"
        or _uncertain_session(event, event.get("session_id"))
    ):
        return 0
    session = storage.identifier(event.get("session_id"))
    raw = event.get("transcript_path")
    if not isinstance(raw, str) or not os.path.isabs(raw) or not raw.endswith(".jsonl"):
        return 0
    # Only inspect this hook's own log if the thread has receipts to check
    # or a native, as-yet unbound attachment was explicitly prepared.
    with _locked_scopes(session, deadline) as stores:
        groups, claims, uncertain_sizes, original = _inventory(session, stores, deadline)
    copies = [m for items in groups.values() for m in items]
    if not copies or time.monotonic() >= deadline:
        return 0
    wanted, pending = {}, []
    for m in copies:
        if m["turn"]:
            if m["size"] in uncertain_sizes:
                continue
            wanted.setdefault(storage.identifier(m["turn"]), set()).add(m["sha"])
        else:
            pending.append(m)
    if not wanted and not pending:
        return 0
    path = Path(raw)
    if path.resolve(strict=True) != path:
        return 0
    count = 0
    with os.fdopen(os.open(path, storage.READ_FLAGS), "rb") as stream:
        snapshot = _stamp(os.fstat(stream.fileno()))
        proven = _proof(stream, session, wanted, deadline, pending, claims)
        if not proven or stream.tell() != snapshot[2] or time.monotonic() >= deadline:
            return 0

        def unchanged():
            # The host can append while Store.delete rereads and hashes the
            # audio. Check both the open log and its name again at unlink.
            try:
                return (
                    _stamp(os.fstat(stream.fileno())) == snapshot
                    and _stamp(os.stat(path, follow_symlinks=False)) == snapshot
                    and _directory_stamps(stores) == directories
                    and all(
                        storage._stamp(stores[scope]._stat(name)) == stamp
                        for (scope, name), stamp in watched.items()
                    )
                    and time.monotonic() < deadline
                )
            except (OSError, ValueError):
                return False

        # The log scan runs unlocked so a pin or a new claim can win.
        # Hold the root lock from the final inventory through every unlink.
        with _locked_scopes(session, deadline) as stores:
            directories = _directory_stamps(stores)
            _, current, damaged, indices = _inventory(session, stores, deadline)
            if wanted:
                # The first scan precedes the rollout snapshot. A newly claimed
                # sibling may own the only output even if our own row is unchanged.
                # Never grant a new receipt based on this second inventory.
                changed = {
                    sha for cid, keys in current.items() if keys != claims.get(cid) for _, sha in keys
                }
                for m in copies:
                    if m["turn"] and (m["sha"] in changed or m["size"] in damaged):
                        proven.pop((m["turn"], m["sha"]), None)

            for source, records in groups.items():
                store = stores.get(source)
                if not store:
                    continue
                for m in records:
                    key = (m["turn"], m["sha"]) if m["turn"] else ("", m["clip"])
                    if key not in proven:
                        continue
                    # A delayed read by a superseded turn cannot consume a new draft.
                    started, ids = proven[key]
                    guard = max(m.get("reused_at", 0), m.get("prepared_at", 0))
                    if guard and (started <= guard or m["clip"] not in ids):
                        continue
                    if not guard and started and started < m["when"]:
                        continue
                    location = (source, "." + m["clip"] + ".json")
                    peers = indices.get(m["sha"], {})
                    if peers.get(location) != original[m["sha"]][location]:
                        continue
                    # A tool output identifies bytes, while a native receipt
                    # identifies the specific path even among identical copies.
                    watched = peers if m["turn"] else {}
                    if not unchanged():
                        return count
                    try:
                        if store.delete(m["clip"], expected=m, before_unlink=unchanged):
                            count += 1
                            peers.pop(location)
                            directories[source] = storage._stamp(os.fstat(store.fd))
                    except (OSError, storage.VoiceError, ValueError):
                        continue
    return count


def cleanup(event):
    try:
        return _run(event, time.monotonic() + BUDGET)
    except Exception:
        # Hooks must not echo user data, exception messages, or transcript paths.
        return 0


if __name__ == "__main__":
    try:
        data = sys.stdin.buffer.read(131073)
        if len(data) <= 131072:
            cleanup(json.loads(data, object_pairs_hook=_object, parse_constant=_bad_number))
    except Exception:
        pass
