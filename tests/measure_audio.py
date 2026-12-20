"""Offline signal regressions on synthetic fixtures. No hardware or account."""

from array import array
from contextlib import ExitStack
from hashlib import sha256
import math
from pathlib import Path
from random import Random
from statistics import correlation
import sys
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS), str(TESTS.parent / "plugins" / "voice-notes")]
from test_voice_core import decode  # noqa: E402
import speech  # noqa: E402


def envelope(pcm):
    values = memoryview(pcm).cast("h")
    return [
        math.sqrt(sum(v * v for v in values[i : i + 320]) / 320)
        for i in range(0, len(values) - 319, 320)
    ]


def mean_square(pcm):
    values = memoryview(pcm).cast("h")
    return sum(x * x for x in values) / len(values)


def measure(name, pcm, low, high):
    # Capture the encoder input for comparison. Do not inspect a real profile
    # even when a developer runs this script outside the disposable test home.
    with (
        patch.object(speech, "speaker", return_value={"enrolled": False}),
        patch.object(speech, "encode", wraps=speech.encode) as encoder,
    ):
        webm, kept, _, _ = speech.process(pcm, False)
    before = encoder.call_args.args[0]
    after = decode(webm)
    decoded_ms = round(len(after) / 32)
    if len(after) != len(before) or decoded_ms != kept or not low <= kept <= high:
        raise AssertionError("Unexpected retained duration or decoded sample count")
    if len(webm) > 700 + 2.3 * kept:
        raise AssertionError("Unexpected size for fixed voice fixture")
    # Correlation alone accepts uniform attenuation. Allow about 3 dB
    # of codec variation, and require at least 2x RMS gain end to end on
    # the fixed quiet take. Neither check measures individual syllables.
    source_power = mean_square(before)
    decoded_power = mean_square(after)
    if not 0 < source_power / 2 < decoded_power < source_power * 2:
        raise AssertionError("Unexpected encode/decode power change")
    if name == "quiet" and decoded_power < 4 * mean_square(pcm):
        raise AssertionError("Insufficient gain on the quiet fixture")
    # Energy over 20 ms frames catches gross timing or gain-envelope errors.
    # This does not test recognition or prove that VAD retained every word.
    similarity = correlation(envelope(before), envelope(after))
    if not 0.97 <= similarity <= 1:
        raise AssertionError("Unexpected encode/decode envelope mismatch")
    print(
        "PASS AUDIO",
        name,
        round(len(pcm) / 32),
        kept,
        decoded_ms,
        len(webm),
        round(similarity * 10000),
    )


def measure_gain(pcm):
    # An active 148 ms slice of sample.webm. Both endpoints exceed the
    # quiet peak limit, so the gap has an exact length down to one sample.
    active = memoryview(pcm).cast("h")[1400 * 16 : 1548 * 16]
    word = array("h", (round(x / 160) for x in active))
    if min(abs(word[0]), abs(word[-1])) <= 32 or max(map(abs, word)) > 125:
        raise AssertionError("Unexpected level at the synthetic gain boundary")
    boosted = array("h", (16 * x for x in word))
    rng = Random(76311)
    noise = array("h", (rng.randint(-24000, 24000) for _ in range(1600)))
    noise[0], noise[-1] = -32768, 32767
    # Check peak and RMS independently. A single 33-unit impulse has low
    # RMS, while a steady 5-unit signal has a low peak but too much energy.
    impulse = array("h", [0]) * 1280
    impulse[640] = 33
    for gap, expected in (
        (array("h", [0]) * 1279, word),
        (array("h", [0]) * 1280, boosted),
        (array("h", [4, -4]) * 640, boosted),
        (array("h", [0]) * 1281, boosted),
        (array("h", [5, -5]) * 800, word),
        (impulse, word),
    ):
        for offset in (0, 1, 79, 159):
            prefix = bytes(offset * 2)
            for head in (True, False):
                take = word + gap + noise if head else noise + gap + word
                data = speech._boost(prefix + take.tobytes())
                out = memoryview(data)[len(prefix):].cast("h")
                soft = out[:len(word)] if head else out[-len(word):]
                loud = out[-len(noise):] if head else out[:len(noise)]
                if len(out) != len(take) or soft != expected or loud != noise:
                    raise AssertionError(
                        f"Gain mismatch at gap={len(gap)}, peak={max(map(abs, gap))}, "
                        f"offset={offset}, head={head}"
                    )


