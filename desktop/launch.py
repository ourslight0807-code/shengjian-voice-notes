#!/usr/bin/python3 -IB
"""Optional Linux launcher for one tested Codex desktop build.

All packaged binaries and the main process remain byte-for-byte original.
Only the web UI of the running private copy has a local composer extension.
There is no listener, clipboard, keystroke generator, profile handling or
remote code. On mismatch, run the OS installation with the original argv.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time

PACKAGE = Path("/usr/lib/chatgpt")
ORIGINAL = "/usr/bin/chatgpt"
EDITION = "26.1209.41427"
SOURCES = ("transport.js", "capture.js", "voice.js", "voice.css", "audio-processor.js")
VIEW = "resources/webview.asar"
METADATA = "resources/linux-package-metadata.json"
MODULE = "webview/assets/async/586229.c7c82fb943.js"
PROCESSOR = "voice-notes-pcm-1.4.js"
TESTED = {
    "ChatGPT": "2791301b7123bc2a787215938aaedc4155074f452776988813326a2485c4e250",
    "resources/app.asar": "82601bb41e93f75c41ba7a6b2c3cfdb5b57a1788cb9a24407c331c9a54ecdeb6",
    VIEW: "504b6bad6b7cf41ef21af275bd3bb15f1bd43f79b8ef38188a12e62c9da443ad",
    "resources/codex": "3a06dba71debee8e224a2456767df20081b94478eae5341af05a8ba5f132885f",
    "resources/owl-electron-app.json": "7ea75b90c8ecfad36b3951515861eb17c1d9568e59551e1f598063246bb22efd",
    "resources/owl-app.ini": "08ec3d5c106395a435428736d68b02bdff31ddcf59d9ab5312b9d2365e0f7e57",
}
COPY = {
    "ChatGPT",
    "version",
    "owl-shell-runtime.json",
    "resources/app.asar",
    "resources/owl-app.ini",
    "resources/owl-electron-app.json",
    METADATA,
}
# menu.py substitutes an immutable snapshot of our own UI files at install time.
# In source mode the files are loaded from this folder instead.
EMBEDDED = None
OWNER = "codex-voice-notes-v1.2"
TARGET = "function g$(e){var t;let i,F,O,Q,Z,Y,J,ee,"
MOUNT = "(0,mn.o)(ow,nA);let fd=JSON.stringify([ld,aq,l5,lj,lD,sq,lB]),fc=function("
# All names below are private to the exact build above. The adapter receives
# the current composer only. It does not get a submit function. The default
# host (ly) may be local before a thread resolves. Subscribe to the actual
# manager (C.sb) and any host override (C.Qk) on every render, in hook order.
BRIDGE = """const $voiceManager=(0,d.L7)((0,l.WT)(C.sb,ld));
const $voiceHost=(0,d.L7)((0,l.WT)(C.Qk,ld));
$voiceNotes({
    home:aW,inHome:aK,isWork:az,editor:rI,hostId:sn,localId:t_.fI,
    conversationId:ld,
    inThread:ad.kind==='thread' && !!ld && !oO && !lv && !i3 && !sm && !aD && !a_ && !oq
      && ly===t_.fI && sn===t_.fI && sA===t_.fI && $voiceManager===t_.fI
      && ($voiceHost==null || $voiceHost===t_.fI),
    stopLabel:()=>rK.formatMessage({id:'composer.submitButtonTooltip.stop',defaultMessage:'Stop'}),
    scope:ow,appScope:og,route:lA.key,target:fd,unavailable:!sy,cloud:sm,
    generation:()=>dj.current,files:()=>[...ow.get(e1.a$),...ow.get(e1.PA)],
    add:dV,append:nC,focus:d3,
    reviewCleanup:()=>rG('/settings/hooks-settings?hostId=local&source=plugin&pluginId=voice-notes%40voice-local'),
    connect:(factory,assertCurrent)=>factory({
      scope:og,hostId:sn,localId:t_.fI,rpc:ie,routes:n('geS6'),mcp:n('ILnd'),assertCurrent
    })
});"""


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def read_sources():
    if EMBEDDED is not None:
        return EMBEDDED
    folder = Path(__file__).resolve().parent
    return {name: (folder / name).read_text(encoding="utf-8") for name in SOURCES}


def hash_file(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def file_identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode


def unique_fields(pairs):
    record = dict(pairs)
    require(len(record) == len(pairs), "记录包含重复字段。")
    return record


def valid_cache_file(info):
    return stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1


def read_record(path, limit, *, cache=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        valid = valid_cache_file(info) if cache else stat.S_ISREG(info.st_mode)
        require(valid and info.st_size <= limit, "启动记录文件异常。")
        identity = file_identity(info)
        data = stream.read(limit + 1)
        require(
            len(data) == info.st_size and file_identity(path.lstat()) == identity,
            "启动记录正在变更。",
        )
    return json.loads(data, object_pairs_hook=unique_fields), identity


def read_metadata(root):
    return read_record(root / METADATA, 65536)


def check_version(root):
    meta, identity = read_metadata(root)
    require(
        isinstance(meta, dict) and meta.get("version") == EDITION,
        "Codex 已升级，当前使用系统原版。",
    )
    return identity


def check_package():
    records = {METADATA: check_version(PACKAGE)}
    for name, expected in TESTED.items():
        file = PACKAGE / name
        before = file.lstat()
        require(
            stat.S_ISREG(before.st_mode) and before.st_uid == 0 and not before.st_mode & 0o022,
            "客户端安装文件或权限有变动。",
        )
        require(hash_file(file) == expected, "安装文件版本不匹配。")
        records[name] = file_identity(before)
    require(unchanged(records), "客户端正在更新。")
    return records


def unchanged(records):
    for name, info in records.items():
        if info != file_identity((PACKAGE / name).lstat()):
            return False
    return True


def transform(source, assets):
    require(set(assets) == set(SOURCES), "缺少语音界面资源。")
    module = source.decode("utf-8")
    require(
        module.count(TARGET) == 1 and module.count(MOUNT) == 1 and "$voiceNotes" not in module,
        "不兼容的输入框。",
    )
    library = "\n".join(assets[name] for name in SOURCES[:3])
    # Only ordinary local stylesheet text is used. Preserve the original CSP.
    css = assets["voice.css"]
    require(
        library.count("/* MIC STYLE */") == 1 and "`" not in css and "${" not in css,
        "样式资源有误。",
    )
    code = (
        "const $voiceNotes=(()=>{\n"
        + library.replace("/* MIC STYLE */", css)
        + "\nreturn useVoiceLocal;})();\n"
    )
    mount = MOUNT.split(",fc=function(")[0] + ";" + BRIDGE + "let fc=function("
    return module.replace(TARGET, code + TARGET).replace(MOUNT, mount).encode("utf8")


def archive_entries(header, prefix=""):
    require(
        isinstance(header, dict) and isinstance(header.get("files"), dict),
        "未知的界面目录格式。",
    )
    for name, item in header["files"].items():
        require(isinstance(item, dict), "未知的界面文件格式。")
        if "files" in item:
            yield from archive_entries(item, prefix + name + "/")
        elif "offset" in item:
            yield prefix + name, item


def integrity(data):
    size = 4194304
    return dict(
        algorithm="SHA256",
        hash=hashlib.sha256(data).hexdigest(),
        blockSize=size,
        blocks=[hashlib.sha256(data[i : i + size]).hexdigest() for i in range(0, len(data), size)],
    )


def copy_range(src, dst, count):
    while count > 0:
        chunk = src.read(min(2**20, count))
        require(chunk, "界面文件不完整。")
        dst.write(chunk)
        count -= len(chunk)


def write_view(source, dest, assets):
    """Pack two local UI changes without touching any other payload.

    The input archive has deduplicated entries. Offsets, rather than the sum
    of previous lengths, determine the start of each member.
    """
    with source.open("rb") as src:
        outer, size, inner, length = struct.unpack("<4I", src.read(16))
        require(
            outer == 4 and size == inner + 4
            and 0 < length <= size - 8 and size <= 16 * 1024 * 1024,
            "未知的界面文件格式。",
        )
        header = json.loads(src.read(length))
        start = size + 8
        length = os.fstat(src.fileno()).st_size - start
        entries = dict(archive_entries(header))
        member = entries[MODULE]
        off = int(member["offset"])
        old = member["size"]
        require(type(old) is int and 0 <= off < off + old <= length, "输入框文件范围异常。")
        src.seek(start + off)
        data = src.read(old)
        require(
            len(data) == old and member["integrity"] == integrity(data),
            "输入框界面文件不完整。",
        )
        replacement = transform(data, assets)
        growth = len(replacement) - old
        for name, item in entries.items():
            if name == MODULE:
                continue
            pos = int(item["offset"])
            require(pos >= off + old or pos + item["size"] <= off, "检测到共享的输入框文件。")
            if pos >= off + old:
                item["offset"] = str(pos + growth)
        member.update(size=len(replacement), integrity=integrity(replacement))
        worker = assets["audio-processor.js"].encode("utf8")
        folder = header["files"]["webview"]["files"]["assets"]["files"]
        require(PROCESSOR not in folder, "已存在同名语音资源。")
        folder[PROCESSOR] = dict(
            size=len(worker), offset=str(length + growth), integrity=integrity(worker)
        )
        raw = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode()
        padded = (len(raw) + 3) // 4 * 4
        with dest.open("xb") as dst:
            dst.write(struct.pack("<4I", 4, padded + 8, padded + 4, len(raw)))
            dst.write(raw.ljust(padded, b"\0"))
            src.seek(start)
            copy_range(src, dst, off)
            dst.write(replacement)
            src.seek(start + off + old)
            copy_range(src, dst, length - off - old)
            dst.write(worker)
            require(
                dst.tell() == padded + 16 + length + growth + len(worker), "界面文件写入不完整。"
            )


def materialize(root):
    require(not (os.statvfs(root).f_flag & os.ST_NOEXEC), "临时界面缓存目录不允许执行程序。")
    records = check_package()
    require(shutil.disk_usage(root).free > 920 * 1024 * 1024, "用于临时界面的可用空间不足。")
    (root / "resources").mkdir(mode=0o700)
    for parent in (PACKAGE, PACKAGE / "resources"):
        for path in parent.iterdir():
            name = path.relative_to(PACKAGE).as_posix()
            if name in ("resources", VIEW):
                continue
            dest = root / name
            if name in COPY:
                shutil.copyfile(path, dest)
                dest.chmod(0o700 if name == "ChatGPT" else 0o600)
            else:
                dest.symlink_to(path)
    write_view(PACKAGE / VIEW, root / VIEW, read_sources())
    check_version(root)
    require(unchanged(records), "客户端正在更新。")
    return root / "ChatGPT"


def private_directory(base):
    directory = base / "voice-notes-desktop"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    sb = directory.lstat()
    require(
        stat.S_ISDIR(sb.st_mode) and sb.st_uid == os.getuid() and not sb.st_mode & 0o077,
        "无法使用私有临时目录。",
    )
    return directory


@contextlib.contextmanager
def open_lock(path, *, create=True):
    flags = (os.O_RDWR | os.O_CREAT) if create else os.O_RDONLY
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        require(valid_cache_file(os.fstat(fd)), "临时目录的锁文件异常。")
        yield fd
    finally:
        os.close(fd)


def clean_abandoned(base):
    # Only our marked, direct, private, disposable runs, never a recording,
    # original application, home folder or installed source. Do not follow links.
    for child in base.glob("run-????????"):
        try:
            statinfo = child.lstat()
            if (
                not stat.S_ISDIR(statinfo.st_mode)
                or statinfo.st_uid != os.getuid()
                or statinfo.st_mode & 0o077
            ):
                continue
            tag = child / ".owner"
            info, marker = read_record(tag, 256, cache=True)
            if (
                not isinstance(info, dict)
                or set(info) != {"owner", "name", "pid"}
                or info["owner"] != OWNER
                or info["name"] != child.name
            ):
                continue
            running = info["pid"]
            if running is not None:
                if type(running) is not int or not 0 < running < 2**31:
                    continue
                try:
                    Path("/proc", str(running)).stat()
                except FileNotFoundError:
                    pass
                else:
                    continue
            if (
                shutil.rmtree.avoids_symlink_attacks
                and file_identity(child.lstat()) == file_identity(statinfo)
                and file_identity(tag.lstat()) == marker
            ):
                shutil.rmtree(child)
        except (OSError, ValueError, TypeError, AttributeError):
            continue


def mark(directory, pid):
    info = {"owner": OWNER, "name": directory.name, "pid": pid}
    # A crash during an update must leave the previous complete tag intact.
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
        stream.write(json.dumps(info).encode())
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(stream.name, directory / ".owner")


def cache_root():
    cache = os.getenv("XDG_CACHE_HOME")
    return Path(cache) if cache and Path(cache).is_absolute() else Path.home() / ".cache"


def cache_dir():
    return private_directory(cache_root())


def reclaim_on_restore():
    """Clear only abandoned UI copies, never wait for a running application."""
    if not (cache_root() / "voice-notes-desktop").is_dir():
        return
    base = cache_dir()
    with open_lock(base / "active.lock", create=False) as lease:
        fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        clean_abandoned(base)


@contextlib.contextmanager
def runtime():
    base = cache_dir()
    with open_lock(base / "active.lock") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Already running. Let the application's normal singleton code
            # dispatch links and files. It never receives special arguments.
            yield None
            return
        clean_abandoned(base)
        with tempfile.TemporaryDirectory(
            dir=base, prefix="run-", ignore_cleanup_errors=True
        ) as tmp:
            folder = Path(tmp)
            mark(folder, None)
            yield folder


def stock(argv):
    try:
        os.execv(ORIGINAL, [ORIGINAL, *argv])
    except OSError as exc:
        # The system package itself may be mid-update. Never replay the URL
        # elsewhere or include arguments and file paths in a traceback.
        with contextlib.suppress(OSError, ValueError):
            print("无法启动系统原版。请检查桌面应用的安装状态和执行权限。", file=sys.stderr)
        return 127 if isinstance(exc, FileNotFoundError) else 126


def run(argv):
    process = None
    try:
        # Block the second click only during startup. Once the new process
        # owns its application singleton, stock launches safely forward to it.
        with contextlib.ExitStack() as resources:
            with open_lock(cache_dir() / "starting.lock") as gate:
                fcntl.flock(gate, fcntl.LOCK_EX)
                directory = resources.enter_context(runtime())
                if directory is not None:
                    app = materialize(directory)
                    start = time.monotonic()
                    process = subprocess.Popen([str(app), *argv])
                    resources.callback(process.wait)
                    mark(directory, process.pid)
                    if process.poll() is None:
                        try:
                            process.wait(timeout=1.25)
                        except subprocess.TimeoutExpired:
                            pass
            if process is not None:
                status = process.wait()
                # Never replay a document/URL that might have opened. On
                # early failure without arguments, clean up before execv.
                if status == 0 or argv or time.monotonic() - start >= 4:
                    return status
    except (OSError, ValueError, KeyError, TypeError, RecursionError, OverflowError, struct.error) as exc:
        if process is not None:
            return process.wait()
        with contextlib.suppress(OSError, ValueError):
            print("声笺未启用，将打开系统原版。", type(exc).__name__, file=sys.stderr)
    return stock(argv)


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
