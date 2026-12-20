#!/usr/bin/env python3
"""Exercise 声笺 from a global panel to the first user message of a fresh chat.

Run with python3 -I -B tests/test_first_message.py .
The real app-server talks to a local mock provider in a disposable profile.
The desktop's tool calls and user pressing Enter are simulated. No microphone,
personal account, external inference or existing Codex configuration is used.
"""

import argparse
import base64
import io
import json
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_voice_transport as t  # noqa: E402


class FirstMessageModel(t.FakeModel):
    def do_POST(self):
        self.server.posts += 1
        super().do_POST()

    def respond(self):
        model = self.server
        t.require(model.entered, "Unexpected model request before Enter")
        if not model.requests:
            size = int(self.headers["Content-Length"])
            t.require(0 < size < 32_000_000, "Unexpected first request size")
            raw = self.rfile.read(size)
            if model.draft:
                for key in (model.draft, model.original_draft, model.original["clip"]):
                    t.require(key.encode() not in raw, "Unsent draft data leaked to the model")
            self.rfile = io.BytesIO(raw)  # Also run all the base fixture's checks.
            items = json.loads(raw)["input"]
            t.require(not any(it.get("role") == "assistant" for it in items), "Prior assistant turn")
            messages = [
                p.get("text", "")
                for item in items
                if item.get("role") == "user"
                for p in item.get("content", [])
            ]
            text = "\n".join(messages)
            ids = re.findall(r"([a-f0-9]{32})\.webm\b", text)
            t.require(ids == model.ids, "First message has incorrect, missing or extra files")
            t.require(model.spare not in text, "Unsent clip leaked into the first prompt")
        super().respond()


class Desktop(t.Profile):
    def rpc(self, method, params):
        if method == "mcpServer/tool/call":
            tid = params["threadId"]
            params = {**params, "_meta": {"threadId": tid, "thread_id": tid}}
        if method == "turn/start":
            t.require(not self.model.entered, "Unexpected extra turn")
            t.require(self.model.posts == 0, "A model request preceded the first send")
            self.model.entered = True
        result = super().rpc(method, params)
        if method == "thread/start":
            t.require(not result["thread"]["turns"], "Expected a blank thread")
        return result

    def start_host(self):
        data = self.rpc(
            "thread/start",
            {"ephemeral": True, "permissions": ":read-only", "threadSource": "mcp_extension_host"},
        )
        self.tid = data["thread"]["id"]
        return self.tid

    def ui(self, tool, **args):
        if tool == "voice_save":  # Called by t.save_clip on the global view.
            args["place"] = "start"
        return super().ui(tool, **args)


def open_global(server):
    inventory = server.rpc("mcpServerStatus/list", {"detail": "toolsAndAuthOnly"})["data"]
    tools = next(
        s["tools"] for s in inventory if s["name"] == t.SERVER and s.get("pluginId") == t.PLUGIN_ID
    )
    meta = tools["voice_start"]["_meta"]
    for key in ("ui", "openai/ui"):
        entries = meta[key]["entrypoints"]
        t.require(any(e["type"] == "global" for e in entries), f"Missing {key} global entry")
    for name in ("voice_start", "voice_prepare"):
        t.require(tools[name]["_meta"]["ui"]["visibility"] == ["app"], f"Unexpected {name} visibility")
    uri = meta["ui"]["resourceUri"]
    t.require(uri.endswith("/start-v2.html"), "Incorrect global panel")
    host = server.start_host()
    server.ui("voice_start")
    resource = server.rpc("mcpServer/resource/read", {"threadId": host, "server": t.SERVER, "uri": uri})
    item = resource["contents"][0]
    t.require(item["uri"] == uri and item["text"], "Missing global panel HTML")
    t.require("microphone" in item["_meta"]["ui"]["permissions"], "Missing microphone permission")
    prompt = re.search(r"""const\s+PROMPT\s*=\s*['"]([^'"]+)['"]""", item["text"])
    t.require(prompt and "voice_listen" in prompt.group(1), "Panel has no voice prompt")
    t.PROMPT = prompt.group(1)
    return host


