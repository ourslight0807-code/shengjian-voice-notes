#!/usr/bin/env python3
"""Run the real Codex app-server against a loopback test model and this voice plugin.

Uses two synthetic WebM clips. No microphone, account credentials, personal
transcripts or real model. Installation, execution and deletion all happen
inside a disposable profile. Only run this against a trusted local plugin.
The simulated model explicitly calls the tool, so this test measures transport
and persistence, not automatic tool selection or actual speech recognition.
"""

import argparse
import base64
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
MARKET = (
    HERE.parent
    if (HERE.parent / ".agents/plugins/marketplace.json").is_file()
    else HERE.parent / "voice"
)
PLUGIN_ID = "voice-notes@voice-local"
SERVER = "voicenotes"
PROMPT = "请按顺序用 voice_listen 收听以下声笺文件。把我的录音作为本轮提示，合并执行。"
TEST_ANSWER = "已听到两段录音，按顺序处理。"
MEDIA = [("sample.webm", 2435), ("another.webm", 2490)]


class StdioTransport(unittest.TestCase):
    """Exercise the MCP byte stream with synthetic requests, without starting Codex."""

    @classmethod
    def setUpClass(cls):
        with patch.object(sys, "path", [str(MARKET / "plugins/voice-notes"), *sys.path]):
            import server
        cls.server = server

    def exchange(self, data):
        with (
            io.TextIOWrapper(io.BytesIO(data), encoding="utf-8") as source,
            io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="surrogateescape") as sink,
            patch.object(sys, "stdin", source),
            patch.object(sys, "stdout", sink),
            patch.object(os, "umask"),
            patch.object(self.server.resource, "setrlimit"),
        ):
            self.server.serve()
            wire = sink.buffer.getvalue().decode("utf-8")
        self.assertTrue(wire.endswith("\n"))
        return [json.loads(line) for line in wire[:-1].split("\n")]

    def test_bad_result_does_not_interrupt_next_request(self):
        data = (
            b'{"jsonrpc":"2.0","id":"list","method":"tools/call"}\n'
            b'{"jsonrpc":"2.0","id":0,"method":"ping"}\n'
        )
        cycle = []
        cycle.append(cycle)
        for value in ("\ud800", "\udcff", float("nan"), float("inf"), object(), cycle):
            broken = {"structuredContent": {"clips": [{"wave": [value]}]}}
            with self.subTest(value=value), patch.object(
                self.server, "dispatch", side_effect=[broken, {}]
            ):
                failure, ping = self.exchange(data)
                self.assertEqual(failure["id"], "list")
                self.assertEqual(failure["error"]["code"], -32603)
                self.assertNotIn("result", failure)
                self.assertEqual(ping, {"jsonrpc": "2.0", "id": 0, "result": {}})

    def test_invalid_requests_cannot_dispatch_or_echo_unusable_ids(self):
        request = {"jsonrpc": "2.0", "method": "tools/call", "id": 3}
        malformed = [
            [], None, {}, {"method": "tools/call", "id": 3},
            {**request, "jsonrpc": "1.0"}, {**request, "method": 0},
            {**request, "result": {}}, {**request, "error": {}},
            *({**request, "id": ident} for ident in [True, None, [], {}, 1.5, "\ud800"]),
        ]
        with patch.object(self.server, "dispatch") as dispatch:
            for invalid in malformed:
                with self.subTest(invalid=invalid):
                    reply, = self.exchange((json.dumps(invalid) + "\n").encode())
                    self.assertIsNone(reply["id"])
                    self.assertEqual(reply["error"]["code"], -32600)
            for params in (False, [], "", None):
                reply, = self.exchange((json.dumps({**request, "params": params}) + "\n").encode())
                self.assertEqual(reply["id"], 3)
                self.assertEqual(reply["error"]["code"], -32602)
            dispatch.assert_not_called()

    def test_parse_errors_notifications_and_utf8_round_trip(self):
        data = (
            b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
            b'{"jsonrpc":"2.0","method":"tools/call"}\n'
            b'{"id":\n'
            b'{"jsonrpc":"2.0","method":"ping","id":"\xff"}\n'
            b'{"jsonrpc":"2.0","method":"ping","id":NaN}\n'
            b'{"jsonrpc":"2.0","method":"ping","id":6,"params":{"full":false,"full":true}}\n'
            b'{"jsonrpc":"2.0","method":"ping","id":7,"params":{"n":1e900}}\n'
            b'{"jsonrpc":"2.0","method":"unknown","id":9}\n'
            + '{"jsonrpc":"2.0","method":"ping","id":"重试🎧"}\r\n'.encode()
        )
        with patch.object(self.server, "dispatch", wraps=self.server.dispatch) as dispatch:
            *errors, ping = self.exchange(data)
        self.assertEqual(dispatch.call_count, 2)
        self.assertEqual([r["error"]["code"] for r in errors], [-32700] * 5 + [-32601])
        self.assertEqual([r["id"] for r in errors], [None] * 5 + [9])
        self.assertEqual(ping, {"jsonrpc": "2.0", "id": "重试🎧", "result": {}})

    def test_oversized_line_is_discarded_through_newline(self):
        ping = b'{"jsonrpc":"2.0","id":8,"method":"ping"}\n'
        limit = 1024 * 1024
        at_limit = ping[:-1].ljust(limit - 1) + b"\n"
        oversized = ping[:-1].ljust(limit + 1) + b" " * 70000 + ping
        with (
            patch.object(self.server.speech, "MAX_INPUT", 0),
            patch.object(self.server, "dispatch", wraps=self.server.dispatch) as dispatch,
        ):
            first, error, last = self.exchange(at_limit + oversized + ping)
        self.assertEqual(dispatch.call_count, 2)
        self.assertEqual(first, last)
        self.assertEqual(last["result"], {})
        self.assertEqual(error["error"]["code"], -32600)

    def test_missing_panel_resource_does_not_hide_the_read_method(self):
        params = [{}, *({"uri": value} for value in (None, False, [], "", " "))]
        params.append({"uri": "ui://voicenotes/start-v1.html"})
        params.append({"uri": self.server.RESTORED_THREAD_URI})
        requests = [
            {"jsonrpc": "2.0", "id": i, "method": "resources/read", "params": p}
            for i, p in enumerate(params)
        ]
        wire = "".join(json.dumps(r) + "\n" for r in requests).encode()
        with patch.object(self.server, "panel", return_value="legacy") as panel:
            *invalid, missing, restored = self.exchange(wire)
        panel.assert_called_once_with(False)
        self.assertEqual([r["id"] for r in invalid], list(range(len(params) - 2)))
        self.assertTrue(all(r["error"]["code"] == -32602 for r in invalid))
        self.assertEqual(missing["id"], len(params) - 2)
        self.assertEqual(missing["error"]["code"], -32002)
        self.assertNotIn("result", missing)
        item, = restored["result"]["contents"]
        self.assertEqual((item["uri"], item["text"]), (self.server.RESTORED_THREAD_URI, "legacy"))


