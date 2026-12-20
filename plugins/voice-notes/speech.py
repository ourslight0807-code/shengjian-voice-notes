"""Make one Opus encode of either selected speech or the entire captured input."""

import array
import base64
import json
import os
from pathlib import Path
import re
import subprocess
import sys

from storage import MAX_BYTES, MAX_MS, VoiceError
from voice_vad import segments, voice_dynamics

HERE = Path(__file__).resolve().parent
PROFILE_DIR = Path.home() / ".local" / "share" / "voice-notes-speaker"
REVISION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,58}")
SAMPLE_RATE = 16000
MIN_MATCH_SAMPLES = 550 * SAMPLE_RATE // 1000  # speaker/voiceprint.py MIN_SPEECH
PCM_SIZE = MAX_MS * 32
MAX_INPUT = 4 * ((PCM_SIZE + 2) // 3)
GST_PCM = (
    "/usr/bin/gst-launch-1.0",
    "-q",
    "fdsrc",
    "fd=0",
    "!",
    "rawaudioparse",
    "pcm-format=s16le",
    f"sample-rate={SAMPLE_RATE}",
    "num-channels=1",
    "!",
)


def request_pcm(text):
    if not isinstance(text, str) or len(text) > MAX_INPUT:
        raise VoiceError("录音超过 15 分钟，请分段录制。")
    raw = base64.b64decode(text, validate=True)
    if len(raw) % 2 or len(raw) < 32 * 150 or len(raw) > PCM_SIZE:
        raise VoiceError("有效录音太短或已中断，请重新录制。")
    return raw


def valid_revision(value):
    return isinstance(value, str) and value != "none" and REVISION.fullmatch(value) is not None


def _speaker_fields(pairs):
    # Never let a second copy of a field silently turn filtering off.
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError
    return fields


def _valid_match(info, spans):
    # The helper can join adjacent verified windows. It cannot include gaps
    # or pool fragments that were too short to verify on their own.
    selected = info.get("segments")
    if (
        info.get("installed") is not True
        or info.get("enrolled") is not True
        or not isinstance(selected, list)
    ):
        return False
    index = last = 0
    for span in selected:
        if not isinstance(span, list) or len(span) != 2:
            return False
        a, b = span
        if type(a) is not int or type(b) is not int or not last <= a < b:
            return False
        while a < b:
            while index < len(spans) and spans[index][1] <= a:
                index += 1
            if index == len(spans) or spans[index][0] > a:
                return False
            stop = min(b, spans[index][1])
            if stop - a < MIN_MATCH_SAMPLES:
                return False
            a = stop
        last = b
    # Count samples before rounding, as the matcher does. Padding added at
    # joins belongs to playback, never to these source-duration statistics.
    total = sum(b - a for a, b in spans)
    kept = sum(b - a for a, b in selected)
    removed = (total - kept) // 16
    for key, ms in (("speech_ms", total // 16), ("kept_ms", kept // 16), ("removed_ms", removed)):
        if key in info and (type(info[key]) is not int or info[key] != ms):
            return False
    for key, limit in (("short_ms", removed), ("uncertain_ms", total // 16)):
        if key in info and (type(info[key]) is not int or not 0 <= info[key] <= limit):
            return False
    return True


def speaker(command, pcm=None, spans=None, revision=None, *, recovered=()):
    # Only the explicit CLI can omit a version. An empty profile must have
    # been observed by the uninstalling window and is rechecked under lock.
    if command in ("forget", "uninstall") and not (
        valid_revision(revision) or (command == "uninstall" and revision == "none")
    ):
        raise VoiceError("请重新检查声纹状态后再确认操作。")
    if command == "match" and (not valid_revision(revision) or not spans):
        raise VoiceError("无法确认需要核对的声纹或人声分段。")
    installer = command in ("install", "status", "uninstall")
    # Let the helper distinguish a missing directory from a dangling link
    # or inaccessible path. Unknown status must never disable filtering.
    helper = "install_speaker.py" if installer else "voiceprint.py"
    argv = [
        sys.executable,
        "-I",
        "-B",
        str(HERE / "speaker" / helper),
        command,
        "--root",
        str(PROFILE_DIR),
    ]
    if revision is not None:
        argv += ["--revision", revision]
    if recovered:
        argv += ["--recovered", json.dumps(recovered, separators=(",", ":"))]
    if spans is not None:
        argv += ["--segments", json.dumps(spans, separators=(",", ":"))]
    try:
        proc = subprocess.run(
            argv,
            input=pcm or b"",
            capture_output=True,
            timeout=180 if command == "install" else 110,
        )
        info = json.loads(proc.stdout, object_pairs_hook=_speaker_fields)
    except (ValueError, OSError, RecursionError, subprocess.SubprocessError):
        raise VoiceError("声纹组件暂不可用，请检查本机组件。") from None
    if not isinstance(info, dict):
        raise VoiceError("无法确认声纹设置。")
    if info.get("ok") is not True or proc.returncode:
        raise VoiceError(str(info.get("error") or "声纹处理未完成。")[:220])
    if command == "match":
        if not _valid_match(info, spans):
            raise VoiceError("声纹筛选结果异常，未保存录音。")
        fields = ("installed", "enrolled", "segments", "removed_ms", "short_ms", "uncertain_ms")
    else:
        installed = info.get("installed")
        enrolled = info.get("enrolled")
        version = info.get("revision", "")
        size = info.get("bytes", 0)
        if (
            type(installed) is not bool
            or type(enrolled) is not bool
            or not (valid_revision(version) if enrolled else version == "")
            or type(size) is not int or size < 0
            or (command in ("install", "enroll") and not installed)
            or (command == "enroll" and not enrolled)
            or (command in ("forget", "uninstall") and enrolled)
            or (command == "uninstall" and installed)
        ):
            raise VoiceError("无法确认声纹设置。")
        fields = ("installed", "enrolled", "revision", "bytes")
    return {key: info[key] for key in fields if key in info}


def detect(pcm, *, purpose="trim", recovered=None):
    try:
        regions = segments(pcm, purpose=purpose, recovered=recovered)
    except RuntimeError:
        raise VoiceError("本机人声检测启动失败，未保存录音。请检查 ONNX Runtime。") from None
    if not regions:
        raise VoiceError("没有听到清晰人声，未生成文件。请靠近麦克风再试。")
    return regions


def enroll(pcm):
    if not 8 * 32000 <= len(pcm) <= 25 * 32000:
        raise VoiceError("请独自连续说话 10 至 15 秒。")
    return speaker("enroll", pcm, detect(pcm, purpose="enroll"))


def _peak(samples):
    return max(abs(min(samples, default=0)), abs(max(samples, default=0)))


def _speech_peak(samples):
    # Ignore a single impulsive click when estimating the reference level.
    # A lower estimate can only protect more of the existing margin.
    peaks = [_peak(samples[i : i + 160]) for i in range(0, len(samples), 160)]
    return sorted(peaks)[-2] if len(peaks) > 1 else 0


def _padded(samples, start, end):
    # Keep 80 ms on either side. Only shorten the old 200/180 ms margins
    # when the outer part is quiet even relative to nearby speech. A weak
    # consonant or breath keeps the entire margin on its side.
    a, b = max(0, start - 3200), min(len(samples), end + 2880)
    left, right = max(a, start - 1280), min(b, end + 1280)
    # Test against the peak of each adjacent 250 ms of speech. The limit
    # is at least 42 dB below that peak, capped at 96 PCM units.
    head = _speech_peak(samples[start : min(end, start + 4000)])
    tail = _speech_peak(samples[max(start, end - 4000) : end])
    if _peak(samples[a:left]) <= min(96, head // 128):
        a = left
    if _peak(samples[right:b]) <= min(96, tail // 128):
        b = right
    return a, b


def _quiet_edge(edge):
    # Count at most 100 ms in whole 10 ms steps, starting at the join.
    # 32/32768 is about -60 dBFS. Never trim actual accepted samples.
    for i in range(0, len(edge) - 159, 160):
        if _peak(edge[i : i + 160]) > 32:
            return i
    return len(edge) // 160 * 160


def _trim_ranges(samples, regions, verified):
    """Validate detector ordering before merging the actual retained ranges."""
    last = 0
    ranges = []
    for start, end in regions:
        if not (type(start) is int and type(end) is int and last <= start < end <= len(samples)):
            raise VoiceError("人声分段异常，未写入文件。")
        last = end
        # Never reinsert a rejected speaker via silence padding.
        ranges.append((start, end) if verified else _padded(samples, start, end))
    if not ranges:
        raise VoiceError("没听到和声纹匹配的语音。请靠近麦克风，多说几秒。")
    # Adaptive margins can put a later interval's left edge first.
    merged = []
    for a, b in sorted(ranges):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def trim(pcm, regions, verified=False):
    samples = memoryview(pcm).cast("h")
    n = len(samples)
    merged = _trim_ranges(samples, regions, verified)
    # Reserve space for all accepted audio before adding synthetic silence.
    remaining = max(0, PCM_SIZE // 2 - sum(b - a for a, b in merged))
    output = bytearray()
    for i, (a, b) in enumerate(merged):
        chunk = array.array("h", pcm[a * 2 : b * 2])
        # 4 ms taper avoids clicks at joins, without fading whole syllables.
        width = min(len(chunk) // 3, 64)
        for j in range(width):
            if a:
                chunk[j] = int(chunk[j] * j / width)
            if b < n:
                chunk[-j - 1] = int(chunk[-j - 1] * j / width)
        if i and verified:
            # Keep up to 100 ms, crediting quiet already present on each
            # accepted edge. Read neither the gap nor rejected speech.
            prev_a, prev_b = merged[i - 1]
            tail = _quiet_edge(samples[max(prev_a, prev_b - 1600) : prev_b][::-1])
            head = _quiet_edge(samples[a : min(b, a + 1600)])
            gap = min(remaining, max(0, 1600 - tail - head))
            remaining -= gap
            output.extend(bytes(2 * gap))
        output.extend(chunk.tobytes())
    return bytes(output)


def _gain_breaks(values):
    # Eight 10 ms frames with peak <= 32 and RMS <= 4 can start on any
    # sample. Track each phase independently without rounding a pause up.
    frame = 160
    quiet = [0] * frame
    start = None
    energy = 0
    for end, value in enumerate(values, 1):
        if value > 32 or value < -32:
            start, energy = end, 0
            continue
        if start is None:
            # Do not create a new gain region for a sub-threshold floor.
            if -16 <= value <= 16:
                continue
            start = end - 1
        energy += value * value
        size = end - start
        if size < frame:
            continue
        if size > frame:
            old = values[end - frame - 1]
            energy -= old * old
        phase = size % frame
        if energy > 16 * frame:
            quiet[phase] = 0
            continue
        # The first complete window in each phase resets its old count.
        quiet[phase] = 1 if size < 2 * frame else quiet[phase] + 1
        if quiet[phase] == 8:
            yield end - 4 * frame
            start, energy = None, 0


def _boost(raw):
    # Use only selected, filtered audio. Counting quiet by peak alone can
    # split a very faint vowel. Require 80 ms of both low peak and low RMS.
    values = memoryview(raw).cast("h")
    bounds = [0, *_gain_breaks(values), len(values)]
    # Measure the exact intervals, including both halves of every split.
    # One gain per part. Normal speech, tones and clicks keep the 4x cap.
    parts = [values[a:b] for a, b in zip(bounds, bounds[1:])]
    peaks = [_peak(part) for part in parts]
    common = max(1, min(4, 15000 / max(1, max(peaks))))
    gains = []
    for part, p in zip(parts, peaks):
        gain = max(common, min(4, 2000 / p)) if p > 32 else 1
        # Brief isolated words with speech-like dynamics may need more.
        # Target at most -24 dBFS peak, with a single 16x absolute cap.
        if 16 < p < 500 and len(part) <= 2 * SAMPLE_RATE and voice_dynamics(part):
            gain = min(16, 2000 / p)
        gains.append(gain)
    if max(gains) == 1:
        return raw
    output = bytearray()
    for part, gain in zip(parts, gains):
        if gain == 1:
            output.extend(part.cast("B"))
        else:
            output.extend(array.array("h", (round(v * gain) for v in part)).tobytes())
    return bytes(output)


def denoise(raw):
    """Optional, local WebRTC filter. Only pass it already selected speech."""
    # At 16 kHz the filter consumes whole 10 ms blocks and delays audio by
    # 96 samples. Flush the final partial block and delay, then restore the
    # original sample count. Never discard a take if the filter is absent.
    frame_bytes, delay_bytes = 160 * 2, 96 * 2
    padded = raw + bytes((-len(raw) % frame_bytes) + frame_bytes)
    argv = [
        *GST_PCM,
        "webrtcdsp",
        "echo-cancel=false",
        "gain-control=false",
        "high-pass-filter=true",
        "noise-suppression=true",
        "noise-suppression-level=low",
        "!",
        "fdsink",
        "fd=1",
    ]
    try:
        data = subprocess.run(
            argv, input=padded, capture_output=True, timeout=12, check=True
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return raw
    if len(data) != len(padded):
        return raw
    clean = data[delay_bytes : delay_bytes + len(raw)]
    return clean if any(clean) else raw


def encode(raw, *, full=False):
    argv = [
        *GST_PCM,
        "opusenc",
        "audio-type=generic" if full else "audio-type=voice",
        "bitrate=24000" if full else "bitrate=13000",
        "bitrate-type=vbr",
        "complexity=10",
        "frame-size=20" if full else "frame-size=60",
        "dtx=false",
        "bandwidth=wideband",
        "!",
        "webmmux",
        "streamable=false",
        # Fewer index entries, identical Opus packets and seekable playback.
        "writing-app=VN",
        "min-index-interval=5000000000",
        "min-cluster-duration=5000000000",
        "!",
        "fdsink",
        "fd=1",
    ]
    try:
        with os.fdopen(os.memfd_create("voice-encoded"), "w+b") as stream:
            subprocess.run(
                argv, input=raw, stdout=stream, stderr=subprocess.PIPE, timeout=28, check=True
            )
            stream.seek(0)
            data = stream.read(MAX_BYTES + 1)
    except (OSError, subprocess.SubprocessError):
        raise VoiceError("无法编码录音，请检查 GStreamer 和 Opus 支持。") from None
    if not 100 < len(data) <= MAX_BYTES or b"OpusHead" not in data[:8192]:
        raise VoiceError("压缩失败，请留在当前页面重试。")
    return data


def _selected_speech(pcm, profile):
    recovered = [] if profile else None
    regions = detect(pcm, purpose="match" if profile else "trim", recovered=recovered)
    stats = {}
    if profile:
        # Match the 550 ms minimum in speaker/voiceprint.py. Do not join
        # unrelated voices or retry without verification to meet the limit.
        if all(end - start < MIN_MATCH_SAMPLES for start, end in regions):
            raise VoiceError("每段语音都太短，无法核对声纹。请连续说几秒再试。")
        match = speaker("match", pcm, regions, profile, recovered=recovered)
        regions = match["segments"]
        stats = {key: match.get(key, 0) for key in ("removed_ms", "short_ms", "uncertain_ms")}
    return _boost(denoise(trim(pcm, regions, profile))), stats


def process(pcm, profile, *, full=False):
    if type(full) is not bool:
        raise VoiceError("录音模式无效。")
    if profile is not False and not valid_revision(profile):
        raise VoiceError("无法确认声纹设置。")
    # In full mode the revision still guards against a settings race. Never
    # send PCM to the matcher, VAD, denoiser or gain stage on this path.
    state = speaker("status")
    if (state["revision"] if state["enrolled"] else False) != profile:
        raise VoiceError("声纹设置刚刚变化，未保存本段。请检查后重新录制。")
    if state["enrolled"] and state.get("installed") is False:
        raise VoiceError("声纹仍在，缺少组件。请先恢复声纹组件再重试。")
    selected, stats = (pcm, {}) if full else _selected_speech(pcm, profile)
    points = memoryview(selected).cast("h")
    bars = []
    # A zero preview in a full take means every captured sample was zero.
    # Inspect the input without mutating or rejecting even a silent take.
    stride = 1 if full else 4
    for k in range(56):
        block = points[k * len(points) // 56 : (k + 1) * len(points) // 56 : stride]
        level = _peak(block)
        bars.append(min(100, round((level / 32768) ** 0.5 * 130)))
    data = encode(selected, full=True) if full else encode(selected)
    return data, round(len(selected) / 32), stats, bars
