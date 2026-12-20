"""Exercise the global MCP panel before the first user message.

Run with python3 -I -B tests/test_global_inventory.py .
Uses an isolated profile, no account, microphone, real conversation or hook
approval. A local test model guard asserts that no model requests were made.
"""

import http.server
from pathlib import Path
import sys
import tempfile
import threading

MARKET = Path(__file__).resolve().parents[1]
if __name__ == "__main__" and len(sys.argv) > 1:
    MARKET = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(MARKET / "tests"), str(MARKET)]
from maintenance import catalog  # noqa: E402
from test_plugin import IsolatedServer, require  # noqa: E402


class ModelGuard(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.posts.append(self.path)
        self.send_error(400, "No model calls expected before the first turn")

    def log_message(self, *args):
        pass


def check_view(rig, resource):
    (item,) = rig.rpc("mcpServer/resource/read", resource)["contents"]
    require(
        item["uri"] == resource["uri"]
        and item["mimeType"] == "text/html;profile=mcp-app"
        and 'data-place="start"' in item["text"].split("<head>", 1)[0],
        "Missing or wrong global panel",
    )
    require("microphone" in item["_meta"]["ui"]["permissions"], "No mic declaration")


def check_start(reply):
    state = reply.get("structuredContent", {})
    require(
        not reply.get("isError") and state.get("ready") is True and state.get("place") == "start",
        "Global startup tool failed before any turn",
    )


def check(rig, api):
    rig.initialize()
    data = list(catalog._pages(rig.rpc, "mcpServerStatus/list", detail="toolsAndAuthOnly"))
    # Check the schema actually returned by the installed fixture. Stale or
    # incomplete servers must fail discovery before calling any entrypoint.
    report = catalog._mcp(data)
    require(report["ok"], f"Incompatible voice tool inventory: {report}")
    entries = []
    for server in data:
        if server.get("pluginId") != rig.plugin:
            continue
        for name, tool in server["tools"].items():
            meta = tool.get("_meta", {})
            for standard in ("ui", "openai/ui"):
                entrypoints = meta.get(standard, {}).get("entrypoints", [])
                if any(entry.get("type") == "global" for entry in entrypoints):
                    entries.append((server["name"], name, meta["ui"]["resourceUri"]))
                    break
    require(
        entries == [("voicenotes", "voice_start", "ui://voicenotes/start-v2.html")],
        "Missing or unexpected global entry without a thread",
    )
    ((server, name, uri),) = entries
    payload = {"server": server, "tool": name, "arguments": {}}
    resource = {"server": server, "uri": uri}
    check_view(rig, resource)
    print("PASS", name, "discoverable, HTML readable with no thread")
    try:
        reply = rig.rpc("mcpServer/tool/call", payload)
    except RuntimeError as e:
        require("missing field `threadId`" in str(e), str(e))
        print("Host requires thread/start for calls (no turn/start).")
    else:
        check_start(reply)
    for ephemeral in (True, False):
        attrs = (
            {"ephemeral": True, "permissions": ":read-only", "threadSource": "mcp_extension_host"}
            if ephemeral
            else {
                "cwd": str(rig.root),
                "sandbox": "read-only",
                "approvalPolicy": "never",
                "ephemeral": False,
            }
        )
        thread = rig.rpc("thread/start", attrs)["thread"]
        require(not thread["turns"], "Unexpected initial turn")
        tid = thread["id"]
        call = rig.rpc(
            "mcpServer/tool/call",
            {**payload, "threadId": tid, "_meta": {"threadId": tid, "thread_id": tid}},
        )
        check_start(call)
        check_view(rig, {**resource, "threadId": tid})
        kind = "ephemeral" if ephemeral else "persistent"
        print("PASS", name, "works in a blank", kind, "thread")
    require(not api.posts, "Unexpected model POST")


if __name__ == "__main__":
    with (
        tempfile.TemporaryDirectory(prefix="voice-inventory-") as directory,
        http.server.ThreadingHTTPServer(("127.0.0.1", 0), ModelGuard) as api,
    ):
        api.posts = []
        worker = threading.Thread(target=api.serve_forever, daemon=True)
        worker.start()
        try:
            rig = IsolatedServer(Path(directory), False)
            cfg = rig.cfg.read_text()
            require("127.0.0.1:9/v1" in cfg, "No mock provider to replace")
            rig.cfg.write_text(cfg.replace("127.0.0.1:9/v1", f"127.0.0.1:{api.server_port}/v1"))
            rig.install(MARKET, None)
            with rig:
                check(rig, api)
        finally:
            api.shutdown()
            worker.join(2)
        require(not api.posts, "Unexpected model POST")
        print("PASS no model requests")