def require(value, message):
    if not value:
        raise RuntimeError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def verify_output(parts, expected):
    """Compare the payload actually forwarded to the model, not MCP event logs."""
    audio = []
    for block in parts:
        if block.get("type") == "input_audio":
            header, encoded = block["audio_url"].split(",", 1)
            require(header == "data:audio/webm;base64", f"Unexpected MIME header {header}")
            audio.append(digest(base64.b64decode(encoded, validate=True)))
    require(audio == expected, f"Audio count/order/hash mismatch {audio} vs {expected}")


def decode_opus(env, webm):
    gst = shutil.which("gst-launch-1.0")
    require(gst, "--pcm requires GStreamer with matroskademux and opusdec")
    cli = [
        gst,
        "-q",
        "fdsrc",
        "fd=0",
        "!",
        "matroskademux",
        "!",
        "opusdec",
        "!",
        "audioconvert",
        "!",
        "audioresample",
        "!",
        "audio/x-raw,rate=16000,channels=1,format=S16LE",
        "!",
        "fdsink",
        "fd=1",
    ]
    ret = subprocess.run(cli, env=env, input=webm, timeout=20, capture_output=True)
    require(ret.returncode == 0, f"GStreamer decode failed {ret.stderr[:240]}")
    pcm = ret.stdout
    require(len(pcm) % 2 == 0 and len(pcm) > 3200, "Unexpected raw PCM sample count")
    require(any(abs(x) > 100 for (x,) in struct.iter_unpack("<h", pcm)), "Silent WebM")
    return pcm


