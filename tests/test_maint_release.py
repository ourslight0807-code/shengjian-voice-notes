"""Round-trip a release on the supported stock build, under a disposable HOME.

This exercises the actual installer and rollback actions without starting the UI.
An unsupported stock build must fail release acceptance, not be force-enabled.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from zipfile import ZipFile

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]
from maintenance import bundle  # noqa: E402
from test_plugin import IsolatedServer, require  # noqa: E402


def unpack(archive, target):
    with ZipFile(archive) as z:
        require(not (target / "声笺").exists() and z.testzip() is None, "Unsafe restore")
        for item in z.infolist():
            name = Path(item.filename)
            require(
                not name.is_absolute() and name.parts[0] == "声笺" and ".." not in name.parts,
                "Unsafe release member",
            )
            dest = target / name
            dest.parent.mkdir(exist_ok=True, parents=True)
            with dest.open("xb") as out:
                out.write(z.read(item))
            dest.chmod((item.external_attr >> 16) & 0o777)


def check(base):
    profile = IsolatedServer(base, False)
    env = profile.env
    require(
        all(
            Path(env[v]).parent == base
            for v in ("HOME", "CODEX_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME")
        ),
        "Not an isolated installation",
    )
    # A fresh application-menu process may not include Codex in PATH.
    env["PATH"] = "/usr/bin:/bin"
    archive = base / "release.zip"
    fingerprint = bundle.build(archive)["fingerprint"]
    target = base / "本机 插件"
    source = target / "声笺"
    shortcut = Path(env["XDG_DATA_HOME"]) / "applications/chatgpt.desktop"
    link = Path(env["HOME"]) / ".agents/skills/maintain-voice-notes"

    def run(*argv, status=0):
        result = subprocess.run(
            argv, env=env, cwd=base, stdin=subprocess.DEVNULL, capture_output=True, timeout=85
        )
        require(result.returncode == status, "Unexpected installer or diagnostic status")
        return result.stdout

    def inspect(*args, status=0):
        return json.loads(run(sys.executable, "-IB", source / "maintain.py", *args, status=status))

    unpack(archive, target)
    before = inspect("doctor", status=1)
    require(
        before["desktop"]["compatibility"] == "verified",
        "Validate stock compatibility first. Keep unknown builds disabled.",
    )
    for _ in range(2):
        run(source / "安装声笺.sh")
        installed = inspect("doctor", "--live")
        require(
            installed["ok"] and installed["project"]["fingerprint"] == fingerprint,
            "Unexpected installed version",
        )
        require(installed["live"]["cleanup"]["trust"] == "untrusted", "Unexpected hook trust")
        require(shortcut.is_file() and link.is_symlink(), "Missing desktop or skill")
    print("PASS repeat full install in private home with no automatic hook trust")

    fresh = base / "new.zip"
    inspect("package", fresh, "--expect", fingerprint)
    require(fresh.read_bytes() == archive.read_bytes(), "Non-reproducible archive")
    source.rename(base / "saved")
    require(link.is_symlink() and not link.exists(), "Lost source fixture did not isolate links")
    require(Path(os.readlink(link)).parents[1] == source, "Lost source location not recoverable")
    unpack(archive, target)
    after = inspect("doctor", "--live")
    require(after["ok"] and after["project"] == installed["project"], "Restored source mismatch")
    require(after["live"]["cleanup"] == installed["live"]["cleanup"], "Changed trust")
    print("PASS exact rebuild and recovery after losing the source without reinstall")

    # Some extraction tools discard the executable bits encoded in the ZIP.
    # Diagnose the missing desktop entry without repairing permissions silently.
    shell = source / "安装声笺.sh"
    shell.chmod(0o644)
    notice = inspect("doctor")
    require(any("执行权限" in s for s in notice["notices"]), "Lost script modes not diagnosed")
    require(shell.stat().st_mode & 0o777 == 0o644, "Doctor changed file modes")
    shell.chmod(0o755)
    print("PASS detect missing launcher permissions without changing them")

    for _ in range(2):
        run(source / "恢复原版启动.sh")
        require(not os.path.lexists(shortcut), "Shortcut was not reverted")
    restored = inspect("doctor", "--live", status=1)
    require(
        restored["desktop"]["menu"] == "missing"
        and restored["plugin"]["ok"]
        and restored["live"]["skills"]["ok"],
        "Independent desktop rollback failed",
    )
    require(inspect("skills", "remove")["removed"] == 2, "Owned skills not removed")
    require(not os.path.lexists(link), "Stale skill link")
    print("PASS repeat desktop rollback independently of plugin and skill removal")


if __name__ == "__main__":
    # Inherit the verifier's private TMPDIR so it can clean up after a timeout.
    with tempfile.TemporaryDirectory(prefix="vn-release-") as root:
        check(Path(root).resolve())
