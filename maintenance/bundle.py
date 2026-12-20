"""Build a reproducible release from a reviewed list, never from the working tree glob."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import stat
import zipfile


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "maintenance/FILES"
PINNED = {
    "tests/sample.webm": "1e93dab890659bb6d5ec9b11d62ca6fc93f0f88e66a74bb714f2a11f5eb5d8ff",
    "tests/another.webm": "e03498ad322d802127e13fac1cc35d8689ab23fddc2c927c21cc2926808926f1",
    "plugins/voice-notes/silero_vad_16k_sequence.onnx": "b8918bcf4e9e13870dd43a6eda22ab4faaa0afcb22b9c7cd6bc85900d30cffca",
}
PNG = {"输入框实测.png", "plugins/voice-notes/assets/icon.png"}
NAMED = {
    MANIFEST,
    "LICENSE",
    ".gitignore",
    ".gitattributes",
    "tests/test_local_voice.cjs",
    ".agents/plugins/marketplace.json",
    "plugins/voice-notes/LICENSE",
    "plugins/voice-notes/plugin.json",
    "plugins/voice-notes/mcp.json",
    "plugins/voice-notes/hooks/hooks.json",
    "plugins/voice-notes/aux/versions.json",
    "plugins/voice-notes/NOTICE.vad.txt",
    "plugins/voice-notes/LICENSE.silero.txt",
    "plugins/voice-notes/speaker/NOTICE.txt",
    "plugins/voice-notes/aux/NOTICE.txt",
}
SOURCE = {".py", ".sh", ".js", ".cjs", ".css", ".html", ".md"}
PRIVATE = re.compile(
    r"(?:^|[. /_-])(?:secrets?|private|credentials?|auth|tokens?|passwords?|"
    r"transcripts?|recordings?|local|cache|sessions?|api[_-]?key)(?:$|[. /_-])",
    re.I,
)
KEY = re.compile(rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----|\bsk-[a-zA-Z0-9_-]{25,}")


def _allowed(name):
    if name in NAMED or name in PINNED or name in PNG:
        return True
    p = PurePosixPath(name)
    if (
        not name
        or p.is_absolute()
        or str(p) != name
        or not name.isprintable()
        or "\\" in name
        or ":" in name
        or PRIVATE.search(name)
        or any(s.startswith(".") or s.endswith(".") or s != s.strip() for s in p.parts)
    ):
        return False
    return p.suffix in SOURCE or name.endswith("/agents/openai.yaml")


def _signature(st):
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > 8 << 20:
        raise ValueError("发布目录存在链接、特殊文件或过大的文件。")
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _raise(exc):
    raise exc


def _inventory():
    files = {}
    for folder, dirs, items, fd in os.fwalk(ROOT, onerror=_raise):
        rel = Path(folder).relative_to(ROOT)
        for item in dirs[:] + items:
            st = os.stat(item, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                raise ValueError("发布目录包含符号链接。")
            if item in dirs:
                if (item == ".git" and not rel.parts) or item == "__pycache__":
                    dirs.remove(item)
                continue
            if (item == ".git" and not rel.parts) or item.endswith(".pyc"):
                continue
            files[(rel / item).as_posix()] = _signature(st)
    if len(files) > 1024 or sum(s[2] for s in files.values()) > 32 << 20:
        raise ValueError("发布目录超出大小限制。")
    return files


def _read(name, signatures):
    fd = os.open(ROOT / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if _signature(os.fstat(fd)) != signatures[name]:
            raise ValueError("构建过程中源文件已变化。")
        data = stream.read(signatures[name][2] + 1)
    if len(data) != signatures[name][2]:
        raise ValueError("构建过程中源文件长度变化。")
    if name in PINNED:
        if hashlib.sha256(data).hexdigest() != PINNED[name]:
            raise ValueError("合成样本或模型与审核过的版本不一致。")
    elif name in PNG:
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("图标或截图格式错误。")
    elif b"\0" in data or KEY.search(data):
        raise ValueError("源文件含二进制内容或疑似密钥。")
    else:
        data.decode("utf-8")
    return data


def _publish(destination, data):
    """Publish only complete bytes. A concurrent file or symlink wins untouched."""
    parent = destination.parent.resolve(strict=True)
    if parent != Path(os.path.abspath(destination.parent)) or parent.is_relative_to(ROOT):
        raise ValueError("请选择项目外的真实目录。")
    directory = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    tmp = ".voice-release-" + secrets.token_hex(12)
    try:
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.link(tmp, destination.name, src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            os.unlink(tmp, dir_fd=directory)
    finally:
        os.close(directory)


def sources() -> dict[str, bytes]:
    """One validated snapshot for both isolated test copies and ZIP releases."""
    files = _inventory()
    if MANIFEST not in files:
        raise ValueError("缺少 maintenance/FILES。")
    raw = _read(MANIFEST, files)
    names = raw.decode("utf-8").splitlines()
    if (
        len({name.casefold() for name in names}) != len(names)
        or not all(map(_allowed, names))
        or set(names) != set(files)
    ):
        raise ValueError("请核对 maintenance/FILES 的路径、遗漏、重复及非发布文件。")
    contents = {name: raw if name == MANIFEST else _read(name, files) for name in sorted(names)}
    # CLI installs can copy just the plugin subtree. Keep the license with it.
    if "plugins/voice-notes/plugin.json" in contents and (
        not contents.get("LICENSE", b"").strip()
        or contents.get("plugins/voice-notes/LICENSE") != contents["LICENSE"]
    ):
        raise ValueError("插件副本应保留与项目相同的 LICENSE 许可文本。")
    # A separately built or reduced archive must also retain the notices
    # for every bundled model and optional component installer it contains.
    for asset, required in (
        ("silero_vad_16k_sequence.onnx", ("LICENSE.silero.txt", "NOTICE.vad.txt")),
        ("speaker/install_speaker.py", ("speaker/NOTICE.txt",)),
        ("aux/install_asr.py", ("aux/NOTICE.txt",)),
    ):
        if "plugins/voice-notes/" + asset in contents:
            for document in required:
                if not contents.get("plugins/voice-notes/" + document, b"").strip():
                    raise ValueError(f"请为 {asset} 保留随附的 {document}。")
    if _inventory() != files:
        raise ValueError("构建期间项目有变化，请重新检查。")
    return contents


def fingerprint(files):
    h = hashlib.sha256()
    for key, data in sorted(files.items()):
        h.update(key.encode() + b"\0" + hashlib.sha256(data).digest())
    return h.hexdigest()[:20]


def build(destination: Path, *, expect=None) -> dict:
    destination = Path(destination)
    if (
        destination.suffix != ".zip"
        or destination.name.startswith(".")
        or not destination.name.isprintable()
        or "\\" in destination.name
    ):
        raise ValueError("请指定新的 .zip 文件名。")
    files = sources()
    stamp = fingerprint(files)
    if expect is not None and expect != stamp:
        raise ValueError("项目内容与已验证的指纹不同。请核对其他窗口的改动，重新验证后再打包。")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, payload in files.items():
            item = zipfile.ZipInfo("声笺/" + name, date_time=(1980, 1, 1, 0, 0, 0))
            item.create_system = 3
            executable = name.endswith(".sh") or name in {"desktop/launch.py", "maintain.py"}
            item.external_attr = (stat.S_IFREG | (0o755 if executable else 0o644)) << 16
            archive.writestr(item, payload, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    data = buffer.getvalue()
    _publish(destination, data)
    return {
        "ok": True,
        "fingerprint": stamp,
        "sha256": hashlib.sha256(data).hexdigest(),
        "files": len(files),
        "bytes": len(data),
    }
