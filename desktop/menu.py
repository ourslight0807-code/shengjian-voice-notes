#!/usr/bin/python3 -IB
"""Create or restore just the user-level ChatGPT desktop launcher on Linux."""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

SOURCE = Path(__file__).resolve().parent
STOCK = Path("/usr/share/applications/chatgpt.desktop")
NAME = "voice-notes-desktop"
SYSTEM_EXEC = "/usr/bin/chatgpt"
LEGACY_ID = "voice-notes@voice-local/menu-1"
ID = "voice-notes@voice-local/menu-2"
PENDING = ".pending"
UNSAFE = "恢复记录不完整或已损坏，已保留当前文件。"
NO_RECORD = "个人图标仍指向声笺，但缺少恢复记录。已保留图标，请核对原启动器目录。"
CONFLICT = "个人启动文件有其他改动，已保留。请核对后重试。"
INTERRUPTED = "上次设置未完成，已保留恢复记录和有改动的文件。请核对后重试。"
STOCK_CHANGED = "系统启动配置正在变更，请稍后重试。"
MAX_FILE = 1024 * 1024
SAVED = "rollback.json"
START = "launch.py"
RESTORE = "restore.py"
MANAGED_FILES = {START, RESTORE, SAVED, "chatgpt.desktop"}
STAGED_FILES = {prefix + name for prefix in ("new-", "discard-") for name in MANAGED_FILES}
EDITION = "26.1209.41427"
LAUNCH_HASH = None
LOCATION_HASH = None


def digest(data):
    return hashlib.sha256(data).hexdigest()


def require(test, msg):
    if not test:
        raise RuntimeError(msg)


def data_home():
    path = Path(os.environ.get("XDG_DATA_HOME", ""))
    return path if path.is_absolute() else Path.home() / ".local/share"


def locations():
    base = data_home()
    folder = base / NAME
    require(
        re.fullmatch(r"/[A-Za-z0-9_./+-]+", str(folder)) is not None and ".." not in folder.parts,
        "个人图标的数据目录路径仅支持英文字母、数字及 / _ . + -，不支持空格。",
    )
    if LAUNCH_HASH is not None:
        # A desktop action may inherit a different XDG profile. Refuse it
        # before creating any directory or resuming the other profile's journal.
        target = folder.resolve()
        require(
            SOURCE == target and LOCATION_HASH == digest(os.fsencode(target)),
            "恢复脚本与当前个人图标目录不一致，已保留两处文件。请使用安装时的数据目录。",
        )
    return folder, base / "applications/chatgpt.desktop"


def check_managed_metadata(path, fd):
    # The restore record can preserve bytes and mode, but not a user's
    # extended attributes or ACL. Never read their values or drop them.
    if path.name not in MANAGED_FILES and not (
        path.parent.name == PENDING and path.name in STAGED_FILES
    ):
        return
    require(
        not any(
            name.startswith("user.") or name == "system.posix_acl_access"
            for name in os.listxattr(fd)
        ),
        "个人图标、启动脚本或恢复文件含扩展属性或访问控制列表，已保留原文件。",
    )


