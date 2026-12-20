"""Check source, user links, Codex metadata and desktop independently."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
import subprocess

from . import bundle, catalog, desktop_check, links

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = catalog.PLUGIN
DESKTOP_CLI = catalog.DESKTOP_CLI
TESTED_CLI = "0.177.4"
ERRORS = (
    OSError,
    KeyError,
    ValueError,
    TypeError,
    RuntimeError,
    AttributeError,
    ImportError,
    subprocess.SubprocessError,
)


def _version(data):
    if isinstance(data, str) and re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9}){1,4}", data):
        return data
    return None


def _metadata(raw):
    """Reject duplicate fields at every level of plugin or marketplace metadata."""
    def unique(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError
        return fields

    return json.loads(raw, object_pairs_hook=unique)


def _cli(path, *args):
    if not path.is_absolute():
        raise ValueError
    return subprocess.run(
        [path, *args],
        stdout=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=14,
        cwd=ROOT,
        env={**os.environ, "PATH": catalog._absolute_path() or os.defpath},
    ).stdout


def _cli_version(path):
    try:
        value = _cli(path, "--version").decode().strip()
        return _version(value.removeprefix("codex-cli "))
    except ERRORS:
        return None


def _cache_dir(version):
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    return home / "plugins/cache/voice-local/voice-notes" / version


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _cache_matches(folder, files):
    """Compare approved plugin files only. Do not import any installed modules."""
    if not folder.is_absolute() or folder.resolve() != folder or not folder.is_dir():
        return False
    prefix = "plugins/voice-notes/"
    expected = {
        name[len(prefix) :]: data for name, data in files.items() if name.startswith(prefix)
    }
    pending = set(expected)
    if not pending:
        return False
    allowed = {parent for key in expected for parent in Path(key).parents}
    # Empty bytecode directories are harmless. Even with -B, any preexisting
    # .pyc might be loaded, so no files are exempted from the comparison.
    allowed |= {parent / "__pycache__" for parent in allowed}
    checked = {}
    for base, dirs, names, dirfd in os.fwalk(folder, onerror=_raise):
        base = Path(base)
        directory = os.fstat(dirfd)
        # fwalk collected its listing before we could record the directory.
        if directory.st_uid != os.getuid() or set(os.listdir(dirfd)) != set(dirs + names):
            return False
        checked[base] = _identity(directory)
        for name in dirs:
            if (base / name).relative_to(folder) not in allowed or not stat.S_ISDIR(
                os.stat(name, dir_fd=dirfd, follow_symlinks=False).st_mode
            ):
                return False
        for name in names:
            key = (base / name).relative_to(folder).as_posix()
            if key not in pending:
                return False
            info = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
                or info.st_size != len(expected[key])
            ):
                return False
            checked[base / name] = _identity(info)
            fd = os.open(name, os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK, dir_fd=dirfd)
            with os.fdopen(fd, "rb") as stream:
                if _identity(os.fstat(fd)) != checked[base / name]:
                    return False
                if stream.read(info.st_size + 1) != expected[key]:
                    return False
            pending.remove(key)
    return not pending and folder.resolve(strict=True) == folder and all(
        _identity(path.lstat()) == initial for path, initial in checked.items()
    )


def _raise(exc):
    raise exc


def _registered(row):
    def same_directory(value, target):
        path = Path(value)
        return path.is_absolute() and path.is_dir() and path.resolve(strict=True) == target

    src = row["marketplaceSource"]
    item = row["source"]
    return (
        row["pluginId"] == PLUGIN
        and src["sourceType"] == "local"
        and item["source"] == "local"
        and same_directory(src["source"], ROOT)
        and same_directory(item["path"], ROOT / "plugins" / "voice-notes")
    )


def _plugin(cli, files):
    report = {"ok": False, "source": "unknown", "cache": "unchecked"}
    try:
        data = _metadata(_cli(cli, "plugin", "list", "--marketplace", "voice-local", "--json"))
        rows = [p for p in data["installed"] if p["pluginId"] == PLUGIN]
        if len(rows) != 1:
            return dict(report, source="missing" if not rows else "conflict")
        row = rows[0]
        same = _registered(row)
        version = _version(row["version"])
        report.update(
            source="current" if same else "different",
            installed=version,
            enabled=row.get("enabled") is True and row.get("installed") is True,
        )
        if not same or not version or not files:
            return report
        source = _metadata(files["plugins/voice-notes/plugin.json"])
        if source.get("name") != "voice-notes" or _version(source.get("version")) != version:
            return dict(report, cache="version_differs")
        matches = _cache_matches(_cache_dir(version), files)
        report.update(
            cache="current" if matches else "different_or_missing", ok=report["enabled"] and matches
        )
    except ERRORS:
        report["error"] = "codex_plugin_inventory_or_cache_unavailable"
    return report


def _link_status():
    try:
        return links.status()
    except ERRORS:
        return {"ok": False}


def check(cwd: Path, live=False):
    report, notices, files = {}, [], None
    try:
        files = bundle.sources()
        version = _version(_metadata(files["plugins/voice-notes/plugin.json"])["version"])
        report["project"] = dict(
            ok=bool(version),
            version=version,
            files=len(files),
            fingerprint=bundle.fingerprint(files),
        )
        if any(not os.access(ROOT / name, os.X_OK) for name in files if name.endswith(".sh")):
            notices.append(
                "部分入口脚本没有执行权限。核对解压方式或目录挂载选项，"
                "安装时可按 README.md 直接用 Python 运行 install.py。"
            )
    except ERRORS:
        report["project"] = {"ok": False}
        notices.append("请核对源码清单和新增文件。不要将临时目录、聊天或录音加入发布清单。")

    cli = catalog.cli_path()
    active, stock = _cli_version(cli), _cli_version(DESKTOP_CLI)
    report["cli"] = dict(
        ok=bool(active and stock),
        selected=active,
        desktop=stock,
        tested=TESTED_CLI,
        changed=not (active == stock == TESTED_CLI),
    )
    if report["cli"]["changed"]:
        notices.append("CLI 与已验证组合不同或不可用。先检查协议并用合成录音验证传输。")

    plugin = report["plugin"] = _plugin(cli, files)
    previous_links = report["links"] = _link_status()
    report["desktop"] = desktop_check.check()
    if live:
        expected_cache = _cache_dir(plugin["installed"]) if plugin["ok"] else None
        report["live"] = catalog.check(cwd, expected_cache)
        notices.extend(report["live"].pop("notices", []))
    # CLI and live probes can span a concurrent reinstall or source edit.
    if plugin["ok"]:
        plugin = report["plugin"] = _plugin(cli, files)
    if report["project"]["ok"]:
        try:
            changed = files != bundle.sources()
        except ERRORS:
            changed = True
        if changed:
            report["project"].update(ok=False, source_changed=True)
            if plugin["cache"] == "current":
                plugin.update(ok=False, cache="source_changed")
            notices.append("诊断期间源码已变化或无法读取。请核对并行修改后重新运行 doctor。")
    if plugin["cache"] == "different_or_missing":
        notices.append("插件缓存缺失、与源码不符或含未核验的文件（包括 Python 字节码）。")
    if not plugin["ok"]:
        notices.append(
            "请核对 voice-local 注册位置、启用状态和版本。避免编辑缓存或覆盖另一份源码。"
        )
        skills = report.get("live", {}).get("skills", {})
        if skills.get("prompts") == "ready":
            skills.update(ok=False, prompts="changed")
            report["live"]["ok"] = False
            notices.append("插件状态未通过复核，无法确认插件提示技能。请重新运行 doctor --live。")
        cleanup = report.get("live", {}).get("cleanup", {})
        if cleanup.get("command_current") or cleanup.get("ready"):
            cleanup.update(ok=False, ready=False, command_current=False)
            report["live"]["ok"] = False
            notices = [item for item in notices if item != catalog.HINTS["cleanup"]]
            notices.append("插件状态未通过复核，无法确认自动清理命令。请暂勿批准 SessionEnd。")
    current_links = _link_status()
    if current_links != previous_links:
        report["links"] = dict(current_links, ok=False, changed=True)
        notices.append("诊断期间个人技能入口已变化或无法复核。请核对入口后重新运行 doctor。")
        if live:
            report["live"]["ok"] = False
            skills = report["live"].get("skills")
            if skills is not None:
                skills["ok"] = False
                for name, key in zip(links.NAMES, ("maintenance", "test")):
                    state = current_links.get(name)
                    if state is None or state != previous_links.get(name):
                        skills[key] = "missing" if state == "absent" else "changed"
    elif not current_links["ok"]:
        notices.append("检查两个个人技能入口和同名冲突。确认唯一源码后可用 skills install 挂接。")
    return {"ok": all(item["ok"] for item in report.values()), **report, "notices": notices}
