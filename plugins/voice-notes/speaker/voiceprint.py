#!/usr/bin/env python3
"""Local voice matching using explicitly enrolled CAM++ embeddings. No microphone calls."""

from __future__ import annotations

import argparse
import array
import ctypes as ct
import hashlib
import json
import math
import os
from pathlib import Path
import resource
import struct
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import install_speaker as state  # noqa: E402

SR = 16000
STEP = 12000  # 750 ms between windows
WIDTH = 28800  # 1.8 s of speaker context
MIN_SPEECH = 8800  # 550 ms is a conservative lower bound for this filter
DEFAULT = 0.42
RECOVERY_MIN = 0.70  # Extra faint candidates only. Cosine similarity, not a probability.
MARGIN = 0.07  # uncertainty band on either side of the threshold
MAX_SECONDS = 930
INVALID = "声纹识别失败。没有把未筛选的声音作为识别结果。"
QUIET = "请在安静环境下单独、自然地说 10 至 15 秒，避免长时间停顿。"


def norm(v):
    length = math.sqrt(sum(x * x for x in v))
    if not math.isfinite(length) or length < 1e-10:
        raise ValueError(INVALID)
    return [x / length for x in v]


def dot(a, b):
    return sum(x * y for x, y in zip(a, b))


class _Config(ct.Structure):
    _fields_ = [
        ("model", ct.c_char_p),
        ("num_threads", ct.c_int32),
        ("debug", ct.c_int32),
        ("provider", ct.c_char_p),
    ]


class Extractor:
    """The ABI matches the exact pinned version of sherpa-onnx-core's c-api.h."""

    def __init__(self, base):
        lib = ct.CDLL(str(base / state.LIB))

        def bind(name, value, *types):
            fn = getattr(lib, "SherpaOnnx" + name)
            fn.argtypes, fn.restype = list(types), value
            return fn

        p, i, f = ct.c_void_p, ct.c_int32, ct.POINTER(ct.c_float)
        create = bind("CreateSpeakerEmbeddingExtractor", p, ct.POINTER(_Config))
        dimension = bind("SpeakerEmbeddingExtractorDim", i, p)
        self.destroy = bind("DestroySpeakerEmbeddingExtractor", None, p)
        self.open = bind("SpeakerEmbeddingExtractorCreateStream", p, p)
        self.close = bind("DestroyOnlineStream", None, p)
        self.accept = bind("OnlineStreamAcceptWaveform", None, p, i, f, i)
        self.finish = bind("OnlineStreamInputFinished", None, p)
        self.ready = bind("SpeakerEmbeddingExtractorIsReady", i, p, p)
        self.compute = bind("SpeakerEmbeddingExtractorComputeEmbedding", f, p, p)
        self.free = bind("SpeakerEmbeddingExtractorDestroyEmbedding", None, f)
        config = _Config(os.fsencode(base / state.MODEL), 2, 0, b"cpu")
        self.handle = create(ct.byref(config))
        if not self.handle:
            raise ValueError(INVALID)
        if dimension(self.handle) != state.DIMS:
            self.destroy(self.handle)
            raise ValueError(INVALID)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.destroy(self.handle)

    def __call__(self, pcm):
        stream = self.open(self.handle)
        if not stream:
            raise ValueError(INVALID)
        try:
            floats = array.array("f", (sample / 32768 for sample in pcm))
            buf = (ct.c_float * len(floats)).from_buffer(floats)
            self.accept(stream, SR, buf, len(floats))
            self.finish(stream)
            if not self.ready(self.handle, stream):
                raise ValueError(INVALID)
            vector = self.compute(self.handle, stream)
            if not vector:
                raise ValueError(INVALID)
            try:
                return norm(vector[: state.DIMS])
            finally:
                self.free(vector)
        finally:
            self.close(stream)


def parse_segments(text, count):
    if text is None:
        return [(0, count)]
    try:
        ranges = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError("语音分段格式有误。") from None
    if not isinstance(ranges, list) or len(ranges) > 6000:
        raise ValueError("语音分段数量超限或格式有误。")
    previous = 0
    for pair in ranges:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not all(type(n) is int for n in pair)
            or not previous <= pair[0] < pair[1] <= count
        ):
            raise ValueError("语音分段越界、顺序有误或重叠。")
        previous = pair[1]
    return ranges


