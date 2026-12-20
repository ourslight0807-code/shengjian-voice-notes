"""Handoff from a global desktop view to a new or existing Codex thread.

The extension host uses a disposable thread that may span many windows.
It is never made the owner of a voice prompt. A fresh random 128-bit
filename is a one-use bearer reference, activated by the panel immediately
before placing a draft. On the first model read it becomes private to the
destination thread. All state transitions use the existing filesystem lock.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import sys
import time

if __name__ == "__main__":
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent))

from storage import (
    MAX_DATE_MS,
    START,
    VoiceError,
    _journal_store,
    _stamp,
    audio_models as validate_models,
    clip_id,
    digest,
    identifier,
    index_version,
    native_prepared,
    opened,
    profile_hash,
)

MISSING = "这段录音不可用，可能已在其他对话使用、移走或清理。"
CONFLICT = "这段录音已留给另一份草稿。请移出本次队列，刷新本机录音后选择创建副本。"

# The locked start directory has at most one outstanding preparation. Its
# undo record is durable before the first change. Removing it commits the
# entire batch. Recovery can itself be interrupted and is safe to repeat.
_JOURNAL = ".prepare-v1"
_LIMIT = 500 * (4096 + 80) + 128
_FAILED = "上次准备录音未完成，无法安全恢复。请暂停同步，保留录音、索引和恢复日志。"
_PREPARE_FIELDS = {"v", "keep", "selected", "draft_hash", "native", "audio_models", "landing", "prepared_at"}


def _encoded(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


def _confirm_commit(store):
    # After unlink the commit is visible, even if its durability is uncertain.
    # A retry from the owning panel can verify and sync without changing any row.
    try:
        os.fsync(store.fd)
    except OSError:
        raise VoiceError("草稿准备状态无法确认。请检查磁盘并从原草稿重试。") from None
    # A sync client can restore an old row or the undo record during fsync.
    store.recheck_references()
    _check_rows(store, {_JOURNAL: None})


def _check_rows(store, stamps):
    # An older client may have removed both members of a pair. They must
    # still be absent, just as restored and untouched rows must still match.
    for name, expected in stamps.items():
        try:
            current = _stamp(store._stat(name))
        except FileNotFoundError:
            current = None
        if current != expected:
            raise VoiceError(_FAILED)


def _remove_journal(store, expected, *, committing=False, stamps=None, pins=False):
    current, info = store._read(_JOURNAL, _LIMIT)
    if current != expected:
        raise VoiceError(_FAILED)
    if committing:
        if store._indices.get(_JOURNAL) != _stamp(info):
            raise VoiceError(_FAILED)
        store.recheck_references()
    else:
        # Ordinary rollback must work even if an audio file was moved.
        if pins:
            store.recheck_audio()
        _check_rows(store, stamps)
    if _stamp(info) != _stamp(store._stat(_JOURNAL)):
        raise VoiceError(_FAILED)
    os.unlink(_JOURNAL, dir_fd=store.fd)


def _same_fields(left, right):
    # JSON booleans and numbers can compare equal in Python. This comparison
    # ignores key order but preserves types, including in extension fields.
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
        right, sort_keys=True, allow_nan=False
    )


def _recording(row):
    return {key: value for key, value in row.items() if key not in _PREPARE_FIELDS}


def _pins_on_prepare(row, native):
    return (native and row.get("selected", False)) or (
        row.get("landing") == "" and native_prepared(row) != native
    )


def _plan_rollback(store, data, *, live, repair):
    rows = json.loads(data)
    if not isinstance(rows, list) or not 1 <= len(rows) <= 500 or _encoded(rows) != data:
        raise VoiceError(_FAILED)
    restore, stamps, pins = [], {}, 0
    unpinned = False
    for original, changed in rows:
        cid = clip_id(original["clip"])
        name = "." + cid + ".json"
        store._validate_metadata(cid, original)
        if (name in stamps or original.get("landing") or len(_encoded(original)) > 4096
                or not re.fullmatch("[0-9a-f]{64}", changed)):
            raise VoiceError(_FAILED)
        legacy = original["v"] in (1, 2)
        try:
            current, side = store.metadata(cid)
        except FileNotFoundError:
            if not legacy or repair:
                raise VoiceError(_FAILED) from None
            stamps[name] = stamps[cid + ".webm"] = None
            continue
        stamps[name] = _stamp(side)
        if _same_fields(current, original):
            continue
        if _same_fields(current, {**original, "keep": current["keep"]}):
            # Preserve older windows' explicit keep toggles on untouched
            # legacy rows. Newer rows require live evidence or local repair.
            if legacy and not repair and not current["keep"]:
                unpinned = True
                continue
            if not current["keep"] or not (legacy or live or repair):
                raise VoiceError(_FAILED)
            pins += 1
            continue
        if (current.get("landing") != "" or current["prepared_at"] <= original.get("prepared_at", 0)
                or not _same_fields(_recording(current), _recording(original))
                or "draft_hash" in original and current.get("draft_hash") != original["draft_hash"]):
            raise VoiceError(_FAILED)
        # First match the exact planned result, including pins added by
        # preparation itself. Only an additional false -> true is mergeable.
        added = digest(_encoded(current)) != changed
        native = native_prepared(current)
        planned_keep = current["keep"] and not added
        if planned_keep != (original["keep"] or _pins_on_prepare(original, native)):
            # Only an explicit single-clip native recovery may add another
            # pin. Never clear a pin on the basis of an impossible undo row.
            if not (planned_keep and native and native_prepared(original) and len(rows) == 1):
                raise VoiceError(_FAILED)
        if added:
            if (not (live or repair) or original["keep"] or not current["keep"]
                    or digest(_encoded({**current, "keep": False})) != changed):
                raise VoiceError(_FAILED)
            original = {**original, "keep": True}
            pins += 1
        restore.append((name, original, added))
    if pins:
        # Never adopt another audio file or infer a pin from a missing pair.
        if unpinned:
            raise VoiceError(_FAILED)
        store.recheck_audio()
        for original, _ in rows:
            store.audio(original)
        store.recheck_audio()
    return restore, stamps, pins


def recover_batch(store, *, active=None, repair=None):
    """Only the active writer or the local checker may reconcile new pins.

    The checker uses False for inspection, True for an explicit repair.
    Ordinary opens never reconcile an externally edited prepared row.
    """
    try:
        raw, info = store._read(_JOURNAL, _LIMIT)
    except FileNotFoundError:
        return 0
    if active is not None and (raw != active or store._indices.get(_JOURNAL) != _stamp(info)):
        raise VoiceError(_FAILED)
    checksum, _, data = raw.partition(b"\n")
    if digest(data).encode() != checksum:
        raise VoiceError(_FAILED)
    try:
        restore, stamps, pins = _plan_rollback(
            store, data, live=active is not None, repair=repair is not None
        )
    except (ValueError, TypeError, KeyError, RecursionError, FileNotFoundError):
        raise VoiceError(_FAILED) from None
    stamps[_JOURNAL] = _stamp(info)
    _check_rows(store, stamps)
    if repair is not None and (not pins or not repair):
        return pins
    for name, original, added in restore:
        if added:
            # Only this validated pin may supersede the live writer's stamp.
            # _write still compares that exact version before replacement.
            store._indices[name] = stamps[name]
        store.write_meta(original, preserve_version=True)
        stamps[name] = store._indices[name]
    _remove_journal(store, raw, stamps=stamps, pins=pins)
    stamps[_JOURNAL] = None
    try:
        os.fsync(store.fd)
        if pins:
            store.recheck_audio()
        _check_rows(store, stamps)
    except (OSError, VoiceError):
        # A pending index may have reappeared during the last sync. Re-arm
        # the same undo record without replacing a concurrent writer's file.
        with contextlib.suppress(OSError, VoiceError):
            store._write(_JOURNAL, raw)
        raise
    return pins


def _commit(store, changes):
    if not changes:
        return _confirm_commit(store)
    for before, row in changes:
        row["v"] = index_version(row)
        if max(len(_encoded(before)), len(_encoded(row))) > 4096:
            raise VoiceError("录音索引过大，无法安全准备和恢复草稿。")
    data = _encoded([[before, digest(_encoded(after))] for before, after in changes])
    journal = digest(data).encode() + b"\n" + data
    if len(journal) > _LIMIT:
        raise VoiceError("录音索引过大，无法准备草稿。")
    store._write(_JOURNAL, journal)
    try:
        for _, row in changes:
            store.write_meta(row)
        _remove_journal(store, journal, committing=True)
    except Exception:
        recover_batch(store, active=journal)
        raise
    # The journal is already gone. A failed recheck must not roll back a
    # different writer's state or claim that every file is ready.
    _confirm_commit(store)


def owner(thread):
    return digest(identifier(thread).encode())


def visible(m, thread):
    """Missing and empty ownership are distinct from any valid thread hash."""
    if thread is START:
        return not m.get("landing")
    return m.get("landing") == owner(thread)


@contextlib.contextmanager
def _scopes(thread):
    """Inspect both possible locations under one root lock, without creating either."""
    with opened(START) as staging:
        if thread is START:
            yield None, staging
            return
        if staging:
            with staging.sibling(thread) as local:
                yield local, staging
            return
    # The start directory did not exist. Recheck it once under the local lock.
    with opened(thread) as local:
        if local:
            with local.sibling(START) as staging:
                yield local, staging
        else:
            yield None, None


def library(thread):
    with _scopes(thread) as (local, staging):
        clips = {m["clip"]: local.public(m) for m in local.list()} if local else {}
        if staging:
            for m in staging.list():
                cid = m["clip"]
                if cid in clips and (visible(m, thread) or m.get("landing") == ""):
                    del clips[cid]  # Neither copy is safe to address by the bare ID.
                elif visible(m, thread):
                    clips[cid] = staging.public(m)
    return sorted(clips.values(), key=lambda item: item["when"])


def _draft_hash(draft_id):
    return digest(b"voice-draft\0" + clip_id(draft_id).encode())


def _panel_reference(m):
    return "draft_hash" in m or (m.get("landing") == "" and not native_prepared(m))


def reuse(store, m, thread):
    # A stale library view cannot silently take over another panel's reference.
    if thread is START and _panel_reference(m):
        raise VoiceError(CONFLICT)
    return store.reuse(m, selected=True)


def _copy_id(draft, cid):
    return digest(f"voice-copy:{draft}:{clip_id(cid)}".encode())[:32]


def copy_for_draft(cid, draft_id, full):
    """A lost reply can be retried even if the original is now in another chat."""
    with opened(START) as store:
        m = _lookup(store, cid)
        if m is None:
            # Cleanup may have removed the original. Only the exact reservation
            # still awaiting this draft can be returned. Never rebuild a file.
            draft = _draft_hash(draft_id)
            prior = _lookup(store, _copy_id(draft, cid))
            if (
                not prior or "landing" in prior or prior.get("draft_hash") != draft
                or prior.get("full", False) != full
            ):
                raise VoiceError(MISSING)
            store.audio(prior)
            store.recheck_references(retry=True)
            return store.public(prior)
        if m.get("full", False) != full:
            raise VoiceError(MISSING)
        return copy_prepared(store, m, draft_id)


def copy_prepared(store, m, draft_id):
    """An explicitly confirmed reuse gets its own file and one-use reference."""
    available = visible(m, START)
    if available and not (m.get("landing") == "" or "draft_hash" in m):
        raise VoiceError("录音准备状态已变化，请重新检查本机录音。")
    draft = _draft_hash(draft_id)
    # A lost reply may be retried without making a second copy. Neither
    # the draft nonce nor its hash is part of the public clip description.
    cid = _copy_id(draft, m["clip"])
    source = digest(_encoded([
        cid, m["sha"], m.get("source"), m.get("full", False), m.get("profile_hash"),
        m["ms"], m.get("rawMs", m["ms"]), m.get("filter", {}), m.get("wave", []),
    ]))
    # The original may already have been claimed. In that case only an
    # existing, matching copy of this exact draft can ever be returned.
    data = store.audio(m) if available else None
    try:
        prior, _ = store.metadata(cid)
    except FileNotFoundError:
        pass
    else:
        if (
            prior.get("draft_hash") != draft
            or prior.get("source") != source
            or prior.get("landing")
            or prior["sha"] != m["sha"]
            or prior.get("profile_hash") != m.get("profile_hash")
            or prior.get("full") != m.get("full")
        ):
            raise VoiceError(MISSING)
        try:
            store.audio(prior)
        except FileNotFoundError:
            pass  # An interrupted save can rebuild this exact, reserved copy.
        else:
            store.recheck_references(retry=True)
            return store.public(prior)
    if data is None:
        raise VoiceError(MISSING)
    return store.save(
        cid, data, m["ms"], source=source, raw_ms=m.get("rawMs", m["ms"]),
        stats=m.get("filter"), wave=m.get("wave"), full=m.get("full", False),
        profile_digest=m.get("profile_hash"), draft_hash=draft,
    )


def _check_profile(rows):
    import speech

    # A missing model catalog disables cleanup proof but must never disable
    # speaker checks. Query after audio verification, just before publication.
    state = speech.speaker("status")
    if (
        not isinstance(state, dict)
        or type(state.get("enrolled")) is not bool
        or type(state.get("installed")) is not bool
        or (
            state["enrolled"]
            and (not state["installed"] or not isinstance(state.get("revision"), str))
        )
    ):
        raise VoiceError("无法核对当前声纹状态。")
    expected = profile_hash(state.get("revision") if state["enrolled"] else False)
    if any(m.get("profile_hash") != expected for m in rows):
        raise VoiceError("声纹已变更，未将录音放入草稿。请检查设置后重录。")


def prepare(ids, *, audio_models=None, native=False, recover=False, full_clips=None, draft_id=None):
    """Validate every file before activating any reference. No copies."""
    if not isinstance(ids, list) or not 1 <= len(ids) <= 500:
        raise VoiceError("请选择要加入草稿的录音。")
    ids = [clip_id(i) for i in ids]
    if len(ids) != len(set(ids)):
        raise VoiceError("同一段录音只能添加一次。")
    if full_clips is not None and (
        not isinstance(full_clips, list) or not 1 <= len(full_clips) <= len(ids)
    ):
        raise VoiceError("完整录音列表无效。")
    full_ids = [clip_id(i) for i in full_clips or []]
    if type(native) is not bool:
        raise VoiceError("录音来源无效。")
    if type(recover) is not bool or (recover and (not native or len(ids) != 1)):
        raise VoiceError("只能找回一段已添加到本机草稿的录音。")
    if audio_models is not None:
        audio_models = validate_models(audio_models)
        native = True  # compatibility with the early localAudio adapter
    if native and draft_id is not None:
        raise VoiceError("本机直录不能使用侧栏草稿编号。")
    draft = _draft_hash(draft_id) if draft_id is not None else None
    with opened(START) as s:
        if s is None:
            raise VoiceError(MISSING)
        rows = []
        for cid in ids:
            try:
                m, _ = s.metadata(cid)
                if not visible(m, START):
                    raise VoiceError(MISSING)
                if recover and not (
                    m.get("landing") == "" and not m["turn"] and native_prepared(m)
                ):
                    raise VoiceError("这段录音不在本机草稿的可恢复列表中。")
                if _panel_reference(m):
                    # An ID-less legacy panel may prepare a fresh clip once,
                    # but cannot prove ownership of any earlier preparation.
                    if native:
                        if "landing" not in m:  # a reserved, unprepared copy
                            raise VoiceError(CONFLICT)
                    elif draft is None or m.get("draft_hash") != draft:
                        raise VoiceError(CONFLICT)
                s.audio(m)
            except FileNotFoundError:
                raise VoiceError(MISSING) from None
            rows.append(m)
        if [m["clip"] for m in rows if m.get("full")] != full_ids:
            raise VoiceError("完整录音列表已变化，未加入草稿。请检查本机录音。")
        if native:
            _check_profile(rows)
        changes = []
        for m in rows:
            pending = m.get("landing") == ""
            was_native = native_prepared(m)
            if not native and pending and not was_native:
                continue  # An authenticated retry leaves all receipt guards intact.
            changes.append((m.copy(), m))
            if recover or _pins_on_prepare(m, native):
                m["keep"] = True
            m.pop("selected", None)
            if native:
                if pending and not was_native and "draft_hash" not in m:
                    # A legacy panel's claim must survive a native round trip.
                    m["draft_hash"] = digest(secrets.token_bytes(16))
                m["native"] = True
            else:
                m.pop("native", None)
                if draft:
                    m["draft_hash"] = draft
            if audio_models:
                m["audio_models"] = audio_models
            else:
                m.pop("audio_models", None)
            m["landing"] = ""
            m["prepared_at"] = max(time.time_ns() // 1_000_000, m.get("prepared_at", 0) + 1)
            if not 0 < m["prepared_at"] <= MAX_DATE_MS:
                raise VoiceError("录音准备时间异常，已保留原文件。")
        _commit(s, changes)
        return [s.public(m) for m in rows]


def _lookup(store, cid):
    if store:
        try:
            return store.metadata(cid)[0]
        except FileNotFoundError:
            pass
    return None


@contextlib.contextmanager
def resolve(thread, cid, *, first_read=False):
    """Hold the same lock through the owner's audio verification and metadata write."""
    with _scopes(thread) as (local, staging):
        own = _lookup(local, cid)
        m = _lookup(staging, cid)
        if own:
            if m and (visible(m, thread) or m.get("landing") == ""):
                raise VoiceError(MISSING)
            yield local, own
            return
        if not m:
            raise VoiceError(MISSING)
        if first_read and thread is not START and m.get("landing") == "":
            # A failed audio check must not claim a file. The caller commits
            # this field and the actual turn in a single atomic write.
            m["landing"] = owner(thread)
            m.pop("draft_hash", None)
            m.pop("selected", None)
            m.pop("audio_models", None)
            m.pop("native", None)
        if not visible(m, thread):
            raise VoiceError(MISSING)
        yield staging, m


