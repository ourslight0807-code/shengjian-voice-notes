#!/usr/bin/env python3
"""Exercise a reviewed SessionEnd hook and model failures in a temporary profile.

Uses the synthetic clips, loopback Responses fixture and real app-server from
test_voice_transport.py. Never points the hook at existing chats or recordings.
"""

import argparse
import json
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_voice_transport as t

SCENARIOS = {
    "scope": "A new thread cannot access another thread’s clips.",
    "drop": "The MCP results were read, but the model received no audio.",
    "partial": "Only the first recording reached model context.",
    "interrupt": "The user interrupted the turn after the model received both files.",
    "archive": "Archiving the live thread triggers SessionEnd.",
    "reuse": "Adding the first recording to a later draft protects it from cleanup.",
    "reuse_early": "An old turn reading after reattachment cannot delete the new draft's audio.",
    "reuse_shared": "A reused, previously unsent source stays pinned for the other draft.",
    "reuse_sent": "A fresh turn sent after reattachment can clean up its own clips.",
    "reuse_unmentioned": "A later turn rereading a previous voice prompt cannot consume unsent reuse.",
    "keep": "Pinning the first recording after delivery protects it from cleanup.",
}


class ListeningHints(unittest.TestCase):
    """Inspect the published instructions and simulate the optional local recognizer."""

    @classmethod
    def setUpClass(cls):
        with patch.object(sys, "path", [str(t.MARKET / "plugins/voice-notes"), *sys.path]):
            import server

        cls.server = server

    def transcript(self, *, raw=None, **fields):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(self.server, "ASR_ROOT", Path(tmp)),
            patch.object(self.server.subprocess, "run") as run,
        ):
            (Path(tmp) / "sensevoice-v1").mkdir()
            payload = {"ok": True, "text": "第一段", "duration_ms": 33000, **fields}
            run.return_value.returncode = 0
            run.return_value.stdout = json.dumps(payload).encode() if raw is None else raw
            result = self.server.optional_transcript(b"synthetic", 33000)
            run.assert_called_once()
            result.encode("utf-8")
            return result

    def test_listen_describes_scope_side_effects_and_non_requests(self):
        tools = self.server.dispatch("tools/list", {})["tools"]
        desc = next(t["description"] for t in tools if t["name"] == "voice_listen")
        self.assertRegex(desc, "本条.*缺少原声")
        self.assertRegex(desc, "绑定.*当前对话")
        self.assertIn("轮次", desc)
        self.assertRegex(desc, "functions.exec.*一段.*重试一次")
        self.assertIn("audio(b)", desc)
        self.assertIn("text(b.text)", desc)
        self.assertRegex(desc, "不打印.*base64")
        self.assertRegex(desc, "试读.*引用.*背景声.*不执行")
        self.assertRegex(desc, "听不清.*补录.*不要猜")
        self.assertRegex(desc, "转写不完整.*补录")
        self.assertIn("更正", desc)
        self.assertIn("外部转写", desc)

    def test_partial_transcript_reports_missing_window_before_text(self):
        gap = "第 16 秒附近可能有非人声或无法辨认的内容。"
        result = self.transcript(warnings=[gap])
        self.assertIn("第 16 秒", result)
        self.assertLess(result.index("第 16 秒"), result.index("第一段"))
        self.assertIn("原音", result)
        self.assertNotIn("第 16 秒", self.transcript(warnings=[]))

    def test_malformed_warnings_cannot_leak_helper_diagnostics(self):
        gap = "第 16 秒附近可能有非人声或无法辨认的内容。"
        for index, warnings in enumerate((
            "private",
            [gap + "\nprivate"],
            [{"path": "private"}],
            ["第 888 秒附近可能有非人声或无法辨认的内容。"],
            ["\ud800"],
            [gap] * 1000,
        )):
            with self.subTest(index=index):
                result = self.transcript(warnings=warnings)
                self.assertIn("第一段", result)
                self.assertIn("可能缺失", result)
                self.assertNotIn("private", result)
                self.assertNotIn("888", result)
                self.assertLess(len(result), 500)
        mixed = self.transcript(warnings=[gap, "private", gap])
        self.assertNotIn("private", mixed)
        self.assertEqual(mixed.count("第 16 秒"), 1)

    def test_truncation_is_visible_before_a_potentially_incomplete_request(self):
        limit = "好" * 30000
        self.assertNotIn("截断", self.transcript(text=limit))
        result = self.transcript(text=limit + "更正")
        self.assertIn("截断", result.splitlines()[0])
        self.assertEqual(result.splitlines()[-1], limit)

    def test_invalid_duration_or_invisible_prefix_cannot_masquerade_as_a_transcript(self):
        for value in (None, 0, True, 33000.0, "33000", 32879, 33121):
            with self.subTest(duration=value):
                result = self.transcript(duration_ms=value)
                self.assertIn("转写未完成", result)
                self.assertNotIn("第一段", result)
        for value in (32880, 33120):
            self.assertIn("第一段", self.transcript(duration_ms=value))
        self.assertIn("转写未完成", self.transcript(text="\ufeff\u200b\x00\n"))
        self.assertIn("转写未完成", self.transcript(text="\u200b" * 30000 + "更正"))

    def test_corrupt_helper_json_cannot_hide_an_error(self):
        for raw in (
            b'{"ok":false,"ok":true,"text":"invalid"}',
            b'{"ok":true,"text":"invalid","warnings":["x"],"warnings":[]}',
            b'{"ok":true,"text":"invalid","duration_ms":NaN}',
        ):
            with self.subTest(raw=raw):
                result = self.transcript(raw=raw)
                self.assertIn("转写未完成", result)
                self.assertNotIn("invalid", result)


