#!/usr/bin/env python3
"""Verify desktop localAudio via real app-server + a loopback model.

Run with python3 -I -B tests/test_native_audio.py . [--long]
Uses a disposable, isolated profile and two synthetic WebMs. No credentials,
real microphone, existing configuration, or online model. The host's
turn/start request and the user's Enter are simulated. --case followup covers
a live second audio turn, a resumed third audio turn and text-only replay.
"""

import argparse
import base64
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_voice_transport as t  # noqa: E402

CASES = ("normal", "followup", "trial", "failed", "unsupported", "interrupt", "protect")
DELIVERED = ("normal", "followup", "trial", "long")
CONTINUE = "继续"


def install_trial(server, marketplace):
    # Only the explicit skill case installs personal links in this temporary
    # account. Check the actual policy in the request, beyond its catalog name.
    root = server.root.resolve()
    for key in ("HOME", "CODEX_HOME"):
        t.require(Path(server.env[key]).resolve().parent == root, "Non-fixture skill path")
    result = subprocess.run(
        [sys.executable, "-IB", marketplace / "maintain.py", "skills", "install"],
        env=server.env,
        cwd=root,
        check=True,
        timeout=10,
        capture_output=True,
    )
    t.require(json.loads(result.stdout).get("installed") == 2, "Fixture skills not installed")
    source = marketplace / "skills" / "test-voice-notes" / "SKILL.md"
    policy = source.read_text(encoding="utf-8").split("\n---\n", 1)[-1].strip()
    t.require(policy and "试录" in policy, "Missing trial instructions")
    server.model.trial_policy = policy


def verify_audio_turns(users, model):
    # The provider receives history, including prior audio on text-only replay.
    # Check each prompt and its ordered references in the same message as the bytes.
    messages = [
        index
        for index, parts in enumerate(users)
        if any(p.get("type") == "input_audio" for p in parts)
    ]
    t.require(len(messages) == len(model.batches), "Missing or extra audio message")
    for index, clips in zip(messages, model.batches, strict=True):
        parts = users[index]
        t.verify_output(parts, [sha for _, sha in clips])
        positions = [i for i, part in enumerate(parts) if part.get("type") == "input_audio"]
        # The trial command can share the text block with the desktop prompt.
        before = [p["text"] for p in parts[: positions[0]] if p.get("type") == "input_text"]
        t.require(
            model.prompt in before
            or (model.case == "trial" and any(model.prompt in text for text in before)),
            "Desktop prompt must precede the first audio reference",
        )
        references = sum(p.get("text", "").startswith("<audio name=") for p in parts)
        t.require(references == len(clips), "Wrong audio reference count")
        for number, (path, _) in enumerate(clips, 1):
            marker = f'<audio name=[Audio #{number}] path="{path}">'
            reference = parts[positions[number - 1] - 1]
            t.require(
                reference.get("type") == "input_text" and reference.get("text") == marker,
                "Wrong file reference before audio",
            )
    if model.case == "followup" and model.requests == len(model.batches) + 1:
        tail = users[messages[-1] + 1 :]
        t.require(
            tail == [[{"type": "input_text", "text": CONTINUE}]],
            "Expected only the new text after replayed audio turns",
        )


class Receiver(t.FakeModel):
    def respond(self):
        s = self.server
        s.requests += 1
        t.require(s.entered, "Model request before Enter")
        size = int(self.headers["Content-Length"])
        t.require(0 < size <= 32_000_000, "Unexpected request size")
        body = json.loads(self.rfile.read(size))
        users = [item.get("content", []) for item in body["input"] if item.get("role") == "user"]
        remote = [part for parts in users for part in parts]
        text = "\n".join(p.get("text", "") for p in remote)
        t.require(text.count(s.prompt) == len(s.batches), "Prompt missing or duplicated")
        if s.case == "trial" and s.requests == 1:
            t.require(s.trial_policy in text, "Trial skill not loaded with the first audio turn")
        t.require(s.spare not in text, "Unsent clip leaked")
        if s.case == "unsupported":
            t.verify_output(remote, [])
            t.require(text.count("audio content omitted") == 2, "Audio omission marker missing")
        else:
            verify_audio_turns(users, s)
        if s.case == "interrupt":
            s.arrived.set()
            s.released.wait(12)
            return
        if s.case == "failed":
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":{"message":"fixture","type":"invalid_request_error"}}')
            return
        item = {
            "type": "message",
            "id": f"msg_{s.requests}",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "收到"}],
        }
        response_id = f"result_{s.requests}"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in [
            {"type": "response.created", "response": {"id": response_id}},
            {"type": "response.output_item.done", "item": item},
            {
                "type": "response.completed",
                "response": {"id": response_id, "status": "completed", "output": []},
            },
        ]:
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())