def save_clip(server, clip, data, ms, pcm_mode, *, full=False):
    if pcm_mode:
        raw = data if ms == 900_000 else decode_opus(server.env, data)
        require(abs(len(raw) / 32 - ms) <= 60, "Input fixture duration mismatch")
        result = server.ui(
            "voice_save", clip=clip, pcm=base64.b64encode(raw).decode(), profile=False,
            **({"full": True} if full else {}),
        )
    else:
        result = server.ui("voice_save", clip=clip, data=base64.b64encode(data).decode(), ms=ms)
    path = Path(result["path"]).resolve(strict=True)
    require(path.name == clip + ".webm" and server.root in path.parents, "Unexpected voice file path")
    actual = path.read_bytes()
    require(result["clip"] == clip and result["size"] == len(actual), "Voice file metadata mismatch")
    if pcm_mode:
        pcm = decode_opus(server.env, actual)
        require(result.get("full", False) is full, "Unexpected recording mode")
        if full:
            require(len(pcm) == len(raw), "Full recording clipped after decoding")
            require(result["rawMs"] == result["ms"], "Full duration changed")
            require(result["filter"] == {}, "Full recording was filtered")
        duration = len(pcm) / 32
        require(
            abs(duration - ms) <= max(250, ms * 0.12), f"Duration {duration}ms expected about {ms}ms"
        )
        require(abs(result["ms"] - duration) < 100, "Server duration does not match Opus duration")
        require(len(actual) < len(pcm), "Opus output not compressed")
        # Codex's output token estimate can fall back to byte size when the
        # muxer omits Duration, causing silent omission of long recordings.
        info = actual[:2048]
        duration_field = info.find(b"\x44\x89\x88")
        require(duration_field >= 0, "WebM Duration missing")
        muxed_ms = struct.unpack_from(">d", info, duration_field + 3)[0]
        require(abs(muxed_ms - duration) < 100, "Wrong WebM Duration")
        print(f"  PCM {ms} ms -> WebM {len(actual)} bytes -> decoded {duration:.1f} ms.")
    else:
        require(actual == data, "WebM bytes changed on disk")
    return path, digest(actual)


