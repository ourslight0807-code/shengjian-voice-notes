"""Local 16 kHz mono signed little-endian PCM speech detection, no Python packages.

Silero VAD v6.3, see LICENSE.silero.txt.  The only native dependency is the
system's ONNX Runtime shared library. Inference is isolated from the MCP
server; audio is piped in RAM, never persisted by this module.
"""

from __future__ import annotations

from array import array
from bisect import bisect_left
from contextlib import ExitStack
import ctypes as c
import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys

_MODEL = Path(__file__).resolve().with_name("silero_vad_16k_sequence.onnx")
_SHA = "b8918bcf4e9e13870dd43a6eda22ab4faaa0afcb22b9c7cd6bc85900d30cffca"
_MAX_SIZE = 930 * 16000 * 2
_FRAME = 512  # 32 ms
_BATCH = 256  # bound native inference memory for long recordings
_MAX_RECOVERY = 28800  # one 1.8 s speaker verification window
_QUIET_PEAK = 1536  # peak limit for a faint speech candidate
_KEEP = 0.25
_GAP = 5  # consecutive frames below _KEEP to separate regions


class _Ort:
    """Narrow bindings for the stable OrtApi v16 ABI in onnxruntime_c_api.h.

    Indices are offsetof(struct OrtApi, member) / sizeof(void *), verified
    against ONNX Runtime 1.23.2. Use only system directories, not the cwd.
    """

    def __init__(self, stack):
        if sys.byteorder != "little":
            raise RuntimeError("需要小端系统。")
        p, s, i = c.c_void_p, c.c_size_t, c.c_int
        for root in (
            "/usr/lib/x86_64-linux-gnu",
            "/usr/lib/aarch64-linux-gnu",
            "/usr/lib",
            "/usr/lib64",
        ):
            for name in ("libonnxruntime.so.1.23", "libonnxruntime.so.1", "libonnxruntime.so"):
                lib = Path(root) / name
                if lib.is_file():
                    break
            else:
                continue
            break
        else:
            raise RuntimeError("未找到 ONNX Runtime。")
        self.lib = c.CDLL(str(lib))
        self.lib.OrtGetApiBase.restype = c.POINTER(p)
        self.lib.OrtGetApiBase.argtypes = []
        base = self.lib.OrtGetApiBase()
        api = c.CFUNCTYPE(c.POINTER(p), c.c_uint32)(base[0])(16)
        if not api:
            raise RuntimeError("ONNX Runtime 版本不兼容。")

        def fn(n, *types, result=p):
            return c.CFUNCTYPE(result, *types)(api[n])

        self.error = fn(2, p, result=c.c_char_p)
        self.free_error = fn(93, p, result=None)
        self.make_tensor = fn(49, p, p, s, p, s, i, p)
        self.free_tensor = fn(96, p, result=None)
        self.run = fn(9, p, p, p, p, s, p, s, p)
        model = _MODEL.read_bytes()
        if hashlib.sha256(model).hexdigest() != _SHA:
            raise RuntimeError("人声模型校验失败。")
        env, opt, self.mem, self.session = p(), p(), p(), p()
        self.check(fn(3, i, c.c_char_p, p)(3, b"voice-notes", c.byref(env)))
        stack.callback(fn(92, p, result=None), env)
        self.check(fn(10, p)(c.byref(opt)))
        stack.callback(fn(100, p, result=None), opt)
        self.check(fn(24, p, i)(opt, 1))
        self.check(fn(25, p, i)(opt, 1))
        self.check(fn(69, i, i, p)(1, 0, c.byref(self.mem)))
        stack.callback(fn(94, p, result=None), self.mem)
        self.check(fn(8, p, p, s, p, p)(env, model, len(model), opt, c.byref(self.session)))
        stack.callback(fn(95, p, result=None), self.session)

    def check(self, status):
        if status:
            try:
                raise RuntimeError(self.error(status).decode("utf-8", "replace"))
            finally:
                self.free_error(status)

    def batch(self, matrix, n, h, state):
        prob = (c.c_float * n)()
        h_next, state_next = (c.c_float * 128)(), (c.c_float * 128)()
        with ExitStack() as stack:

            def tensor(data, *shape):
                v = c.c_void_p()
                dims = (c.c_int64 * len(shape))(*shape)
                self.check(
                    self.make_tensor(self.mem, data, c.sizeof(data), dims, len(shape), 1, c.byref(v))
                )
                stack.callback(self.free_tensor, v)
                return v

            names = (c.c_char_p * 3)(b"input", b"h", b"c")
            names_out = (c.c_char_p * 3)(b"speech_probs", b"hn", b"cn")
            values = (c.c_void_p * 3)(
                tensor(matrix, n, 576), tensor(h, 1, 1, 128), tensor(state, 1, 1, 128)
            )
            outputs = (c.c_void_p * 3)(
                tensor(prob, n), tensor(h_next, 1, 1, 128), tensor(state_next, 1, 1, 128)
            )
            self.check(self.run(self.session, None, names, values, 3, names_out, 3, outputs))
        return prob[:], h_next, state_next


