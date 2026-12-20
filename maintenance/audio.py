"""Inspect one explicitly attached 声笺 clip without opening the mic or claiming it.

The caller must take the ID from this user's current attachment. Native IDs
are bearer references until claimed. No transcript search can establish that
the caller actually saw one. Do not print paths, IDs, waveforms or free text.
"""

import math
import os
from pathlib import Path
import stat
import subprocess
import sys

from maintenance.bundle import PINNED

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins" / "voice-notes"))
import handoff  # noqa: E402
import storage  # noqa: E402
from aux import asr  # noqa: E402  (decoder only, no model or transcription)


class _InvalidStats(ValueError):
    """Invalid measurement fields, unrelated to the media decoder."""


def _read(clip):
    storage.clip_id(clip)
    thread = storage.identifier(os.environ.get("CODEX_THREAD_ID"))
    if storage.ROOT.resolve() != storage.ROOT:
        raise ValueError
    for scope in (thread, storage.START):
        with storage.opened(scope, inspect_only=True) as store:
            if not store:
                continue
            try:
                meta, side = store.metadata(clip)
            except FileNotFoundError:
                continue
            if scope is storage.START:
                native = meta.get("landing") == "" and storage.native_prepared(meta)
                if not native and not handoff.visible(meta, thread):
                    raise ValueError
            name = clip + ".webm"
            before = os.stat(name, dir_fd=store.fd, follow_symlinks=False)
            if (side.st_mode | before.st_mode) & 0o077 or not store.matches(meta, before):
                raise ValueError
            # Verify file identity under the plugin's lock. Release before decoding.
            data = store.audio(meta)
            after = os.stat(name, dir_fd=store.fd, follow_symlinks=False)
            # A concurrent replacement can revoke a clip while its bytes
            # are being verified. Do not decode against stale ownership.
            current, index = store.metadata(clip)
            if (
                not os.path.samestat(before, after)
                or after.st_ctime_ns != before.st_ctime_ns
                or after.st_mode & 0o077
                or not os.path.samestat(side, index)
                or side.st_ctime_ns != index.st_ctime_ns
                or index.st_mode & 0o077
                or current != meta
            ):
                raise ValueError
            return data, meta
    raise ValueError


def _levels(pcm):
    """20 ms frames, dBFS referenced to 1.0 peak, -120 dB numerical floor."""
    frame = asr.RATE // 50
    total = peak = 0.0
    quiet = leading = run = longest = near = 0
    for start in range(0, len(pcm), frame):
        block = pcm[start : start + frame]
        energy = sum(x * x for x in block)
        if not math.isfinite(energy):
            raise ValueError
        total += energy
        local_peak = max(abs(min(block)), abs(max(block)))
        peak = max(peak, local_peak)
        if local_peak >= 0.999:
            near += sum(abs(x) >= 0.999 for x in block)
        if energy <= 1e-5 * len(block):  # RMS at or below -50 dBFS
            quiet += len(block)
            if leading == start:
                leading += len(block)
            run += len(block)
            longest = max(run, longest)
        else:
            run = 0
    peak_db = round(20 * math.log10(max(peak, 1e-6)), 1)
    return {
        "peak_dbfs": peak_db,
        "headroom_db": -peak_db,
        "rms_dbfs": round(10 * math.log10(max(total / len(pcm), 1e-12)), 1),
        "quiet_pct": round(100 * quiet / len(pcm), 1),
        "leading_quiet_ms": round(1000 * leading / asr.RATE),
        "trailing_quiet_ms": round(1000 * run / asr.RATE),
        "longest_quiet_ms": round(1000 * longest / asr.RATE),
        "near_full_scale_pct": round(100 * near / len(pcm), 4),
    }


