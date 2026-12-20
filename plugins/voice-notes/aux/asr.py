#!/usr/bin/env python3
"""One local WebM or Ogg/Opus clip on stdin, JSON on stdout. No microphone or network."""

import argparse
import array
import contextlib
import importlib.util
import json
import math
import os
from pathlib import Path
import resource
import subprocess
import sys

sys.dont_write_bytecode = True
if __package__:
    from . import install_asr
else:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import install_asr
    finally:
        sys.path.pop(0)

RATE = 16000
MAX_SECONDS = 930
MAX_BYTES = 6 * 1024 * 1024


def cap_decoder():
    maximum = (MAX_SECONDS + 1) * RATE * 4
    resource.setrlimit(resource.RLIMIT_FSIZE, (maximum, maximum))


def decoder_env():
    # With HOME unset GLib can recover a real profile from the password database.
    # Avoid loading user plugins or reading/writing a personal GStreamer registry.
    return {
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "HOME": "/nonexistent",
        "XDG_DATA_HOME": "/nonexistent",
        "XDG_CACHE_HOME": "/nonexistent",
        "GST_REGISTRY": "/dev/null/registry.bin",
        "MESA_SHADER_CACHE_DISABLE": "true",
    }


def decode(data):
    if len(data) > MAX_BYTES:
        raise ValueError("录音过大，请拆成几段转写。")
    if data.startswith(b"\x1aE\xdf\xa3") and b"webm" in data[:256]:
        demux = "matroskademux"
    elif data.startswith(b"OggS"):
        demux = "oggdemux"
    else:
        raise ValueError("本地转写只支持 WebM 或 Ogg 格式的 Opus 录音。")
    if b"OpusHead" not in data[:8192]:
        raise ValueError("未找到 Opus 音轨。")
    cmd = [
        "/usr/bin/gst-launch-1.0",
        "-q",
        "fdsrc",
        "fd=0",
        "!",
        demux,
        "!",
        "opusdec",
        "!",
        "audioconvert",
        "!",
        "audioresample",
        "!",
        "audio/x-raw,format=F32LE,rate=16000,channels=1",
        "!",
        "fdsink",
        "fd=1",
    ]
    # Linux memfd keeps decoded PCM off disk. A file-size limit also bounds malformed input.
    with os.fdopen(os.memfd_create("voice-pcm"), "w+b") as out:
        result = subprocess.run(
            cmd,
            input=data,
            stdout=out,
            stderr=subprocess.DEVNULL,
            preexec_fn=cap_decoder,
            timeout=20,
            env=decoder_env(),
        )
        count, tail = divmod(out.tell(), 4)
        if result.returncode or tail or not RATE // 8 <= count <= RATE * MAX_SECONDS:
            raise ValueError("解码失败，录音可能过短、过长或不完整。")
        out.seek(0)
        pcm = array.array("f")
        pcm.fromfile(out, count)
    if not all(map(math.isfinite, pcm)):
        raise ValueError("解码失败，音频采样异常。")
    return pcm


def windows(pcm):
    """Split near a low-energy 120 ms interval. No overlapping or skipped samples."""
    start = 0
    while start < len(pcm):
        end = len(pcm)
        if end - start > 25 * RATE:
            half = RATE * 60 // 1000
            points = range(start + 16 * RATE, start + 24 * RATE + 1, half)

            def energy(i):
                return sum(x * x for x in pcm[i - half : i + half])

            end = min(points, key=energy)
        yield start, end
        start = end


@contextlib.contextmanager
def recognizer(base, *, root_fd=None):
    """Load only the checked package, keeping model files open across recognition."""
    def package_names():
        return [n for n in sys.modules if n == "sherpa_onnx" or n.startswith("sherpa_onnx.")]

    if package_names():
        raise ValueError(install_asr.CHANGED)
    snapshot = {}
    install_asr.verify(base, root_fd=root_fd, snapshot=snapshot)

    def check(name, current):
        original = snapshot.get(name)
        if (
            original is None
            or not os.path.samestat(original, current)
            or original.st_ctime_ns != current.st_ctime_ns
        ):
            raise ValueError(install_asr.CHANGED)

    with contextlib.ExitStack() as stack:
        def pin(name, parent_fd):
            path = name or (base if parent_fd is None else base.name)
            flags = install_asr.READ | (0 if name else os.O_DIRECTORY)
            fd = os.open(path, flags, dir_fd=parent_fd)
            stack.callback(os.close, fd)
            check(name, os.fstat(fd))
            return fd

        def recheck():
            for name in snapshot:
                check(name, (base / name).lstat())

        folder = pin("", root_fd)
        root = Path(f"/proc/self/fd/{folder}")
        model = pin("models/model.int8.onnx", folder)
        tokens = pin("models/tokens.txt", folder)
        recheck()
        # An explicit package path avoids falling back to a global installation.
        spec = importlib.util.spec_from_file_location("sherpa_onnx", root / "sherpa_onnx/__init__.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
            recheck()
            rec = module.OfflineRecognizer.from_sense_voice(
                model=f"/proc/self/fd/{model}",
                tokens=f"/proc/self/fd/{tokens}",
                num_threads=3,
                provider="cpu",
                language="auto",
                use_itn=True,
            )
            recheck()
            yield rec
        finally:
            for name in package_names():
                sys.modules.pop(name, None)


def _caption(result):
    text = getattr(result, "text", None)
    if not isinstance(text, str) or not any(c.isprintable() and not c.isspace() for c in text):
        return ""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return ""
    return text.strip()


def transcribe(base, data, expected_ms, *, root_fd=None):
    pcm = decode(data)
    duration = round(1000 * len(pcm) / RATE)
    # Match the maintenance decoder check. Percentage tolerances can hide many
    # seconds of missing speech on a long clip.
    if expected_ms is not None and (
        type(expected_ms) is not int
        or not 0 < expected_ms <= MAX_SECONDS * 1000
        or abs(duration - expected_ms) > 120
    ):
        raise ValueError("解码时长与原录音不符，未采用可能不完整的转写。")

    output, warnings = [], []
    with recognizer(base, root_fd=root_fd) as rec:
        for start, end in windows(pcm):
            samples = pcm[start:end]
            text, event = "", ""
            if any(samples):
                stream = rec.create_stream()
                stream.accept_waveform(RATE, samples)
                rec.decode_stream(stream)
                result = stream.result
                text, event = _caption(result), getattr(result, "event", None)
            if not text or event not in ("", "<|Speech|>"):
                warnings.append("第 %d 秒附近可能有非人声或无法辨认的内容。" % (start // RATE))
            if text:
                output.append(text)
    if not output:
        raise ValueError("没有识别到清晰的人声，请复听原音。")
    return {
        "ok": True,
        "text": "\n".join(output),
        "duration_ms": duration,
        "segments": len(output),
        "warnings": warnings,
    }


def main():
    parser = argparse.ArgumentParser(description="离线转写一段录音")
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--expected-ms", type=int)
    args = parser.parse_args()
    if not install_asr.present(args.root / install_asr.MODULE):
        raise ValueError(install_asr.MISSING)
    data = sys.stdin.buffer.read(MAX_BYTES + 1)
    with install_asr.locked(args.root, with_fd=True) as (base, fd):
        return transcribe(base, data, args.expected_ms, root_fd=fd)


if __name__ == "__main__":
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    try:
        result = main()
    except ValueError as exc:
        result = {"ok": False, "error": str(exc)}
    except (OSError, ImportError, RuntimeError, subprocess.SubprocessError, EOFError):
        result = {"ok": False, "error": "本地转写失败，请检查组件与 GStreamer。"}
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["ok"] else 1)
