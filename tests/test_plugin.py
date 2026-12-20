#!/usr/bin/python3 -I
"""Validate the voice panel in an isolated, local Codex CLI instance.

Does not start a model turn, open a real conversation, touch the microphone, or
grant hook trust. Only run this check on trusted plugins, as Codex launches
their declared MCP server. A disposable account-free profile is created and
removed inside the temporary directory chosen by the test runner.
"""

import argparse
import json
import os
from pathlib import Path
import queue
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


class ToolProtocol(unittest.TestCase):
    """Exercise bundled dispatch in process, without starting the CLI or a component."""

    clip = "1a" * 16
    draft = "2b" * 16
    panel = {"threadId": "panel-host"}
    model = {"threadId": "chat", "x-codex-turn-metadata": {"thread_id": "chat", "turn_id": "t1"}}

    @classmethod
    def setUpClass(cls):
        plugin = Path(__file__).resolve().parents[1] / "plugins" / "voice-notes"
        with patch.object(sys, "path", [str(plugin), *sys.path]):
            import server
            import storage

        cls.server, cls.storage = server, storage
        cls.tools = {t["name"]: t for t in server.dispatch("tools/list", {})["tools"]}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        for module, name, value in (
            (self.storage, "ROOT", Path(temp.name) / "audio"),
            (self.server, "ASR_ROOT", Path(temp.name) / "asr"),
            (self.server.speech, "PROFILE_DIR", Path(temp.name) / "profile"),
        ):
            guard = patch.object(module, name, value)
            guard.start()
            self.addCleanup(guard.stop)

    def request(self, name, meta, **args):
        return self.server.dispatch("tools/call", {"name": name, "_meta": meta, "arguments": args})

    def denied(self, reply):
        self.assertIs(reply.get("isError"), True)
        self.assertNotIn("structuredContent", reply)
        self.assertTrue(all(block["type"] == "text" for block in reply["content"]))

    def test_listen_discloses_local_metadata_write(self):
        hints = self.tools["voice_listen"]["annotations"]
        self.assertIs(hints["readOnlyHint"], False)
        self.assertIs(hints["idempotentHint"], False)
        self.assertIs(hints["destructiveHint"], False)
        self.assertIs(hints["openWorldHint"], False)
        for name in ("voice_profile", "voice_start", "voice_panel"):
            self.assertIs(self.tools[name]["annotations"]["readOnlyHint"], True)
        for name in ("voice_save", "voice_prepare", "voice_reuse", "voice_register"):
            with self.subTest(name=name):
                self.assertIs(self.tools[name]["annotations"]["idempotentHint"], False)

    def test_library_and_preview_disclose_interrupted_batch_recovery(self):
        # Opening the start store can restore metadata from an interrupted
        # preparation. Both tools remain app-only, with no external access.
        with self.storage.opened(self.storage.START, create=True) as store:
            store.save(self.clip, b"synthetic", 300, profile=False)
        handoff = self.server.handoff
        journal = self.storage.folder(self.storage.START) / handoff._JOURNAL
        for name, args in (("voice_library", {}), ("voice_preview", {"clip": self.clip})):
            with self.subTest(name=name):
                with (
                    patch.object(handoff, "_remove_journal", side_effect=SystemExit),
                    self.assertRaises(SystemExit),
                ):
                    self.request("voice_prepare", self.panel, clips=[self.clip], draftId=self.draft)
                self.assertTrue(journal.exists())
                reply = self.request(name, self.panel, place="start", **args)
                self.assertFalse(reply.get("isError"))
                self.assertFalse(journal.exists())
                with self.storage.opened(self.storage.START) as store:
                    self.assertNotIn("landing", store.metadata(self.clip)[0])
                tool = self.tools[name]
                self.assertEqual(tool["_meta"]["ui"]["visibility"], ["app"])
                self.assertIs(tool["annotations"]["readOnlyHint"], False)
                self.assertIs(tool["annotations"]["destructiveHint"], False)
                self.assertIs(tool["annotations"]["openWorldHint"], False)

    def test_read_retry_is_scoped_and_missing_turn_cannot_reset_owner_receipt(self):
        with self.storage.opened(self.storage.START, create=True) as store:
            store.save(self.clip, b"synthetic", 300, profile=False)
        ready = self.request("voice_prepare", self.panel, clips=[self.clip])
        self.assertFalse(ready.get("isError"))

        def metadata():
            with self.storage.opened(self.storage.START) as store:
                return store.metadata(self.clip)[0]

        first = self.request("voice_listen", self.model, clip=self.clip)
        self.assertEqual(first["content"][0]["type"], "audio")
        bound = metadata()
        self.assertEqual(bound["landing"], self.server.handoff.owner("chat"))
        self.assertEqual(bound["turn"], "t1")
        with patch.object(
            self.storage.Store, "write_meta", side_effect=AssertionError("same-turn retry wrote metadata")
        ):
            self.assertEqual(self.request("voice_listen", self.model, clip=self.clip), first)
        self.assertEqual(metadata(), bound)
        for meta in (
            {"threadId": "other", "x-codex-turn-metadata": {"thread_id": "other", "turn_id": "t2"}},
            {"threadId": "chat"},
            {"threadId": "chat", "x-codex-turn-metadata": {"thread_id": "chat"}},
            {"threadId": "chat", "x-codex-turn-metadata": {"turn_id": "t2"}},
            {"threadId": "chat", "x-codex-turn-metadata": {"thread_id": "chat", "turn_id": False}},
        ):
            with self.subTest(meta=meta):
                self.denied(self.request("voice_listen", meta, clip=self.clip))
                self.assertEqual(metadata(), bound)
        later = {"threadId": "chat", "x-codex-turn-metadata": {"thread_id": "chat", "turn_id": "t2"}}
        self.assertEqual(self.request("voice_listen", later, clip=self.clip), first)
        self.assertEqual(metadata(), {**bound, "turn": "t2"})

    def test_erase_only_accepts_the_confirmed_state(self):
        tool = self.tools["voice_forget"]
        self.assertIn("revision", tool["inputSchema"]["required"])
        self.assertEqual(tool["_meta"]["ui"]["visibility"], ["app"])
        self.assertIs(tool["annotations"]["destructiveHint"], True)
        with patch.object(self.server.speech, "speaker", return_value={"enrolled": False}) as speaker:
            for action, revision in (("forget", "a-b"), ("uninstall", "a-b"), ("uninstall", "none")):
                with self.subTest(action=action, revision=revision):
                    speaker.reset_mock()
                    reply = self.request("voice_forget", self.panel, action=action, revision=revision)
                    self.assertFalse(reply.get("isError"), reply)
                    speaker.assert_called_once_with(action, revision=revision)

    def test_missing_or_invalid_confirmation_never_reaches_speaker(self):
        for action in ("forget", "uninstall"):
            variants = [{}] + [{"revision": v} for v in (None, "", False, "a-b\n", "x" * 60)]
            if action == "forget":
                variants.append({"revision": "none"})
            for args in variants:
                with (
                    self.subTest(action=action, args=args),
                    patch.object(self.server.speech, "speaker") as speaker,
                ):
                    self.denied(self.request("voice_forget", self.panel, action=action, **args))
                    speaker.assert_not_called()

    def test_model_metadata_cannot_authorize_panel_changes(self):
        with (
            patch.object(self.server.speech, "speaker") as speaker,
            patch.object(self.server.handoff, "prepare") as prepare,
        ):
            for meta in (
                self.model,
                {**self.panel, "callId": ""},
                {**self.panel, "sessionId": None},
                {**self.panel, "x-codex-turn-metadata": {}},
            ):
                with self.subTest(meta=meta):
                    self.denied(self.request("voice_forget", meta, action="forget", revision="a-b"))
                    args = {"clips": [self.clip], "draftId": self.draft}
                    self.denied(self.request("voice_prepare", meta, **args))
            speaker.assert_not_called()
            prepare.assert_not_called()

    def test_prepare_accepts_only_an_optional_lowercase_hex_draft(self):
        schema = self.tools["voice_prepare"]["inputSchema"]
        self.assertNotIn("draftId", schema["required"])
        self.assertIn("draftId", schema["properties"])
        draft = schema["properties"]["draftId"]
        self.assertEqual(draft["type"], "string")
        self.assertRegex(self.draft, draft["pattern"])
        invalid = (
            None, False, 123, [], {}, "", self.draft.upper(), "g" * 32,
            self.draft[:-1], self.draft + "0", self.draft + "\n",
        )
        with patch.object(self.server.handoff, "prepare", return_value=[]) as prepare:
            for value in invalid:
                with self.subTest(value=value):
                    args = {"clips": [self.clip], "draftId": value}
                    self.denied(self.request("voice_prepare", self.panel, **args))
            prepare.assert_not_called()
            for args in ({}, {"draftId": self.draft}):
                with self.subTest(args=args):
                    prepare.reset_mock()
                    reply = self.request("voice_prepare", self.panel, clips=[self.clip], **args)
                    self.assertFalse(reply.get("isError"), reply)
                    prepare.assert_called_once()
                    self.assertEqual(prepare.call_args.kwargs.get("draft_id"), args.get("draftId"))
                    self.assertNotIn(self.draft, json.dumps(reply))

    def test_only_explicit_start_reuse_can_copy_a_prepared_clip(self):
        schema = self.tools["voice_reuse"]["inputSchema"]
        self.assertEqual(schema["required"], ["clip"])
        self.assertIs(schema["properties"]["copyPrepared"]["const"], True)
        self.assertEqual(
            schema["properties"]["draftId"],
            self.tools["voice_prepare"]["inputSchema"]["properties"]["draftId"],
        )
        with self.storage.opened(self.storage.START, create=True) as store:
            store.save(self.clip, b"synthetic", 300, profile=False)
        prepared = self.request("voice_prepare", self.panel, clips=[self.clip], draftId="d" * 32)
        self.assertFalse(prepared.get("isError"))
        flags = {"draftId": self.draft, "copyPrepared": True}
        target = {**flags, "place": "start"}
        handoff = self.server.handoff
        with patch.object(handoff, "copy_prepared", wraps=handoff.copy_prepared) as copy:
            for args in (
                flags, {**target, "full": True}, {"draftId": self.draft, "place": "start"},
                {"copyPrepared": True, "place": "start"}, {**target, "draftId": None},
                {**target, "draftId": self.draft.upper()}, {**target, "copyPrepared": 1},
                {**target, "copyPrepared": False},
            ):
                with self.subTest(args=args):
                    self.denied(self.request("voice_reuse", self.panel, clip=self.clip, **args))
            self.denied(self.request("voice_reuse", self.model, clip=self.clip, **target))
            copy.assert_not_called()
            reply = self.request("voice_reuse", self.panel, clip=self.clip, **target)
            self.assertNotEqual(reply["structuredContent"]["clip"], self.clip)
            self.assertNotIn(self.draft, json.dumps(reply))
            copy.assert_called_once()
            self.assertEqual(copy.call_args.args[1]["clip"], self.clip)
            self.assertEqual(copy.call_args.args[2], self.draft)

    def test_invalid_profile_request_stays_a_tool_error(self):
        with patch.object(self.server.speech, "speaker") as speaker:
            for args in ({"action": "forget", "pcm": ""}, {"action": "status", "pcm": "x"}):
                with self.subTest(args=args):
                    self.denied(self.request("voice_profile", self.panel, **args))
            speaker.assert_not_called()

    def test_invalid_recording_configuration_is_rejected_before_decoding(self):
        payload = {"clip": self.clip, "pcm": "synthetic"}
        with patch.object(self.server.speech, "request_pcm", side_effect=ValueError) as decode:
            for profile in (None, 0, {}, "", "none", "a" * 60, "-x", "a\n", "\ud800"):
                with self.subTest(profile=profile):
                    self.denied(self.request("voice_save", self.panel, **payload, profile=profile))
            self.denied(self.request("voice_register", self.panel, pcm="A" * 1100001))
            self.assertEqual(decode.call_count, 0)

    def test_explicit_invalid_thread_id_cannot_fall_back_to_the_turn(self):
        with self.storage.opened("chat", create=True) as store:
            store.save(self.clip, b"synthetic", 300, profile=False)
        for bad in (None, False, "", []):
            with self.subTest(thread=bad):
                self.denied(self.request("voice_listen", {**self.model, "threadId": bad}, clip=self.clip))
        with self.storage.opened("chat") as store:
            self.assertEqual(store.metadata(self.clip)[0]["turn"], "")


