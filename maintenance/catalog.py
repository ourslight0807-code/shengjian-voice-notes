"""Inspect the local Codex catalog in the selected trusted workspace.

The stdio app-server may start configured MCP servers or refresh catalogs. This
probe only lists metadata. It never opens a thread, invokes a tool, changes trust
or returns response bodies, paths, credentials, hook commands or process logs.
"""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import re
import selectors
import shutil
import signal
import subprocess
import time

PLUGIN = "voice-notes@voice-local"
SOURCES = Path(__file__).resolve().parents[1] / "skills"
DESKTOP_CLI = Path("/usr/lib/chatgpt/resources/codex")
TIMEOUT = 25
REQUEST_TIMEOUT = 8
# The desktop adapter can only include these model IDs in a native receipt.
MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9./_:+-]{0,95}")
# Unknown provider names may contain account/project identifiers. Keep counting
# their capabilities, but only show recognizable public model families by name.
PUBLIC_MODEL = re.compile(
    r"(?:gpt-\d{1,2}(?:\.\d{1,2})?o?|gpt-audio|gpt-realtime|o[1-9]|codex)"
    r"(?:-(?:astra|sol|audio|realtime|mini|pro|nano|codex|preview)){0,4}"
    r"(?:-\d{4}-\d{2}-\d{2})?",
    re.ASCII,
)
HINTS = {
    "skills": "检查本机维护、试录技能的链接与同名冲突，以及声笺插件是否已启用。",
    "cleanup": "右键麦克风进入自动清理设置，由用户审阅 SessionEnd 命令并决定是否信任。",
    "mcp": "检查本机 voicenotes 的来源、工具权限与缓存版本，更新后完整退出并重开客户端。",
    "models": "核对当前提供商的模型目录和音频输入能力。目录无法证明本次已经收到声音。",
}


def _absolute_path():
    return os.pathsep.join(entry for entry in os.get_exec_path() if os.path.isabs(entry))


def cli_path() -> Path:
    """Resolve before changing cwd. Empty/relative PATH entries are project-local."""
    found = shutil.which("codex", path=_absolute_path())
    if found and os.path.isabs(found):
        try:
            return Path(found).resolve(strict=True)
        except (OSError, RuntimeError):
            pass
    return DESKTOP_CLI


@contextlib.contextmanager
def _server(cwd):
    with (
        subprocess.Popen(
            [cli_path(), "app-server", "--stdio"],
            cwd=cwd,
            env={**os.environ, "PATH": _absolute_path() or os.defpath},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            bufsize=0,
        ) as proc,
        selectors.DefaultSelector() as ready,
    ):
        try:
            ready.register(proc.stdout, selectors.EVENT_READ)
            os.set_blocking(proc.stdin.fileno(), False)
            buf = bytearray()
            sequence = 0
            end = time.monotonic() + TIMEOUT

            def rpc(method, params):
                nonlocal sequence
                sequence += 1
                deadline = min(end, time.monotonic() + REQUEST_TIMEOUT)
                request = {"method": method, "params": params}
                if method != "initialized":
                    request["id"] = sequence
                packet = json.dumps(request, ensure_ascii=False).encode() + b"\n"
                if proc.stdin.write(packet) != len(packet):
                    raise BrokenPipeError
                if "id" not in request:
                    return
                while time.monotonic() < deadline:
                    i = buf.find(b"\n")
                    if i == -1:
                        if not ready.select(max(0, deadline - time.monotonic())):
                            break
                        data = os.read(proc.stdout.fileno(), 65536)
                        if not data or len(buf) + len(data) > 8 * 1024 * 1024:
                            raise ValueError
                        buf.extend(data)
                        continue
                    response = json.loads(buf[:i])
                    del buf[: i + 1]
                    if "method" in response or response.get("id") != sequence:
                        continue  # notification or late reply to a previous request
                    if "error" in response or not isinstance(response.get("result"), dict):
                        raise ValueError
                    return response["result"]
                raise TimeoutError

            rpc(
                "initialize",
                {
                    "clientInfo": {"name": "voice_catalog", "version": "1"},
                    "capabilities": {"experimentalApi": True},
                },
            )
            rpc("initialized", {})
            yield rpc
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                # Only this probe's new process group, never the desktop session.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait(timeout=2)


def _rows(page):
    if page.get("error") is not None or not isinstance(page["data"], list):
        raise ValueError
    return page["data"]


