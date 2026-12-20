"""Read-only Linux desktop diagnostics. No installed script is ever imported."""

from __future__ import annotations

from contextlib import nullcontext
import os
from pathlib import Path
import re
import shutil
import stat
import struct


class _CountOnly:
    """Use the launcher's exact archive checks without creating a second copy."""

    def open(self, mode):
        if mode != "xb":
            raise ValueError
        self.position = 0
        return nullcontext(self)

    def write(self, content):
        self.position += len(content)
        return len(content)

    def tell(self):
        return self.position


_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    AttributeError,
    KeyError,
    RuntimeError,
    SyntaxError,
    ImportError,
    OverflowError,
    struct.error,
)


def _version(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,8}){1,4}", value):
        return value
    return None


def _compatible(launch, report):
    try:
        meta, initial = launch.read_metadata(launch.PACKAGE)
        version = _version(meta.get("version"))
        report["installed_version"] = version
        if not version:
            return "metadata_unavailable"
    except _ERRORS:
        return "metadata_unavailable"
    if version != report["pinned_version"]:
        return "version_changed"
    try:
        records = launch.check_package()
        if records[launch.METADATA] != initial:
            return "package_changed"
    except _ERRORS:
        return "package_changed"
    try:
        launch.write_view(launch.PACKAGE / launch.VIEW, _CountOnly(), launch.read_sources())
        status = "verified"
    except _ERRORS:
        status = "bridge_changed"
    try:
        return status if launch.unchanged(records) else "package_changed"
    except _ERRORS:
        return "package_changed"


def _expected(launch, menu, folder):
    # Mirror the two install-time substitutions, even when the current build
    # would refuse a fresh installation. Never evaluate installed Python.
    source = (menu.SOURCE / menu.START).read_text(encoding="utf-8")
    marker = "EMBEDDED = None"
    if source.count(marker) != 1 or launch.EDITION != menu.EDITION:
        raise ValueError
    image = source.replace(marker, "EMBEDDED = " + repr(launch.read_sources())).encode()
    hashed = menu.digest(image)
    restore = menu.create_restorer(folder, hashed)
    return {menu.START: hashed, menu.RESTORE: menu.digest(restore)}


def _shortcut(launch, menu):
    def identity(path):
        try:
            return launch.file_identity(path.lstat())
        except FileNotFoundError:
            return None

    try:
        folder, entry = menu.locations()
        if folder.is_symlink() or entry.parent.is_symlink():
            return "unsafe"
        # Do not acquire the install lock here. That can create directories.
        paths = (folder, entry, folder / menu.SAVED, folder / menu.START, folder / menu.RESTORE)
        before = tuple(map(identity, paths))
        if identity(folder / menu.PENDING) is not None:
            return "unsafe"
        # managed() verifies backup contents and mode. An upgrade may have
        # replaced the stock template since the backup was created.
        state = menu.managed(folder)
        if state is None:
            return "orphaned" if menu.points_to_launcher(menu.regular_or_missing(entry)) else "missing"
        if not menu.writable(folder) or not os.access(entry.parent, os.R_OK | os.W_OK | os.X_OK):
            return "unsafe"
        applications = entry.parent.lstat()
        if not stat.S_ISDIR(applications.st_mode):
            return "unsafe"
        icon = menu.read_file(entry)
        if icon is None or not icon[0] or menu.digest(icon[0]) != state["entryHash"]:
            return "modified"
        if icon[1] != 0o644:
            return "unsafe"
        for name in (menu.START, menu.RESTORE):
            path = folder / name
            script = menu.read_file(path)
            if script is None or not script[0] or menu.digest(script[0]) != state["owned"][name]:
                return "modified"
            if script[1] != 0o700:
                return "unsafe"
            if not os.access(path, os.X_OK):
                return "noexec"
    except _ERRORS:
        return "unsafe"
    try:
        stock = identity(menu.STOCK)
        if icon[0] != menu.render(folder, menu.stock_bytes().decode("utf-8")):
            return "stock_entry_changed"
    except _ERRORS:
        return "stock_entry_changed"
    try:
        if state["owned"] != _expected(launch, menu, folder):
            return "source_changed"
    except _ERRORS:
        return "source_error"
    try:
        if identity(menu.STOCK) != stock:
            return "stock_entry_changed"
        if not os.path.samestat(applications, entry.parent.lstat()):
            return "unsafe"
        return "current" if tuple(map(identity, paths)) == before else "modified"
    except _ERRORS:
        return "unsafe"