class Desktop(t.Profile):
    def __init__(self, root, marketplace, model, verbose):
        marketplace = marketplace.resolve()
        source = (marketplace / "desktop" / "voice.js").read_text(encoding="utf-8")
        prompts = re.findall(r"^const\s+PROMPT\s*=\s*'([^'\n]+)';", source, re.M)
        t.require(len(prompts) == 1, "Check the current desktop prompt declaration")
        model.prompt = prompts[0]
        super().__init__(root, marketplace, model, verbose)
        if model.case == "trial":
            install_trial(self, marketplace)

    def ephemeral(self):
        result = self.rpc(
            "thread/start",
            {"ephemeral": True, "permissions": ":read-only", "threadSource": "mcp_extension_host"},
        )
        t.require(not result["thread"]["turns"], "Busy composer fixture")
        self.tid = result["thread"]["id"]
        return self.tid

    def ui(self, tool, **args):
        if tool == "voice_save":
            args["place"] = "start"
        return super().ui(tool, **args)


def prepare_native(server, path, models, *, full=False):
    # Exercise the desktop request, not the legacy inference from audioModels.
    cid = path.stem
    clips = server.ui(
        "voice_prepare", clips=[cid], native=True, audioModels=models,
        **({"fullClips": [cid]} if full else {}),
    )["clips"]
    t.require(isinstance(clips, list) and len(clips) == 1, "Wrong preparation count")
    item = clips[0]
    t.require(
        item["clip"] == cid and item["path"] == str(path)
        and item["fromStart"] is True and item["read"] is False
        and item["prepared"] is True and item["nativePrepared"] is True,
        "Wrong native attachment or preparation state",
    )
    t.require(item.get("full", False) is full, "Mode lost during handoff")


