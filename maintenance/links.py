"""Manage only two user-scope Codex skill symlinks. Never replace a foreign entry."""

from __future__ import annotations

from contextlib import ExitStack, suppress
import ctypes
import fcntl
import os
from pathlib import Path
import secrets
import stat

ROOT = Path(__file__).resolve().parents[1]
NAMES = ("maintain-voice-notes", "test-voice-notes")
_RENAME = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)


def _locations():
    home = Path.home()
    codex_home = Path(os.environ.get("CODEX_HOME") or home / ".codex")
    if os.environ.get("HOME") == "" or any(
        not path.is_absolute() or ".." in path.parts for path in (home, codex_home)
    ):
        raise ValueError("请为用户目录和 Codex 目录设置不含上级引用的绝对路径。")
    return home / ".agents" / "skills", codex_home / "skills"


def _source(name):
    path = ROOT / "skills" / name
    entry = path / "SKILL.md"
    if entry.resolve() != entry or not entry.is_file():
        raise ValueError("请从完整的声笺项目运行。")
    lines = entry.read_text(encoding="utf-8").splitlines()
    # Our two skills use simple, single-line YAML values. The Codex discovery
    # check is still authoritative for eligibility, collisions and opt-outs.
    if (
        len(lines) < 5
        or lines[:2] != ["---", "name: " + name]
        or not lines[2].startswith("description: ")
        or not lines[2][13:].strip()
        or lines[3] != "---"
        or not any(row.strip() for row in lines[4:])
    ):
        raise ValueError("本机维护技能的名称或格式有变化。")
    return path


def _stat(name, fd=None):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _owned(name, src, info, fd=None):
    current = _stat(name, fd)
    return (
        current is not None
        and os.path.samestat(info, current)
        and stat.S_ISLNK(current.st_mode)
        and current.st_uid == os.getuid()
        and os.readlink(name, dir_fd=fd) == str(src)
    )


def _safe_folder(info):
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022


def status():
    folder, alternate = _locations()
    if folder.parent.parent.resolve() != folder.parent.parent:
        return {"ok": False, "error": "unsafe_parent"}
    for path in (folder.parent, folder):
        info = _stat(path)
        if info is not None and not _safe_folder(info):
            return {"ok": False, "error": "unsafe_parent"}
    states = {}
    other = alternate.resolve() != folder.resolve()
    for name in NAMES:
        try:
            path, src = folder / name, _source(name)
            info = _stat(path)
            state = "absent"
            if info is not None:
                state = "linked" if _owned(path, src, info) else "occupied"
        except (ValueError, OSError, RuntimeError):
            state = "invalid_source"
        if other and _stat(alternate / name) is not None:
            state = "other_scope"
        states[name] = state
    return {"ok": all(s == "linked" for s in states.values()), **states}


_UNSAFE = "技能目录不属于当前用户、可被其他账户写入或是链接。"
_CONFLICT = "存在其他同名技能或旧入口。请核对来源，未覆盖。"
_CHANGED = "检测到并行变更，请核对技能入口。"


def _directory(stack, name, parent, create=False, *, ancestor=False):
    if create:
        with suppress(FileExistsError):
            os.mkdir(name, mode=0o700, dir_fd=parent)
    try:
        flags = os.O_PATH if ancestor else os.O_RDONLY
        fd = os.open(name, os.O_DIRECTORY | flags | os.O_NOFOLLOW, dir_fd=parent)
    except NotADirectoryError:
        raise ValueError(_UNSAFE) from None
    stack.callback(os.close, fd)
    if not ancestor and not _safe_folder(os.fstat(fd)):
        raise ValueError(_UNSAFE)
    return fd


def _pin(stack, fd, name, src):
    # Keep the inode alive across concurrent unlinks, even for broken symlinks.
    try:
        link = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
    except FileNotFoundError:
        return None
    stack.callback(os.close, link)
    info = os.fstat(link)
    if not _owned(name, src, info, fd):
        raise ValueError(_CONFLICT)
    return info