def _probabilities(pcm, ort):
    # The sequence model expects 64 preceding samples per 512-sample frame
    # and separate recurrent h and c tensors. Never reuse state across clips.
    h, state = (c.c_float * 128)(), (c.c_float * 128)()
    context = array("f", [0]) * 64
    samples = memoryview(pcm).cast("h")
    out = []
    for ofs in range(0, len(samples), _FRAME * _BATCH):
        chunk = samples[ofs : ofs + _FRAME * _BATCH]
        n = (len(chunk) + _FRAME - 1) // _FRAME
        signal = context + array("f", [x / 32768.0 for x in chunk])
        signal.extend([0.0] * (n * _FRAME - len(chunk)))
        context = signal[-64:]
        matrix = (c.c_float * (n * 576))()
        start = signal.buffer_info()[0]
        for i in range(n):
            c.memmove(c.byref(matrix, i * 576 * 4), start + i * _FRAME * 4, 576 * 4)
        p, h, state = ort.batch(matrix, n, h, state)
        out.extend(p)
    if not all(math.isfinite(p) and 0 <= p <= 1 for p in out):
        raise RuntimeError("无效的人声概率。")
    return out


def _regions(probs, n):
    """Return half-open speech regions, before the caller adds any padding."""
    start = last = None
    out = []
    for i, p in enumerate(probs + [0.0] * _GAP):
        if start is None:
            if p < 0.44:
                continue
            start = i
        if p >= _KEEP:
            last = i + 1
        elif i + 1 - last >= _GAP:
            if last - start >= 3 and sum(p >= 0.44 for p in probs[start:last]) >= 2:
                out.append((start * _FRAME, min(n, last * _FRAME)))
            start = last = None
    return out


def _follows_sine(samples, tolerance, stride=3):
    # A sinusoid satisfies x[t-k] + x[t+k] = a*x[t] at a fixed frequency.
    xx = yy = xy = 0
    for i in range(11, len(samples) - 11, stride):
        x, y = samples[i], samples[i - 11] + samples[i + 11]
        xx += x * x
        yy += y * y
        xy += x * y
    return not xx or yy - xy * xy / xx < tolerance * xx


