#!/usr/bin/env python3
"""Explicit opt-in installer. Only this script's install subcommand uses a network."""

from __future__ import annotations
import argparse
import contextlib
import fcntl
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import stat
import struct
import sys
import tempfile
import urllib.request
import zipfile

NAME = "campplus-v1"
PROFILE = "voiceprint-v1.bin"
MODEL = "campplus-zh-en.onnx"
LIB = "libsherpa-onnx-c-api.so"
ORT = "libonnxruntime.so"
FILES = {
    MODEL: (28281165, "53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b"),
    LIB: (8144512, "b39629eda4ebcac8d952a928a2ef36d0b23d519a1b31cbdba1f87776602bfba7"),
    ORT: (27026609, "4b3607aebd1784b26b6f9b20e4bd974c7ab8287043e4d095cb7d2cb40b5e566e"),
}
REMOTE_MODEL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"
    "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"
)
WHEEL = (
    "https://files.pythonhosted.org/packages/eb/49/72fc824414b42d3f0729f9b6ed7f43c1c506b085b0f927f6217ebcbe6c02/"
    "sherpa_onnx_core-2.0.4-py3-none-manylinux2014_x86_64.whl"
)
REMOTE_WHEEL = (11797675, "085a997fd0d12f1b0dcc98c72dfeed8127be31d88399fb28122c524cb4585698")
CHANGED = "声纹目录、文件或权限有变化。为保护文件，已停止操作。"
MISSING = "请先安装本机声纹组件。"
INVALID = "声纹数据异常。请检查本机声纹文件。"
TOTAL = sum(size for size, _ in FILES.values())
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
PREFIX = b"VOICENOTES:CAMPP-V1\0"
DIMS = 192
LEGACY = re.compile(r"\.stamp-[a-z0-9_]{8}")


def private(st, is_dir=False):
    if st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise ValueError(CHANGED)
    if is_dir:
        if not stat.S_ISDIR(st.st_mode) or not st.st_mode & stat.S_IXUSR:
            raise ValueError(CHANGED)
    elif not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError(CHANGED)


def optional_stat(path):
    # Permission and I/O errors must never turn an enrolled profile into "off".
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def unchanged(before, after):
    if (
        not os.path.samestat(before, after)
        or before.st_ctime_ns != after.st_ctime_ns
        or before.st_mtime_ns != after.st_mtime_ns
        or before.st_size != after.st_size
        or before.st_mode != after.st_mode
        or before.st_nlink != after.st_nlink
        or before.st_uid != after.st_uid
    ):
        raise ValueError(CHANGED)


@contextlib.contextmanager
def locked(root, *, write=False, create=False):
    root = Path(root).absolute()
    if root != root.resolve():
        raise ValueError("声纹目录不能包含符号链接。")
    if create:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        if create:
            raise
        yield None
        return
    try:
        locked_dir = os.fstat(fd)
        private(locked_dir, True)
        if write and not locked_dir.st_mode & stat.S_IWUSR:
            # Unlinking component files might otherwise succeed before rmdir fails.
            raise ValueError(CHANGED)
        try:
            fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("声纹组件正在使用，请稍后重试。") from None
        # Keep all descendants anchored at the directory we actually locked.
        view = Path(f"/proc/self/fd/{fd}")
        unchanged(locked_dir, root.lstat())
        unchanged(locked_dir, view.stat())
        yield view
        if not os.path.samestat(locked_dir, root.lstat()):
            raise ValueError(CHANGED)
    finally:
        os.close(fd)


def read_vector(path, st):
    """Return a validated vector payload or None for unrecognized content."""
    private(st)
    if st.st_size != len(PREFIX) + DIMS * 4 + 32:
        return None
    with os.fdopen(os.open(path, READ), "rb") as f:
        unchanged(st, os.fstat(f.fileno()))
        data = f.read(st.st_size)
    if len(data) != st.st_size or not data.startswith(PREFIX):
        return None
    if hashlib.sha256(data[:-32]).digest() != data[-32:]:
        return None
    unchanged(st, path.lstat())
    payload = data[len(PREFIX) : -32]
    # CAM++ enrollment normalizes every vector before packing as float32.
    energy = sum(v * v for v in struct.unpack(f"<{DIMS}f", payload))
    return payload if 0.99999 <= energy <= 1.00001 else None