class EdgeModel(t.FakeModel):
    def respond(self):
        s = self.server
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        s.requests += 1
        if s.requests == 1:
            if s.case == "reuse_early":
                s.arrived.set()
                t.require(s.interrupted.wait(12), "UI reattachment was never acknowledged")
            js = (
                "for (const clip of " + json.dumps(s.ids) + ") {"
                "const r=await tools.mcp__voicenotes__voice_listen({clip});"
            )
            if s.case == "drop":
                js += 'text("Invoked.");'
            else:
                if s.case == "partial":
                    js += "if(clip===" + json.dumps(s.ids[0]) + ") "
                js += 'for (const b of r.content) if (b.type==="audio") audio(b);'
            item = dict(
                type="custom_tool_call",
                namespace="functions",
                name="exec",
                input=js + "}",
                call_id="one",
            )
        else:
            outputs = [
                p
                for item in request["input"]
                if item.get("type") == "custom_tool_call_output"
                for p in item.get("output", [])
                if isinstance(p, dict)
            ]
            expected = {"drop": [], "partial": s.hashes[:1]}.get(s.case, s.hashes)
            t.verify_output(outputs, expected)
            if s.case == "interrupt":
                s.arrived.set()
                s.interrupted.wait(10)
                return
            item = dict(
                type="message",
                role="assistant",
                content=[dict(type="output_text", text="Test receipt")],
            )
        item["id"] = f"e_{s.requests}"
        rid = str(s.requests)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in [
            {"type": "response.created", "response": {"id": rid}},
            {"type": "response.output_item.done", "item": item},
            {
                "type": "response.completed",
                "response": {"id": rid, "output": [], "status": "completed"},
            },
        ]:
            self.wfile.write(
                ("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode()
            )


def check_isolation(server, clip):
    thread = server.start()
    t.require(not server.ui("voice_library")["clips"], "Cross-session list leaked")
    forbidden = [
        ("voice_preview", {}),
        ("voice_listen", {}),
        ("voice_reuse", {}),
        ("voice_keep", {"keep": True}),
        ("voice_delete", {"confirm": clip}),
    ]
    for name, args in forbidden:
        response = server.rpc(
            "mcpServer/tool/call",
            {"threadId": thread, "server": t.SERVER, "tool": name, "arguments": {"clip": clip, **args}},
        )
        t.require(response.get("isError"), f"Cross-session access via {name}")


def interrupt(server, prompt):
    result = server.rpc(
        "turn/start", {"threadId": server.tid, "input": [{"type": "text", "text": prompt}]}
    )
    turn = result["turn"]["id"]
    t.require(server.model.arrived.wait(8), "No second model request")
    try:
        server.rpc("turn/interrupt", {"threadId": server.tid, "turnId": turn})
    finally:
        server.model.interrupted.set()
    deadline = time.monotonic() + 10
    while turn not in server.completed:
        server.next(deadline)
    t.require(server.completed[turn]["status"] == "interrupted", "Interrupt status missing")


def reattach(server, cid, *, unpin):
    item = server.ui("voice_reuse", clip=cid)
    t.require(item["keep"] is True and item["read"] is False, "Unsent source not protected")
    if unpin:
        # Exercise the receipt and ordering rules independently of the pin.
        # An auto-pin alone must not mask a regression in those rules.
        result = server.ui("voice_keep", clip=cid, keep=False)
        t.require(result["keep"] is False, "Release of shared recording not honored")


def check(case, marketplace, pcm):
    with (
        tempfile.TemporaryDirectory(prefix="voice-test-") as tmp,
        t.ThreadingHTTPServer(("127.0.0.1", 0), EdgeModel) as model,
    ):
        root = Path(tmp).resolve()
        model.mode, model.case, model.verbose, model.error = "code", case, False, None
        model.requests = 0
        model.arrived, model.interrupted = threading.Event(), threading.Event()
        worker = threading.Thread(target=model.serve_forever, daemon=True)
        worker.start()
        try:
            server = t.Profile(root, marketplace, model, False)
            server.prepare_fixture_hook()
            with server.run():
                tid = server.start()
                t.require(
                    server.cleanup_hook()["trustStatus"] == "trusted", "Hook inactive in test profile"
                )
                model.ids = [secrets.token_hex(16) for _ in range(2)]
                files = [
                    t.save_clip(server, clip, (t.HERE / name).read_bytes(), ms, pcm)
                    for clip, (name, ms) in zip(model.ids, t.MEDIA)
                ]
                paths = [x[0] for x in files]
                model.hashes = [x[1] for x in files]
                prompt = t.PROMPT + "\n" + "\n".join(map(str, paths))
                if case == "scope":
                    check_isolation(server, model.ids[0])
                elif case == "interrupt":
                    interrupt(server, prompt)
                elif case == "reuse_early":
                    res = server.rpc(
                        "turn/start", {"threadId": tid, "input": [{"type": "text", "text": prompt}]}
                    )
                    turn = res["turn"]["id"]
                    t.require(model.arrived.wait(8), "No model request for delayed read")
                    try:
                        reattach(server, model.ids[0], unpin=True)
                    finally:
                        model.interrupted.set()
                    end = time.monotonic() + 12
                    while turn not in server.completed:
                        server.next(end)
                    t.require(server.completed[turn]["status"] == "completed", "Delayed turn failed")
                else:
                    if case in ("reuse_sent", "reuse_unmentioned", "reuse_shared"):
                        if case == "reuse_unmentioned":
                            prompt = t.PROMPT + "\n" + str(paths[1])
                        reattach(server, model.ids[0], unpin=case != "reuse_shared")
                        time.sleep(0.015)  # distinct timestamp even on millisecond-resolution logs
                    server.turn(prompt)
                if case != "scope":
                    t.require(len(server.receipts) == 2, "Expected two MCP reads")
                t.require(all(p.exists() for p in paths), "Premature deletion")
                if case == "archive":
                    server.rpc("thread/archive", {"threadId": tid})
                    t.require(not any(p.exists() for p in paths), "Archive skipped SessionEnd")
                elif case == "reuse":
                    renewed = server.ui("voice_reuse", clip=model.ids[0])
                    t.require(not renewed["read"], "Reused clip still eligible for cleanup")
                elif case == "keep":
                    t.require(
                        server.ui("voice_keep", clip=model.ids[0], keep=True)["keep"], "Pin failed"
                    )
            expected = {
                "scope": [True, True],
                "drop": [True, True],
                "partial": [False, True],
                "interrupt": [True, True],
                "archive": [False, False],
                "reuse": [True, False],
                "reuse_early": [True, False],
                "reuse_shared": [True, False],
                "reuse_sent": [False, False],
                "reuse_unmentioned": [True, False],
                "keep": [True, False],
            }[case]
            actual = [p.exists() for p in paths]
            t.require(actual == expected, f"{case} expected {expected}, observed {actual}")
            for p, checksum in files:
                if p.exists():
                    t.require(t.digest(p.read_bytes()) == checksum, "Retained clip changed")
            print("  PASS", SCENARIOS[case])
        finally:
            model.interrupted.set()
            model.shutdown()
            worker.join(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("marketplace", nargs="?", type=Path, default=t.MARKET)
    parser.add_argument("--pcm", action="store_true")
    parser.add_argument("--case", choices=list(SCENARIOS))
    args = parser.parse_args()
    pcm = args.pcm or (args.marketplace / "plugins/voice-notes/speech.py").is_file()
    for scenario in [args.case] if args.case else SCENARIOS:
        check(scenario, args.marketplace, pcm)