def _cache(launch, menu):
    # Don't call cache_dir(): it creates a directory. Check the first existing
    # parent if the user has not launched the custom UI yet.
    target = launch.cache_root() / menu.NAME
    path = target
    try:
        # A dangling ancestor is an existing directory entry. Stop there:
        # mkdir(parents=True) cannot skip it to reach a writable grandparent.
        while True:
            try:
                info = path.lstat()
                break
            except FileNotFoundError:
                if path == path.parent:
                    return "unavailable"
                path = path.parent
        if path == target and (
            not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077
        ):
            return "unsafe"
        if not path.is_dir() or not os.access(path, os.W_OK | os.X_OK):
            return "unavailable"
        if path == target:
            for name in ("active.lock", "starting.lock"):
                lock = target / name
                try:
                    info = lock.lstat()
                except FileNotFoundError:
                    continue
                if not launch.valid_cache_file(info):
                    return "unsafe"
                if not os.access(lock, os.R_OK | os.W_OK):
                    return "unavailable"
        if os.statvfs(path).f_flag & os.ST_NOEXEC:
            return "noexec"
        # Same temporary allocation threshold as launch.materialize().
        if shutil.disk_usage(path).free <= 920 * 1024 * 1024:
            return "insufficient_space"
        return "ready"
    except _ERRORS:
        return "unavailable"


def check() -> dict:
    """Verify this checkout, not the state of an already-open window."""
    result = dict(
        ok=False,
        pinned_version=None,
        installed_version=None,
        compatibility="source_error",
        menu="unknown",
        cache="unknown",
        stock_available=False,
    )
    try:
        from desktop import launch, menu

        result["pinned_version"] = _version(launch.EDITION)
        original = Path(launch.ORIGINAL)
        result["stock_available"] = original.is_file() and os.access(original, os.X_OK)
        result["compatibility"] = _compatible(launch, result)
        result["menu"] = _shortcut(launch, menu)
        result["cache"] = _cache(launch, menu)
    except _ERRORS:
        result["advice"] = "检查项目内的桌面适配源码和 Python 环境。"
        return result

    if not result["stock_available"]:
        advice = "未找到可执行的系统原版，先排查桌面应用安装。"
    elif result["compatibility"] != "verified":
        advice = (
            "先用系统原版，核对官方原生语音能力与版本变化。保留原校验，勿强行替换版本号或摘要。"
        )
    elif result["menu"] == "missing":
        advice = "未检测到声笺管理的个人启动图标。核实是否主动恢复了原版。"
    elif result["menu"] == "orphaned":
        advice = menu.NO_RECORD
    elif result["menu"] == "source_changed":
        advice = "已安装的启动器与当前源码不同。确认改动和测试结果后再更新。"
    elif result["menu"] == "noexec":
        advice = "个人启动或恢复脚本不可执行。检查挂载选项和执行权限，暂用系统原版。"
    elif result["menu"] == "stock_entry_changed":
        advice = "系统启动模板已变化或无法核验。暂用系统原版，核对启动命令后再更新。"
    elif result["menu"] != "current":
        advice = "启动配置或恢复记录有变化。保留现场，勿覆盖个人设置。"
    elif result["cache"] == "insufficient_space":
        advice = "临时界面需要超过 920 MiB 可用空间。正常退出后复查，勿清除正在运行的副本。"
    elif result["cache"] != "ready":
        advice = "检查临时副本目录的权限和挂载选项。保留系统限制，暂用原版。"
    else:
        result["ok"] = True
        advice = "桌面端静态校验已通过。当前窗口实际加载状态仍需另行验证。"
    return dict(result, advice=advice)