def run():
    from maintenance.bundle import PINNED

    def fixture(name):
        data = (TESTS / name).read_bytes()
        if sha256(data).hexdigest() != PINNED["tests/" + name]:
            raise ValueError("Unexpected test input")
        return decode(data)

    first = fixture("sample.webm")
    second = fixture("another.webm")
    measure_gain(first)
    measure("speech", first, 2000, 2435)
    measure("quiet", array("h", (v // 16 for v in array("h", first))).tobytes(), 1900, 2435)
    measure("pause", first + bytes(4 * 32000) + second, 4100, 5600)


# Latin identifiers keep the outward-facing summary independent of the text.
# Two synthetic Mandarin voices, ten short words each. All PCM stays in memory.
EDGE_CASES = (
    (
        "cmn",
        "现在不要做这件事。",
        ("不", "也别", "停", "九", "两", "取消", "好", "改", "周四", "别动"),
        (150, 250, 500, 1000),
    ),
    (
        "cmn+f4",
        "我们需要再商量一下。",
        ("别", "不要", "留着", "十七", "六点", "等等", "不行", "对", "五", "改成八"),
        (120, 320, 660, 920),
    ),
)


def word_energy(clip, regions, left, right):
    """Input energy inside unverified trim ranges before tapers, DSP or codec."""
    samples = memoryview(clip).cast("h")
    total = sum(x * x for x in samples[left:right])
    if not total:
        raise AssertionError("Missing synthetic word")
    kept = 0
    if not regions:
        return 0.0
    for a, b in speech._trim_ranges(samples, regions, False):
        if a < right and b > left:
            kept += sum(x * x for x in samples[max(a, left) : min(b, right)])
            # The actual trim merges overlapping margins. Never count twice.
            left = max(left, b)
        if left >= right:
            break
    return kept / total


def measure_edges():
    import voice_vad
    from test_voice_vad import synthesize

    scores = {"head": [], "tail": []}
    # _detect_with starts each take with fresh h/c. Reuse only the weights.
    with ExitStack() as stack:
        ort = voice_vad._Ort(stack)
        for voice, phrase, words, pauses in EDGE_CASES:
            body = synthesize(phrase, voice)
            for word in words:
                raw = memoryview(synthesize(word, voice)).cast("h")
                for scale in (1, 4, 8, 16, 32, 64, 96, 128):
                    soft = array("h", (round(value / scale) for value in raw)).tobytes()
                    for gap in pauses:
                        pause = bytes(gap * 32)
                        for pos in scores:
                            first = pos == "head"
                            clip = soft + pause + body if first else body + pause + soft
                            begin = 0 if first else (len(body) + len(pause)) // 2
                            regions = voice_vad._detect_with(clip, ort)
                            share = word_energy(clip, regions, begin, begin + len(raw))
                            scores[pos].append(share)
    # Always report both positions, even on regression, without the audio.
    passed = True
    for pos, values in scores.items():
        high = sum(v >= 0.98 for v in values)
        ok = high == len(values) == 640
        print(
            "PASS EDGES" if ok else "FAIL EDGES",
            pos, len(values), high, sum(v < 0.05 for v in values),
            flush=True,
        )
        passed &= ok
    if not passed:
        raise AssertionError("Expected at least 98% energy for each fixed synthetic word")


def _stage_model(source, root, installer):
    """Read just the three pinned binaries. The neighboring user profile is never opened."""
    import os

    if source.name != installer.NAME or not source.is_absolute() or source.resolve() != source:
        raise ValueError("Unexpected component directory")
    installer.private(source.lstat(), True)
    dest = root / installer.NAME
    dest.mkdir(mode=0o700)
    for name, (size, digest) in installer.FILES.items():
        with os.fdopen(os.open(source / name, installer.READ), "rb") as f:
            info = os.fstat(f.fileno())
            installer.private(info)
            if info.st_size != size:
                raise ValueError("Invalid component length")
            data = f.read(size)
        if sha256(data).hexdigest() != digest:
            raise ValueError("Invalid component hash")
        with os.fdopen(os.open(dest / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(data)
    installer.verify(dest)


def measure_speaker():
    """Optional offline check. Enroll only generated speech, always in a new directory."""
    import os
    from tempfile import TemporaryDirectory
    from test_speaker import installer
    from test_voice_vad import synthesize

    with TemporaryDirectory(prefix="vn-check-") as temp:
        root = Path(temp)
        try:
            _stage_model(Path(os.environ.get("VOICE_VERIFY_COMPONENT", "")), root, installer)
        except (OSError, RuntimeError, ValueError):
            raise SystemExit(4) from None
        # The patch applies even if this script runs outside the usual test HOME.
        with patch.object(speech, "PROFILE_DIR", root):
            reference = synthesize(
                "先去图书馆找那两本书，星期四再到楼下拿资料。天气晴朗，我们下午一起去公园走走。",
                "cmn",
            )
            revision = speech.enroll(reference)["revision"]
            body = synthesize("今天下午三点，楼下见。不要坐电梯，改走楼梯。", "cmn")
            _, base, _, _ = speech.process(body, revision)
            for case, voice, word in (
                ("own", "cmn", "改成八"),
                ("other", "cmn+f4", "改成八"),
                ("short", "cmn", "不"),
            ):
                raw = memoryview(synthesize(word, voice)).cast("h")
                soft = array("h", (round(v / 128) for v in raw)).tobytes()
                clip = body + bytes(11200) + soft
                with patch.object(speech, "speaker", wraps=speech.speaker) as probe:
                    webm, kept, stats, _ = speech.process(clip, revision)
                call = probe.call_args
                if call.args[0] != "match" or not call.kwargs.get("recovered"):
                    raise AssertionError("Expected an independent speaker recheck")
                if round(len(decode(webm)) / 32) != kept:
                    raise AssertionError("Speaker check duration mismatch")
                # VAD can shift the last boundary slightly when silence is added.
                extra = kept - base
                if case == "own":
                    ok = 600 <= extra <= 1400 and not stats["removed_ms"]
                elif case == "short":
                    ok = abs(extra) <= 100 and stats["short_ms"] > 0
                else:
                    ok = abs(extra) <= 100 and stats["removed_ms"] >= 550 and not stats["short_ms"]
                if not ok:
                    raise AssertionError("Unexpected synthetic speaker decision")
                # The identical input in a full take must retain even the
                # shortest correction and any other voices. Never match PCM.
                with (
                    patch.object(speech, "speaker", wraps=speech.speaker) as probe,
                    patch.object(speech, "encode", wraps=speech.encode) as encoder,
                ):
                    entire, duration, flags, _ = speech.process(clip, revision, full=True)
                probe.assert_called_once_with("status")
                encoder.assert_called_once_with(clip, full=True)
                decoded = decode(entire)
                if flags or duration != round(len(clip) / 32) or len(decoded) != len(clip):
                    raise AssertionError("Full recording did not preserve the timeline")
                original = sum(x * x for x in memoryview(soft).cast("h"))
                measured = sum(x * x for x in memoryview(decoded)[-len(soft):].cast("h"))
                if not 0 < original / 2 < measured < original * 2:
                    raise AssertionError("Full recording lost the soft word")
                print("PASS MATCH", case, extra)


if __name__ == "__main__":
    sys.path.insert(0, str(TESTS.parent))
    if sys.argv[1:] == ["--edges"]:
        measure_edges()
    elif sys.argv[1:] == ["--speaker"]:
        measure_speaker()
    elif not sys.argv[1:]:
        run()
    else:
        raise SystemExit(2)
