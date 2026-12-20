"""Fresh-window integration, using only temporary accounts and a loopback provider.

Run separately or through maintain.py verify transport/full. Never call live
tools or use a live conversation. An isolated shortcut is optional, so detection
and repair can be tested even when the desktop build is no longer supported.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
MAINTENANCE = ROOT / "skills" / "maintain-voice-notes" / "SKILL.md"
REPORT = "帮我维护这个语音插件。第一轮能录，第二轮没有麦克风。"
sys.path.insert(0, str(HERE))
from test_plugin import IsolatedServer, require  # noqa: E402
import test_voice_transport as transport  # noqa: E402


def trial(temp):
    profile = IsolatedServer(temp, False)
    home = Path(profile.env["HOME"])
    require(
        home.parent == temp and Path(profile.env["CODEX_HOME"]).parent == temp,
        "Disposable profile not available",
    )
    empty = temp / "空白 新窗口"
    other = temp / "另一个项目" / "子目录"
    empty.mkdir()
    other.mkdir(parents=True)
    (other.parent / ".git").mkdir()
    shadow = other / "maintain.py"
    shadow.write_text("raise AssertionError('wrong project')")
    (other / "json.py").write_text("raise AssertionError('wrong import')")
    launcher = ROOT / "maintain.py"

    def invoke(cwd, *args, ok=True):
        result = subprocess.run(
            [sys.executable, "-IB", launcher, *args],
            stdin=subprocess.DEVNULL,
            cwd=cwd,
            env=profile.env,
            capture_output=True,
            timeout=45,
        )
        require(result.returncode in (0, 1) and result.stdout, "CLI did not return JSON")
        data = json.loads(result.stdout)
        require(data["ok"] == (result.returncode == 0), "Exit code and output disagree")
        if ok:
            require(data["ok"], "Expected success in isolated profile")
        return data

    # Exercise the exact release entry, not a copied mock.
    installed = subprocess.run(
        [sys.executable, "-IB", ROOT / "install.py", "--skills"],
        stdin=subprocess.DEVNULL,
        cwd=empty,
        env=profile.env,
        capture_output=True,
        timeout=90,
    )
    require(installed.returncode == 0, "Fixture plugin/skill installation failed")
    require(invoke(other, "skills", "install")["installed"] == 0, "Not idempotent")
    link = home / ".agents" / "skills" / "maintain-voice-notes"
    launcher = (link / ".." / ".." / "maintain.py").resolve(strict=True)
    require(launcher == ROOT / "maintain.py", "Wrong code path")
    for cwd in (empty, other):
        report = invoke(cwd, "doctor", "--live", ok=False)
        require(report["plugin"]["ok"] and report["links"]["ok"], "Registration mismatch")
        live = report["live"]
        require(live["skills"]["ok"] and live["mcp"]["ok"], "Discovery failed")
        require(not live["cleanup"]["ready"], "Installation must not trust hooks")
        require(report["desktop"]["menu"] == "missing", "Unexpected desktop changes")
    print("PASS fresh project and unrelated nested project; no auto-trust or desktop install")

    # A fresh window must have recovery directions even when the personal
    # skill itself has vanished. The installed plugin is still discoverable.
    link.unlink()
    report = invoke(empty, "doctor", "--live", ok=False)
    require(report["live"]["skills"]["maintenance"] == "missing", "Stale personal skill")
    require(report["live"]["skills"]["prompts"] == "ready", "Lost voice prompt skill")
    skills = ROOT / "plugins" / "voice-notes" / "skills" / "voice-prompts" / "SKILL.md"
    require("plugin list --marketplace voice-local --json" in skills.read_text(), "No fallback")
    require(invoke(empty, "skills", "install")["installed"] == 1, "Missing link not repaired")
    print("PASS installed prompt skill explains recovery when the personal link is missing")

    profile.cli("plugin", "remove", "voice-notes@voice-local", "--json")
    report = invoke(other, "doctor", "--live", ok=False)
    skills = report["live"]["skills"]
    require(not report["plugin"]["ok"] and skills["prompts"] == "missing", "Stale plugin")
    require(skills["maintenance"] == skills["test"] == "ready", "Skill depends on plugin")
    print("PASS independent maintenance and trial skills after plugin removal")

    require(invoke(empty, "skills", "remove")["removed"] == 2, "Missing owned entry")
    require(invoke(empty, "skills", "remove")["removed"] == 0, "Removal not idempotent")
    require(not invoke(other, "skills", "status", ok=False)["ok"], "Stale status")
    # A new agent no longer has a working link or an installed plugin. Resolve
    # the source afresh, rather than reusing the pre-removal launcher path.
    sources = json.loads(profile.cli("plugin", "marketplace", "list", "--json"))
    (local,) = [m for m in sources["marketplaces"] if m["name"] == "voice-local"]
    require(local["marketplaceSource"]["sourceType"] == "local", "Unexpected marketplace")
    launcher = (Path(local["root"]) / "maintain.py").resolve(strict=True)
    require(launcher == ROOT / "maintain.py", "Wrong recovery source")
    require(invoke(empty, "skills", "install")["installed"] == 2, "Repair failed")
    require((link / "SKILL.md").resolve(strict=True) == MAINTENANCE, "Wrong skill restored")
    require(shadow.is_file(), "Unexpected external project change")
    print("PASS remove twice and recover from local marketplace with plugin unavailable")


class SkillReceiver(transport.FakeModel):
    """Distinguish a visible skill name from an explicitly loaded policy."""

    def respond(self):
        size = int(self.headers.get("Content-Length", 0))
        require(0 < size < 4_000_000, "Invalid request from the fixture")
        body = self.rfile.read(size)
        request = json.loads(body)

        def content(role):
            return "\n".join(
                part.get("text", "")
                for item in request["input"]
                if item.get("role") == role
                for part in item.get("content", [])
                if isinstance(part, dict)
            )

        context, user = content("developer"), content("user")
        for name in ("maintain-voice-notes", "test-voice-notes"):
            require(name in context, f"Missing skill in first model input: {name}")
        require(("voice-notes:voice-prompts" in context) == self.server.plugin, "Stale inventory")
        require("<name>test-voice-notes</name>" not in user, "Unexpected trial policy")
        if not self.server.plugin:
            require(MAINTENANCE.read_text().strip() in user, "Maintenance policy not loaded")
        # FakeModel returns a canned acknowledgment for the empty list of tool calls.
        original = self.rfile
        try:
            self.rfile = io.BytesIO(body)
            super().respond()
        finally:
            self.rfile = original


def first_prompt():
    """Exercise real app-server first-turn discovery without an online model."""
    with (
        tempfile.TemporaryDirectory(prefix="first-") as root,
        transport.ThreadingHTTPServer(("127.0.0.1", 0), SkillReceiver) as mock,
    ):
        mock.ids, mock.requests, mock.error = [], 0, None
        mock.case, mock.mode = "normal", "direct"
        worker = threading.Thread(target=mock.serve_forever, daemon=True)
        worker.start()
        try:
            profile = transport.Profile(Path(root).resolve(), ROOT, mock, False)
            subprocess.run(
                [sys.executable, "-IB", ROOT / "maintain.py", "skills", "install"],
                cwd=root,
                env=profile.env,
                check=True,
                capture_output=True,
                timeout=10,
            )
            mock.plugin = True
            with profile.run(), patch.object(transport, "PROMPT", REPORT):
                profile.start()
                profile.turn(transport.PROMPT)
                require(mock.requests == 1 and not profile.receipts, "Unexpected tool calls")
            print("PASS both skills and plugin in first model input for a fresh local chat")

            profile.cli("plugin", "remove", "voice-notes@voice-local", "--json")
            mock.plugin, mock.requests = False, 0
            with profile.run(), patch.object(transport, "PROMPT", "$maintain-voice-notes\n" + REPORT):
                (catalog,) = profile.rpc("skills/list", {"cwds": [root], "forceReload": True})["data"]
                (skill,) = [s for s in catalog["skills"] if s["name"] == "maintain-voice-notes"]
                require(
                    "语音插件" in skill["description"] and "第二轮" in skill["description"],
                    "Missing generic plugin or follow-up cue in the skill catalog",
                )
                # Profile.start() requires the voice MCP. This case must work without it.
                options = dict(cwd=root, approvalPolicy="never", sandbox="read-only", ephemeral=True)
                profile.tid = profile.rpc("thread/start", options)["thread"]["id"]
                profile.turn(transport.PROMPT)
                require(mock.requests == 1 and not profile.receipts, "Unexpected tool calls")
            print("PASS explicit maintenance policy in first turn with plugin removed")
        finally:
            mock.shutdown()
            worker.join(3)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="windows-") as root:
        trial(Path(root).resolve())
    first_prompt()