class IsolatedServer:
    def __init__(self, root, verbose):
        path = shutil.which("codex")
        require(path, "codex missing from PATH")
        self.exe = Path(path).resolve()
        self.root = root
        self.verbose = verbose
        self.env = {
            "PATH": str(self.exe.parent) + ":/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "SHELL": "/bin/sh",
            "LOGNAME": "voice_test",
            "USER": "voice_test",
            "NO_PROXY": "localhost,127.0.0.1",
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "ALL_PROXY": "http://127.0.0.1:9",
        }
        for key in (
            "HOME",
            "CODEX_HOME",
            "TMPDIR",
            "XDG_CACHE_HOME",
            "XDG_STATE_HOME",
            "XDG_CONFIG_HOME",
            "XDG_DATA_HOME",
            "XDG_RUNTIME_DIR",
        ):
            folder = root / key
            folder.mkdir(mode=0o700)
            self.env[key] = str(folder)

        self.cfg = root / "CODEX_HOME/config.toml"
        self.cfg.write_text(f"""
check_for_update_on_startup = false
model_provider = "test"
[analytics]
enabled = false
[model_providers.test]
name = "test"
base_url = "http://127.0.0.1:9/v1"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
[projects.{json.dumps(str(root))}]
trust_level = "trusted"
""")
        self.seq = 0
        self.out = queue.Queue()
        self.log = root / "stderr.log"
        self.plugin = self.catalog = None

    def debug(self, *values):
        if self.verbose:
            print(*values)

    def cli(self, *argv):
        result = subprocess.run(
            [str(self.exe), *argv],
            text=True,
            capture_output=True,
            cwd=self.root,
            env=self.env,
            timeout=20,
        )
        require(result.returncode == 0, f"{argv}: {result.stderr}")
        return result.stdout

    def install(self, marketplace, plugin):
        print(self.cli("--version").strip())
        if not marketplace:
            stub = Path(__file__).resolve().with_name("stub.py")
            require(stub.is_file(), "Provide a marketplace root or include stub.py")
            with self.cfg.open("a") as f:
                print(
                    f"""
[mcp_servers.voice_probe]
command = "python3"
args = ["-I", {json.dumps(str(stub))}]
""",
                    file=f,
                )
            return

        src = marketplace.resolve()
        self.catalog = src / ".agents/plugins/marketplace.json"
        cat = json.loads(self.catalog.read_text())
        self.plugin = f"{plugin or cat['plugins'][0]['name']}@{cat['name']}"
        self.debug(self.cli("plugin", "marketplace", "add", str(src), "--json"))
        install = json.loads(self.cli("plugin", "add", self.plugin, "--json"))
        require(install["pluginId"] == self.plugin, "Plugin ID mismatch")
        print("Installed in disposable profile:", self.plugin, install.get("version"))

    def __enter__(self):
        with self.log.open("w") as err:
            self.proc = subprocess.Popen(
                [str(self.exe), "app-server", "--stdio"],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=err,
                cwd=self.root,
                env=self.env,
                text=True,
                start_new_session=True,
            )
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        return self

    def __exit__(self, *exc):
        self.proc.stdin.close()
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            os.killpg(self.proc.pid, signal.SIGTERM)
            self.proc.wait(4)
        self.reader.join(1)
        self.proc.stdout.close()
        if exc[0] or self.verbose:
            print(self.log.read_text()[:1800])

    def _read(self):
        for line in self.proc.stdout:
            self.out.put(json.loads(line))
        self.out.put(None)

    def rpc(self, method, params=None, *, notification=False):
        self.seq += 1
        request = {"method": method, "params": params or {}}
        if not notification:
            request["id"] = self.seq
        self.proc.stdin.write(json.dumps(request) + "\n")
        self.proc.stdin.flush()
        if notification:
            return
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                obj = self.out.get(timeout=max(0.05, deadline - time.monotonic()))
            except queue.Empty:
                break
            require(obj is not None, "Server exited during " + method)
            if "method" in obj:
                self.debug("Notification", str(obj)[:350])
                require("id" not in obj, "Unexpected server request: " + obj["method"])
            elif obj.get("id") == self.seq:
                require("error" not in obj, method + ": " + str(obj.get("error")))
                return obj["result"]
        raise TimeoutError(method)

    def initialize(self):
        hello = self.rpc(
            "initialize",
            {
                "clientInfo": {"name": "voice_test", "version": "1.0"},
                "capabilities": {"experimentalApi": True},
            },
        )
        require(Path(hello["codexHome"]).resolve() == self.cfg.parent.resolve(), "Isolation failed")
        self.rpc("initialized", notification=True)
        if self.plugin:
            p = self.rpc(
                "plugin/read",
                {
                    "marketplacePath": str(self.catalog),
                    "pluginName": self.plugin.split("@")[0],
                },
            )["plugin"]
            require(p["summary"]["enabled"] and p["summary"]["installed"], "Plugin not enabled")
            require(
                p["mcpServers"],
                "MCP server missing from plugin/read. Check portable mcp.json, including command.",
            )
            print("MCP servers:", p["mcpServers"])
            print("Packaged hooks:", [h["eventName"] for h in p["hooks"]])

    def inventory(self, thread=None, detail="full"):
        params = {"detail": detail}
        if thread:
            params["threadId"] = thread
        statuses = self.rpc("mcpServerStatus/list", params)["data"]
        found = []
        for server in statuses:
            if self.plugin and server.get("pluginId") != self.plugin:
                continue
            self.debug(
                "Server",
                server["name"],
                "tools",
                list(server["tools"]),
                "error",
                server.get("toolsError"),
            )
            for tool in server["tools"].values():
                meta = tool.get("_meta") or {}
                entries = (meta.get("openai/ui") or {}).get("entrypoints", [])
                if any(e.get("type") == "thread" for e in entries):
                    found.append((server, tool))
        print(
            "Inventory",
            detail,
            "with thread" if thread else "without thread",
            "→",
            [t["name"] for _, t in found],
        )
        return found

    def test(self, tools):
        self.initialize()
        self.inventory()
        thread = self.rpc(
            "thread/start",
            {
                "cwd": str(self.root),
                "ephemeral": True,
                "sandbox": "read-only",
                "approvalPolicy": "never",
            },
        )["thread"]["id"]
        entries = self.inventory(thread)
        require(entries, "No thread entrypoint in MCP inventory")
        if tools:
            require(self.inventory(thread, "toolsAndAuthOnly"), "No entrypoint in reduced inventory")
        if self.plugin:
            details = self.rpc("hooks/list", {"threadId": thread})
            for d in details["data"]:
                require(not d["errors"], "Hook load errors: " + str(d["errors"]))
                print(
                    "Hook trust in disposable profile:",
                    [
                        (h["eventName"], h["trustStatus"])
                        for h in d["hooks"]
                        if h.get("pluginId") == self.plugin
                    ],
                )
        try:
            apps = self.rpc("app/list", {"threadId": thread})["data"]
            self.debug("app/list count, excludes local tools:", len(apps))
        except RuntimeError as e:
            self.debug("app/list unavailable (non-critical):", e)
        server, tool = entries[0]
        if self.plugin == "voice-notes@voice-local":
            catalog = server["tools"]
            hints = catalog["voice_listen"]["annotations"]
            require(hints.get("readOnlyHint") is False, "Host missed the local metadata write")
            require(hints.get("idempotentHint") is False, "Host missed turn-dependent writes")
            forget = catalog["voice_forget"]["inputSchema"]
            require("revision" in forget["required"], "Host omitted required voiceprint revision")
            prepare = catalog["voice_prepare"]["inputSchema"]
            require(
                "draftId" in prepare["properties"] and "draftId" not in prepare["required"],
                "Host omitted optional draft identity",
            )
        ui = tool["_meta"]["ui"]
        uri = ui["resourceUri"]
        require(uri.startswith("ui://"), "Malformed app resource URI")
        print("Panel:", tool["name"], "visibility", ui.get("visibility"))
        key = {"threadId": thread, "server": server["name"]}
        result = self.rpc("mcpServer/tool/call", {**key, "tool": tool["name"], "arguments": {}})
        require(not result.get("isError"), str(result)[:350])
        contents = self.rpc("mcpServer/resource/read", {**key, "uri": uri})["contents"]
        require(contents, "Empty resource result")
        item = contents[0]
        permissions = item.get("_meta", {}).get("ui", {}).get("permissions", {})
        print(
            "Resource:",
            item["uri"],
            item["mimeType"],
            len(item["text"]),
            "chars",
            "permissions",
            permissions,
        )
        require(item["mimeType"] == "text/html;profile=mcp-app", "Wrong MCP App MIME type")
        require(item["uri"] == uri and item["text"].strip(), "Missing or mismatched panel HTML")
        require("microphone" in permissions, "Missing microphone permission")
        if not self.plugin:
            log = self.root / "HOME/probe-log"
            rows = [json.loads(line) for line in log.read_text().splitlines()]
            calls = [r["params"] for r in rows if r["method"] == "tools/call"]
            require(calls and calls[-1]["_meta"]["threadId"] == thread, "MCP thread binding missing")
            require(result["_meta"]["ticket"] == "secret", "Missing result metadata")
        print("PASS: local discovery, thread entry, tool call, UI resource and microphone declaration.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "marketplace",
        nargs="?",
        type=Path,
        help="Directory containing .agents/plugins/marketplace.json",
    )
    parser.add_argument("--plugin", help="Plugin name. Default first one in the marketplace")
    parser.add_argument("--verbose", "-v", action="store_true")
    parser.add_argument("--tools", action="store_true", help="Check toolsAndAuthOnly response too")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as temp:
        check = IsolatedServer(Path(temp), args.verbose)
        check.install(args.marketplace, args.plugin)
        with check:
            check.test(args.tools)


if __name__ == "__main__":
    main()
