"""Private, thread-scoped source audio. No transcript or absolute path in metadata."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import stat
import time

ROOT = Path.home() / "Documents" / "Codex" / "语音提示"
START = object()  # never a client-supplied thread identifier
MAX_BYTES = 6 * 1024 * 1024
MAX_MS = 15 * 60 * 1000
MAX_DATE_MS = 8_640_000_000_000_000  # JavaScript Date range
FILTER_KEYS = ("removed_ms", "short_ms", "uncertain_ms")
CLIP = re.compile(r"[0-9a-f]{32}")
TOKEN = re.compile(r"[a-zA-Z0-9_-]{1,160}")
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9./_:+-]{0,95}")
DIR_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
READ_FLAGS = os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK


class VoiceError(Exception):
    """Safe error for the panel."""


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise VoiceError("录音索引包含重复字段，已保留原文件。")
    return fields


def _finite(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


def _measurements(ms, raw_ms, size, stats, wave):
    # Verified joins can insert silence, so kept duration can exceed raw duration.
    return (
        type(ms) is int and 0 < ms <= MAX_MS
        and type(raw_ms) is int and 0 < raw_ms <= MAX_MS
        and type(size) is int and 0 < size <= MAX_BYTES
        and isinstance(stats, dict)
        and all(type(stats[k]) is int and 0 <= stats[k] <= MAX_MS for k in FILTER_KEYS if k in stats)
        and isinstance(wave, list) and len(wave) in (0, 56)
        and all(type(bar) is int and 0 <= bar <= 100 for bar in wave)
    )


def digest(data):
    return hashlib.sha256(data).hexdigest()


def audio_models(values):
    """These are capabilities at capture time, never a global model allowlist."""
    if (
        not isinstance(values, list)
        or not 1 <= len(values) <= 16
        or not all(isinstance(v, str) and MODEL.fullmatch(v) for v in values)
        or len(set(values)) != len(values)
    ):
        raise VoiceError("无法核对模型的音频支持。")
    return list(values)


def native_prepared(m):
    # Older native attachments only carried the audio model catalog.
    return bool(m.get("native") or m.get("audio_models"))


def index_version(m):
    # Keep ordinary and full captures distinct, including while reserved.
    # Older readers cannot safely claim references protected by a new draft.
    guarded = "draft_hash" in m or "selected" in m or m.get("landing") == ""
    return (2 if "full" in m else 1) + (2 if guarded else 0)


def profile_hash(profile):
    if profile is False:
        return digest(b"voice-profile:off")
    if not isinstance(profile, str) or not 1 <= len(profile) < 60:
        raise VoiceError("声纹状态无效。")
    return digest(b"voice-profile:on:" + profile.encode())


def identifier(value):
    if not isinstance(value, str) or not TOKEN.fullmatch(value):
        raise VoiceError("没有可用的对话标识。请在本机 Codex 对话里重新打开声笺。")
    return value


def clip_id(value):
    if not isinstance(value, str) or not CLIP.fullmatch(value):
        raise VoiceError("录音编号无效。")
    return value


def folder(thread):
    if thread is START:
        return ROOT / "新对话"
    return ROOT / digest(identifier(thread).encode())[:24]


def _dir(parent, name, create):
    if create:
        try:
            os.mkdir(name, mode=0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    info = os.fstat(fd)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        os.close(fd)
        raise VoiceError("录音目录权限不安全，请使用仅自己可访问的目录。")
    return fd


def _writable(fd):
    if not os.access(".", os.W_OK | os.X_OK, dir_fd=fd):
        raise VoiceError("无法写入录音目录，请检查目录权限。")


def _root(create=False, *, check=False):
    # Resolve each ancestor by descriptor. Checking just ROOT.parent allows
    # an earlier directory link to redirect both mkdir and subsequent reads.
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    if not ROOT.is_absolute() or ".." in ROOT.parts:
        raise VoiceError("录音目录无效。")
    parent = os.open("/", flags)
    try:
        for name in ROOT.parent.parts[1:]:
            try:
                child = os.open(name, flags, dir_fd=parent)
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(name, mode=0o700, dir_fd=parent)
                child = os.open(name, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        return _dir(parent, ROOT.name, create)
    except FileNotFoundError:
        if check:
            _writable(parent)
        raise
    finally:
        os.close(parent)


def check_root():
    """Check existing storage and its nearest parent without creating files."""
    with contextlib.suppress(FileNotFoundError):
        root = _root(check=True)
        try:
            _writable(root)
            start = _dir(root, folder(START).name, False)
            try:
                _writable(start)
            finally:
                os.close(start)
        finally:
            os.close(root)


def opened(thread, create=False, *, timeout=1.0, inspect_only=False):
    """All file operations are relative to locked directory descriptors."""
    return _locked(thread, create, timeout, inspect_only, journal_only=False)


def _journal_store(*, inspect_only):
    """Only for the local journal checker. Never resolve clips or open siblings here."""
    return _locked(START, False, 1.0, inspect_only, journal_only=True)


@contextlib.contextmanager
def _locked(thread, create, timeout, inspect_only, *, journal_only):
    path = folder(thread)
    if create and inspect_only:
        raise VoiceError("只读检查不能创建录音目录。")
    with contextlib.ExitStack() as stack:
        try:
            root = _root(create)
            stack.callback(os.close, root)
            end = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(root, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() > end:
                        raise VoiceError("录音目录正在使用，请稍后再试。") from None
                    time.sleep(0.015)
        except FileNotFoundError:
            if create:
                raise
            yield None
            return
        with _scope(root, path, create, inspect_only, journal_only=journal_only) as store:
            yield store


@contextlib.contextmanager
def _scope(root, path, create, inspect_only, *, journal_only=False):
    try:
        fd = _dir(root, path.name, create)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    store = Store(fd, path, root, inspect_only)
    try:
        if path == folder(START) and not journal_only:
            store._recover()
        yield store
    finally:
        if store.removed:
            with contextlib.suppress(OSError):
                info = os.stat(path.name, dir_fd=root, follow_symlinks=False)
                if os.path.samestat(info, os.fstat(fd)):
                    os.rmdir(path.name, dir_fd=root)
        os.close(fd)


def _stamp(st):
    # st_atime may change as a result of our own reads.
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns,
            st.st_nlink, st.st_uid, st.st_mode)


class Store:
    def __init__(self, fd, path, root, inspect_only):
        self.fd, self.path = fd, path
        self._root_fd = root
        self._directory = os.fstat(fd)
        self._root_info = os.fstat(root)
        self._inspect_only = inspect_only
        self.removed = False
        self._indices = {}
        self._verified = {}
        self.unavailable_claims = set()
        self.unavailable_sizes = set()

    def _stat(self, name):
        return os.stat(name, dir_fd=self.fd, follow_symlinks=False)

    def _same_scope(self):
        return (
            os.path.samestat(ROOT.lstat(), self._root_info)
            and os.path.samestat(
                self._directory, os.stat(self.path.name, dir_fd=self._root_fd, follow_symlinks=False)
            )
        )

    def _recover(self):
        # Recovery runs under the same lock as claims and cleanup. A passive
        # inspection must never roll back or enumerate unrelated recordings.
        import handoff

        if not self._inspect_only:
            return handoff.recover_batch(self)
        try:
            self._stat(handoff._JOURNAL)
        except FileNotFoundError:
            return
        raise VoiceError("上次准备录音未完成，暂时无法只读检查。")

    def sibling(self, thread):
        """Access a second scope without releasing or re-acquiring our root lock."""
        return _scope(self._root_fd, folder(thread), False, self._inspect_only)

    def _read(self, name, limit):
        with os.fdopen(os.open(name, READ_FLAGS, dir_fd=self.fd), "rb") as f:
            info = os.fstat(f.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
                or info.st_size > limit
            ):
                raise VoiceError("文件已更换或超出允许的大小。已保留原文件。")
            data = f.read(limit + 1)
            if len(data) != info.st_size or _stamp(info) != _stamp(self._stat(name)):
                raise VoiceError("文件正在变更，稍后再试。")
            return data, info

    def _write(self, name, data, replace=False):
        # A new index (or undo journal) must get exactly one name, even if
        # the process exits immediately after link. Never adopt a second link.
        if self._inspect_only:
            raise VoiceError("只读检查不能更改录音。")
        fd = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600, dir_fd=self.fd)
        with os.fdopen(fd, "wb") as h:
            h.write(data)
            h.flush()
            os.fsync(fd)
            written = os.fstat(fd)
            target = ".part-" + secrets.token_hex(16) if replace else name
            os.link(f"/proc/self/fd/{fd}", target, dst_dir_fd=self.fd, follow_symlinks=True)
            if replace:
                try:
                    # An external sync client need not honor our directory lock.
                    stage = self._stat(target)
                    if (
                        not os.path.samestat(written, stage) or stage.st_nlink != 1
                        or stage.st_size != written.st_size or stage.st_mtime_ns != written.st_mtime_ns
                        or self._indices.get(name) != _stamp(self._stat(name))
                    ):
                        raise VoiceError("录音索引已在外部修改，未覆盖。")
                    os.replace(target, name, src_dir_fd=self.fd, dst_dir_fd=self.fd)
                except Exception:
                    with contextlib.suppress(OSError):
                        if os.path.samestat(self._stat(target), os.fstat(fd)):
                            os.unlink(target, dir_fd=self.fd)
                    raise
            # Capture the stamp before sync so a failed unpin can restore the
            # original protection. Never adopt an in-place edit as our own.
            linked = os.fstat(fd)
            if linked.st_size != written.st_size or linked.st_mtime_ns != written.st_mtime_ns:
                raise VoiceError("录音索引已在外部修改，无法确认写入结果。请刷新本机录音。")
            self._indices[name] = written_stamp = _stamp(linked)
        os.fsync(self.fd)
        # A sync client may restore an older index in place immediately after
        # replace, before even the first stat. Check the visible bytes as well.
        current, info = self._read(name, len(data))
        if current != data or _stamp(info) != written_stamp:
            raise VoiceError("录音索引已在外部修改，无法确认写入结果。请刷新本机录音。")

    def _index(self, cid):
        name = "." + clip_id(cid) + ".json"
        raw, st = self._read(name, 4096)
        try:
            m = json.loads(
                raw, object_pairs_hook=_unique_fields, parse_constant=_finite, parse_float=_finite
            )
        except (ValueError, RecursionError):
            raise VoiceError("录音索引无法解析，已保留原文件。") from None
        return m, st

    def metadata(self, cid):
        m, st = self._index(cid)
        self._validate(cid, m, st)
        return m, st

    def _validate(self, cid, m, st):
        self._validate_metadata(cid, m)
        # A later directory scan must not authorize an older pending write.
        self._indices.setdefault("." + cid + ".json", _stamp(st))

    def _validate_metadata(self, cid, m):
        if not (
            isinstance(m, dict)
            # Older readers must never present a full take as speaker-filtered.
            and type(m.get("v")) is int
            and (
                m["v"] == index_version(m)
                or (
                    "draft_hash" not in m and "selected" not in m
                    and m["v"] == (2 if "full" in m else 1)
                )
            )
            and m.get("clip") == cid
            and isinstance(m.get("sha"), str)
            and re.fullmatch("[0-9a-f]{64}", m["sha"])
            and _measurements(m.get("ms"), m.get("rawMs", m.get("ms")), m.get("size"),
                              m.get("filter", {}), m.get("wave", []))
            and type(m.get("when")) is int and 0 < m["when"] <= MAX_DATE_MS
            and type(m.get("keep")) is bool
            and type(m.get("ino")) is int
            and type(m.get("mtime")) is int
            and isinstance(m.get("turn"), str)
            and (not m["turn"] or TOKEN.fullmatch(m["turn"]))
            and type(m.get("reused_at", 0)) is int
            and 0 <= m.get("reused_at", 0) <= MAX_DATE_MS
            and (
                "full" not in m
                or (
                    m["full"] is True
                    and "profile_hash" in m
                    and m.get("filter") == {}
                    and type(m.get("rawMs")) is int and m["rawMs"] == m["ms"]
                    and 150 <= m["ms"] <= MAX_MS
                )
            )
            and (
                "profile_hash" not in m
                or (
                    isinstance(m["profile_hash"], str)
                    and re.fullmatch("[0-9a-f]{64}", m["profile_hash"])
                )
            )
            and (
                "native" not in m
                or (m["native"] is True and "profile_hash" in m and m.get("landing") == "")
            )
            and (
                "audio_models" not in m
                or (
                    "profile_hash" in m
                    and m.get("landing") == ""
                    and audio_models(m["audio_models"])
                )
            )
            and ("landing" in m) == ("prepared_at" in m)
            and (
                "draft_hash" not in m
                or (
                    self.path == folder(START) and not m.get("landing")
                    and isinstance(m["draft_hash"], str)
                    and re.fullmatch("[0-9a-f]{64}", m["draft_hash"])
                )
            )
            and (
                "selected" not in m or (
                    m["selected"] is True and self.path == folder(START) and "landing" not in m
                )
            )
            and (self.path != folder(START) or not m["turn"] or m.get("landing"))
            and (
                "landing" not in m
                or (
                    self.path == folder(START)
                    and isinstance(m["landing"], str)
                    and (m["landing"] == "" or re.fullmatch("[0-9a-f]{64}", m["landing"]))
                    and type(m.get("prepared_at")) is int
                    and 0 < m["prepared_at"] <= MAX_DATE_MS
                )
            )
        ):
            raise VoiceError("录音索引不完整，已保留原文件。")

    def write_meta(self, m, new=False, *, preserve_version=False):
        if not preserve_version:
            self.recheck_audio(clip_id(m["clip"]))
            m["v"] = index_version(m)
        try:
            raw = json.dumps(m, separators=(",", ":"), allow_nan=False).encode()
        except (TypeError, ValueError, RecursionError):
            raise VoiceError("录音索引无效，未保存。") from None
        if len(raw) > 4096:
            raise VoiceError("录音索引过大，请减少音频模型列表。")
        self._write("." + clip_id(m["clip"]) + ".json", raw, not new)

    def set_keep(self, m, keep):
        if type(keep) is not bool:
            raise VoiceError("保留选项无效。")
        self.audio(m)
        requested = {**m, "keep": keep}
        if not keep:
            # Native preparation must honor an explicit unpin after selection.
            # Draft ownership and the receipt time barrier remain untouched.
            requested.pop("selected", None)
        index = "." + m["clip"] + ".json"
        previous = self._indices.get(index)
        try:
            self.write_meta(requested)
            self.recheck_references()
        except OSError:
            # A directory sync can fail *after* replacement. Reconcile while
            # still locked. The new inode's stamp lets us restore the pin
            # even when the disk cannot be read, without replacing a newer row.
            if m["keep"] and not keep and self._indices.get(index) != previous:
                with contextlib.suppress(VoiceError, OSError):
                    self.write_meta(m, preserve_version=True)
            state = "未知"
            with contextlib.suppress(VoiceError, OSError):
                actual, _ = self.metadata(m["clip"])
                self.recheck_references()
                state = "已保留" if actual["keep"] else "未保留"
            raise VoiceError(f"保存未确认，当前保留状态为{state}。请刷新列表再试。") from None
        return self.public(requested)

    def reuse(self, m, *, selected=False):
        # Earlier turns may still be about to call voice_listen. The new draft
        # can be consumed only by a turn started after this attachment.
        if selected and (self.path != folder(START) or m.get("landing")):
            # An old turn can read again after the first selection. Its turn ID
            # cannot prove that an earlier draft has been sent or discarded.
            if not m["turn"] or "reused_at" in m:
                m["keep"] = True
        m["reused_at"] = max(
            time.time_ns() // 1_000_000, m.get("reused_at", 0), m.get("prepared_at", 0)
        )
        m["turn"] = ""
        # A stale selection or save retry is not a handoff. Protect the source
        # and leave desktop recovery intact until an explicit prepare or claim.
        if native_prepared(m):
            m["keep"] = True
        if selected and self.path == folder(START) and "landing" not in m:
            # A new recording joins its original queue without calling reuse.
            # The first explicit selection may already be a second draft.
            m["keep"] = True
            m["selected"] = True
        self.write_meta(m)
        self.recheck_references()
        return self.public(m)

    def list(self):
        self.unavailable_claims.clear()
        self.unavailable_sizes.clear()
        names = os.listdir(self.fd)
        present = set(names)
        for name in names:
            if name.endswith(".webm") and CLIP.fullmatch(name[:-5]):
                if "." + name[:-5] + ".json" not in present:
                    self._unavailable(name[:-5], None)
                continue
            if not re.fullmatch(r"\.[a-f0-9]{32}\.json", name):
                continue
            cid = name[1:-5]
            m = None
            try:
                m, side = self._index(cid)
                self._validate(cid, m, side)
                if self.matches(m, self._stat(cid + ".webm")):
                    yield m
                    continue
            except (VoiceError, OSError, ValueError, TypeError):
                pass
            self._unavailable(cid, m)

    def _unavailable(self, cid, m):
        # A damaged sibling may own the only receipt for identical audio.
        # These hints can veto cleanup, never authorize a claim or a deletion.
        if (
            isinstance(m, dict) and m.get("clip") == cid
            and isinstance(m.get("turn"), str) and TOKEN.fullmatch(m["turn"])
            and isinstance(m.get("sha"), str) and re.fullmatch("[0-9a-f]{64}", m["sha"])
            and (
                self.path != folder(START) and "landing" not in m
                or self.path == folder(START) and isinstance(m.get("landing"), str)
                and re.fullmatch("[0-9a-f]{64}", m["landing"])
            )
        ):
            self.unavailable_claims.add((cid, m.get("landing"), m["turn"], m["sha"]))
            return
        with contextlib.suppress(OSError):
            info = self._stat(cid + ".webm")
            if stat.S_ISREG(info.st_mode):
                self.unavailable_sizes.add(info.st_size)

    @staticmethod
    def matches(m, st):
        return (
            stat.S_ISREG(st.st_mode)
            and st.st_uid == os.getuid()
            and not st.st_mode & 0o077
            and st.st_nlink == 1
            and st.st_ino == m["ino"]
            and st.st_mtime_ns == m["mtime"]
            and st.st_size == m["size"]
        )

    def audio(self, m):
        cid = clip_id(m["clip"])
        data, st = self._read(cid + ".webm", MAX_BYTES)
        if not self.matches(m, st) or digest(data) != m["sha"]:
            raise VoiceError("这份录音已在外部修改，请到录音目录查看。")
        self._verified[cid] = _stamp(st)
        self.recheck_audio(cid)
        return data

    def recheck_audio(self, cid=None):
        # Hashing a large batch can take time. Verify that each recorded
        # identity still names the bytes we read before activating a reference.
        if cid is None and not self._same_scope():
            raise VoiceError("录音目录已变动，未更新引用。")
        keys = self._verified if cid is None else (cid,)
        for key in keys:
            if key in self._verified and self._verified[key] != _stamp(self._stat(key + ".webm")):
                raise VoiceError("录音文件正在变更，未更新引用。请检查本机录音。")

    def recheck_references(self, *, retry=False):
        # A previous replace/link can be visible after a failed directory sync.
        # Read-only retries must finish that sync before confirming a claim or copy.
        if retry:
            try:
                os.fsync(self.fd)
            except OSError:
                raise VoiceError("录音状态无法确认。请检查磁盘后重试。") from None
        self.recheck_audio()
        # Include unchanged rows of a mixed retry. A sync client can restore an
        # earlier index while another member of this batch is still being written.
        for cid in self._verified:
            name = "." + cid + ".json"
            if self._indices.get(name) != _stamp(self._stat(name)):
                raise VoiceError("录音索引已在外部修改，请刷新本机录音。")

    def public(self, m):
        p = self.path / (m["clip"] + ".webm")
        stats = {k: m["filter"][k] for k in FILTER_KEYS if k in m.get("filter", {})}
        filtered = None  # Legacy clips may have no reliable capture state.
        if m.get("full") or m.get("profile_hash") == profile_hash(False):
            filtered = False
        elif m.get("profile_hash") and stats:
            filtered = True
        return {
            **{k: m[k] for k in ("clip", "ms", "when", "size", "keep")},
            "path": str(p),
            "uri": p.as_uri(),
            "read": bool(m["turn"]),
            "fromStart": self.path == folder(START),
            "prepared": m.get("landing") == "",
            "reserved": "draft_hash" in m and "landing" not in m,
            "nativePrepared": native_prepared(m),
            "full": m.get("full", False),
            "filtered": filtered,
            "filter": stats,
            "rawMs": m.get("rawMs", m["ms"]),
            "wave": m.get("wave", []),
        }

    def save(self, cid, raw, ms, *, source=None, raw_ms=None, stats=None, wave=None,
             profile=None, full=False, profile_digest=None, draft_hash=None):
        cid = clip_id(cid)
        if draft_hash is not None and not (
            self.path == folder(START) and isinstance(draft_hash, str)
            and re.fullmatch("[0-9a-f]{64}", draft_hash)
        ):
            raise VoiceError("草稿编号无效，未保存。")
        if profile_digest is not None and not (
            profile is None and isinstance(profile_digest, str)
            and re.fullmatch("[0-9a-f]{64}", profile_digest)
        ):
            raise VoiceError("录音声纹状态无效，未保存。")
        if type(full) is not bool or (full and (
            (profile is None and profile_digest is None) or stats or raw_ms != ms
            or type(ms) is not int or not 150 <= ms <= MAX_MS
        )):
            raise VoiceError("完整录音校验失败，未保存。")
        raw_ms = ms if raw_ms is None else raw_ms
        stats = {} if stats is None else stats
        wave = [] if wave is None else wave
        if not _measurements(ms, raw_ms, len(raw), stats, wave):
            raise VoiceError("录音数据无效，未保存。")
        if profile is not None:
            if profile is not False and not stats and not full:
                raise VoiceError("缺少声纹筛选结果，未保存。")
            profile_digest = profile_hash(profile)
        name = cid + ".webm"
        orphan = False
        try:
            old, _ = self.metadata(cid)
        except FileNotFoundError:
            pass
        else:
            if draft_hash is not None and old.get("draft_hash") != draft_hash:
                raise VoiceError("录音编号已用于其他草稿，未覆盖。")
            if (
                old.get("full", False) != full
                or old.get("profile_hash") != profile_digest
                or ((full or old.get("source") is not None) and old.get("source") != source)
            ):
                raise VoiceError("录音模式或来源不一致，未覆盖原文件。")
            try:
                if old.get("landing"):
                    raise VoiceError("这段录音已在对话中使用，请回到该对话查看。")
                existing = self.audio(old)
            except FileNotFoundError:
                # An interruption between index commit and the final link, or
                # a user who removed the file. Only the identical take may retry.
                if not (source and old.get("source") == source and not old["turn"]):
                    raise VoiceError("原文件已移出，未覆盖索引。") from None
                self._verified.pop(cid, None)
                orphan = True
            else:
                if existing != raw and not (source and old.get("source") == source):
                    raise VoiceError("录音编号冲突，未覆盖原文件。")
                return self.reuse(old)
        if sum(1 for m in self.list() if not m.get("landing")) >= 500:
            raise VoiceError("这段对话已保存 500 段。请先清理不需要的原音。")
        try:
            os.stat(name, dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise VoiceError("本机有同名文件，未覆盖。")
        # Keep the encoded file unnamed until its index is durable. Never
        # expose a partial .webm or allow an old file to become plugin-owned.
        fd = os.open(".", os.O_TMPFILE | os.O_RDWR, 0o600, dir_fd=self.fd)
        with os.fdopen(fd, "w+b") as tmp:
            tmp.write(raw)
            tmp.flush()
            os.fsync(fd)
            st = os.fstat(fd)
            m = dict(
                v=2 if full else 1,
                clip=cid,
                when=time.time_ns() // 1000000,
                ms=ms,
                size=len(raw),
                sha=digest(raw),
                keep=old["keep"] if orphan else False,
                turn="",
                ino=st.st_ino,
                mtime=st.st_mtime_ns,
                source=source,
                rawMs=raw_ms,
                filter=stats,
                wave=wave,
            )
            if full:
                m["full"] = True
            if draft_hash is not None:
                m["draft_hash"] = draft_hash
            if profile_digest is not None:
                m["profile_hash"] = profile_digest
            if orphan:
                # The original file may still be referenced by an unsent draft.
                # Do not let a late receipt consume the replacement.
                m["reused_at"] = max(m["when"], old.get("reused_at", 0), old.get("prepared_at", 0))
                if old.get("landing") == "":
                    m["keep"] = True
                for key in ("draft_hash", "selected", "landing", "prepared_at", "native", "audio_models"):
                    if key in old:
                        m[key] = old[key]
            self.write_meta(m, new=not orphan)
            try:
                os.link(f"/proc/self/fd/{fd}", name, dst_dir_fd=self.fd, follow_symlinks=True)
            except Exception:
                # An error reported after publication must not strand a named
                # recording without its index. Never undo another writer's row.
                with contextlib.suppress(OSError, VoiceError, ValueError):
                    if not os.fstat(fd).st_nlink:
                        index = "." + cid + ".json"
                        current, side = self.metadata(cid)
                        if current == m and _stamp(side) == self._indices[index]:
                            if orphan:
                                self.write_meta(old, preserve_version=True)
                            else:
                                os.unlink(index, dir_fd=self.fd)
                                self._indices.pop(index, None)
                    os.fsync(self.fd)
                raise
        os.fsync(self.fd)
        return self.public(m)

    def delete(self, cid, *, expected=None, before_unlink=None):
        if self._inspect_only:
            raise VoiceError("只读检查不能更改录音。")
        m, side = self.metadata(cid)
        if expected is not None and (m != expected or m["keep"]):
            return False
        name = cid + ".webm"
        index = "." + cid + ".json"
        if _stamp(side) != self._indices[index]:
            raise VoiceError("文件已经变动，取消删除。")
        audio = self._stat(name)
        self.audio(m)
        latest, current = self.metadata(cid)
        if (latest != m or _stamp(current) != _stamp(side)
                or _stamp(audio) != _stamp(self._stat(name))):
            raise VoiceError("文件已经变动，取消删除。")
        if before_unlink is not None and not before_unlink():
            return False
        if (not self._same_scope()
                or _stamp(side) != _stamp(self._stat(index))
                or _stamp(audio) != _stamp(self._stat(name))):
            raise VoiceError("文件已经变动，取消删除。")
        os.unlink(name, dir_fd=self.fd)
        self._verified.pop(cid, None)
        if _stamp(side) == _stamp(self._stat(index)):
            os.unlink(index, dir_fd=self.fd)
            self._indices.pop(index, None)
        self.removed = True
        os.fsync(self.fd)
        return True