def profile(root):
    """Return the validated payload and its identity together, never print the vector."""
    st = optional_stat(root / PROFILE) if root is not None else None
    if st is None:
        return None, None
    payload = read_vector(root / PROFILE, st)
    if payload is None:
        raise ValueError(INVALID)
    return payload, st


def legacy_stamps(root):
    """Only called on explicit deletion. Leave unrecognized files untouched."""
    for path in root.iterdir():
        if not LEGACY.fullmatch(path.name):
            continue
        st = path.lstat()
        if (
            st.st_mode == (stat.S_IFREG | 0o600)
            and st.st_uid == os.getuid()
            and st.st_nlink == 1
            and read_vector(path, st) is not None
        ):
            yield path, st


def verify(base, *, remove=False, before_remove=None):
    folder = optional_stat(base)
    if folder is None:
        raise ValueError(MISSING)
    private(folder, True)
    fd = os.open(base, READ | os.O_DIRECTORY)
    try:
        unchanged(folder, os.fstat(fd))
        if set(os.listdir(fd)) != set(FILES):
            raise ValueError(CHANGED)
        checked = {}
        for name, (size, digest) in FILES.items():
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            private(st)
            with os.fdopen(os.open(name, READ, dir_fd=fd), "rb") as f:
                unchanged(st, os.fstat(f.fileno()))
                if st.st_size != size or hashlib.sha256(f.read(size)).hexdigest() != digest:
                    raise ValueError(CHANGED)
            checked[name] = st
        unchanged(folder, base.lstat())
        for name, st in checked.items():
            unchanged(st, os.stat(name, dir_fd=fd, follow_symlinks=False))
        if remove:
            if before_remove:
                before_remove()
            for name, st in checked.items():
                unchanged(st, os.stat(name, dir_fd=fd, follow_symlinks=False))
                os.unlink(name, dir_fd=fd)
            if not os.path.samestat(folder, base.lstat()):
                raise ValueError(CHANGED)
            base.rmdir()
    finally:
        os.close(fd)


class HttpsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.lower().startswith("https://"):
            raise ValueError("下载必须使用 HTTPS。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def transfer(stream, target, spec):
    size, digest = spec
    checksum = hashlib.sha256()
    count = 0
    with stream, target.open("xb") as f:
        target.chmod(0o600)
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            count += len(chunk)
            if count > size:
                raise ValueError("组件体积超出预期。")
            checksum.update(chunk)
            f.write(chunk)
    if count != size or checksum.hexdigest() != digest:
        raise ValueError("声纹组件未通过 SHA-256 校验，未安装。")


def fetch(url, target, spec, sources):
    if sources:
        stream = (sources / url.rsplit("/", 1)[-1]).open("rb")
    else:
        stream = urllib.request.build_opener(HttpsOnly).open(url, timeout=45)
    transfer(stream, target, spec)


def install(base, archives):
    if not (sys.platform == "linux" and platform.machine() == "x86_64"):
        raise ValueError("声纹组件目前支持 Linux x86_64。")
    if shutil.disk_usage(base.parent).free < 100_000_000:
        raise ValueError("安装时需要约 100 MB 可用空间。")
    location = base.parent.resolve(strict=True)
    with tempfile.TemporaryDirectory(dir=base.parent, prefix=".speaker-install-") as t:
        target = Path(t) / NAME
        target.mkdir(mode=0o700)
        wheel = Path(t) / "core.whl"
        fetch(WHEEL, wheel, REMOTE_WHEEL, archives)
        with zipfile.ZipFile(wheel) as archive:
            for name in (LIB, ORT):
                transfer(archive.open("sherpa_onnx/lib/" + name), target / name, FILES[name])
        wheel.unlink()
        fetch(REMOTE_MODEL, target / MODEL, FILES[MODEL], archives)
        verify(target)
        unchanged(base.parent.stat(), location.lstat())
        if optional_stat(base) is not None:
            raise ValueError(CHANGED)
        target.rename(base)


def revision_of(st):
    # Existing drafts store the hash of this exact token. App enrollments
    # always publish a new inode. An external in-place edit restoring mtime
    # cannot be distinguished between calls, so also compare ctime within one.
    return f"{st.st_ino:x}-{st.st_mtime_ns:x}" if st is not None else None


def revision(root):
    return revision_of((root / PROFILE).lstat())


def check_revision(root, expected, *, uninstall=False):
    """Compare the confirmed profile under the enrollment/deletion lock."""
    try:
        current = revision(root) if root is not None else None
    except FileNotFoundError:
        current = None
    # Only a direct legacy CLI invocation may omit the confirmation.
    if expected is not None and expected != current:
        if not (uninstall and expected == "none" and current is None):
            raise ValueError("声纹已变化，未执行操作。请重新打开声纹设置。")
    return current


def purge(root, expected, *, uninstall=False):
    """Validate all owned files before removing any under the caller's exclusive lock."""
    current = check_revision(root, expected, uninstall=uninstall)
    if root is None:
        return
    location, directory = root.resolve(strict=True), root.stat()
    _, original = profile(root)
    if revision_of(original) != current:
        raise ValueError(CHANGED)
    leftovers = list(legacy_stamps(root))
    path = root / PROFILE

    def confirm():
        unchanged(directory, location.lstat())
        if original is not None:
            unchanged(original, path.lstat())
        elif optional_stat(path) is not None:
            raise ValueError(CHANGED)
        for stamp, st in leftovers:
            unchanged(st, stamp.lstat())

    if uninstall and optional_stat(root / NAME) is not None:
        verify(root / NAME, remove=True, before_remove=confirm)
    else:
        confirm()
    for stamp, st in leftovers:
        unchanged(st, stamp.lstat())
        stamp.unlink()
    if original is not None:
        unchanged(original, path.lstat())
        path.unlink()
    if optional_stat(path) is not None or any(legacy_stamps(root)):
        raise ValueError(CHANGED)


def status(root, verify_files=True):
    installed = root is not None and optional_stat(root / NAME) is not None
    if installed and verify_files:
        verify(root / NAME)
    _, st = profile(root)
    return {
        "ok": True,
        "installed": installed,
        "enrolled": st is not None,
        "revision": revision_of(st) or "",
        "bytes": TOTAL if installed else 0,
    }


def main():
    ap = argparse.ArgumentParser(description="可选声纹组件。安装时仅下载模型和运行库。")
    ap.add_argument("command", choices=["install", "status", "uninstall"])
    ap.add_argument("--root", type=Path, required=True)
    ap.add_argument("--archive-dir", type=Path)
    ap.add_argument("--revision", help="卸载时核对确认的声纹版本，无声纹时传 none。")
    args = ap.parse_args()
    if args.revision is not None and args.command != "uninstall":
        raise ValueError("仅卸载时可指定声纹版本。")
    with locked(args.root, write=args.command != "status", create=args.command == "install") as root:
        if args.command == "uninstall":
            purge(root, args.revision, uninstall=True)
        elif args.command == "install" and root is not None and optional_stat(root / NAME) is None:
            # Do not start a transfer that would only discover an invalid
            # pre-existing profile after committing the component.
            profile(root)
            install(root / NAME, args.archive_dir)
        return status(root)


if __name__ == "__main__":
    os.umask(0o077)

    def interrupted(*unused):
        raise ValueError("安装已取消，请重试。")

    if sys.argv[1:2] == ["install"]:
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGALRM):
            signal.signal(sig, interrupted)
        signal.alarm(160)
    try:
        result = main()
    except ValueError as e:
        result = {"ok": False, "error": str(e)}
    except (OSError, http.client.HTTPException, zipfile.BadZipFile, KeyError, RuntimeError) as e:
        result = {"ok": False, "error": "请检查网络、存储空间和声纹目录权限（%s）。" % type(e).__name__}
    print(json.dumps(result, ensure_ascii=False))
    raise SystemExit(0 if result["ok"] else 1)