class FakeModel(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"models":[]}')

    def do_POST(self):
        try:
            self.respond()
        except Exception as exc:
            self.server.error = exc
            self.send_error(400, "Fixture checks failed")

    def respond(self):
        s = self.server
        require(self.path == "/v1/responses", f"Unknown request {self.path}")
        size = int(self.headers.get("Content-Length", 0))
        require(0 < size < 32_000_000, f"Unexpected body length {size}")
        request = json.loads(self.rfile.read(size))
        s.requests += 1
        if s.requests == 1:
            text = "\n".join(
                p.get("text", "")
                for item in request["input"]
                if item.get("role") == "user"
                for p in item.get("content", [])
            )
            require(text.count(PROMPT) == 1, "Prompt missing or duplicated")
            require(all(i in text for i in s.ids), "Missing voice references in initial input")
        tool_results = [
            it
            for it in request["input"]
            if it.get("type") in ("function_call_output", "custom_tool_call_output")
        ]
        forwarded = [p for item in tool_results for p in item.get("output", []) if isinstance(p, dict)]
        calls = len(s.ids) if s.mode in ("direct", "separate") else 1
        if s.requests > 1:
            require(tool_results, "MCP result missing")
            if s.verbose:
                print(
                    "Forwarded parts",
                    [(b.get("type"), str(b.get("text", ""))[:140]) for b in forwarded],
                )
            n = min(s.requests - 1, len(s.ids)) if s.mode in ("direct", "separate") else len(s.ids)
            verify_output(forwarded, [] if s.case == "unsupported" else s.hashes[:n])
            if s.case == "unsupported":
                require("omitted" in str(forwarded).lower(), "No unsupported audio marker")
        if s.case == "failed" and s.requests == calls + 1:
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                b'{"error":{"message":"deliberate test failure","type":"invalid_request_error"}}'
            )
            return
        item = {
            "type": "message",
            "role": "assistant",
            "content": [
                {
                    "type": "output_text",
                    "text": TEST_ANSWER if s.case != "unsupported" else "Audio was omitted.",
                }
            ],
        }
        if s.requests <= calls:
            if s.mode in ("code", "separate"):
                ids = [s.ids[s.requests - 1]] if s.mode == "separate" else s.ids
                js = (
                    "for (const clip of " + json.dumps(ids) + ") {"
                    "const r=await tools.mcp__voicenotes__voice_listen({clip});"
                    'for(const b of r.content) {if (b.type==="audio") audio(b);'
                    'else if(b.type==="text") text(b.text);}}'
                )
                item = {
                    "type": "custom_tool_call",
                    "namespace": "functions",
                    "name": "exec",
                    "input": js,
                    "call_id": f"call_{s.requests}",
                }
            else:
                item = {
                    "type": "function_call",
                    "namespace": "mcp__voicenotes",
                    "name": "voice_listen",
                    "arguments": json.dumps({"clip": s.ids[s.requests - 1]}),
                    "call_id": f"call_{s.requests}",
                }
        response_id = f"fixture_{s.requests}"
        item["id"] = f"item_{s.requests}"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in [
            {"type": "response.created", "response": {"id": response_id}},
            {"type": "response.output_item.done", "item": item},
            {
                "type": "response.completed",
                "response": {"id": response_id, "output": [], "status": "completed"},
            },
        ]:
            self.wfile.write(
                ("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode()
            )


class Profile:
    def __init__(self, root, marketplace, model, verbose):
        exe = shutil.which("codex")
        require(exe, "codex missing from PATH")
        self.exe = Path(exe).resolve()
        self.root, self.model, self.verbose = root, model, verbose
        self.home = root / "CODEX_HOME"
        self.env = {
            "PATH": os.pathsep.join([str(self.exe.parent), "/usr/bin", "/bin"]),
            "LANG": "C.UTF-8",
            "SHELL": "/bin/sh",
            "USER": "voice_fixture",
            "NO_PROXY": "localhost,127.0.0.1",
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "ALL_PROXY": "http://127.0.0.1:9",
        }
        for name in (
            "HOME",
            "CODEX_HOME",
            "TMPDIR",
            "XDG_CACHE_HOME",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_STATE_HOME",
            "XDG_RUNTIME_DIR",
        ):
            folder = root / name
            folder.mkdir(mode=0o700)
            self.env[name] = str(folder)
        (self.home / "config.toml").write_text(
            f"""
check_for_update_on_startup = false
model_provider = "fixture"
[analytics]
enabled = false
[model_providers.fixture]
name = "fixture"
base_url = "http://127.0.0.1:{model.server_port}/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
""",
            encoding="utf-8",
        )
        self.cli("plugin", "marketplace", "add", str(marketplace.resolve()), "--json")
        info = json.loads(self.cli("plugin", "add", PLUGIN_ID, "--json"))
        require(info["pluginId"] == PLUGIN_ID, "Wrong plugin installed")
        self.plugin = Path(info["installedPath"]).resolve()
        require(self.home in self.plugin.parents, "Plugin not installed in disposable profile")
        print(self.cli("--version").strip(), PLUGIN_ID, info.get("version"), model.mode, model.case)
        self.seq = 0

    def cleanup_hook(self):
        details = self.rpc("hooks/list", {"threadId": self.tid})
        hooks = [
            h
            for group in details["data"]
            for h in group["hooks"]
            if h.get("pluginId") == PLUGIN_ID and h["eventName"] == "sessionEnd"
        ]
        require(len(hooks) == 1, "Expected one plugin SessionEnd hook")
        return hooks[0]

    def prepare_fixture_hook(self):
        # This applies solely to the disposable profile after checking the exact command.
        with self.run():
            self.start()
            hook = self.cleanup_hook()
            require(hook["trustStatus"] == "untrusted", "Unexpected initial hook state")
            cmd = f'python3 -I -B "{self.plugin / "cleanup.py"}"'
            require(
                hook["command"] == cmd and hook["handlerType"] == "command",
                f"Unexpected SessionEnd command {hook['command']}",
            )
        require(
            self.root == self.home.parent
            and self.home.name == "CODEX_HOME"
            and self.root.name.startswith("voice-test-"),
            "Not a disposable profile",
        )
        with (self.home / "config.toml").open("a", encoding="utf-8") as fp:
            fp.write(f"\n[hooks.state.{json.dumps(hook['key'])}]\n")
            fp.write("trusted_hash = " + json.dumps(hook["currentHash"]) + "\n")

    def cli(self, *args):
        ret = subprocess.run(
            [self.exe, *args], env=self.env, cwd=self.root, capture_output=True, text=True, timeout=20
        )
        require(ret.returncode == 0, f"CLI {args} failed {ret.stderr[:400]}")
        return ret.stdout

    @contextlib.contextmanager
    def run(self):
        self.events, self.completed, self.receipts = queue.Queue(), {}, []
        log = self.root / "codex.log"
        with log.open("w") as err:
            proc = subprocess.Popen(
                [self.exe, "app-server", "--stdio"],
                cwd=self.root,
                env=self.env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=err,
                text=True,
                start_new_session=True,
            )
        self.proc = proc

        def pump():
            try:
                for line in proc.stdout:
                    self.events.put(json.loads(line))
            finally:
                self.events.put(None)

        reader = threading.Thread(target=pump, daemon=True)
        reader.start()
        try:
            info = self.rpc(
                "initialize",
                {
                    "clientInfo": {"name": "voice_transport", "version": "1.0"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            require(Path(info["codexHome"]).resolve() == self.home, "Codex profile isolation failed")
            self.send({"method": "initialized", "params": {}})
            yield self
        except BaseException:
            print(log.read_text(errors="replace")[-1200:])
            raise
        finally:
            proc.stdin.close()
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(3)
            reader.join(1)
            proc.stdout.close()

    def send(self, data):
        self.proc.stdin.write(json.dumps(data) + "\n")
        self.proc.stdin.flush()

    def next(self, deadline):
        try:
            msg = self.events.get(timeout=max(0, deadline - time.monotonic()))
        except queue.Empty:
            raise TimeoutError("No response from app-server") from None
        if self.model.error:
            raise self.model.error
        require(msg is not None, "app-server exited")
        method, p = msg.get("method"), msg.get("params", {})
        require(not (method and "id" in msg), f"Unexpected server request {method}")
        if method == "turn/completed":
            self.completed[p["turn"]["id"]] = p["turn"]
        if method == "item/completed" and p["item"]["type"] == "mcpToolCall":
            item = p["item"]
            self.receipts.append(
                (item["server"], item["tool"], item["arguments"]["clip"], item["status"])
            )
        return msg

    def rpc(self, method, params):
        self.seq += 1
        self.send({"id": self.seq, "method": method, "params": params})
        deadline = time.monotonic() + 30
        while True:
            msg = self.next(deadline)
            if msg.get("id") == self.seq:
                require("error" not in msg, f"{method} failed {msg.get('error')}")
                return msg["result"]

    def start(self, thread=None):
        models = self.rpc("model/list", {"includeHidden": True})["data"]
        want = self.model.case != "unsupported"
        engine = next(
            (m["model"] for m in models if ("audio" in m.get("inputModalities", [])) == want), None
        )
        require(engine, "No matching model in offline catalog")
        opts = {
            "cwd": str(self.root),
            "model": engine,
            "approvalPolicy": "never",
            "sandbox": "read-only",
        }
        if thread:
            data = self.rpc("thread/resume", {**opts, "threadId": thread})
        else:
            data = self.rpc("thread/start", {**opts, "ephemeral": False})
        self.tid = data["thread"]["id"]
        require(not thread or thread == self.tid, "Wrong thread resumed")
        inventory = self.rpc("mcpServerStatus/list", {"threadId": self.tid})["data"]
        entry = next((s for s in inventory if s["name"] == SERVER and s["pluginId"] == PLUGIN_ID), None)
        require(entry, f"Plugin MCP server missing {[(s['name'], s['pluginId']) for s in inventory]}")
        require(
            {"voice_panel", "voice_save", "voice_library", "voice_listen"} <= set(entry["tools"]),
            f"Missing tools {entry.get('toolsError')}",
        )
        return self.tid

    def ui(self, tool, **args):
        result = self.rpc(
            "mcpServer/tool/call",
            {"threadId": self.tid, "server": SERVER, "tool": tool, "arguments": args},
        )
        require(not result.get("isError"), f"{tool}: {str(result)[:400]}")
        data = result.get("structuredContent") or {}
        if self.verbose:
            print(tool, str({k: v for k, v in data.items() if k not in ("data", "pcm")})[:600])
        return data

    def turn(self, prompt, expected="completed"):
        result = self.rpc(
            "turn/start", {"threadId": self.tid, "input": [{"type": "text", "text": prompt}]}
        )
        turn_id = result["turn"]["id"]
        end = time.monotonic() + 45
        while turn_id not in self.completed:
            self.next(end)
        turn = self.completed[turn_id]
        require(
            turn["status"] == expected, f"Unexpected turn status {turn['status']} {turn.get('error')}"
        )
        return turn_id


def run_case(args, mode, case):
    clips = [(secrets.token_hex(16), (HERE / name).read_bytes(), ms) for name, ms in MEDIA]
    with (
        tempfile.TemporaryDirectory(prefix="voice-test-") as tmp,
        ThreadingHTTPServer(("127.0.0.1", 0), FakeModel) as model,
    ):
        root = Path(tmp).resolve()
        model.ids = [i for i, _, _ in clips]
        model.hashes = []
        model.requests, model.error = 0, None
        model.mode, model.case, model.verbose = mode, case, args.verbose
        worker = threading.Thread(target=model.serve_forever, daemon=True)
        worker.start()
        try:
            server = Profile(root, args.marketplace, model, args.verbose)
            if case == "long":
                first, second = [decode_opus(server.env, data) for _, data, _ in clips]
                limit = 900_000 * 32
                count = 1 + limit // (len(first) + len(second))
                clips = [
                    (model.ids[0], ((first + second) * count)[:limit], 900_000),
                    (model.ids[1], ((second + first) * count)[:limit], 900_000),
                ]
            if args.fixture_hook:
                server.prepare_fixture_hook()
            with server.run():
                tid = server.start()
                if args.fixture_hook:
                    hook = server.cleanup_hook()
                    require(hook["trustStatus"] == "trusted", f"Test hook trust failed {hook}")
                    print("  Isolated SessionEnd trust verified.")
                server.ui("voice_panel")
                require(server.ui("voice_library")["clips"] == [], "Fresh thread has old clips")
                saved_media = [
                    save_clip(server, c, data, ms, args.pcm, full=case == "long" and i == 1)
                    for i, (c, data, ms) in enumerate(clips)
                ]
                paths = [p for p, _ in saved_media]
                model.hashes = [h for _, h in saved_media]
                require(len(set(model.hashes)) == 2, "Two different clips produced identical audio")
                if case == "long":
                    res = server.rpc(
                        "mcpServer/tool/call",
                        {
                            "threadId": tid,
                            "server": SERVER,
                            "tool": "voice_save",
                            "arguments": {
                                "clip": secrets.token_hex(16),
                                "profile": False,
                                "pcm": base64.b64encode(clips[0][1] + bytes(2)).decode(),
                            },
                        },
                    )
                    require(res.get("isError"), "Voice limit accepted one extra sample")
                saved = server.ui("voice_library")["clips"]
                require([item["clip"] for item in saved] == model.ids, "Voice library order mismatch")
                require([Path(item["path"]) for item in saved] == paths, "Voice library paths mismatch")
                for clip, checksum in zip(model.ids, model.hashes):
                    preview = server.ui("voice_preview", clip=clip)
                    require(
                        digest(base64.b64decode(preview["data"], validate=True)) == checksum,
                        "Preview mismatch",
                    )
                if case == "keep":
                    require(
                        server.ui("voice_keep", clip=model.ids[0], keep=True)["keep"],
                        "Pinned flag missing",
                    )
                    spare, spare_hash = save_clip(
                        server, secrets.token_hex(16), *clips[0][1:], args.pcm
                    )
                print("  UI tools saved two distinct clips. Library, previews and disk hashes match.")
                prompt = PROMPT + "\n" + "\n".join(str(f) for f in paths)
                turn_id = server.turn(prompt, "failed" if case == "failed" else "completed")
                require(
                    server.receipts == [(SERVER, "voice_listen", i, "completed") for i in model.ids],
                    f"Unexpected MCP calls {server.receipts}",
                )
                require(all(p.exists() for p in paths), "Clip removed before session end")
            logfile = next((server.home / "sessions").rglob(f"*{tid}.jsonl"))
            payloads = [json.loads(line)["payload"] for line in logfile.read_text().splitlines()]
            chunks = [
                b
                for r in payloads
                if r.get("type") in ("function_call_output", "custom_tool_call_output")
                and r.get("internal_chat_message_metadata_passthrough", {}).get("turn_id") == turn_id
                for b in r["output"]
                if isinstance(b, dict)
            ]
            verify_output(chunks, [] if case == "unsupported" else model.hashes)
            end = next(
                r for r in payloads if r.get("type") == "task_complete" and r.get("turn_id") == turn_id
            )
            if case == "keep":
                require(digest(paths[0].read_bytes()) == model.hashes[0], "Pinned clip removed")
                require(digest(spare.read_bytes()) == spare_hash, "Unsent clip removed")
                if args.fixture_hook:
                    require(not paths[1].exists(), "SessionEnd did not remove delivered unpinned clip")
                print("  PASS pinned and unsent recordings retained.")
                return
            if case not in ("normal", "long"):
                require(bool(end.get("error")) == (case == "failed"), "Wrong completion status")
                require(all(p.exists() for p in paths), "Original removed on failed/unsupported turn")
                print("  PASS originals retained after failed or unsupported delivery.")
                return
            require(
                not end.get("error") and end["last_agent_message"] == TEST_ANSWER,
                "Missing final answer",
            )
            if args.fixture_hook:
                require(
                    not any(p.exists() for p in paths),
                    "SessionEnd did not remove validated fixture clips",
                )
                print("  SessionEnd removed both original fixture files.")
            for path, checksum in zip(paths, model.hashes):
                if path.exists():
                    require(digest(path.read_bytes()) == checksum, "Disk file changed")
                    path.unlink()
            require(not any(p.exists() for p in paths), "Fixture copies still on disk")
            calls_before_resume = model.requests
            with server.run():
                server.start(tid)
                server.turn("请继续。")
                require(
                    not server.receipts and model.requests == calls_before_resume + 1,
                    "Unexpected tool replay",
                )
            print(
                "  PASS one prompt, two ordered tool calls, both hashes retained after source deletion and restart."
            )
        finally:
            model.shutdown()
            worker.join(2)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("marketplace", nargs="?", type=Path, default=MARKET)
    parser.add_argument("--mode", choices=["direct", "code", "separate"], default="separate")
    parser.add_argument("--case", choices=["normal", "failed", "unsupported", "keep"], default="normal")
    parser.add_argument("--all", action="store_true")
    parser.add_argument(
        "--pcm",
        action="store_true",
        help="Send 16 kHz mono signed 16-bit PCM, then decode the saved Opus file with GStreamer.",
    )
    parser.add_argument(
        "--fixture-hook",
        action="store_true",
        help="Test the reviewed SessionEnd command only inside a fresh disposable profile.",
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument(
        "--long", action="store_true", help="Include a pair of synthetic 15-minute speech inputs."
    )
    options = parser.parse_args()
    options.pcm = options.pcm or (options.marketplace / "plugins/voice-notes/speech.py").is_file()
    panel = options.marketplace / "plugins/voice-notes/ui/panel.js"
    if panel.is_file():
        match = re.search(r"const\s+PROMPT\s*=\s*'([^']+)'", panel.read_text(encoding="utf-8"))
        if match:
            PROMPT = match.group(1)
    cases = [
        ("separate", "normal"),
        ("code", "normal"),
        ("direct", "normal"),
        ("separate", "failed"),
        ("separate", "unsupported"),
        ("separate", "keep"),
    ]
    if not options.all:
        cases = [] if options.long else [(options.mode, options.case)]
    if options.long:
        options.pcm = True
        cases.append(("separate", "long"))
    for mode, case in cases:
        run_case(options, mode, case)