def _main():
    """Offline, explicit repair only. No panel or model tool uses this path."""
    import argparse

    parser = argparse.ArgumentParser(description="暂停同步、关闭录音窗口后，核对未完成的录音准备。", allow_abbrev=False)
    flags = parser.add_mutually_exclusive_group()
    flags.add_argument("--check-pins", action="store_true", help="只检查能否保留新增标记并撤回未完成的准备")
    flags.add_argument("--repair-pins", action="store_true", help="重新核对后撤回准备，保留新增标记和全部原音")
    args = parser.parse_args()
    if not (args.check_pins or args.repair_pins):
        parser.print_help()
        return 0
    try:
        with _journal_store(inspect_only=args.check_pins) as store:
            pins = recover_batch(store, repair=args.repair_pins) if store else 0
    except (VoiceError, OSError):
        print("无法确认恢复结果。请暂停同步，保留录音、索引和恢复日志后再检查。", file=sys.stderr)
        return 1
    if not pins:
        print("没有可单独恢复的新增保留标记，未修改文件。")
    elif args.check_pins:
        print(f"已核对 {pins} 个新增保留标记，未修改文件。可用 --repair-pins 撤回未完成的准备。")
    else:
        print(f"已撤回未完成的准备，保留 {pins} 个新增标记和全部原音。请重新核对草稿。")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