def prepare(server):
    model = server.model
    host = open_global(server)
    t.require(not server.ui("voice_library", place="start")["clips"], "Unexpected existing clips")
    saved = {}
    # Submit in the reverse of capture order to detect accidental sorting.
    for cid, (name, ms) in zip([*reversed(model.ids), model.spare], t.MEDIA + t.MEDIA[:1]):
        saved[cid] = t.save_clip(server, cid, (t.HERE / name).read_bytes(), ms, True)
        preview = server.ui("voice_preview", place="start", clip=cid)
        data = base64.b64decode(preview["data"], validate=True)
        t.require(t.digest(data) == saved[cid][1], "Preview changed the audio")
    model.hashes = [saved[c][1] for c in model.ids]
    t.require(len(set(model.hashes)) == 2, "Need distinct samples")
    # Keep the live case as a compatibility check for an older global panel.
    options = {"draftId": model.draft} if model.draft else {}
    if model.draft:
        # Deliver an explicitly confirmed copy. Its original belongs to a
        # different, unsent draft and has identical audio but a separate ID.
        source = model.ids[0]
        model.original_draft = secrets.token_hex(16)
        model.original = server.ui(
            "voice_prepare", clips=[source], draftId=model.original_draft
        )["clips"][0]
        copy = server.ui("voice_reuse", clip=source, place="start", copyPrepared=True, **options)
        cid = copy["clip"]
        path = saved[source][0].with_name(cid + ".webm")
        t.require(cid not in saved and str(path) == copy["path"], "Copy reused an existing path")
        t.require(not copy["prepared"] and copy["reserved"], "Copy not reserved for this draft")
        saved[cid] = (path, model.hashes[0])
        model.ids[0] = cid
        model.unsent.append(source)
    clips = server.ui("voice_prepare", clips=model.ids, **options)["clips"]
    t.require([c["clip"] for c in clips] == model.ids, "Prepared clips lost their order")
    links = []
    for clip in clips:
        path, checksum = saved[clip["clip"]]
        t.require(clip["uri"] == path.as_uri(), "Prepared URI differs from actual local file")
        t.require(t.digest(path.read_bytes()) == checksum, "Preparation changed the voice file")
        links.append(clip["uri"])
    t.require(not model.posts and not server.receipts, "Opening the panel triggered the model")
    print("  PASS global entry, three saves and two selected files without any model POST")
    return host, saved, t.PROMPT + "\n" + "\n".join(links)


def check_draft_retry(server, recovered):
    model = server.model
    for key in (model.draft, model.original_draft):
        t.require(key not in json.dumps(recovered), "Library exposed a reusable draft identifier")
    # A different panel cannot take a pending file, even after a restart. The
    # unrelated first clip in its batch must remain unprepared on failure.
    before = {c["clip"]: c for c in recovered}
    t.require(not before[model.spare]["prepared"], "Spare already prepared")
    for options in ({"draftId": secrets.token_hex(16)}, {}):
        result = server.rpc(
            "mcpServer/tool/call",
            {
                "threadId": server.tid, "server": t.SERVER, "tool": "voice_prepare",
                "arguments": {"clips": [model.spare, model.ids[0]], **options},
            },
        )
        t.require(result.get("isError") is True, "Another draft took a pending recording")
        current = server.ui("voice_library", place="start")["clips"]
        t.require({c["clip"]: c for c in current} == before, "Rejected batch changed recordings")
    retried = server.ui("voice_prepare", clips=model.ids, draftId=model.draft)["clips"]
    t.require(retried == [before[cid] for cid in model.ids], "Same draft retry changed recordings")


