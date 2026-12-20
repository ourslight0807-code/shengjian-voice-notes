"""Two pre-chat windows, one restored recording, separate native sends.

Run with python3 -I -B tests/test_shared_drafts.py .
Uses the real local app-server, an isolated test profile and a mock responder.
No device, account, personal conversation or real model is used.
"""

from pathlib import Path
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_native_audio import Desktop, Receiver, prepare, send, t  # noqa: E402


def exercise(server, model, full):
    with patch.object(server, "start", server.ephemeral):
        server.prepare_fixture_hook()
    with server.run():
        chosen, spare, models = prepare(server, model)
        first_host = server.tid
        t.require(server.ephemeral() != first_host, "Fixture did not open two windows")
        # prepare() returns one complete recording and one ordinary recording.
        # Exercise both recovery directions and verify the actual library flag.
        if not full:
            chosen.reverse()
        shared, other = chosen
        folder = shared[0].parent
        files = set(folder.iterdir())
        cid = shared[0].stem
        args = dict(clips=[cid], audioModels=models, native=True, recover=True)
        flagged = {"fullClips": [cid]}
        library = {row["clip"]: row for row in server.ui("voice_library", place="start")["clips"]}
        t.require(library[cid]["full"] is full, "Shared recording mode mismatch")
        t.require(library[other[0].stem]["full"] is not full, "Expected a mixed draft")
        # Old windows must not implicitly restore a full recording. A false
        # claim of full audio on an ordinary recording is equally invalid.
        denied = server.rpc(
            "mcpServer/tool/call",
            {
                "threadId": server.tid, "server": t.SERVER, "tool": "voice_prepare",
                "arguments": {**args, **({} if full else flagged)},
            },
        )
        t.require(denied.get("isError") is True, "Missing or incorrect consent flag accepted")
        current = server.ui("voice_library", place="start")["clips"]
        t.require({c["clip"]: c for c in current} == library, "Rejected recovery changed a clip")
        restored = server.ui("voice_prepare", **args, **(flagged if full else {}))["clips"][0]
        t.require(restored["full"] is full, "Recovery changed the recording mode")
        t.require(restored["keep"] and restored["nativePrepared"], "Recovered clip not pinned")
        t.require(restored["path"] == str(shared[0]), "Unexpected path")
        t.require(set(folder.iterdir()) == files, "Recovery made a duplicate")
        t.require(model.requests == 0, "Unexpected model request before first user turn")

    # The older window submits *after* the new window has prepared its draft.
    with server.run():
        first = send(server, model, chosen)
    t.require(t.digest(shared[0].read_bytes()) == shared[1], "Unsent draft lost its source")
    t.require(not other[0].exists(), "Non-shared source not cleaned")
    t.require(t.digest(spare[0].read_bytes()) == spare[1], "Unsent source lost")
    print("PASS shared file pinned, only non-shared source cleaned after first turn", full)

    model.requests, model.entered = 0, False
    model.hashes = [shared[1]]
    with server.run():
        server.ephemeral()
        released = server.ui("voice_keep", clip=shared[0].stem, place="start", keep=False)
        t.require(released["keep"] is False, "Pin could not be cleared")
        second = send(server, model, [shared])
    t.require(first != second, "Same conversation ID")
    t.require(not shared[0].exists(), "Explicitly unpinned source not cleaned after second turn")
    t.require(t.digest(spare[0].read_bytes()) == spare[1], "Unsent source lost")
    print("PASS unpin, send in a second chat, cleanup after successful delivery")


def run(marketplace, full):
    with (
        tempfile.TemporaryDirectory(prefix="voice-test-dual-", dir=t.HERE) as tmp,
        t.ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as model,
    ):
        model.mode, model.case, model.error = "localAudio", "normal", None
        model.requests, model.entered = 0, False
        model.arrived, model.released = threading.Event(), threading.Event()
        worker = threading.Thread(target=model.serve_forever, daemon=True)
        worker.start()
        try:
            exercise(Desktop(Path(tmp), marketplace, model, False), model, full)
        finally:
            model.released.set()
            model.shutdown()
            worker.join(2)


if __name__ == "__main__":
    for full in (True, False):
        run(Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else t.MARKET, full)