def _pages(rpc, method, **params):
    seen = set()
    for _ in range(8):
        page = rpc(method, {"limit": 100, **params})
        yield from _rows(page)
        cursor = page.get("nextCursor") if method == "model/list" else page["nextCursor"]
        if cursor is None:
            return
        # The desktop counts UTF-16 code units, not Unicode code points.
        if (
            not isinstance(cursor, str) or not cursor or cursor in seen
            or len(cursor) > 4096 or len(cursor.encode("utf-16-le")) > 2 * 4096
        ):
            raise ValueError
        seen.add(cursor)
        params["cursor"] = cursor
    raise ValueError


def _skills(entry, expected_cache):
    def status(name, plugin):
        rows = [r for r in entry["skills"] if r["name"] == name]
        if len(rows) != 1:
            return "conflict" if rows else "missing"
        row = rows[0]
        if row["pluginId"] != plugin:
            return "wrong_source"
        path = row.get("path")
        if plugin:
            if expected_cache is None:
                return "wrong_source"
            source = expected_cache / "skills/voice-prompts/SKILL.md"
            if path != str(source):
                return "wrong_source"
        else:
            if row["scope"] != "user":
                return "wrong_source"
            source = SOURCES / name / "SKILL.md"
        if (
            not isinstance(path, str)
            or not Path(path).is_absolute()
            # resolve() can normalize away a missing component, trailing
            # slash or a file incorrectly used as a parent directory.
            or not os.path.isfile(path)
            or Path(path).resolve() != source
            or not source.is_file()
        ):
            return "wrong_source"
        return "ready" if row["enabled"] is True else "disabled"

    report = {
        "maintenance": status("maintain-voice-notes", None),
        "test": status("test-voice-notes", None),
        "prompts": status("voice-notes:voice-prompts", PLUGIN),
    }
    return {"ok": all(s == "ready" for s in report.values()), **report}


def _cleanup(entry, expected_cache=None):
    found = [
        h for h in entry["hooks"] if h.get("pluginId") == PLUGIN and h["eventName"] == "sessionEnd"
    ]
    if len(found) != 1:
        return {"ok": False, "ready": False, "trust": "conflict" if found else "missing"}
    hook = found[0]
    trust = hook.get("trustStatus")
    if trust not in ("trusted", "managed", "untrusted", "modified"):
        trust = "unknown"
    # Trust can survive an upgrade. Only the exact expanded command from the
    # verified cache belongs to this version. Never execute or print it.
    script = expected_cache / "cleanup.py" if expected_cache else None
    current = (
        script is not None
        and hook.get("command") == f'python3 -I -B "{script}"'
        and script.is_file()
        and script.resolve() == script
    )
    valid = (
        current
        and hook.get("source") == "plugin"
        and hook.get("handlerType") == "command"
        and trust != "unknown"
        and type(hook.get("enabled")) is bool
    )
    enabled = hook.get("enabled") is True
    return {
        "ok": valid,
        "command_current": current,
        "trust": trust,
        "enabled": enabled,
        "ready": valid and enabled and trust in ("trusted", "managed"),
    }