def _timing(meta):
    raw, kept = meta.get("rawMs"), meta.get("ms")
    if (
        type(kept) is not int
        or not 0 < kept <= storage.MAX_MS
        or ("rawMs" in meta and (type(raw) is not int or not 0 < raw <= storage.MAX_MS))
    ):
        raise _InvalidStats
    stats = meta.get("filter", {})
    if not isinstance(stats, dict):
        raise _InvalidStats
    # Filter intervals may overlap. They must not be summed as "lost words".
    selected = {}
    inconsistent = raw is not None and (raw < 150 or (not stats and kept > raw))
    if stats:
        for key in ("removed_ms", "short_ms", "uncertain_ms"):
            value = stats.get(key)
            if type(value) is not int or not 0 <= value <= storage.MAX_MS:
                raise _InvalidStats
            selected[key] = value
        removed, short = selected["removed_ms"], selected["short_ms"]
        # voiceprint.match discards every span shorter than 550 ms.
        inconsistent |= short > removed or kept < 550
        if raw is not None:
            # speech.trim adds up to 100 ms per join. Both the remaining
            # input and the saved duration must accommodate the retained spans.
            available = raw - removed
            max_spans = min(available, kept) // 550
            max_padding = 100 * max(0, max_spans - 1)
            inconsistent |= (
                available < 550
                # A discarded fragment can also be near the score threshold.
                or selected["uncertain_ms"] > raw
                or kept > available + max_padding + 1  # Allow 1 ms rounding.
            )
    return raw, kept, selected, inconsistent


def _measure(data, meta):
    raw, kept, selected, inconsistent = _timing(meta)
    if not data.startswith(b"\x1aE\xdf\xa3"):
        raise ValueError
    pcm = asr.decode(data)
    duration = round(1000 * len(pcm) / asr.RATE)
    if not duration:
        raise ValueError
    levels = _levels(pcm)
    # These are review cues on the decoded file. They cannot establish a
    # capture gain, actual microphone clipping, speech accuracy or speaker.
    cues = {
        "metadata_inconsistent": inconsistent,
        "duration_mismatch": abs(duration - kept) > 120,
        "very_quiet": levels["rms_dbfs"] < -38,
        "long_quiet": levels["longest_quiet_ms"] >= 800,
        "possible_clipping": levels["near_full_scale_pct"] >= 0.1,
    }
    return {
        "ok": True,
        "full": meta.get("full") is True,
        "raw_ms": raw,
        "kept_ms": kept,
        "decoded_ms": duration,
        "bytes": len(data),
        "kbps": round(len(data) * 8 / duration, 2),
        **levels,
        "filter": selected,
        "flags": [name for name, active in cues.items() if active],
    }


def inspect_clip(clip: str) -> dict:
    """Return bounded aggregate metrics, never the local filename or audio."""
    try:
        data, meta = _read(clip)
    except (storage.VoiceError, OSError, ValueError, TypeError, RuntimeError):
        raise ValueError("无法核对本条录音索引及所属对话，已跳过检测。") from None
    try:
        return _measure(data, meta)
    except _InvalidStats:
        raise ValueError("录音索引中的时长或筛选数据无效，已跳过检测。") from None
    except (OSError, ValueError, EOFError, RuntimeError, subprocess.SubprocessError):
        raise ValueError("无法验证录音指标或解码 WebM，请检查本机 GStreamer。") from None


def synthetic_check() -> dict:
    """Exercise only the fixed, synthetic WebM. No user directory lookups."""
    sample = ROOT / "tests" / "sample.webm"
    try:
        if sample.parent.resolve() != sample.parent:
            raise ValueError
        with os.fdopen(os.open(sample, storage.READ_FLAGS), "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError
            data = stream.read(storage.MAX_BYTES + 1)
        if storage.digest(data) != PINNED["tests/sample.webm"]:
            raise ValueError
        result = _measure(data, {"ms": 2435})
        if (
            result["flags"]
            or not -23 < result["rms_dbfs"] < -13
            or result["peak_dbfs"] - result["rms_dbfs"] < 6
        ):
            raise ValueError
        return result
    except (OSError, ValueError, EOFError, RuntimeError, subprocess.SubprocessError):
        raise ValueError("合成样本校验或解码失败。") from None