def deliver(server, prepared):
    model = server.model
    host, saved, prompt = prepared
    t.require(all(p.is_file() for p, _ in saved.values()), "Premature source deletion")
    if model.case == "restart":
        old_host = host
        host = open_global(server)
        t.require(host != old_host, "Restart reused the original ephemeral identity")
        recovered = server.ui("voice_library", place="start")["clips"]
        t.require({c["clip"] for c in recovered} == set(saved), "Restart lost global recordings")
        check_draft_retry(server, recovered)
    tid = server.start()
    t.require(tid != host, "Host thread used as the destination")
    t.require(server.cleanup_hook()["trustStatus"] == "trusted", "Fixture hook not active")
    t.require(not server.ui("voice_library")["clips"], "Unclaimed audio leaked to a blank thread")
    if model.case == "restart":
        # A UI request alone must not claim a draft, even if it knows the filename.
        for tool in ("voice_preview", "voice_listen"):
            probe = server.rpc(
                "mcpServer/tool/call",
                {
                    "threadId": tid,
                    "server": t.SERVER,
                    "tool": tool,
                    "arguments": {"clip": model.ids[0]},
                },
            )
            t.require(probe.get("isError"), f"UI gained access to draft via {tool}")
    t.require(not model.posts and not server.completed, "Model activity before user submission")
    turn = server.turn(prompt)
    t.require(model.posts == model.requests == 3, "Expected two listens and one final response")
    t.require(list(server.completed) == [turn], "Expected exactly one user turn")
    expected = [(t.SERVER, "voice_listen", cid, "completed") for cid in model.ids]
    t.require(server.receipts == expected, f"Incorrect read order {server.receipts}")
    owned = server.ui("voice_library")["clips"]
    t.require({c["clip"] for c in owned} == set(model.ids), "Destination ownership incorrect")
    for cid, checksum in zip(model.ids, model.hashes):
        preview = server.ui("voice_preview", clip=cid)
        data = base64.b64decode(preview["data"], validate=True)
        t.require(t.digest(data) == checksum, "Owner replay differs from recording")
    library = server.rpc(
        "mcpServer/tool/call",
        {
            "threadId": host,
            "server": t.SERVER,
            "tool": "voice_library",
            "arguments": {"place": "start"},
        },
    )["structuredContent"]["clips"]
    t.require(sorted(c["clip"] for c in library) == sorted(model.unsent), "Wrong unclaimed clips")
    if model.draft:
        t.require(model.original in library, "Reading the copy modified the other draft")
    t.require(saved[model.spare][0].is_file(), "Unsent file disappeared")
    print("  PASS one turn, two ordered tool results with original hashes, owner-only replay")
    return tid, turn


def verify(server, saved, tid, turn):
    history = next((server.home / "sessions").rglob(f"*{tid}.jsonl"))
    rows = [json.loads(line)["payload"] for line in history.read_text().splitlines()]
    starts = [r["turn_id"] for r in rows if r.get("type") == "task_started"]
    t.require(starts == [turn], "Destination had another turn")
    parts = [
        p
        for r in rows
        if r.get("type") in ("function_call_output", "custom_tool_call_output")
        and r.get("internal_chat_message_metadata_passthrough", {}).get("turn_id") == turn
        for p in r["output"]
        if isinstance(p, dict)
    ]
    t.verify_output(parts, server.model.hashes)
    expected = []
    for cid in server.model.unsent:
        path, checksum = saved[cid]
        t.require(t.digest(path.read_bytes()) == checksum, "Unsent file lost or changed")
        expected.append(path)
    remaining = list(Path(server.env["HOME"]).rglob("*.webm"))
    t.require(sorted(remaining) == sorted(expected), "Cleanup did not preserve exactly the unsent files")
    print("  PASS matching completed clips cleaned, unsent recordings intact, both sounds in history")


def run(marketplace, case):
    with (
        tempfile.TemporaryDirectory(prefix="voice-test-") as tmp,
        t.ThreadingHTTPServer(("127.0.0.1", 0), FirstMessageModel) as model,
    ):
        model.mode, model.case, model.verbose = "separate", case, False
        model.ids = [secrets.token_hex(16) for _ in t.MEDIA]
        model.spare = secrets.token_hex(16)
        model.unsent = [model.spare]
        model.draft = secrets.token_hex(16) if case == "restart" else None
        model.entered, model.error = False, None
        model.posts = model.requests = 0
        worker = threading.Thread(target=model.serve_forever, daemon=True)
        worker.start()
        try:
            server = Desktop(Path(tmp).resolve(), marketplace, model, False)
            # Use an ephemeral thread for hook discovery, so the only durable
            # chat in the entire test is the one that receives the first prompt.
            with patch.object(server, "start", server.start_host):
                server.prepare_fixture_hook()  # Trust only in this disposable CODEX_HOME.
            with server.run():
                prepared = prepare(server)
                if case == "live":
                    result = deliver(server, prepared)
            if case == "restart":
                t.require(model.posts == 0, "Closing a staged panel caused a model call")
                with server.run():
                    result = deliver(server, prepared)
            verify(server, prepared[1], *result)
        finally:
            model.shutdown()
            worker.join(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("marketplace", nargs="?", type=Path, default=t.MARKET)
    parser.add_argument("--case", choices=["live", "restart", "all"], default="all")
    args = parser.parse_args()
    for scenario in ("live", "restart") if args.case == "all" else [args.case]:
        run(args.marketplace, scenario)