def _protocol(tools):
    """Check advertised capabilities without importing or invoking the plugin."""

    def mapping(value):
        return value if isinstance(value, dict) else {}

    def properties(tool, *required):
        schema = mapping(tools.get(tool, {}).get("inputSchema"))
        fields = mapping(schema.get("properties"))
        names = schema.get("required")
        # In particular, making full or draftId mandatory breaks older callers.
        # An optional revision cannot protect all removals on an older server.
        if (
            schema.get("type") != "object"
            or not isinstance(names, list)
            or len(names) != len(required)
            or not all(key in names and key in fields for key in required)
        ):
            return {}
        return {name: mapping(field) for name, field in fields.items()}

    def flag(field):
        return field.get("type") == "boolean" and field.get("const") is True

    def identifier(field):
        return field.get("type") == "string" and field.get("pattern") in (
            "^[a-f0-9]{32}$", "^[0-9a-f]{32}$"
        )

    def items(field):
        return mapping(field.get("items")) if field.get("type") == "array" else {}

    def clip_list(field):
        return (
            identifier(items(field))
            and type(field.get("minItems")) is int
            and field["minItems"] == 1
            and field.get("maxItems") == 500
            and field.get("uniqueItems") is True
        )

    def start_clip(fields):
        place = fields.get("place", {})
        return (
            identifier(fields.get("clip", {}))
            and place.get("type") == "string" and place.get("enum") == ["start"]
        )

    def profile_choice(field):
        choices = field.get("anyOf")
        return (
            isinstance(choices, list) and len(choices) == 2
            and any(mapping(c).get("type") == "string" for c in choices)
            and any(
                mapping(c).get("type") == "boolean" and c.get("const") is False
                for c in choices
            )
        )

    prepare = properties("voice_prepare", "clips")
    models = prepare.get("audioModels", {})
    profile = properties("voice_profile", "action", "pcm")
    save = properties("voice_save", "clip", "pcm", "profile")
    reuse = properties("voice_reuse", "clip")
    # The desktop sends an empty profile probe before saving, and always
    # supplies a start location, even when using ordinary recording mode.
    can_save = (
        profile.get("action", {}).get("type") == "string"
        and profile["action"].get("enum") == ["status"]
        and profile.get("pcm", {}).get("type") == "string"
        and start_clip(save)
        and save.get("pcm", {}).get("type") == "string"
        and profile_choice(save.get("profile", {}))
    )
    forget = properties("voice_forget", "action", "revision")
    action = forget.get("action", {})
    revision = forget.get("revision", {})
    listen = mapping(tools.get("voice_listen", {}).get("annotations"))
    return {
        "native": can_save and clip_list(prepare.get("clips", {}))
        and flag(prepare.get("native", {}))
        and flag(prepare.get("recover", {}))
        and items(models).get("type") == "string"
        and type(models.get("minItems")) is int and models["minItems"] == 1
        and models.get("maxItems") == 16 and models.get("uniqueItems") is True,
        "full": can_save and start_clip(reuse)
        and flag(save.get("full", {}))
        and flag(reuse.get("full", {}))
        and clip_list(prepare.get("fullClips", {})),
        "draft": start_clip(reuse) and identifier(prepare.get("draftId", {}))
        and identifier(reuse.get("draftId", {}))
        and flag(reuse.get("copyPrepared", {})),
        "revision_guard": action.get("type") == "string"
        and action.get("enum") in (["forget", "uninstall"], ["uninstall", "forget"])
        and revision.get("type") == "string"
        and revision.get("pattern") == "^[A-Za-z0-9][A-Za-z0-9_.-]{0,58}$",
        "listen_guard": identifier(properties("voice_listen", "clip").get("clip", {}))
        and listen.get("readOnlyHint") is False
        and listen.get("idempotentHint") is False,
    }


def _mcp(rows):
    found = [s for s in rows if s["name"] == "voicenotes"]
    if len(found) != 1:
        return {"ok": False, "registration": "conflict" if found else "missing"}
    srv = found[0]
    if (
        srv["pluginId"] != PLUGIN
        or srv["environmentId"] != "local"
        or srv["httpUrl"] is not None
        or srv["httpOrigin"] is not None
        or srv["toolsError"] is not None
    ):
        return {"ok": False, "registration": "not_local_or_unavailable"}
    tools = srv["tools"]
    if not isinstance(tools, dict) or not all(
        isinstance(tool, dict) and tool.get("name") == key for key, tool in tools.items()
    ):
        return {"ok": False, "tool_names": False}

    def ui(name):
        return tools.get(name, {}).get("_meta", {}).get("ui", {})

    def entry(name, kind, uri):
        view = ui(name)
        legacy = tools.get(name, {}).get("_meta", {}).get("openai/ui", {})
        schema = tools.get(name, {}).get("inputSchema")
        return (
            isinstance(schema, dict) and schema.get("type") == "object"
            and schema.get("required", []) == []
            and view.get("resourceUri") == uri
            and view.get("entrypoints") == legacy.get("entrypoints") == [{"type": kind}]
        )

    # A launcher has no user-selected arguments. A write tool (for example
    # voice_download) must never become one, even if it is app-only.
    no_other_entries = all(
        tool.get("_meta", {}).get(style, {}).get("entrypoints", []) == []
        for name, tool in tools.items()
        if name not in ("voice_panel", "voice_start")
        for style in ("ui", "openai/ui")
    )
    # Omitted UI visibility is model-visible. Check all keys, including additions
    # unknown to this version, and fail closed on an ambiguous visibility list.
    private = set(tools) - {"voice_panel", "voice_listen"}
    required = {
        "voice_start",
        "voice_profile",
        "voice_prepare",
        "voice_save",
        "voice_preview",
        "voice_library",
        "voice_reuse",
        "voice_keep",
        "voice_delete",
        "voice_register",
        "voice_download",
        "voice_forget",
    }
    both = (["model", "app"], ["app", "model"])
    report = {
        "entrypoints": no_other_entries
        and entry("voice_start", "global", "ui://voicenotes/start-v2.html")
        and entry("voice_panel", "thread", "ui://voicenotes/panel-v2.html")
        and ui("voice_panel").get("visibility") in both
        and "voice_listen" in tools
        and ui("voice_listen").get("visibility", ["model"]) in (["model"], *both),
        "app_only": required <= private
        and all(ui(n).get("visibility") == ["app"] for n in private),
        **_protocol(tools),
    }
    return {"ok": all(report.values()), **report}