def _move(name, source_fd, target_fd):
    # Linux RENAME_NOREPLACE restores even a foreign directory without
    # overwriting a second concurrent edit at the public name.
    raw = os.fsencode(name)
    if _RENAME(source_fd, raw, target_fd, raw, 1):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _staging(stack, fd):
    directory = ".voice-links-" + secrets.token_hex(16)
    try:
        os.mkdir(directory, 0o700, dir_fd=fd)
    except KeyboardInterrupt:
        with suppress(FileNotFoundError):
            os.rmdir(directory, dir_fd=fd)
        raise
    original = os.stat(directory, dir_fd=fd, follow_symlinks=False)

    def discard_empty():
        with suppress(OSError):
            if os.path.samestat(original, os.stat(directory, dir_fd=fd, follow_symlinks=False)):
                os.rmdir(directory, dir_fd=fd)
                return
        raise ValueError("技能入口发生冲突。请检查个人技能目录中保留的 .voice-links-* 暂存目录。")

    stack.callback(discard_empty)
    tmp = _directory(stack, directory, fd)
    if original.st_mode & 0o077 or not os.path.samestat(original, os.fstat(tmp)):
        raise ValueError(_CHANGED)
    return tmp


def update(install: bool):
    folder, _ = _locations()
    if _RENAME is None:
        raise ValueError("当前系统缺少 renameat2，无法安全修改个人技能链接。")
    # Broken sources may still be unlinked, but only by this exact installation.
    targets = {name: _source(name) if install else ROOT / "skills" / name for name in NAMES}
    with ExitStack() as stack:
        try:
            home = None
            for part in folder.parent.parent.parts:
                home = _directory(stack, part, home, ancestor=True)
            parent = _directory(stack, folder.parent.name, home, create=install)
            fd = _directory(stack, folder.name, parent, create=install)
        except FileNotFoundError:
            if install:
                raise
            return {"ok": True, "removed": 0}
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def verify_folder():
            if folder.resolve(strict=True) != folder:
                raise ValueError(_CHANGED)
            for path, handle in ((folder.parent, parent), (folder, fd)):
                info = path.lstat()
                if not _safe_folder(info) or not os.path.samestat(info, os.fstat(handle)):
                    raise ValueError(_CHANGED)

        verify_folder()
        pins = {name: _pin(stack, fd, name, src) for name, src in targets.items()}
        if install:
            states = status()
            if any(
                states.get(name) != ("absent" if pins[name] is None else "linked")
                for name in NAMES
            ):
                raise ValueError(_CONFLICT)
        changes = [name for name in NAMES if (pins[name] is None) == install]
        result = {"ok": True, "installed" if install else "removed": len(changes)}
        if not changes:
            return result

        # Never unlink a public name. Move it into a fresh private directory,
        # then compare it with the pinned inode before committing or rolling back.
        tmp = _staging(stack, fd)
        committed = False

        def finish(name):
            if pins[name] is None:
                # A signal may have arrived just after symlink() succeeded.
                pins[name] = _pin(stack, tmp, name, targets[name])
                if pins[name] is None:
                    return
            if _stat(name, tmp) is None:
                if not install or committed:
                    return
                # Roll back only a link we published and that still belongs to us.
                info = _stat(name, fd)
                if info is None or not os.path.samestat(info, pins[name]):
                    return
                _move(name, fd, tmp)
            if (install or committed) and _owned(name, targets[name], pins[name], tmp):
                try:
                    os.unlink(name, dir_fd=tmp)
                except (OSError, KeyboardInterrupt):
                    if not install and _stat(name, tmp) is not None:
                        _move(name, tmp, fd)
                    raise
            else:
                _move(name, tmp, fd)

        with ExitStack() as transaction:
            for name in changes:
                verify_folder()
                transaction.callback(finish, name)
                if install:
                    os.symlink(targets[name], name, dir_fd=tmp)
                    pins[name] = _pin(stack, tmp, name, targets[name])
                    if pins[name] is None:
                        raise ValueError(_CHANGED)
                    _move(name, tmp, fd)
                else:
                    _move(name, fd, tmp)
                    if not _owned(name, targets[name], pins[name], tmp):
                        raise ValueError(_CHANGED)
            verify_folder()
            if install:
                if not status()["ok"] or not all(
                    _owned(name, src, pins[name], fd) for name, src in targets.items()
                ):
                    raise ValueError(_CHANGED)
            elif any(_stat(name, fd) is not None for name in NAMES):
                raise ValueError(_CHANGED)
            committed = True
        return result
