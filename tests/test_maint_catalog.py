"""Synthetic app-server fixtures only. No desktop profile, microphone, model or hook."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "maintenance"))
import catalog  # noqa: E402

PRIVATE = "private-contents-never-returned"


def fake_tools():
    tools = {}
    for name in [
        "start",
        "panel",
        "listen",
        "profile",
        "prepare",
        "save",
        "preview",
        "library",
        "reuse",
        "keep",
        "delete",
        "register",
        "download",
        "forget",
    ]:
        name = "voice_" + name
        tools[name] = {"name": name, "_meta": {"ui": {"visibility": ["app"]}}}
    tools["voice_listen"].pop("_meta")
    tools["voice_listen"]["annotations"] = {"readOnlyHint": False, "idempotentHint": False}
    tools["voice_panel"]["_meta"]["ui"]["visibility"].append("model")
    for name, kind, page in (
        ("voice_panel", "thread", "panel"),
        ("voice_start", "global", "start"),
    ):
        meta = tools[name]["_meta"]
        meta["ui"]["entrypoints"] = [{"type": kind}]
        meta["ui"]["resourceUri"] = f"ui://voicenotes/{page}-v2.html"
        meta["openai/ui"] = {"entrypoints": [{"type": kind}]}

    def schema(required, **properties):
        return {
            "type": "object",
            "properties": properties,
            "required": required,
            "additionalProperties": False,
        }

    cid = {"type": "string", "pattern": "^[a-f0-9]{32}$"}
    clips = {"type": "array", "items": cid, "minItems": 1, "maxItems": 500, "uniqueItems": True}
    flag = {"type": "boolean", "const": True}
    place = {"type": "string", "enum": ["start"]}
    for name in ("voice_panel", "voice_start"):
        tools[name]["inputSchema"] = schema([])
    tools["voice_listen"]["inputSchema"] = schema(["clip"], clip=cid.copy())
    tools["voice_profile"]["inputSchema"] = schema(
        ["action", "pcm"],
        action={"type": "string", "enum": ["status"]},
        pcm={"type": "string", "maxLength": 0},
    )
    tools["voice_prepare"]["inputSchema"] = schema(
        ["clips"],
        clips=clips,
        native=flag,
        recover=flag.copy(),
        audioModels={
            "type": "array", "items": {"type": "string"},
            "minItems": 1, "maxItems": 16, "uniqueItems": True,
        },
        fullClips=clips.copy(),
        draftId=cid.copy(),
    )
    tools["voice_save"]["inputSchema"] = schema(
        ["clip", "pcm", "profile"],
        clip=cid,
        pcm={"type": "string"},
        profile={"anyOf": [{"type": "boolean", "const": False}, {"type": "string"}]},
        place=place,
        full=flag.copy(),
    )
    tools["voice_reuse"]["inputSchema"] = schema(
        ["clip"],
        clip=cid,
        place=place,
        full=flag.copy(),
        draftId=cid.copy(),
        copyPrepared=flag.copy(),
    )
    tools["voice_forget"]["inputSchema"] = schema(
        ["action", "revision"],
        action={"type": "string", "enum": ["forget", "uninstall"]},
        revision={"type": "string", "pattern": "^[A-Za-z0-9][A-Za-z0-9_.-]{0,58}$"},
    )
    return tools


class CatalogTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.cwd = Path(work.name).resolve()
        source = self.cwd / "source"
        patcher = patch.object(catalog, "SOURCES", source)
        patcher.start()
        self.addCleanup(patcher.stop)

        def skill(name):
            folder = source / name
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_text("synthetic")
            link = self.cwd / ("本机-" + name)
            link.symlink_to(folder, target_is_directory=True)
            return {
                "name": name,
                "path": str(link / "SKILL.md"),
                "enabled": True,
                "scope": "user",
                "pluginId": None,
            }

        self.skill = skill("maintain-voice-notes")
        self.test_skill = skill("test-voice-notes")
        self.cache = self.cwd / "plugins/cache/voice-local/voice-notes/4.3.2"
        self.prompt_file = self.cache / "skills/voice-prompts/SKILL.md"
        self.prompt_file.parent.mkdir(parents=True)
        self.prompt_file.write_text("synthetic")
        self.cleanup_file = self.cache / "cleanup.py"
        self.cleanup_file.write_text("raise AssertionError('never execute the hook')")
        self.prompts = {
            "name": "voice-notes:voice-prompts",
            "path": str(self.prompt_file),
            "enabled": True,
            "pluginId": catalog.PLUGIN,
        }
        self.hook = {
            "eventName": "sessionEnd",
            "pluginId": catalog.PLUGIN,
            "source": "plugin",
            "handlerType": "command",
            "command": f'python3 -I -B "{self.cleanup_file}"',
            "enabled": True,
            "trustStatus": "trusted",
        }
        self.server = {
            "name": "voicenotes",
            "pluginId": catalog.PLUGIN,
            "environmentId": "local",
            "httpOrigin": None,
            "httpUrl": None,
            "toolsError": None,
            "tools": fake_tools(),
        }
        self.models = [
            {"model": "gpt-6.3-astra", "inputModalities": ["audio"], "hidden": False},
            {"model": "gpt-6-" + PRIVATE, "inputModalities": ["audio"], "hidden": True},
        ]
        self.calls = []

    def rpc(self, method, params):
        self.calls.append(method)
        if method in ("skills/list", "hooks/list"):
            self.assertEqual(params["cwds"], [str(self.cwd)])
            if method == "skills/list":
                self.assertIs(params["forceReload"], True)
            return {
                "data": [
                    {
                        "cwd": str(self.cwd),
                        "skills": [self.skill, self.test_skill, self.prompts],
                        "hooks": [self.hook],
                        "errors": [PRIVATE],
                    }
                ]
            }
        if method == "mcpServerStatus/list":
            self.assertEqual(params["serverName"], "voicenotes")
            self.assertEqual(params["detail"], "toolsAndAuthOnly")
            return {"data": [self.server], "nextCursor": None}
        self.assertEqual(method, "model/list")
        self.assertIs(params["includeHidden"], True)
        if not params.get("cursor"):
            return {"data": [], "nextCursor": PRIVATE}
        self.assertEqual(params["cursor"], PRIVATE)
        return {"data": self.models, "nextCursor": None}

    def inspect(self, rpc=None):
        result = catalog._inspect(rpc or self.rpc, self.cwd, self.cache)
        encoded = json.dumps(result)
        self.assertNotIn(PRIVATE, encoded)
        self.assertNotIn(str(self.cwd), encoded)
        return result

    def test_read_only_and_pagination(self):
        result = self.inspect()
        self.assertTrue(result["ok"])
        self.assertEqual(result["notices"], [])
        for capability in ("full", "draft", "native", "revision_guard", "listen_guard"):
            self.assertIs(result["mcp"][capability], True)
        self.assertEqual(result["skills"]["test"], "ready")
        self.assertEqual(result["skills"]["prompts"], "ready")
        self.assertTrue(result["cleanup"]["ready"])
        self.assertEqual(result["models"]["audio"], ["gpt-6.3-astra"])
        self.assertEqual(result["models"]["audio_count"], 2)
        self.assertEqual(result["models"]["visible_audio_count"], 1)
        self.assertEqual(
            self.calls,
            ["skills/list", "hooks/list", "mcpServerStatus/list", "model/list", "model/list"],
        )

    def test_trust_is_not_inferred_from_enabled(self):
        for state in ("untrusted", "modified"):
            self.hook["trustStatus"] = state
            result = self.inspect()
            self.assertTrue(result["ok"])
            self.assertFalse(result["cleanup"]["ready"])
            self.assertTrue(result["notices"])
        self.hook.update(enabled=False, trustStatus="trusted")
        self.assertFalse(self.inspect()["cleanup"]["ready"])

    def test_hook_requires_the_current_verified_command(self):
        old = self.cache.parent / "4.3.1/cleanup.py"
        old.parent.mkdir()
        old.write_text("synthetic")

        def rejected():
            report = self.inspect()
            self.assertFalse(report["ok"])
            self.assertFalse(report["cleanup"]["ok"])
            self.assertFalse(report["cleanup"]["ready"])
            self.assertTrue(report["notices"])

        for command in (PRIVATE, f'python3 -I -B "{old}"', self.hook["command"] + " " + PRIVATE):
            with self.subTest(command=command), patch.dict(self.hook, command=command):
                rejected()
        with patch.dict(self.hook, trustStatus="managed"):
            self.assertTrue(self.inspect()["cleanup"]["ready"])
            del self.hook["command"]
            rejected()
        with patch.object(self, "cache", None):
            rejected()
        self.cleanup_file.unlink()
        rejected()
        self.cleanup_file.symlink_to(old)
        rejected()

    def test_wrong_skill_or_duplicate_hook(self):
        self.skill["scope"] = "repo"
        self.assertFalse(self.inspect()["skills"]["ok"])
        self.test_skill["enabled"] = False
        self.assertEqual(self.inspect()["skills"]["test"], "disabled")
        self.skill.update(scope="user", path=str(self.cwd / "other"))
        self.assertEqual(self.inspect()["skills"]["maintenance"], "wrong_source")
        self.prompts["enabled"] = False
        self.assertEqual(self.inspect()["skills"]["prompts"], "disabled")
        self.assertFalse(catalog._cleanup({"hooks": [self.hook] * 2})["ready"])

    def test_unopenable_skill_paths_do_not_become_valid_after_normalization(self):
        for row, key in ((self.skill, "maintenance"), (self.test_skill, "test")):
            original = row["path"]
            for path in (
                original + "/", original + "/.", original + "/../SKILL.md",
                str(Path(original).parent / "missing/../SKILL.md"),
            ):
                with self.subTest(key=key, path=path), patch.dict(row, path=path):
                    self.assertFalse(os.path.isfile(path))
                    skills = self.inspect()["skills"]
                    self.assertEqual(skills[key], "wrong_source")
                    self.assertEqual(skills["prompts"], "ready")
            self.assertTrue(self.inspect()["skills"]["ok"])

    def test_partial_workspace_cannot_confirm_skills_or_hook_readiness(self):
        def rpc(method, params):
            page = self.rpc(method, params)
            if method == target:
                if paged:
                    page["nextCursor"] = PRIVATE
                else:
                    page["data"][0]["error"] = PRIVATE
            return page

        for target, key in (("skills/list", "skills"), ("hooks/list", "cleanup")):
            for paged in (True, False):
                with self.subTest(target=target, paged=paged):
                    result = self.inspect(rpc)
                    self.assertFalse(result[key]["ok"])
                    self.assertEqual(result["cleanup"]["ready"], key != "cleanup")
                    self.assertTrue(result["mcp"]["ok"])

    def test_prompt_requires_current_cache_path(self):
        old = self.cache.parent / "4.3.1/skills/voice-prompts/SKILL.md"
        old.parent.mkdir(parents=True)
        old.write_text("synthetic")
        alias = self.cwd / "alias"
        alias.symlink_to(self.prompt_file)
        paths = (str(old), str(alias), self.skill["path"], "skills/voice-prompts/SKILL.md", None)
        for path in paths:
            with self.subTest(path=path), patch.dict(self.prompts, path=path):
                result = self.inspect()
                self.assertFalse(result["ok"])
                self.assertEqual(result["skills"]["prompts"], "wrong_source")
                self.assertEqual(result["skills"]["maintenance"], "ready")
        self.prompts.pop("path")
        self.assertEqual(self.inspect()["skills"]["prompts"], "wrong_source")

    def test_missing_or_replaced_prompt_file(self):
        self.prompt_file.unlink()
        self.assertEqual(self.inspect()["skills"]["prompts"], "wrong_source")
        self.prompt_file.symlink_to(self.skill["path"])
        self.assertEqual(self.inspect()["skills"]["prompts"], "wrong_source")

    def test_unverified_cache_or_removed_plugin_keeps_personal_skills(self):
        self.cache = None
        self.assertEqual(self.inspect()["skills"]["prompts"], "wrong_source")
        self.prompts["name"] = "unrelated"
        skills = self.inspect()["skills"]
        self.assertEqual(skills["prompts"], "missing")
        self.assertEqual(skills["maintenance"], "ready")
        self.assertEqual(skills["test"], "ready")

    def test_mcp_rejects_remote_ambiguous_or_exposed_mutations(self):
        for field in ("httpOrigin", "httpUrl", "environmentId", "pluginId", "toolsError"):
            with patch.dict(self.server, {field: PRIVATE}):
                self.assertFalse(self.inspect()["mcp"]["ok"])
        self.assertFalse(catalog._mcp([self.server] * 2)["ok"])
        self.server["tools"]["voice_register"]["_meta"]["ui"]["visibility"].append("model")
        self.assertFalse(self.inspect()["mcp"]["app_only"])
        self.server["tools"].pop("voice_forget")
        self.assertFalse(self.inspect()["mcp"]["revision_guard"])
        self.server["tools"]["voice_listen"]["_meta"] = {"ui": {"visibility": ["app"]}}
        self.assertFalse(self.inspect()["mcp"]["entrypoints"])

    def test_desktop_requires_one_complete_mcp_page(self):
        for server_first in (True, False):
            pages = [
                {"data": [self.server] if server_first else [], "nextCursor": PRIVATE},
                {"data": [] if server_first else [self.server], "nextCursor": None},
            ]
            requests = []

            def paged(method, params):
                if method != "mcpServerStatus/list":
                    return self.rpc(method, params)
                requests.append(params)
                return pages[len(requests) - 1]

            with self.subTest(server_first=server_first):
                report = self.inspect(paged)
                self.assertFalse(report["ok"])
                self.assertEqual(report["mcp"], {"ok": False, "error": "unexpected_pagination"})
                self.assertTrue(any("分页" in item for item in report["notices"]))
                self.assertEqual(requests, [{"detail": "toolsAndAuthOnly", "serverName": "voicenotes"}])
                for other in ("skills", "cleanup", "models"):
                    self.assertTrue(report[other]["ok"])

    def test_mcp_resource_and_name_drift(self):
        tools = self.server["tools"]
        for key, tool in tools.items():
            with patch.dict(tool, {"name": key + "_alias"}):
                self.assertFalse(self.inspect()["mcp"]["ok"])
        for key in ("voice_panel", "voice_start"):
            meta = tools[key]["_meta"]
            view = meta["ui"]
            for uri in ("", None, "ui://voicenotes/panel-v1.html", "https://example.invalid"):
                with patch.dict(view, {"resourceUri": uri}):
                    self.assertFalse(self.inspect()["mcp"]["entrypoints"])
            wrong = "thread" if key == "voice_start" else "global"
            with patch.dict(meta["openai/ui"], entrypoints=[{"type": wrong}]):
                self.assert_incompatible("entrypoints")
            with patch.dict(meta):
                del meta["openai/ui"]
                self.assert_incompatible("entrypoints")

    def assert_incompatible(self, capability):
        report = self.inspect()
        self.assertIs(report["ok"], False)
        self.assertIs(report["mcp"]["ok"], False)
        self.assertIs(report["mcp"][capability], False)
        self.assertEqual(report["notices"], [catalog.HINTS["mcp"]])
        for other in ("skills", "cleanup", "models"):
            self.assertTrue(report[other]["ok"])

    def test_mcp_protocol_capabilities(self):
        bad_array = {"type": "array", "items": {"type": "number"}}
        for tool, field, capability, invalid in (
            ("voice_save", "full", "full", {"type": "boolean", "const": 1}),
            ("voice_reuse", "full", "full", {"type": "string", "const": True}),
            ("voice_prepare", "fullClips", "full", bad_array),
            ("voice_prepare", "draftId", "draft", {"type": "number"}),
            ("voice_reuse", "draftId", "draft", {"type": "string", "pattern": ".+"}),
            ("voice_reuse", "copyPrepared", "draft", {"type": "boolean", "const": False}),
            ("voice_prepare", "native", "native", {"type": "string", "const": True}),
            ("voice_prepare", "recover", "native", {"type": "boolean", "const": 1}),
            ("voice_prepare", "audioModels", "native", bad_array),
            ("voice_forget", "revision", "revision_guard", {"type": "boolean"}),
        ):
            schema = self.server["tools"][tool]["inputSchema"]
            props = schema["properties"]
            with self.subTest(tool=tool, missing=field), patch.dict(props):
                del props[field]
                self.assert_incompatible(capability)
            with self.subTest(tool=tool, invalid=field), patch.dict(props, {field: invalid}):
                self.assert_incompatible(capability)
            # Optional fields must stay optional for ordinary recordings and old clients.
            # Old servers with optional revision did not guard every removal.
            required = schema["required"].copy()
            if field == "revision":
                required.remove(field)
            else:
                required.append(field)
            with self.subTest(tool=tool, required=required), patch.dict(schema, required=required):
                self.assert_incompatible(capability)

    def test_mcp_listen_must_disclose_index_writes(self):
        listen = self.server["tools"]["voice_listen"]
        hints = listen["annotations"]
        for key in ("readOnlyHint", "idempotentHint"):
            with self.subTest(missing=key), patch.dict(hints):
                del hints[key]
                self.assert_incompatible("listen_guard")
            for value in (True, 0):
                with self.subTest(key=key, value=value), patch.dict(hints, {key: value}):
                    self.assert_incompatible("listen_guard")
        with patch.dict(listen):
            del listen["annotations"]
            self.assert_incompatible("listen_guard")

    def test_mcp_requires_the_arguments_used_for_local_recordings(self):
        tools = self.server["tools"]
        for tool, field, capability, invalid in (
            ("voice_profile", "action", "native", {"type": "string", "enum": ["other"]}),
            ("voice_profile", "pcm", "native", {"type": "integer"}),
            ("voice_save", "clip", "native", {"type": "number"}),
            ("voice_save", "pcm", "native", {"type": "number"}),
            ("voice_save", "profile", "native", {"type": "string"}),
            ("voice_save", "place", "native", {"type": "string", "enum": ["other"]}),
            ("voice_reuse", "place", "draft", {"type": "string", "enum": ["other"]}),
            ("voice_reuse", "clip", "draft", {"type": "number"}),
            ("voice_listen", "clip", "listen_guard", {"type": "number"}),
        ):
            fields = tools[tool]["inputSchema"]["properties"]
            with self.subTest(tool=tool, invalid=field), patch.dict(fields, {field: invalid}):
                self.assert_incompatible(capability)
            with self.subTest(tool=tool, missing=field), patch.dict(fields):
                del fields[field]
                self.assert_incompatible(capability)
        models = tools["voice_prepare"]["inputSchema"]["properties"]["audioModels"]
        with patch.dict(models, maxItems=1):
            self.assert_incompatible("native")
        for name in ("voice_start", "voice_panel"):
            with self.subTest(name=name), patch.dict(tools[name]["inputSchema"], required=["extra"]):
                self.assert_incompatible("entrypoints")

    def test_mcp_both_removal_actions_and_multi_clip_full_recording(self):
        tools = self.server["tools"]
        forget = tools["voice_forget"]["inputSchema"]["properties"]
        with self.subTest(field="action"), patch.dict(forget["action"], enum=["forget"]):
            self.assert_incompatible("revision_guard")
        with self.subTest(field="revision"), patch.dict(forget["revision"], pattern="^[0-9]+$"):
            self.assert_incompatible("revision_guard")
        prepare = tools["voice_prepare"]["inputSchema"]["properties"]
        for field, capability in (("clips", "native"), ("fullClips", "full")):
            for mismatch in ({"maxItems": 1}, {"minItems": 2}, {"uniqueItems": False}):
                with (
                    self.subTest(field=field, mismatch=mismatch),
                    patch.dict(prepare[field], mismatch),
                ):
                    self.assert_incompatible(capability)

    def test_legacy_catalog_reports_available_recording_modes_separately(self):
        tools = self.server["tools"]
        for name in ("voice_prepare", "voice_reuse"):
            del tools[name]["inputSchema"]["properties"]["draftId"]
        del tools["voice_reuse"]["inputSchema"]["properties"]["copyPrepared"]
        tools["voice_forget"]["inputSchema"]["required"] = ["action"]
        tools["voice_listen"]["annotations"].update(readOnlyHint=True, idempotentHint=True)
        report = self.inspect()
        self.assertFalse(report["ok"])
        self.assertTrue(report["notices"])
        for key in ("native", "full", "app_only", "entrypoints"):
            self.assertIs(report["mcp"][key], True)
        for key in ("ok", "revision_guard", "draft", "listen_guard"):
            self.assertIs(report["mcp"][key], False)

    def test_mcp_falsy_error_is_not_a_healthy_catalog(self):
        for error in ("", False, 0, {}, []):
            with self.subTest(error=error), patch.dict(self.server, toolsError=error):
                report = self.inspect()
                self.assertFalse(report["ok"])
                self.assertFalse(report["mcp"]["ok"])
                self.assertTrue(report["notices"])

    def test_mcp_requires_unambiguous_required_arguments(self):
        for tool, required in (
            ("voice_prepare", "clips"),
            ("voice_prepare", ["clips", "clips"]),
            ("voice_save", ["clip", "pcm"]),
            ("voice_reuse", ["clip", 1]),
            ("voice_forget", ["revision"]),
            ("voice_forget", None),
        ):
            schema = self.server["tools"][tool]["inputSchema"]
            with self.subTest(tool=tool, required=required), patch.dict(schema, required=required):
                self.assertFalse(self.inspect()["mcp"]["ok"])

    def test_mcp_extra_tools_require_explicit_app_only_visibility(self):
        tools = self.server["tools"]
        tools["voice_extra"] = extra = {"name": "voice_extra"}
        self.assertFalse(self.inspect()["mcp"]["ok"])
        for visibility in ([], ["model"], ["app", "model"], None, "app", ["unknown"]):
            extra["_meta"] = {"ui": {"visibility": visibility}}
            self.assertFalse(self.inspect()["mcp"]["app_only"])
        extra["_meta"] = {"ui": {"visibility": ["app"]}}
        self.assertTrue(self.inspect()["mcp"]["ok"])
        for key in ("voice_listen", "voice_panel"):
            view = tools[key].setdefault("_meta", {}).setdefault("ui", {})
            for visibility in ("model", ["model", "app", "unknown"], None):
                with patch.dict(view, {"visibility": visibility}):
                    self.assertFalse(self.inspect()["mcp"]["ok"])

    def test_mcp_unexpected_entrypoint_cannot_advertise_an_operation(self):
        meta = self.server["tools"]["voice_download"]["_meta"]
        for standard in ("ui", "openai/ui"):
            for kind in ("global", "thread"):
                view = {**meta.get(standard, {}), "entrypoints": [{"type": kind}]}
                with self.subTest(standard=standard, kind=kind), patch.dict(meta, {standard: view}):
                    self.assert_incompatible("entrypoints")

    def test_cli_never_resolves_relative_path_entries(self):
        binary = self.cwd / "trusted"
        binary.write_text("#!/bin/sh\nexit 1\n")
        binary.chmod(0o700)
        (self.cwd / "codex").symlink_to(binary)
        with patch.dict(os.environ, {"PATH": ":.:other:" + str(self.cwd)}):
            self.assertEqual(catalog.cli_path(), binary)
            self.assertEqual(catalog._absolute_path(), str(self.cwd))
        with patch.dict(os.environ, {"PATH": ":.:other:"}):
            self.assertEqual(catalog.cli_path(), catalog.DESKTOP_CLI)
        with patch.object(catalog.shutil, "which", return_value="./codex"):
            self.assertEqual(catalog.cli_path(), catalog.DESKTOP_CLI)

    def test_partial_failures_do_not_hide_other_results(self):
        def errors(method, params):
            if method == "skills/list":
                raise TimeoutError(PRIVATE)
            if method == "mcpServerStatus/list":
                raise ValueError(PRIVATE)
            return self.rpc(method, params)

        result = self.inspect(errors)
        self.assertFalse(result["ok"])
        self.assertTrue(result["cleanup"]["ready"])
        self.assertTrue(result["models"]["ok"])
        self.assertEqual(result["skills"]["error"], "timeout")
        self.assertEqual(len(result["notices"]), 2)

    def test_audio_model_availability_is_distinct_from_native_receipt_limits(self):
        def pages(method, params):
            if method != "model/list":
                return self.rpc(method, params)
            page = int(params.get("cursor", "1"))
            if page < last:
                return {"data": [], "nextCursor": str(page + 1)}
            # A terminal page may omit nextCursor.
            return {"data": [{"model": f"gpt-6.{i}", "inputModalities": ["audio"],
                              "hidden": False} for i in range(count)]}

        for last, count, eligible in ((1, 1, True), (4, 16, True), (5, 16, False), (1, 17, False)):
            with self.subTest(last=last, count=count):
                report = self.inspect(pages)
                self.assertTrue(report["ok"])
                self.assertEqual(report["models"]["audio_count"], count)
                self.assertIs(report["models"]["native_receipt_catalog"], eligible)
                self.assertEqual(bool(report["notices"]), not eligible)

    def test_conflicting_catalog_and_repeated_cursor(self):
        self.models[0]["hidden"] = True
        self.assertTrue(self.inspect()["notices"])
        self.models.append({"model": "gpt-6.3-astra", "inputModalities": ["text"]})
        self.assertFalse(self.inspect()["models"]["ok"])
        with self.assertRaises(ValueError):
            list(catalog._pages(lambda *_: {"data": [], "nextCursor": PRIVATE}, "model/list"))

    def test_model_cursor_limit_counts_utf16_units_like_the_desktop(self):
        def rpc(method, params):
            if method != "model/list":
                return self.rpc(method, params)
            if not params.get("cursor"):
                return {"data": [], "nextCursor": "\U0001f319" * count}
            return {"data": self.models}

        for count, expected in ((2048, True), (2049, False)):
            with self.subTest(length=count):
                self.assertIs(self.inspect(rpc)["models"]["ok"], expected)

    def test_catalog_pages_with_data_and_error_are_incomplete(self):
        def rpc(method, params):
            page = self.rpc(method, params)
            if method == target and page["data"]:
                page["error"] = PRIVATE
            return page

        for target, section in (
            ("mcpServerStatus/list", "mcp"),
            ("model/list", "models"),
            ("skills/list", "skills"),
            ("hooks/list", "cleanup"),
        ):
            with self.subTest(target=target):
                report = self.inspect(rpc)
                self.assertFalse(report["ok"])
                self.assertFalse(report[section]["ok"])
                if section == "cleanup":
                    self.assertFalse(report[section]["ready"])
                    self.assertTrue(report["notices"])
                    self.assertNotIn(catalog.HINTS["cleanup"], report["notices"])
                else:
                    self.assertEqual(report["notices"], [catalog.HINTS[section]])

    def test_malformed_models_cannot_confirm_audio_support(self):
        # Even one invalid row makes the desktop's entire capability list unusable.
        for fields in (
            {"model": "bad\nname"},
            {"model": "a" * 97},
            {"model": " "},
            {"inputModalities": ["audio", 1]},
            {"inputModalities": ["audio", ""]},
            {"inputModalities": ["audio", " \ufeff\t"]},
        ):
            with self.subTest(fields=fields), patch.dict(self.models[1], fields):
                report = self.inspect()
                self.assertFalse(report["ok"])
                self.assertFalse(report["models"]["ok"])
                self.assertTrue(report["mcp"]["ok"])
                self.assertEqual(report["notices"], [catalog.HINTS["models"]])

    def synthetic_server(self, code):
        real = subprocess.Popen
        children = []

        def launch(argv, **kwargs):
            self.assertTrue(Path(argv[0]).is_absolute())
            self.assertTrue(all(os.path.isabs(s) for s in kwargs["env"]["PATH"].split(os.pathsep)))
            self.assertEqual(argv[1:], ["app-server", "--stdio"])
            child = real([sys.executable, "-IB", "-c", code], **kwargs)
            children.append(child)
            return child

        with patch.object(catalog.subprocess, "Popen", launch):
            result = catalog.check(self.cwd, self.cache)
        self.assertIsNotNone(children[0].poll())
        self.assertNotIn(PRIVATE, json.dumps(result))
        return result

    def test_stdio_notification_and_error_response(self):
        result = self.synthetic_server("""
import json,sys
for line in sys.stdin:
    msg = json.loads(line)
    if msg["method"] == "initialized":
        continue
    print(json.dumps({"method":"notice","params":{}}), flush=True)
    body = {"result":{}} if msg["method"] == "initialize" else {
        "error":{"message":"private-contents-never-returned"}
    }
    print(json.dumps({"id":msg["id"],**body}), flush=True)
""")
        self.assertFalse(result["ok"])
        self.assertEqual(len(result["notices"]), 4)

    def test_timeout_is_bounded_and_closes_child(self):
        with patch.object(catalog, "TIMEOUT", 0.08):
            result = self.synthetic_server("import sys; list(sys.stdin)")
        self.assertEqual(result["error"], "app_server_unavailable")


if __name__ == "__main__":
    unittest.main()