def _models(rows):
    catalog = {}
    visible = set()
    for row in rows:
        model, modes = row["model"], row["inputModalities"]
        if (
            not isinstance(model, str)
            or not MODEL.fullmatch(model)
            or not isinstance(modes, list)
            # JavaScript trim() also strips the byte-order mark.
            or not all(isinstance(mode, str) and mode.replace("\ufeff", "").strip() for mode in modes)
        ):
            raise ValueError
        audio = "audio" in modes
        if catalog.setdefault(model, audio) != audio:
            raise ValueError
        if audio and row.get("hidden") is False:
            visible.add(model)
    names = sorted(m for m, enabled in catalog.items() if enabled and PUBLIC_MODEL.fullmatch(m))
    count = sum(catalog.values())
    return {
        "ok": bool(count),
        "audio": names[:16],
        "audio_count": count,
        "visible_audio_count": len(visible),
    }


def _inspect(rpc, cwd, expected_cache):
    def workspace(method, **params):
        page = rpc(method, {"cwds": [str(cwd)], **params})
        (entry,) = _rows(page)
        if (
            page.get("nextCursor") is not None or entry.get("error") is not None
            or Path(entry["cwd"]) != cwd
        ):
            raise ValueError
        return entry

    def desktop_mcp():
        # Match desktop/transport.js. A filtered server lookup must be
        # complete in one response, even when the first page has the server.
        page = rpc("mcpServerStatus/list", {"detail": "toolsAndAuthOnly", "serverName": "voicenotes"})
        rows = _rows(page)
        if page["nextCursor"] is not None:
            return {"ok": False, "error": "unexpected_pagination"}
        return _mcp(rows)

    def desktop_models():
        # The diagnostic may examine more pages than the desktop's time budget
        # allows. Availability and a catalogue usable for cleanup are distinct.
        count = 0

        def request(method, params):
            nonlocal count
            count += 1
            return rpc(method, params)

        result = _models(_pages(request, "model/list", includeHidden=True))
        result["native_receipt_catalog"] = count <= 4 and 0 < result["audio_count"] <= 16
        return result

    checks = {
        "skills": lambda: _skills(workspace("skills/list", forceReload=True), expected_cache),
        "cleanup": lambda: _cleanup(workspace("hooks/list"), expected_cache),
        "mcp": desktop_mcp,
        "models": desktop_models,
    }
    sections, notices = {}, []
    for key, probe in checks.items():
        try:
            section = probe()
        except TimeoutError:
            section = {"ok": False, "error": "timeout"}
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
            section = {"ok": False, "error": "unavailable_or_changed"}
        sections[key] = section
        if key == "cleanup" and not section["ok"]:
            section["ready"] = False
            notices.append("无法确认当前版本的自动清理命令。请先核对插件来源与缓存，暂勿批准钩子。")
        elif key == "mcp" and section.get("error") == "unexpected_pagination":
            notices.append("声笺工具目录返回了分页结果，当前桌面入口无法使用。请核对 CLI 与桌面版本。")
        elif not section["ok"] or section.get("ready") is False:
            notices.append(HINTS[key])
        elif key == "models":
            if not section["native_receipt_catalog"]:
                notices.append("模型目录超过四页或音频模型多于 16 个。仍可录音，桌面端不会用此目录确认自动清理。")
            if not section["visible_audio_count"]:
                notices.append("目录中有音频模型，但未确认有可见选项。请在实际模型选择器中核实。")
    return {"ok": all(x["ok"] for x in sections.values()), **sections, "notices": notices}


def check(cwd: Path, expected_cache: Path | None) -> dict:
    """Read-only status. Hook availability is distinct from optional user trust."""
    try:
        cwd = Path(cwd).resolve(strict=True)
        with _server(cwd) as rpc:
            return _inspect(rpc, cwd, expected_cache)
    except (
        OSError,
        ValueError,
        TypeError,
        AttributeError,
        RuntimeError,
        subprocess.SubprocessError,
    ):
        return {
            "ok": False,
            "error": "app_server_unavailable",
            "notices": ["请检查当前工作目录和 codex app-server --stdio 的可用性。"],
        }