def quality(speech):
    # 20 ms blocks catch silent/clipped enrollment attempts and stationary tones.
    energy = sorted(
        sum(x * x for x in speech[i : i + 320]) / 320 for i in range(0, len(speech) - 319, 320)
    )
    if (
        len(energy) < 250
        or sum(n > 55**2 for n in energy) < 220
        or energy[len(energy) * 9 // 10] < max(1, energy[len(energy) // 10]) * 2
        or sum(abs(x) >= 32760 for x in speech) > len(speech) * 0.02
    ):
        raise ValueError(QUIET)


def enroll(root, extract, pcm, ranges):
    if len(pcm) < SR * 7.5 or len(pcm) > SR * 30:
        raise ValueError(QUIET)
    location = root.resolve(strict=True)
    original = root.stat()
    speech = array.array("h")
    for a, b in ranges:
        speech.extend(pcm[a:b])
    if len(speech) < SR * 6:
        raise ValueError(QUIET)
    quality(speech)
    # A single inconsistent chunk often indicates a second speaker or a noise burst.
    n = max(3, round(len(speech) / (SR * 3)))
    chunks = [extract(speech[i * len(speech) // n : (i + 1) * len(speech) // n]) for i in range(n)]
    for i, chunk in enumerate(chunks):
        others = chunks[:i] + chunks[i + 1 :]
        center = norm([sum(row) for row in zip(*others)])
        if dot(chunk, center) < 0.24:
            raise ValueError("参考声音不够一致。请避开其他人说话和背景噪音，重新录制。")
    vec = norm([a + sum(row) / n for a, row in zip(extract(speech), zip(*chunks))])
    encoded = struct.pack("<%df" % state.DIMS, *vec)
    payload = state.PREFIX + encoded
    payload += hashlib.sha256(payload).digest()
    # An interrupted write must not leave even a private, recoverable .stamp-*.
    # Publish the synced inode atomically. linkat refuses a late arrival.
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        state.private(original, True)
        state.unchanged(original, os.fstat(directory))
        try:
            fd = os.open(".", os.O_TMPFILE | os.O_WRONLY, 0o600, dir_fd=directory)
        except (AttributeError, OSError):
            raise ValueError("无法安全暂存声纹。请检查目录权限和文件系统支持。") from None
        with os.fdopen(fd, "wb") as out:
            out.write(payload)
            out.flush()
            os.fsync(fd)
            state.unchanged(original, location.lstat())
            try:
                os.link(f"/proc/self/fd/{fd}", state.PROFILE, dst_dir_fd=directory)
            except FileExistsError:
                raise ValueError("声纹已存在。请先在面板清除后再录入。") from None
            try:
                os.fsync(directory)
                saved, identity = state.profile(root)
            except OSError:
                raise ValueError("声纹已写入，无法确认保存结果。请重新检查声纹状态。") from None
            if saved != encoded:
                raise ValueError(state.CHANGED)
            state.unchanged(os.fstat(fd), identity)
    finally:
        os.close(directory)
    return {
        "ok": True,
        "installed": True,
        "enrolled": True,
        "revision": state.revision_of(identity),
        "speech_ms": len(speech) // 16,
    }


def windows(a, b):
    """Each sample in a speech interval belongs to one overlapping window's center."""
    n = 1 + max(0, math.ceil((b - a - WIDTH) / STEP))
    if n == 1:
        yield a, b, a, b
        return
    starts = [a + (b - a - WIDTH) * i // (n - 1) for i in range(n)]
    splits = [a] + [(x + y + WIDTH) // 2 for x, y in zip(starts, starts[1:])] + [b]
    for start, left, right in zip(starts, splits, splits[1:]):
        yield start, start + WIDTH, left, right


def recovery_probes(pcm, start, end):
    """Tile a long faint candidate including its middle. Never use outside PCM."""
    length = end - start
    if length <= STEP:
        return  # The full candidate was already verified.
    count = math.ceil(length / MIN_SPEECH)
    for k in range(count):
        offset = start + (length - MIN_SPEECH) * k // (count - 1)
        yield pcm[offset : offset + MIN_SPEECH]


def parse_recovered(text, ranges):
    if text is None:
        return set()
    try:
        indices = json.loads(text)
    except (ValueError, RecursionError):
        raise ValueError(INVALID) from None
    if (
        not isinstance(indices, list)
        or any(type(i) is not int or not 0 <= i < len(ranges) for i in indices)
        or indices != sorted(set(indices))
        or any(ranges[i][1] - ranges[i][0] > WIDTH for i in indices)
    ):
        raise ValueError(INVALID)
    return set(indices)


def match(extract, pcm, ranges, profile, threshold, *, recovered=()):
    ref = norm(struct.unpack("<%df" % state.DIMS, profile))
    output = []
    total = kept = short = uncertain = 0
    for index, (a, b) in enumerate(ranges):
        total += b - a
        if b - a < MIN_SPEECH:
            short += b - a
            continue
        accepted = []
        # A faint word found only by boosted probes is more likely to be a
        # distant voice. Use original PCM, a stricter floor and full coverage of
        # a longer candidate. No context from adjacent speakers is allowed.
        extra = index in recovered
        required = max(RECOVERY_MIN, threshold) if extra else threshold
        for start, end, left, right in windows(a, b):
            score = dot(ref, extract(pcm[start:end]))
            if abs(score - required) < MARGIN:
                uncertain += right - left
            if score >= required:
                if extra:
                    probes = recovery_probes(pcm, start, end)
                    if any(dot(ref, extract(probe)) < threshold + MARGIN for probe in probes):
                        continue
                if accepted and accepted[-1][1] == left:
                    accepted[-1][1] = right
                else:
                    accepted.append([left, right])
        for left, right in accepted:
            if left > a:
                left = boundary(extract, pcm, ref, threshold, a, b, left, True)
            if right < b:
                right = boundary(extract, pcm, ref, threshold, a, b, right, False)
            length = right - left
            if length >= 2 * STEP:
                if left == a:
                    left += foreign_edge(extract, pcm, ref, threshold, a, length, True)
                if right == b:
                    right -= foreign_edge(extract, pcm, ref, threshold, b, length, False)
            if right - left < MIN_SPEECH:
                # A fragment left between rejected speakers must meet the
                # same duration requirement as a standalone speech region.
                short += max(0, right - left)
                continue
            if output and output[-1][1] == left:
                output[-1][1] = right
            else:
                output.append([left, right])
            kept += right - left
    return {
        "ok": True,
        "installed": True,
        "enrolled": True,
        "segments": output,
        "speech_ms": total // 16,
        "kept_ms": kept // 16,
        "removed_ms": (total - kept) // 16,
        "threshold": threshold,
        "uncertain_ms": uncertain // 16,
        "short_ms": short // 16,
    }


def foreign_edge(extract, pcm, ref, threshold, edge, length, entering):
    """Veto up to two 750 ms blocks masked by a longer matching window."""

    def block(i):
        start = edge + i * STEP if entering else edge - (i + 1) * STEP
        return pcm[start : start + STEP]

    def energy(i):
        return sum(x * x for x in block(i))

    # Require a clear change across equal-length probes. Short windows can
    # score low on a single speaker, so a low score alone never trims speech.
    if dot(ref, extract(block(0))) >= threshold - MARGIN:
        return 0
    second = dot(ref, extract(block(1)))
    if second > threshold + MARGIN:
        confirmed, count = 1, 1
    elif length >= 3 * STEP and dot(ref, extract(block(2))) > threshold + MARGIN:
        confirmed, count = 2, 2 if second < threshold - MARGIN else 1
    else:
        return 0

    # On a quiet onset or ending, noise can dominate just the short probe.
    # Trust the accepted full context if RMS falls below half that of the
    # confirmed interior. Never extend this protection into rejected speech.
    interior = energy(confirmed)
    for i in range(count):
        if 4 * energy(i) < interior:
            return i * STEP
    return count * STEP


def boundary(extract, pcm, ref, threshold, a, b, split, entering):
    # Refine by at most 320 ms into accepted speech. Probing outward could
    # restore an entire rejected middle window from the two adjacent sides.
    for shift in range(0, 5121, 2560):
        point = split + (shift if entering else -shift)
        lo = max(a, point - 8000)
        hi = min(b, point + 8000)
        if hi - lo >= MIN_SPEECH and dot(ref, extract(pcm[lo:hi])) >= threshold:
            return max(a, min(b, point))
    return max(a, min(b, split + (5120 if entering else -5120)))


def main():
    parser = argparse.ArgumentParser(
        description="声笺本机说话人筛选。只接受 16 kHz 单声道 S16LE PCM。"
    )
    parser.add_argument("command", choices=["status", "enroll", "match", "forget"])
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--revision")
    parser.add_argument("--threshold", type=float, default=DEFAULT)
    parser.add_argument("--segments", help="样本位置的 JSON 二元数组，左闭右开。")
    parser.add_argument("--recovered", help="仅对新检出的极轻片段额外核验声纹。")
    args = parser.parse_args()
    if args.recovered is not None and args.command != "match":
        raise ValueError(INVALID)
    if not 0.25 <= args.threshold <= 0.75:
        raise ValueError("筛选阈值应在 0.25 到 0.75 之间。")
    if args.command in ("enroll", "match"):
        limit = (30 if args.command == "enroll" else MAX_SECONDS) * SR * 2
        raw = sys.stdin.buffer.read(limit + 1)
        if not raw or len(raw) > limit or len(raw) % 2:
            raise ValueError("录音长度或格式无效。")
        pcm = array.array("h", raw)
        del raw
        ranges = parse_segments(args.segments, len(pcm))
        recovered = parse_recovered(args.recovered, ranges)
    with state.locked(args.root, write=args.command in ("enroll", "forget")) as root:
        if args.command == "status":
            return state.status(root)
        if args.command == "forget":
            state.purge(root, args.revision)
            return state.status(root, verify_files=False)
        if root is None:
            raise ValueError(state.MISSING)
        state.verify(root / state.NAME)
        profile, identity = state.profile(root)
        if args.command == "match" and not profile:
            raise ValueError("还没有录入参考声纹。")
        if (
            args.command == "match"
            and args.revision is not None
            and args.revision != state.revision_of(identity)
        ):
            raise ValueError("声纹设置刚刚变化。请重新打开面板。")
        with Extractor(root / state.NAME) as extract:
            if args.command == "enroll":
                state.unchanged(root.stat(), args.root.lstat())
                return enroll(root, extract, pcm, ranges)
            result = match(extract, pcm, ranges, profile, args.threshold, recovered=recovered)
        state.unchanged(identity, (root / state.PROFILE).lstat())
        return result


if __name__ == "__main__":
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        result = main()
    except ValueError as exc:
        result = {"ok": False, "error": str(exc)}
    except (OSError, RuntimeError, AttributeError, struct.error):
        result = {"ok": False, "error": INVALID}
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["ok"] else 1)