def _periodic(samples):
    # A repeating electronic chime may contain multiple harmonics. Require
    # one nearly sample-exact period to persist over the entire active part.
    # Even a quiet syllable over the tone disrupts the repeat.
    peak = max(map(abs, samples), default=0)
    if peak <= 32:
        return False
    threshold = max(1, peak // 50)
    left = next(i for i, x in enumerate(samples) if abs(x) > threshold)
    right = len(samples) - next(i for i, x in enumerate(reversed(samples)) if abs(x) > threshold)
    if right - left < 1600:
        return False
    data = samples[left:right]
    # Find likely periods between 2.5 and 30 ms on ~64 sparse samples,
    # then check at full resolution. A sustained vowel still varies in pitch.
    n = min(480, len(data) // 5)
    step = (len(data) - n) // 64
    points = range(0, len(data) - n, step)
    tolerance = max(2, peak // 15)
    for lag in range(40, n + 1):
        if any(abs(data[i] - data[i + lag]) > tolerance for i in points):
            continue
        if all(abs(a - b) <= tolerance for a, b in zip(data[:-lag], data[lag:])):
            return True
    return False


def _pure_tone(samples):
    if len(samples) > 32000:
        return False
    # A brief onset or a sweep can fool VAD. Preserve the original strict
    # test, then require every active 20 ms window to behave like one sine.
    if len(samples) <= 16000:
        edge = len(samples) // 10
        if _follows_sine(samples[edge : len(samples) - edge], 0.0005, stride=7):
            return True
    if _periodic(samples):
        return True
    size = 320
    peak = max(map(abs, samples), default=0)
    hits = 0
    for i in range(0, len(samples), size):
        frame = samples[min(i, max(0, len(samples) - size)) : i + size]
        local = max(map(abs, frame))
        if not local or local * 32 < peak:
            continue
        if (local * local * len(frame) > 3 * sum(x * x for x in frame)
                or not _follows_sine(frame, 0.02)):
            return False
        hits += 1
    return hits >= 3 or not peak


def _detect(pcm, *, purpose="trim", recovered=None):
    # Reuse the same model and session for all optional short rechecks.
    # _probabilities starts each pass with fresh h/c and sample context.
    with ExitStack() as stack:
        return _detect_with(pcm, _Ort(stack), purpose=purpose, recovered=recovered)


def _detect_with(pcm, ort, *, purpose="trim", recovered=None):
    samples = memoryview(pcm).cast("h")
    probs = _probabilities(pcm, ort)
    regions = _regions(probs, len(samples))
    # A quiet first syllable can be missed with a cold recurrent state.
    # Recheck at most 512 ms of unclaimed audio with 128 ms of silent
    # context. Discard the synthetic frames before computing sample offsets.
    end = min(regions[0][0] if regions else len(samples), 16 * _FRAME)
    frames = (end + _FRAME - 1) // _FRAME
    hints = [i * _FRAME for i, p in enumerate(probs[:frames]) if p >= _KEEP]
    if frames >= 3 and hints:
        warm = _probabilities(bytes(4 * _FRAME * 2) + pcm[: end * 2], ort)[4:]
        onset = _regions(warm, end)
        if onset:
            a, b = onset[0]
            # Never widen an existing span or join a candidate to it. The
            # speaker filter must evaluate any recovered word separately.
            separate = end == len(samples) or b + _GAP * _FRAME <= end
            supported = any(a <= i < b for i in hints)
            # Limit recovery to an immediate onset peaking below -30 dBFS.
            if separate and supported and a < 4 * _FRAME and max(map(abs, samples[:b])) <= 1024:
                regions.insert(0, (a, b))
    if regions:
        # A short, quiet correction after a pause can be missed when the
        # preceding phrase was much louder. Never widen the earlier span.
        tail = _quiet_tail(samples, probs, regions[-1][1], ort)
        if tail:
            regions.append(tail)
    primary = [(a, b) for a, b in regions if not _pure_tone(samples[a:b])]
    result = _recover(
        samples, primary, ort, purpose=purpose, probs=probs if purpose == "trim" else ()
    )
    if purpose == "trim" and primary:
        result = sorted(result + _hum_corrections(samples, result, probs, ort))
        result = _recover(samples, result, ort, purpose=purpose, probs=probs, shifted=True)
        result = sorted(result + _fresh_hum_words(samples, result, probs, ort))
    if purpose == "match" and recovered is not None:
        existing = set(primary)
        recovered.extend(i for i, span in enumerate(result) if span not in existing)
    return result


def _quiet_tail(samples, probs, last, ort):
    # At most the last 64 frames (2.048 s). Require a real gap and evidence in
    # both passes. A new span still needs its own speaker verification.
    start = max(last + _GAP * _FRAME, (len(probs) - 64) * _FRAME)
    if start + 2 * _FRAME >= len(samples):
        return
    hints = [i * _FRAME for i in range(start // _FRAME, len(probs)) if probs[i] >= _KEEP]
    if not hints:
        return
    # Boost a bounded probe only for inference. The returned offsets
    # reference the unchanged capture. Silent context is never stored.
    start = max(start, hints[-1] - 20 * _FRAME)
    probe = samples[start : hints[-1] + 6 * _FRAME]
    if not 32 < max(map(abs, probe)) <= 1024:
        return
    data = bytes(4 * _FRAME * 2) + array("h", (x * 4 for x in probe)).tobytes()
    retry = _probabilities(data, ort)[4:]
    for a, b in reversed(_regions(retry, len(probe))):
        if not a <= hints[-1] - start < b:
            continue
        high = sum(p >= 0.75 for p in retry[a // _FRAME : (b + _FRAME - 1) // _FRAME])
        if high >= 2 and _changing_level(probe[a:b]):
            return start + a, start + b


def _changing_level(samples):
    # Stationary tones and sweeps can trigger both passes. Require at least
    # 60 ms of active signal with a 3 dB spread across its middle half.
    power = [
        sum(x * x for x in samples[i : i + 160])
        for i in range(0, len(samples) - 159, 160)
    ]
    if not power:
        return False
    peak = max(power)
    active = sorted(x for x in power if x * 100 > peak)
    n = len(active)
    return n >= 6 and active[3 * n // 4] > 2 * active[n // 4]


def voice_dynamics(samples):
    """Conservative secondary gate, never a voice or speaker decision on its own.

    Measure 20 ms frames no more than 15 dB below the local maximum.
    A fading sine can have ample level variation, but its peak/RMS ratio
    stays close to sqrt(2). Require both modulation and a varied waveform.
    """
    levels = []
    for i in range(0, len(samples) - 319, 320):
        frame = samples[i : i + 320]
        energy = sum(x * x for x in frame)
        if energy:
            levels.append((energy, 320 * max(map(abs, frame)) ** 2 / energy))
    if not levels:
        return False
    floor = max(levels)[0] / 32
    active = [pair for pair in levels if pair[0] > floor]
    n = len(active)
    if n < 5:
        return False
    power, crest_sq = map(sorted, zip(*active))
    return (
        power[4 * n // 5] > 1.5 * power[n // 5]
        and crest_sq[n // 2] > 4
        and crest_sq[3 * n // 4] > 6
    )


def _bursts(power, floor, gap, longest):
    """Groups above a local RMS threshold with up to gap - 1 quiet frames."""
    start = None
    for i, value in enumerate(power):
        if value > floor:
            if start is None:
                start = i
            end = i + 1
        elif start is not None and i + 1 - end >= gap:
            if 10 <= end - start <= longest and max(power[start:end]) > 1.8 * floor:
                yield start, end
            start = None


def _quiet_candidates(samples, *, close_words=False, lowest_only=False):
    # From near-silence to a quiet room (-78 to -54 dBFS). Keep syllables
    # together over brief gaps. If a loud phrase masks a nearby soft word,
    # try the shorter separation before raising the noise floor.
    step = 160
    power = [
        sum(x * x for x in samples[i : i + step])
        for i in range(0, len(samples), step)
    ]
    longest = _MAX_RECOVERY // step
    gaps = (24, 16, 10)
    power.extend([0] * max(gaps))
    # Each original frame may belong to just one candidate, even if it
    # clears several gates. This bounds work without starving later words.
    checked = bytearray(len(power))
    seen = set()
    gates = (4, 6, 8, 10, 12, 14, 16, 18, 20, 24, 28, 32, 40, 48, 56, 64)
    passes = [(gate, gaps) for gate in (gates[:1] if lowest_only else gates)]
    if close_words:
        # A loud neighbour within 100 ms can mask a quiet word by pushing
        # their combined peak over the limit. Only after every usual pass,
        # try separating them at 20 ms of near-silence. Keep both VAD checks.
        passes.append((4, (2,)))
    for gate, separations in passes:
        for gap in separations:
            for start, end in _bursts(power, step * gate * gate, gap, longest):
                if (start, end) in seen or any(checked[start:end]):
                    continue
                seen.add((start, end))
                a, b = start * step, min(end * step, len(samples))
                peak = max(map(abs, samples[a:b]))
                if not 32 < peak <= _QUIET_PEAK:
                    continue
                if (
                    gap < gaps[-1]
                    and max(map(abs, samples[max(0, a - 1600) : a]), default=0) <= _QUIET_PEAK
                    and max(map(abs, samples[b : b + 1600]), default=0) <= _QUIET_PEAK
                ):
                    continue
                if voice_dynamics(samples[a:b]):
                    checked[start:end] = bytes([1]) * (end - start)
                    yield a, b, peak


def _confirmed(samples, peak, ort):
    # Shift the analysis grid by half a frame and target two levels. At
    # peaks 33..93 both gains reach the 64x cap. The grids and recurrent
    # states remain independent. Never send probe PCM to the speaker matcher.
    passes = []
    for shift, target in ((4 * _FRAME, 6000), (3 * _FRAME + _FRAME // 2, 12000)):
        gain = min(64, target // peak)
        data = bytes(2 * shift) + array("h", (v * gain for v in samples)).tobytes()
        probs = _probabilities(data, ort)
        hits = []
        for a, b in _regions(probs, len(data) // 2):
            left = max(a, shift)
            high = sum(p >= 0.8 for p in probs[left // _FRAME : (b + _FRAME - 1) // _FRAME])
            if high >= 3 and b - left >= 3 * _FRAME:
                hits.append((left - shift, b - shift))
        if not hits:
            return []
        passes.append(hits)
    return [
        (max(a, c), min(b, d))
        for a, b in passes[0]
        for c, d in passes[1]
        if min(b, d) - max(a, c) >= 3 * _FRAME
    ]


def _has_hiss(edge):
    # A quiet margin with rapid changes suggests broadband background hiss.
    # Exclude silence, low hum and loud neighbours before another model pass.
    if len(edge) < 320:
        return False
    energy = sum(x * x for x in edge)
    return (
        4**2 * len(edge) < energy <= 64**2 * len(edge)
        and sum((x - y) ** 2 for x, y in zip(edge, edge[1:])) > energy
    )


def _smooth_probe(samples):
    # A centred seven-sample average attenuates hiss without moving offsets.
    # Keep all three endpoint samples on each side rather than adding zeros.
    out = array("h", samples[:3])
    total = sum(samples[:6])
    for first, last in zip(samples, samples[6:]):
        total += last
        out.append((total + 3) // 7)
        total -= first
    out.extend(samples[-3:])
    return out


def _has_hum(edge):
    # At least 40 ms of quiet, slowly varying background, excluding DC.
    if len(edge) < 640:
        return False
    energy = sum(x * x for x in edge)
    return (
        20**2 * len(edge) <= energy <= 128**2 * len(edge)
        and min(edge) < 0 < max(edge)
        and 32 * sum((x - y) ** 2 for x, y in zip(edge, edge[1:])) <= energy
    )


def _hum_probe(samples):
    # Subtract a centred 63-sample average on an inference copy only.
    padded = array("h", [samples[0]]) * 31 + array("h", samples) + array("h", [samples[-1]]) * 31
    total = sum(padded[:62])
    out = array("h")
    for i, value in enumerate(samples):
        total += padded[i + 62]
        out.append(max(-32768, min(32767, value - (total + 31) // 63)))
        total -= padded[i]
    return out


def _hum_corrections(samples, spans, probs, ort):
    """Search unclaimed gaps only, with evidence from the original recording."""
    additions = []
    left = 0
    for right, following in [*spans, (len(samples), len(samples))]:
        # At most 1.8 s on each side of a first-pass hint. Never rescan
        # samples from an earlier probe or borrow an accepted interval.
        cursor = left
        for i in range((left + _FRAME - 1) // _FRAME, (right + _FRAME - 1) // _FRAME):
            if i * _FRAME < cursor or probs[i] < 0.05:
                continue
            start = max(cursor, i * _FRAME - _MAX_RECOVERY)
            cursor = min(right, i * _FRAME + _MAX_RECOVERY)
            part = samples[start:cursor]
            if not any(_has_hum(part[k : k + 1280]) for k in range(0, len(part), 1280)):
                continue
            # The usual dynamics and two independent VAD passes must agree.
            # Check hum immediately beside the proposed word as well.
            for a, b in _recover(_hum_probe(part), [], ort, purpose="trim"):
                if not (_has_hum(part[max(0, a - 1280) : a]) or _has_hum(part[b : b + 1280])):
                    continue
                if max(map(abs, part[a:b])) > _QUIET_PEAK:
                    continue
                lo, hi = (start + a) // _FRAME, (start + b + _FRAME - 1) // _FRAME
                if any(p >= 0.05 for p in probs[lo:hi]):
                    additions.append((start + a, start + b))
        left = following
    return additions


def _fresh_hum_words(samples, spans, probs, ort):
    # A preceding loud phrase can depress the original scores throughout
    # a quiet word. Reset the recurrent state on unmodified audio only.
    additions = []
    left = 0
    for right, following in [*spans, (len(samples), len(samples))]:
        for start in range(left, right, 2 * _MAX_RECOVERY):
            part = samples[start : min(right, start + 2 * _MAX_RECOVERY)]
            if len(part) < 3 * _FRAME or not _has_hum(part[:1280]):
                continue
            lo, hi = start // _FRAME, (start + len(part) + _FRAME - 1) // _FRAME
            if not any(sum(probs[i : i + 3]) >= 0.05 for i in range(lo, hi - 2)):
                continue
            # Demand a stronger hint after reset, then both usual VAD
            # confirmations. Neither pass can extend an accepted region.
            fresh = _probabilities(part.tobytes(), ort)
            hints = [p if p >= _KEEP else 0.0 for p in fresh]
            for a, b in _hum_corrections(part, [], hints, ort):
                lo, hi = (start + a) // _FRAME, (start + b + _FRAME - 1) // _FRAME
                if sum(probs[lo:hi]) >= 0.05:
                    additions.append((start + a, start + b))
        left = following
    return additions


def _recover(samples, initial, ort, *, purpose, probs=(), shifted=False):
    """Fill only unclaimed intervals. Never change an existing speaker window."""
    if purpose == "enroll":
        return initial
    spans = list(initial)
    close_words = purpose == "trim" and bool(initial)
    # A 5 ms offset changes both the energy and the dynamics windows.
    # Try it only after ordinary trimming, with evidence on the original grid.
    offset = 80 if shifted and close_words else 0
    for a, b, peak in _quiet_candidates(samples[offset:], close_words=close_words, lowest_only=bool(offset)):
        if offset:
            a, b = a + offset, b + offset
            if not any(p >= 0.05 for p in probs[a // _FRAME : (b + _FRAME - 1) // _FRAME]):
                continue
        i = bisect_left(spans, (a,))
        if i and spans[i - 1][1] > a:
            i -= 1
        j = bisect_left(spans, (b,))
        if purpose == "match" and j > i:
            continue
        if any(l - 1280 <= a and r + 1280 >= b for l, r in spans[max(0, i - 1) : j + 1]):
            continue
        # For ordinary trimming only, 80 ms of real context lets the model
        # settle before a weak initial consonant. Discard every sample of that
        # context when mapping hits back. Speaker probes stay isolated.
        start, end = a, b
        if purpose == "trim":
            lo, hi = max(0, a - 1280), min(len(samples), b + 1280)
            if max(map(abs, samples[lo:a]), default=0) <= peak:
                start = lo
            if max(map(abs, samples[b:hi]), default=0) <= peak:
                end = hi
        probe = samples[start:end]
        hits = _confirmed(probe, peak, ort)
        if (
            purpose == "trim" and not hits
            and any(p >= 0.05 for p in probs[a // _FRAME : (b + _FRAME - 1) // _FRAME])
            and (_has_hiss(samples[start:a]) or _has_hiss(samples[b:end]))
        ):
            # One retry only with a hint in the original audio and noisy
            # margins. Same two checks, only offsets into original PCM.
            hits = _confirmed(_smooth_probe(probe), peak, ort)
        additions = []
        for left, right in hits:
            x, y = max(a, start + left), min(b, start + right)
            # Preserve the original anchors for adaptive trim margins.
            # Very short uncovered pieces already lie in those margins.
            for l, r in spans[i:j]:
                if l >= y:
                    break
                if r <= x:
                    continue
                if l - x > 1280:
                    additions.append((x, l))
                x = max(x, r)
            if y - x > 1280:
                additions.append((x, y))
        if additions:
            spans[i:j] = sorted(spans[i:j] + additions)
    return spans


def segments(pcm: bytes, *, purpose="trim", recovered=None) -> list[tuple[int, int]]:
    """Return ordered (start, end) 16 kHz sample offsets, end exclusive.

    For speaker matching, supply an empty recovered list. It receives the
    indices of extra intervals requiring stronger evidence. Never discard it.
    [] signals no detected speech. A failed detector raises RuntimeError so
    callers can avoid silently treating background audio as verified speech.
    """
    if purpose not in ("trim", "match", "enroll"):
        raise ValueError("未知的人声分段用途。")
    if purpose == "match" and (type(recovered) is not list or recovered):
        raise ValueError("未指定空的声纹复核列表。")
    if not isinstance(pcm, bytes) or len(pcm) % 2 or len(pcm) > _MAX_SIZE:
        raise ValueError("请提供 16 kHz 单声道、16 位小端 PCM，最长 930 秒。")
    if not pcm:
        return []
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--worker", purpose],
            input=pcm,
            stdout=subprocess.PIPE,
            # Some ORT builds emit long schema diagnostics even on success.
            # The caller uses the exit status and the validated spans only.
            stderr=subprocess.DEVNULL,
            timeout=5 + len(pcm) / 1600000,
            env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "OMP_NUM_THREADS": "1"},
            check=True,
        )
        result, marks = json.loads(proc.stdout)
        if not isinstance(result, list) or not isinstance(marks, list):
            raise ValueError()
        spans = [(a, b) for a, b in result]
        edge = 0
        for a, b in spans:
            if type(a) is not int or type(b) is not int or not edge <= a < b <= len(pcm) // 2:
                raise ValueError()
            edge = b
        if purpose == "match":
            if (any(type(i) is not int or not 0 <= i < len(spans) for i in marks)
                    or marks != sorted(set(marks))
                    or any(spans[i][1] - spans[i][0] > _MAX_RECOVERY for i in marks)):
                raise ValueError()
            recovered.extend(marks)
        elif marks:
            raise ValueError()
        return spans
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, RecursionError) as exc:
        raise RuntimeError("本机人声检测不可用，请检查 ONNX Runtime 和声笺模型。") from exc


if __name__ == "__main__" and sys.argv[1:2] == ["--worker"]:
    if len(sys.argv) != 3 or sys.argv[2] not in ("trim", "match", "enroll"):
        sys.exit(2)
    data = sys.stdin.buffer.read(_MAX_SIZE + 1)
    if len(data) > _MAX_SIZE or len(data) % 2:
        sys.exit(2)
    marks = []
    spans = _detect(data, purpose=sys.argv[2], recovered=marks)
    print(json.dumps([spans, marks]))
