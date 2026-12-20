#!/usr/bin/env python3
"""Search a disposable Codex profile for our synthetic PCM test markers.

Tests plaintext bytes and their base64 representations in local files, including
session JSONL, logs, SQLite and write-ahead logs. It cannot assess telemetry,
process memory, compressed or encrypted copies, or the desktop client's caches.
Only use this with a reviewed plugin. The fixture enables its specific
SessionEnd hook inside a temporary Codex profile.
"""

import argparse
import base64
from pathlib import Path
import secrets
import sys
import tempfile
import threading

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_voice_transport as t


def scan(label, root, raw, converted=None):
    markers = {"raw-pcm": raw, "pcm-base64": base64.b64encode(raw)}
    if converted:
        markers.update({"webm": converted, "webm-base64": base64.b64encode(converted)})
    windows = {}
    found = {key: [] for key in markers}
    for name, samples in markers.items():
        windows[name] = [
            samples[i : i + 96]
            for i in range(300, len(samples) - 96, 643)
            if len(set(samples[i : i + 96])) >= 16
        ]
        t.require(len(windows[name]) >= 3, "Too few high-entropy samples in " + name)
    count = 0
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            continue
        count += 1
        for name, fragments in windows.items():
            if any(fragment in data for fragment in fragments):
                found[name].append(path)
    print(label, count, "files scanned", {name: len(paths) for name, paths in found.items()})
    t.require(not found["raw-pcm"] and not found["pcm-base64"], "Pre-filter source material persisted")
    return found


def run_profile(marketplace):
    with (
        tempfile.TemporaryDirectory(prefix="voice-test-", dir=t.HERE) as tmp,
        t.ThreadingHTTPServer(("127.0.0.1", 0), t.FakeModel) as model,
    ):
        root = Path(tmp).resolve()
        model.mode, model.case, model.verbose, model.error = "separate", "normal", False, None
        model.requests = 0
        worker = threading.Thread(target=model.serve_forever, daemon=True)
        worker.start()
        try:
            server = t.Profile(root, marketplace, model, False)
            server.prepare_fixture_hook()
            with server.run():
                server.start()
                t.require(server.cleanup_hook()["trustStatus"] == "trusted", "Inactive test hook")
                data = bytearray(t.decode_opus(server.env, (t.HERE / "sample.webm").read_bytes()))
                # Toggle low PCM bits so the fixture bytes are unique to this run.
                for i, byte in enumerate(secrets.token_bytes(len(data) // 2)):
                    data[i * 2] ^= byte & 7
                raw = bytes(data)
                scan("before save", root, raw)
                clip = secrets.token_hex(16)
                saved = server.ui(
                    "voice_save", clip=clip, profile=False, pcm=base64.b64encode(raw).decode()
                )
                path = Path(saved["path"]).resolve(strict=True)
                t.require(
                    root in path.parents and path.name == clip + ".webm", "Unexpected save location"
                )
                webm = path.read_bytes()
                model.hashes, model.ids = [t.digest(webm)], [clip]
                hits = scan("after save, before submission", root, raw, webm)
                t.require(
                    hits["webm"] == [path] and not hits["webm-base64"], "Unexpected pre-send copy"
                )
                server.turn(t.PROMPT + "\n" + str(path))
                scan("after turn", root, raw, webm)
            hits = scan("after shutdown", root, raw, webm)
            t.require(not path.exists() and not hits["webm"], "SessionEnd left a raw WebM copy")
            t.require(
                any(p.suffix == ".jsonl" for p in hits["webm-base64"]),
                "Codex history did not contain the WebM positive control",
            )
            print("PASS raw PCM markers absent, processed WebM retained in Codex history.")
        finally:
            model.shutdown()
            worker.join(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("marketplace", nargs="?", type=Path, default=t.MARKET)
    run_profile(parser.parse_args().marketplace)