def read_file(path, *, stock=False):
    """Return bytes and mode from the same regular file, without following links."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        if stock:
            raise
        return None
    require(
        stat.S_ISREG(info.st_mode)
        and (stock or (info.st_uid == os.getuid() and info.st_nlink == 1)),
        "启动文件不是预期的常规文件，未覆盖。",
    )
    limit = 256 * 1024 if stock else MAX_FILE
    require(info.st_size <= limit, "启动文件过大，未覆盖。")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        require(os.path.samestat(info, os.fstat(fd)), CONFLICT)
        if not stock:
            check_managed_metadata(path, fd)
        data = stream.read(limit + 1)
        require(len(data) == info.st_size and os.fstat(fd).st_ctime_ns == info.st_ctime_ns, CONFLICT)
    return data, stat.S_IMODE(info.st_mode)


def regular_or_missing(path):
    item = read_file(path)
    return None if item is None else item[0]


def stock_bytes():
    return read_file(STOCK, stock=True)[0]


def private_directory(folder):
    attrs = folder.lstat()
    require(
        stat.S_ISDIR(attrs.st_mode) and attrs.st_uid == os.getuid() and not attrs.st_mode & 0o077,
        "启动器目录状态异常，未更改。",
    )


def writable(folder):
    return folder.lstat().st_mode & 0o700 == 0o700 and os.access(folder, os.W_OK | os.X_OK)


def checksum(value):
    return digest(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), UNSAFE)
    return fields


def is_hash(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def validated(data):
    try:
        state = json.loads(data, object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        raise RuntimeError(UNSAFE) from None
    require(isinstance(state, dict) and state.get("id") in (ID, LEGACY_ID), UNSAFE)
    fields = {"id", "entryHash", "owned", "prior"}
    legacy = state["id"] == LEGACY_ID
    require(set(state) == (fields if legacy else fields | {"stateHash"}), UNSAFE)
    if not legacy:
        # Include the original icon, its absence or mode and the ownership
        # claims. A later system update may have replaced the stock template.
        require(state["stateHash"] == checksum({k: state[k] for k in fields}), UNSAFE)
    owned = state["owned"]
    require(
        isinstance(owned, dict) and set(owned) == {START, RESTORE}
        and all(is_hash(value) for value in owned.values()) and is_hash(state["entryHash"]),
        UNSAFE,
    )
    prior = state["prior"]
    if prior is not None:
        require(
            isinstance(prior, dict) and set(prior) == {"bytes", "mode"}
            and type(prior["mode"]) is int and 0o400 <= prior["mode"] <= 0o777
            and isinstance(prior["bytes"], str),
            UNSAFE,
        )
        content = base64.b64decode(prior["bytes"], validate=True)
        require(0 < len(content) <= 256 * 1024, UNSAFE)
        if legacy:
            require(content == stock_bytes(), "旧版备份与系统图标不一致，无法核实，已保留。")
    return state


def empty_or_cache_locks(folder):
    # A shared XDG root can leave the launcher's locks after restore.
    # Preserve their inodes, even when an active instance has them open.
    cache = Path(os.environ.get("XDG_CACHE_HOME", ""))
    if not cache.is_absolute():
        cache = Path.home() / ".cache"
    return all(
        path.name in ("starting.lock", "active.lock")
        and same_file(folder, cache / NAME)
        and regular_or_missing(path) == b""
        for path in folder.iterdir()
    )


def record(folder):
    if not os.path.lexists(folder):
        return None, None
    private_directory(folder)
    require(not os.path.lexists(folder / PENDING), INTERRUPTED)
    item = read_file(folder / SAVED)
    if item is None:
        require(empty_or_cache_locks(folder), "目录中已有其他内容且缺少恢复记录，未更改。")
        return None, None
    require(item[1] == 0o600, UNSAFE)
    return validated(item[0]), item


def managed(folder):
    return record(folder)[0]


def original(item):
    if item is None:
        return None
    data, mode = item
    require(0o400 <= mode <= 0o777, "个人启动图标权限异常，未覆盖。")
    return dict(bytes=base64.b64encode(data).decode(), mode=mode)


def signature(item):
    if item is None:
        return None
    data, mode = item
    return digest(mode.to_bytes(2, "big") + data)


def stage(path, data, mode):
    require(len(data) <= MAX_FILE, "启动文件过大，未覆盖。")
    with path.open("xb") as stream:
        try:
            require(stream.write(data) == len(data), "启动文件写入不完整。")
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            check_managed_metadata(path, stream.fileno())
            os.fsync(stream.fileno())
        except BaseException:
            # The incomplete file is ours only while its name still refers
            # to this open descriptor. Do not remove an editor's replacement.
            if os.path.samestat(path.lstat(), os.fstat(stream.fileno())):
                path.unlink()
            raise


def publish(source, target):
    # An editor can save after our last check. Never overwrite a new name.
    os.link(source, target, follow_symlinks=False)
    source.unlink()


def write(path, data, mode):
    draft = locations()[0] / PENDING / ("new-" + path.name)
    stage(draft, data, mode)
    publish(draft, path)


def claim(path, backup, expected):
    # Move the *actual* file out before checking it. A check followed by
    # unlink/replace would still discard an editor's concurrent atomic save.
    require(not os.path.lexists(backup), INTERRUPTED)
    path.rename(backup)
    try:
        require(signature(read_file(backup)) == expected, CONFLICT)
    except BaseException:
        publish(backup, path)
        raise


def discard(path, expected):
    if os.path.lexists(path):
        require(signature(read_file(path)) == expected, INTERRUPTED)
        path.unlink()


def same_file(first, second):
    try:
        return os.path.samestat(first.lstat(), second.lstat())
    except FileNotFoundError:
        return False


def recover_pending(folder, entry):
    pending = folder / PENDING
    private_directory(pending)
    markers = [
        pending / n for n in ("preparing", "undo", "done") if os.path.lexists(pending / n)
    ]
    if not markers:
        pending.rmdir()
        return
    require(len(markers) == 1, INTERRUPTED)
    marker = markers[0]
    raw = regular_or_missing(marker)
    try:
        plan = json.loads(raw, object_pairs_hook=unique_fields)
    except (ValueError, TypeError, RecursionError):
        raise RuntimeError(INTERRUPTED) from None
    paths = {name: folder / name for name in (START, RESTORE, SAVED)}
    paths[entry.name] = entry
    require(isinstance(plan, dict) and set(plan) == {"id", "hash", "files"}, INTERRUPTED)
    files = plan["files"]
    require(
        plan["id"] == ID and plan["hash"] == checksum(files)
        and isinstance(files, dict) and SAVED in files and files.keys() <= paths.keys()
        and all(isinstance(pair, list) and len(pair) == 2
                and all(v is None or is_hash(v) for v in pair) for pair in files.values()),
        INTERRUPTED,
    )
    # No public name changes until the complete journal is in place.
    if marker.name == "done":
        # Never discard the last good backup if a new file was damaged
        # between commit and a later retry of the cleanup.
        for name, (before, after) in files.items():
            require(signature(read_file(paths[name])) == after, INTERRUPTED)
            old = read_file(pending / name)
            require(old is None or signature(old) == before, INTERRUPTED)
        for name in sorted(files, key=lambda key: key == SAVED):
            if name == SAVED:
                # A concurrent save during cleanup must not cost us the
                # last record of the personal icon and its original mode.
                for key, (_, after) in files.items():
                    require(signature(read_file(paths[key])) == after, INTERRUPTED)
            discard(pending / name, files[name][0])
    elif marker.name == "undo":
        rollback_files(pending, paths, files)
    marker.unlink()
    pending.rmdir()


def rollback_files(pending, paths, files):
    conflicts = False
    for name, (before, after) in reversed(list(files.items())):
        path, old = paths[name], pending / name
        # Recover both sides of an interrupted link/unlink publication.
        draft = pending / ("new-" + name)
        if os.path.lexists(draft):
            if same_file(path, draft) or signature(read_file(draft)) == after:
                draft.unlink()
            else:
                conflicts = True
        trash = pending / ("discard-" + name)
        discard(trash, after)
        if os.path.lexists(old):
            if same_file(path, old):
                old.unlink()
                continue
            require(signature(read_file(old)) == before, INTERRUPTED)
        elif before is not None:
            # A missing backup may mean the file was never displaced or
            # already restored. Only the original public file proves that.
            if signature(read_file(path)) != before:
                conflicts = True
            continue
        current = signature(read_file(path))
        if current is not None:
            if current != after:
                # Keep independent edits, including changes to our scripts.
                if before is not None:
                    if current == before:
                        discard(old, before)
                    else:
                        conflicts = True
                continue
            claim(path, trash, after)
            discard(trash, after)
        if before is not None:
            publish(old, path)
    require(not conflicts, INTERRUPTED)


def change_files(folder, entry, changes, *, stock=None, package=None):
    """Keep the displaced originals until all four names have committed."""
    require(writable(folder), "启动器目录不可写，已保留现有文件。")
    pending = folder / PENDING
    pending.mkdir(mode=0o700)
    try:
        files = {p.name: [signature(old), signature(new)] for p, (old, new) in changes.items()}
        plan = dict(id=ID, files=files, hash=checksum(files))
        stage(pending / "preparing", json.dumps(plan).encode(), 0o600)
        (pending / "preparing").rename(pending / "undo")
        for path, (old, new) in changes.items():
            if old is not None:
                claim(path, pending / path.name, files[path.name][0])
            if new is not None:
                write(path, *new)
                # Mode 0700 alone does not make a script runnable on a noexec
                # mount. Both scripts precede the icon in the install plan.
                if path.name in (START, RESTORE):
                    require(
                        os.access(path, os.X_OK),
                        "个人启动或恢复脚本无法执行。请检查数据目录的挂载选项和执行权限。",
                    )
        if stock is not None:
            require(stock_bytes() == stock, STOCK_CHANGED)
        for path in changes:
            require(signature(read_file(path)) == files[path.name][1], CONFLICT)
        if package is not None:
            launch, records = package
            require(launch.unchanged(records), STOCK_CHANGED)
        (pending / "undo").rename(pending / "done")
    finally:
        # Also runs on Ctrl+C. The next invocation resumes this exact operation
        # if the process was killed, or cleanup failed after a successful commit.
        recover_pending(folder, entry)


@contextlib.contextmanager
def menu_lock():
    # Coordinate simultaneous installs and restores without a stale lockfile.
    folder, entry = locations()
    directory = entry.parent
    directory.mkdir(parents=True, exist_ok=True)
    require(not directory.is_symlink(), "个人应用目录为链接，未更改。")
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        require(os.path.samestat(os.fstat(fd), directory.lstat()), CONFLICT)
        if os.path.lexists(folder):
            private_directory(folder)
            if os.path.lexists(folder / PENDING):
                recover_pending(folder, entry)
        yield
    finally:
        os.close(fd)


def restore():
    with menu_lock():
        return restore_locked()


def recover_temporary_files():
    # In the installed restore entry only use the exact packaged launcher.
    # In source mode this is the sibling module shipped in the plugin kit.
    try:
        if LAUNCH_HASH is not None:
            raw = regular_or_missing(SOURCE / START)
            if not raw or digest(raw) != LAUNCH_HASH:
                return
            # Do not reopen a path that may since have changed, load a .pyc
            # or accidentally import a different module named "launch".
            source = str(SOURCE / START)
            module = {"__name__": "voice_restore_launcher", "__file__": source}
            exec(compile(raw, source, "exec"), module)
            module["reclaim_on_restore"]()
            return
        sys.path.insert(0, str(SOURCE))
        try:
            import launch
        finally:
            sys.path.pop(0)
        launch.reclaim_on_restore()
    except (ImportError, AttributeError, KeyError, OSError, RuntimeError, ValueError):
        # An active session owns its files. Missing or unsafe caches stay intact.
        pass


def user_entry(entry, state):
    current = read_file(entry)
    if state and current is not None:
        # In menu-1, the icon could have been restored before cleanup failed.
        restored = state["id"] == LEGACY_ID and original(current) == state["prior"]
        matches = digest(current[0]) == state["entryHash"] and current[1] == 0o644
        require(restored or matches, CONFLICT)
    return current


def points_to_launcher(data):
    if not data:
        return False
    paths = [f"/{NAME}/{name}".encode() for name in (START, RESTORE)]
    for line in data.splitlines():
        key, _, command = line.partition(b"=")
        if key.strip() in (b"Exec", b"TryExec") and any(p in command for p in paths):
            return True
    return False


def restore_locked():
    folder, entry = locations()
    state, saved = record(folder)
    if not state:
        icon = regular_or_missing(entry)
        require(not points_to_launcher(icon), NO_RECORD)
        with contextlib.suppress(OSError):
            folder.rmdir()
        if icon is not None:
            return "未找到声笺管理的启动图标，现有个人图标已保留。"
        return "系统原版启动方式已在使用。"
    current = user_entry(entry, state)
    prior = state["prior"]
    restored = None
    if prior is not None:
        restored = (base64.b64decode(prior["bytes"], validate=True), prior["mode"])
    changes = {} if current == restored else {entry: (current, restored)}
    for filename, expected in state["owned"].items():
        path = folder / filename
        old = read_file(path)
        if old is not None and old[1] == 0o700 and digest(old[0]) == expected:
            changes[path] = (old, None)
    changes[folder / SAVED] = (saved, None)
    recover_temporary_files()
    change_files(folder, entry, changes)
    try:
        folder.rmdir()
    except OSError:
        pass
    return "已恢复原版图标。保存手头工作，完整退出后再打开即可。录音和声笺插件已保留。"


def render(folder, stock):
    incompatible = "系统启动配置已变更，请先适配当前版本。"
    lines = stock.split("\n")
    section = target = None
    # A hidden entry or D-Bus activation can bypass even a correct Exec.
    expected = {
        "Type": "Application", "Hidden": "false", "NoDisplay": "false",
        "DBusActivatable": "false", "Terminal": "false",
    }
    seen = set()
    for index, raw in enumerate(lines):
        line = raw.removesuffix("\r").strip(" \t")
        require("\x00" not in line and "\r" not in line, incompatible)
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            require(section is None and line == "[Desktop Entry]", incompatible)
            section = line
            continue
        key, sep, value = line.partition("=")
        key = key.strip(" \t")
        require(
            section and sep and key and key not in ("TryExec", "Actions", "OnlyShowIn", "NotShowIn"),
            incompatible,
        )
        if key == "Name":
            require(key not in seen and value.strip(), incompatible)
            seen.add(key)
        if key in expected:
            require(key not in seen and value.strip(" \t") == expected[key], incompatible)
            seen.add(key)
        if key == "Exec":
            require(target is None and line == "Exec=chatgpt %U", incompatible)
            target = index
    require(target is not None and {"Name", "Type"} <= seen, incompatible)
    launch, undo = folder / START, folder / RESTORE
    lines[target] = f"Exec={launch} %U\nTryExec={launch}\nActions=Stock;RestoreVoice;"
    return (
        "\n".join(lines).rstrip()
        + f"\n\n[Desktop Action Stock]\nName=打开系统原版\nExec={SYSTEM_EXEC}\n"
        f"\n[Desktop Action RestoreVoice]\nName=恢复原版启动方式\nExec={undo}\n"
    ).encode()


def checked_package():
    sys.path.insert(0, str(SOURCE))
    try:
        import launch

        require(launch.EDITION == EDITION, "启动器版本不一致。")
        return launch, launch.check_package()
    finally:
        sys.path.pop(0)


def create_launcher(package=None):
    launch, records = package if package is not None else checked_package()
    assets = launch.read_sources()
    data = (SOURCE / START).read_text(encoding="utf8")
    marker = "EMBEDDED = None"
    require(data.count(marker) == 1, "启动器源文件不完整。")
    rendered = data.replace(marker, "EMBEDDED = " + repr(assets))
    compile(rendered, START, "exec")
    require(launch.unchanged(records), STOCK_CHANGED)
    return rendered.encode()


def create_restorer(folder, launcher_hash):
    data = Path(__file__).read_text(encoding="utf8")
    marker = "\nLAUNCH_HASH = None\nLOCATION_HASH = None\n"
    require(data.count(marker) == 1, "恢复脚本不完整。")
    location = digest(os.fsencode(folder.resolve()))
    binding = f"\nLAUNCH_HASH = {launcher_hash!r}\nLOCATION_HASH = {location!r}\n"
    return data.replace(marker, binding).encode()


def install():
    with menu_lock():
        return install_locked()


def install_locked():
    folder, entry = locations()
    prior, saved = record(folder)
    stock = stock_bytes()
    image = render(folder, stock.decode("utf8"))
    package = checked_package()
    launcher = create_launcher(package)
    material = {START: launcher, RESTORE: create_restorer(folder, digest(launcher))}
    current = user_entry(entry, prior)
    changes = {}
    for filename, data in material.items():
        path = folder / filename
        old = read_file(path)
        require(
            old is None or (prior and old[1] == 0o700 and digest(old[0]) == prior["owned"][filename]),
            "启动脚本已另行修改，未覆盖。",
        )
        changes[path] = (old, (data, 0o700))
    if prior:
        backup = prior["prior"]
    else:
        require(current is None or not points_to_launcher(current[0]), NO_RECORD)
        require(current is None or current[0] == stock, "已有自行配置的个人启动图标，保留原样。")
        backup = original(current)
    state = dict(
        id=ID, prior=backup, entryHash=digest(image),
        owned={k: digest(v) for k, v in material.items()},
    )
    state["stateHash"] = checksum(state)
    changes[folder / SAVED] = (saved, (json.dumps(state).encode(), 0o600))
    changes[entry] = (current, (image, 0o644))
    require(stock_bytes() == stock, STOCK_CHANGED)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    private_directory(folder)
    change_files(folder, entry, changes, stock=stock, package=package)
    return "已设置个人 ChatGPT 图标。请保存工作并完整退出，再用平常的图标打开 Codex。"


def show(message, error=False):
    print(message, file=sys.stderr if error else sys.stdout)
    if not sys.stdout.isatty() and (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        zenity = shutil.which("zenity")
        if zenity:
            subprocess.run(
                [
                    zenity,
                    "--error" if error else "--info",
                    "--no-markup",
                    "--title=声笺",
                    "--text=" + message,
                ],
                check=False,
            )


if __name__ == "__main__":
    # -B prevents writes but still reads stale timestamp-based bytecode.
    sys.dont_write_bytecode = True
    sys.pycache_prefix = os.devnull
    try:
        if SOURCE.name == NAME and Path(__file__).name == RESTORE:
            show(restore())
        elif sys.argv[1:] == ["install"]:
            print(install())
        elif sys.argv[1:] == ["restore"]:
            show(restore())
        else:
            raise RuntimeError("请使用安装或恢复入口。")
    except (ValueError, RuntimeError, KeyError, OSError, TypeError) as exc:
        if sys.argv[1:] == ["install"]:
            print(str(exc), file=sys.stderr)
        else:
            show(str(exc), True)
        sys.exit(1)
