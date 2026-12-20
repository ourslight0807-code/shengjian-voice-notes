"""Rebuild both synthetic WebMs offline. Pass a new directory.

Reference: Linux x86-64, eSpeak NG 1.52.0, GStreamer 1.28.2, libopus 1.6.1.
Run both sentences in order in a fresh process. Compare with bundle.PINNED.
"""

from hashlib import sha256
from pathlib import Path
import struct
import sys

TESTS = Path(__file__).resolve().parent
sys.path[:0] = [str(TESTS), str(TESTS.parent / "plugins" / "voice-notes")]
from test_voice_core import decode  # noqa: E402
from test_voice_vad import synthesize  # noqa: E402
from speech import encode  # noqa: E402

# Lead-in puts the 148 ms gain probe inside active speech in sample.webm.
CLIPS = (
    ("sample.webm", "小草长出了嫩芽。", "cmn", 106, 2435),
    ("another.webm", "小河边开满了花。", "cmn+f4", 160, 2490),
)


def fixture(text, voice, lead_ms, ms):
    # 16 kHz mono S16LE. Pad both edges without trimming any speech.
    pcm = bytes(lead_ms * 32) + synthesize(text, voice)
    if len(pcm) > ms * 32:
        raise ValueError("Unexpected synthesis duration")
    pcm = pcm.ljust(ms * 32, b"\0")
    # GStreamer writes the current DateUTC and a random TrackUID. A small
    # UID may take fewer bytes. Require the usual eight-byte layout.
    for _ in range(8):
        webm = bytearray(encode(pcm, full=True))
        header = webm.index(b"OpusHead")
        track = webm.find(b"\x73\xc5\x88", 0, header)
        if track >= 0:
            break
    else:
        raise ValueError("Unexpected WebM TrackUID")
    date = webm.index(b"\x44\x61\x88", 0, track) + 3
    track += 3
    tags = webm.rindex(b"\x12\x54\xc3\x67")
    target = webm.index(b"\x63\xc5\x88" + webm[track : track + 8], tags) + 3
    webm[date : date + 8] = bytes(8)  # Matroska epoch
    webm[track : track + 8] = webm[target : target + 8] = sha256(pcm).digest()[:8]
    if b"\x44\x89\x88" + struct.pack(">d", ms) not in webm[:header] or len(decode(webm)) != len(pcm):
        raise ValueError("Unexpected WebM duration")
    return webm


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python3 -IB tests/generate_fixtures.py NEW_DIRECTORY")
    output = Path(sys.argv[1])
    output.mkdir(mode=0o700)
    for name, text, voice, lead_ms, ms in CLIPS:
        data = fixture(text, voice, lead_ms, ms)
        with (output / name).open("xb") as stream:
            stream.write(data)
        print(sha256(data).hexdigest(), name)
