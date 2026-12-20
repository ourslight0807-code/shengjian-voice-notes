#!/usr/bin/env python3
"""Optional, user-invoked local SenseVoice installation. No pip or root."""

import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile

HERE = Path(__file__).resolve().parent
LOCK = json.loads((HERE / "versions.json").read_text(encoding="utf-8"))
MODULE = "sensevoice-v1"
TAG = "cp%d%d" % sys.version_info[:2]
MISSING = "尚未安装可选转写模型。"
CHANGED = "组件内容或权限已变化。为保护文件，已停止操作。"
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def present(path):
    """Treat a missing entry as absent, but propagate inaccessible or broken paths."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _check_root(root, fd):
    info = os.fstat(fd)
    if not os.path.samestat(info, root.lstat()) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError(CHANGED)


@contextlib.contextmanager
def locked(root, exclusive=False, *, with_fd=False):
    root = Path(root).absolute()
    if root != root.resolve():
        raise ValueError("数据目录不能包含符号链接。")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("请用本人拥有且只有本人可写的数据目录。")
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("本机转写组件正在使用，请稍后重试。") from None
        _check_root(root, fd)
        yield (root / MODULE, fd) if with_fd else root / MODULE
        _check_root(root, fd)
    finally:
        os.close(fd)


def supported():
    return (
        sys.platform == "linux"
        and platform.machine() == "x86_64"
        and sys.implementation.name == "cpython"
        and TAG in LOCK["digests"]
        and "t" not in sys.abiflags
        and "d" not in sys.abiflags
    )


def _sha(file):
    h = hashlib.sha256()
    remaining = os.fstat(file.fileno()).st_size
    if remaining > 300_000_000:
        raise ValueError(CHANGED)
    while remaining:
        block = file.read(min(remaining, 1024 * 1024))
        if not block:
            raise ValueError(CHANGED)
        remaining -= len(block)
        h.update(block)
    if file.read(1):
        raise ValueError(CHANGED)
    return h.hexdigest()


def verify(base, current=True, delete=False, *, root_fd=None, snapshot=None):
    """Hash all runtime code, model bytes and paths, including native libraries."""
    if not present(base):
        raise ValueError(MISSING)
    records, directories, files, observed = {}, [], [], {}
    total = 0

    def collect(parent, leaf, relative):
        nonlocal total
        st = os.stat(leaf, dir_fd=parent, follow_symlinks=False)
        if st.st_uid != os.getuid() or st.st_mode & 0o022:
            raise ValueError(CHANGED)
        observed[relative] = st
        if stat.S_ISDIR(st.st_mode):
            if len(directories) >= 10 or relative.count("/") > 3:
                raise ValueError(CHANGED)
            fd = os.open(leaf, READ | os.O_DIRECTORY, dir_fd=parent)
            stack.callback(os.close, fd)
            if not os.path.samestat(st, os.fstat(fd)):
                raise ValueError(CHANGED)
            directories.append((parent, leaf, st))
            before = len(records)
            with os.scandir(fd) as entries:
                for entry in entries:
                    collect(fd, entry.name, (relative + "/" if relative else "") + entry.name)
            if before == len(records):
                raise ValueError(CHANGED)
        elif stat.S_ISREG(st.st_mode) and st.st_nlink == 1:
            total += st.st_size
            if total > 300_000_000 or len(records) > 24:
                raise ValueError(CHANGED)
            with os.fdopen(os.open(leaf, READ, dir_fd=parent), "rb") as f:
                opened = os.fstat(f.fileno())
                if not os.path.samestat(st, opened) or opened.st_ctime_ns != st.st_ctime_ns:
                    raise ValueError(CHANGED)
                records[relative] = _sha(f)
                files.append((parent, leaf, st))
        else:
            raise ValueError(CHANGED)

    def check_tree():
        # An open descriptor still works if its directory has been moved elsewhere.
        _check_root(base.parent, parent)
        for fd, name, st in directories:
            now = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not os.path.samestat(st, now) or now.st_mode != st.st_mode or now.st_uid != st.st_uid:
                raise ValueError(CHANGED)

    with contextlib.ExitStack() as stack:
        parent = os.dup(root_fd) if root_fd is not None else os.open(base.parent, READ | os.O_DIRECTORY)
        stack.callback(os.close, parent)
        _check_root(base.parent, parent)
        collect(parent, base.name, "")
        data = json.dumps(records, sort_keys=True, separators=(",", ":")).encode()
        digest = hashlib.sha256(data).hexdigest()
        tag = next((k for k, v in LOCK["digests"].items() if v == digest), None)
        if not tag:
            raise ValueError(CHANGED)
        if current and (tag != TAG or not supported()):
            raise ValueError("系统 Python 版本已变化，请卸载并重装转写组件。")
        _check_root(base.parent, parent)
        for fd, name, st in directories + files:
            now = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not os.path.samestat(st, now) or now.st_ctime_ns != st.st_ctime_ns:
                raise ValueError(CHANGED)
        if delete:
            # A read-only ancestor would otherwise strand a partially removed install.
            for fd in {fd for fd, _, _ in directories + files}:
                if not os.access(".", os.W_OK | os.X_OK, dir_fd=fd):
                    raise ValueError(CHANGED)
            for fd, name, st in files:
                check_tree()
                now = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not os.path.samestat(st, now) or now.st_ctime_ns != st.st_ctime_ns:
                    raise ValueError(CHANGED)
                os.unlink(name, dir_fd=fd)
            while directories:
                check_tree()
                fd, name, _ = directories.pop()
                os.rmdir(name, dir_fd=fd)
        elif snapshot is not None:
            snapshot.update(observed)
    return tag, total


class SecureRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise ValueError("下载链接不是 HTTPS，已停止安装。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def retrieve(key, dest, archives):
    url, digest, size = LOCK["sources"][key]
    if archives:
        path = archives / url.rsplit("/", 1)[-1]
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("安装归档必须是普通文件。")
        source = os.fdopen(os.open(path, READ), "rb")
    else:
        source = urllib.request.build_opener(SecureRedirect).open(url, timeout=45)
    h = hashlib.sha256()
    count = 0
    with source, dest.open("xb") as out:
        if archives and not os.path.samestat(st, os.fstat(source.fileno())):
            raise ValueError(CHANGED)
        for data in iter(lambda: source.read(1024 * 1024), b""):
            count += len(data)
            if count > size:
                raise ValueError("安装文件过大。")
            h.update(data)
            out.write(data)
    if count != size or h.hexdigest() != digest:
        raise ValueError("安装文件未通过 SHA-256 校验，未启用。")


def extract(package, target, key):
    def save(name, reader):
        if name.startswith("/") or ".." in Path(name).parts:
            raise ValueError("安装文件路径无效。")
        out = target / name
        out.parent.mkdir(parents=True, exist_ok=True)
        with reader, out.open("xb") as f:
            shutil.copyfileobj(reader, f, 1024 * 1024)

    if key == "model":
        with tarfile.open(package, "r|bz2") as archive:
            for entry in archive:
                name = Path(entry.name).name
                if entry.isfile() and name in ("model.int8.onnx", "tokens.txt"):
                    save("models/" + name, archive.extractfile(entry))
    else:
        with zipfile.ZipFile(package) as archive:
            for name in archive.namelist():
                if (
                    name.startswith("sherpa_onnx/")
                    and name.endswith(".py")
                    or name.startswith("sherpa_onnx/lib/_sherpa_onnx.")
                    and name.endswith(".so")
                    or name == "sherpa_onnx/lib/libonnxruntime.so"
                    or name.startswith("sherpa_onnx.libs/libasound")
                    or name.endswith("dist-info/licenses/LICENSE")
                ):
                    save(name, archive.open(name))


def check_decoder():
    """Round-trip 250 ms of synthetic PCM through both supported Opus containers."""
    try:
        if __package__:
            from . import asr
        else:
            sys.path.insert(0, str(HERE))
            try:
                import asr
            finally:
                sys.path.pop(0)
        raw = (b"\x00\x10" * 20 + b"\x00\xf0" * 20) * 100
        for mux in ("webmmux", "oggmux"):
            cmd = [
                "/usr/bin/gst-launch-1.0", "-q", "fdsrc", "fd=0", "!",
                "rawaudioparse", "pcm-format=s16le", "sample-rate=16000", "num-channels=1", "!",
                "opusenc", "!", mux, "!", "fdsink", "fd=1",
            ]
            encoded = subprocess.run(
                cmd, input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=10, check=True, env=asr.decoder_env(),
            )
            pcm = asr.decode(encoded.stdout)
            if not (3840 <= len(pcm) <= 4160 and min(pcm) < -0.01 and max(pcm) > 0.01):
                raise ValueError
    except (OSError, ImportError, EOFError, ValueError, subprocess.SubprocessError):
        raise ValueError("GStreamer 自检失败，请检查 WebM、Ogg、Opus、音频转换和重采样组件。") from None


def install(base, archives, *, root_fd=None):
    if not supported():
        raise ValueError("转写组件适用于 Linux x86_64 和标准 CPython 3.10–3.15。")
    check_decoder()
    if shutil.disk_usage(base.parent).free < 500_000_000:
        raise ValueError("安装临时需要约 500 MB 可用空间。")
    # Keep staging and cleanup anchored to the locked directory throughout the download.
    root = Path(f"/proc/self/fd/{root_fd}") if root_fd is not None else base.parent
    with tempfile.TemporaryDirectory(dir=root, prefix=".asr-install-") as tmp:
        target = Path(tmp) / MODULE
        target.mkdir(mode=0o700)
        shutil.copyfile(HERE / "NOTICE.txt", target / "NOTICE.txt")
        for key in (TAG, "core", "model"):
            package = Path(tmp) / "package"
            print("正在校验并安装", key, file=sys.stderr, flush=True)
            retrieve(key, package, archives)
            extract(package, target, key)
            package.unlink()
        result = verify(target)
        if root_fd is not None:
            _check_root(base.parent, root_fd)
        if present(root / base.name):
            raise ValueError(CHANGED)
        target.rename(root / base.name)
        return result


def run(args):
    root = args.root.absolute()
    if args.command == "install":
        if root != root.resolve():
            raise ValueError("数据目录不能包含符号链接。")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    elif not present(root):
        return {"ok": True, "installed": False}
    with locked(root, exclusive=args.command != "status", with_fd=True) as (base, fd):
        if not present(base):
            if args.command != "install":
                return {"ok": True, "installed": False}
            tag, size = install(base, args.archive_dir, root_fd=fd)
        elif args.command == "uninstall":
            verify(base, current=False, delete=True, root_fd=fd)
            return {"ok": True, "installed": False}
        else:
            if args.command == "install":
                check_decoder()
            tag, size = verify(base, root_fd=fd)
    return {"ok": True, "installed": True, "path": str(base), "bytes": size, "python": tag}


if __name__ == "__main__":
    os.umask(0o077)
    # Leave no download or partial model when a user cancels the installer.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    parser = argparse.ArgumentParser(description="可选的本机语音转写组件")
    parser.add_argument("command", choices=["install", "status", "uninstall"])
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--archive-dir", type=Path, help="仅从此目录读取已下载的安装文件")
    try:
        result = run(parser.parse_args())
    except ValueError as exc:
        result = {"ok": False, "error": str(exc)}
    except (OSError, http.client.HTTPException, tarfile.TarError, zipfile.BadZipFile) as exc:
        result = {"ok": False, "error": "请检查网络、磁盘和数据目录权限（%s）。" % type(exc).__name__}
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["ok"] else 1)