def prepare(server, model):
    server.ephemeral()
    models = [
        m["model"]
        for m in server.rpc("model/list", {"includeHidden": True})["data"]
        if "audio" in m.get("inputModalities", [])
    ]
    t.require(models, "No audio model in the offline catalog")
    saved = []
    for i, (file, duration) in enumerate([*t.MEDIA, t.MEDIA[0]]):
        cid = secrets.token_hex(16)
        data = (t.HERE / file).read_bytes()
        if model.case == "long" and i < len(t.MEDIA):
            raw = t.decode_opus(server.env, data)
            limit = 900_000 * 32
            data = (raw * (1 + limit // len(raw)))[:limit]
            duration = 900_000
        full = i == 1 and model.case in ("normal", "long", "followup", "failed", "interrupt")
        path, sha = t.save_clip(server, cid, data, duration, True, full=full)
        prepare_native(server, path, models, full=full)
        t.require(not model.requests, "Unexpected model invocation")
        saved.append((path, sha))
    model.spare = saved[-1][0].stem
    chosen = saved[1::-1]  # Invert capture order to detect automatic sorting.
    return chosen, saved[-1], models


def followup(server, models, reverse=False):
    # Wait for the previous answer before recording. Concatenate the two
    # synthetic inputs in different orders to give every turn distinct bytes.
    samples = [t.decode_opus(server.env, (t.HERE / name).read_bytes()) for name, _ in t.MEDIA]
    pcm = b"".join(reversed(samples) if reverse else samples)
    cid = secrets.token_hex(16)
    saved = server.ui("voice_save", clip=cid, pcm=base64.b64encode(pcm).decode(), profile=False)
    path = Path(saved["path"]).resolve(strict=True)
    t.require(server.root in path.parents and path.name == cid + ".webm", "Wrong save location")
    prepare_native(server, path, models)
    sha = t.digest(path.read_bytes())
    t.require(sha not in server.model.hashes, "Follow-up repeated previous audio")
    return [(path, sha)]


def send(server, model, chosen, tid=None):
    if tid is None:
        tid = server.start()
        model.batches = []
    t.require(server.tid == tid, "Wrong thread for follow-up")
    t.require(server.cleanup_hook()["trustStatus"] == "trusted", "Isolated hook inactive")
    t.require(model.requests == len(model.batches), "Pre-send traffic")
    model.batches.append(chosen)
    model.hashes = [sha for clips in model.batches for _, sha in clips]
    model.entered = True
    prefix = "$test-voice-notes\n" if model.case == "trial" else ""
    content = [{"type": "text", "text": prefix + model.prompt}]
    content += [{"type": "localAudio", "path": str(path)} for path, _ in chosen]
    turn = server.rpc("turn/start", {"threadId": tid, "input": content})["turn"]["id"]
    if model.case == "interrupt":
        t.require(model.arrived.wait(10), "No model request to interrupt")
        try:
            server.rpc("turn/interrupt", {"threadId": tid, "turnId": turn})
        finally:
            model.released.set()
    end = time.monotonic() + 30
    while turn not in server.completed:
        server.next(end)
    expected = {"failed": "failed", "interrupt": "interrupted"}.get(model.case, "completed")
    t.require(server.completed[turn]["status"] == expected, "Unexpected final status")
    model.entered = False
    t.require(not server.receipts and model.requests == len(model.batches), "Tool call or retry")
    t.require(all(p.exists() for p, _ in chosen), "Early cleanup")
    return tid


def verify(server, tid, spare):
    history = next((server.home / "sessions").rglob(f"*{tid}.jsonl"))
    rows = [json.loads(line)["payload"] for line in history.read_text().splitlines()]
    turns, settings = 0, set()
    for row in rows:
        if row.get("type") == "task_started":
            turns += 1
        elif row.get("type") == "thread_settings_applied":
            settings.add(turns)
    t.require(turns == len(server.model.batches), "Missing or extra turn")
    if server.model.case in DELIVERED:
        # CLI 0.177.4 repeats turn_context, but reports unchanged model settings
        # only once. Successful transport alone must not authorize deletion.
        t.require(settings == {1}, "Model settings events changed, review native receipts")
    # Unsupported models retain these bytes too. SHA alone can never prove
    # delivery. The provider checks the actual payload independently above.
    user = [p for r in rows if r.get("role") == "user" for p in r["content"]]
    t.verify_output(user, server.model.hashes)
    t.require(t.digest(spare[0].read_bytes()) == spare[1], "Unsent file lost")
    for turn, clips in enumerate(server.model.batches, 1):
        for path, sha in clips:
            index = path.with_name("." + path.stem + ".json")
            if server.model.case in DELIVERED and turn in settings:
                t.require(not path.exists(), "Delivered native clip still present")
                t.require(not index.exists(), "Stale index")
            else:
                t.require(index.exists() and t.digest(path.read_bytes()) == sha, "Protected audio lost")


def run(marketplace, case):
    with (
        tempfile.TemporaryDirectory(prefix="voice-test-") as tmp,
        t.ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as model,
    ):
        model.mode, model.case, model.error = "localAudio", case, None
        model.requests, model.entered = 0, False
        model.arrived, model.released = threading.Event(), threading.Event()
        worker = threading.Thread(target=model.serve_forever, daemon=True)
        worker.start()
        try:
            server = Desktop(Path(tmp).resolve(), marketplace, model, False)
            with patch.object(server, "start", server.ephemeral):
                server.prepare_fixture_hook()
            with server.run():
                chosen, spare, models = prepare(server, model)
            with server.run():
                tid = send(server, model, chosen)
                if case == "followup":
                    send(server, model, followup(server, models), tid)
                if case == "protect":
                    server.ui("voice_keep", clip=chosen[0][0].stem, keep=True, place="start")
                    prepare_native(server, chosen[1][0], models)
            verify(server, tid, spare)
            if case == "followup":
                with server.run():
                    server.start(tid)
                    send(server, model, followup(server, models, reverse=True), tid)
                verify(server, tid, spare)
            if case in DELIVERED:
                with server.run():
                    server.start(tid)
                    model.entered = True
                    server.turn(CONTINUE)
                    t.require(
                        not server.receipts and model.requests == len(model.batches) + 1,
                        "Replay used tool calls",
                    )
            print("  PASS native", case, len(model.batches), "audio turn(s), zero MCP reads")
        finally:
            model.released.set()
            model.shutdown()
            worker.join(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("marketplace", nargs="?", type=Path, default=t.MARKET)
    parser.add_argument("--case", choices=(*CASES, "long"))
    parser.add_argument("--long", action="store_true")
    options = parser.parse_args()
    cases = list(CASES)
    if options.long:
        cases.append("long")
    for scenario in [options.case] if options.case else cases:
        run(options.marketplace, scenario)
