#!/usr/bin/env python3
"""Register this trusted local folder using the Codex CLI. No network setup or hook approval."""

import argparse
import os
from pathlib import Path
import stat
import subprocess
import sys


def check_platform():
    if sys.platform != "linux" or sys.version_info < (3, 10):
        raise RuntimeError("当前版本需要 Linux 和 Python 3.10 或更新版本。")
    if not callable(getattr(os, "memfd_create", None)):
        raise RuntimeError("需要支持匿名内存文件（memfd_create）的 Linux 和 Python。")


if __name__ == "__main__":
    # Check before loading Linux-only maintenance modules such as fcntl.
    try:
        check_platform()
    except RuntimeError as exc:
        sys.exit(str(exc))
    # -B alone still reads bytecode left by a previous checkout.
    sys.dont_write_bytecode = True
    sys.pycache_prefix = os.devnull

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))
from maintenance import bundle, doctor  # noqa: E402
from maintenance.catalog import _absolute_path, cli_path  # noqa: E402

BUNDLE = BASE / "plugins" / "voice-notes"
MARKET = "voice-local"
PLUGIN = "voice-notes@" + MARKET


def _run(command, *, timeout):
    return subprocess.run(
        command,
        cwd=BASE,
        stdin=subprocess.DEVNULL,
        env={**os.environ, "PATH": _absolute_path() or os.defpath},
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def cli(*args):
    exe = cli_path()
    if not Path(exe).is_file():
        raise RuntimeError("需要本机 Codex CLI。请先安装或更新桌面版。")
    p = _run([exe, "plugin", *args, "--json"], timeout=45)
    if p.returncode:
        raise RuntimeError(p.stderr[:600].strip() or "Codex 插件安装失败。")
    try:
        info = doctor._metadata(p.stdout)
    except ValueError:
        info = None
    if not isinstance(info, dict):
        raise RuntimeError("无法核对 Codex 插件及来源，请检查本机 CLI。")
    return info


def preflight():
    check_platform()
    # Deliberately use a generated silent sample. Never ask for a microphone.
    sys.path.insert(0, str(BUNDLE))
    import speech
    import server
    import storage

    try:
        storage.check_root()
    except (OSError, storage.VoiceError):
        raise RuntimeError(
            "无法使用录音目录 ~/Documents/Codex/语音提示。请检查写入权限，"
            "确保目录和上级路径不含符号链接，录音目录仅本人可访问。"
        ) from None
    data = bytes(32000)
    if speech.segments(data):
        raise RuntimeError("本机人声检测自检失败。")
    try:
        valid = all(
            speech.encode(data, full=mode).startswith(b"\x1aE\xdf\xa3") for mode in (False, True)
        )
    except storage.VoiceError:
        valid = False
    if not valid:
        raise RuntimeError(
            "编码自检失败。请检查 GStreamer（/usr/bin/gst-launch-1.0）、"
            "Opus 编码器及 rawaudioparse、opusenc、webmmux 插件。"
        )
    entries = {
        t["name"]: t.get("_meta", {}).get("openai/ui", {}).get("entrypoints", [])
        for t in server.TOOLS
    }
    if not all(
        [
            {"type": "global"} in entries.get("voice_start", []),
            {"type": "thread"} in entries.get("voice_panel", []),
            'data-place="start"' in server.panel(True),
            'data-place="thread"' in server.panel(),
            "ui/initialize" in server.panel(),
        ]
    ):
        raise RuntimeError("没有完整的录音面板文件。")


def _same_source(path):
    try:
        return (
            isinstance(path, str)
            and Path(path).is_absolute()
            and Path(path).resolve(strict=True) == BASE
        )
    except (OSError, RuntimeError, ValueError):
        return False


def check_marketplace():
    catalogs = cli("marketplace", "list").get("marketplaces")
    if not isinstance(catalogs, list) or any(
        not isinstance(entry, dict) or not isinstance(entry.get("name"), str) for entry in catalogs
    ):
        raise RuntimeError("无法核对 Codex 插件来源列表，未注册。")
    current = [entry for entry in catalogs if entry["name"] == MARKET]
    if not current:
        return
    entry = current[0]
    source = entry.get("marketplaceSource", {})
    if (
        len(current) != 1
        or not _same_source(entry.get("root"))
        or not isinstance(source, dict)
        or source.get("sourceType", "local") != "local"
        or not _same_source(source.get("source", entry["root"]))
    ):
        raise RuntimeError(
            "无法确认同名插件来源属于这份源码，未覆盖。请在 Codex 中核对 voice-local 的位置。"
        )


def _check_cache_path(expected):
    # An invalid profile can redirect writes before the post-install cache check.
    try:
        plugin = doctor._metadata(expected["plugins/voice-notes/plugin.json"])
        version = doctor._version(plugin["version"])
        if not version or plugin["name"] != "voice-notes":
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise RuntimeError("无法核对源码中的插件名称或版本。") from None
    cache = doctor._cache_dir(version)
    if os.environ.get("HOME") == "" or not cache.is_absolute() or ".." in cache.parts:
        raise RuntimeError("请检查 HOME 和 CODEX_HOME，使用不含上级引用的绝对路径。")
    for path in (*reversed(cache.parents), cache):
        try:
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise RuntimeError("插件缓存及上级路径不能使用链接或普通文件。请检查 CODEX_HOME。")
        except FileNotFoundError:
            return


def _recheck_install(expected):
    # The CLI reads the working tree independently. A matching old cache does
    # not prove that the sources still match at the next installation step.
    try:
        unchanged = bundle.sources() == expected
    except (OSError, ValueError):
        unchanged = False
    if not unchanged:
        raise RuntimeError(
            "安装期间源码有变化或已不可用，已停止后续操作。请核对已执行的步骤和源码后重试。"
        )
    _check_cache_path(expected)


def _verify_active(expected, info):
    # A successful add can still leave a different version active. Check the
    # registered source and the exact active cache before changing other entries.
    _recheck_install(expected)
    active = doctor._plugin(cli_path(), expected)
    if active.get("enabled") is False:
        raise RuntimeError("未能确认声笺已启用。请在插件管理里核对设置及已执行的安装步骤。")
    if not active["ok"]:
        raise RuntimeError(
            "无法核对声笺的来源、版本或缓存。已执行的步骤可能保留，请运行 python3 -IB maintain.py doctor。"
        )
    cache = doctor._cache_dir(active["installed"])
    if not isinstance(info.get("installedPath"), str) or Path(info["installedPath"]) != cache:
        raise RuntimeError("安装路径与当前启用的插件缓存不一致，请核对 Codex 插件设置。")
    _recheck_install(expected)


def install(desktop=False, skills=False):
    expected = bundle.sources()
    # The CLI uses the manifest to choose what to install. A matching
    # marketplace name alone does not bind that choice to the checked bundle.
    try:
        manifest = doctor._metadata(expected[".agents/plugins/marketplace.json"])
        entries = manifest["plugins"]
        if manifest["name"] != MARKET or not isinstance(entries, list):
            raise ValueError
        (plugin,) = [row for row in entries if row["name"] == "voice-notes"]
        source = plugin["source"]
        if source["source"] != "local" or source["path"] not in (
            "./plugins/voice-notes", "plugins/voice-notes",
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        raise RuntimeError("无法核对本地插件来源名称或路径，未注册。") from None
    _check_cache_path(expected)
    preflight()
    check_marketplace()
    _recheck_install(expected)
    catalog = cli("marketplace", "add", str(BASE))
    if catalog.get("marketplaceName") != MARKET:
        raise RuntimeError("来源的名字和预期不符。")
    _recheck_install(expected)
    info = cli("add", PLUGIN)
    if info.get("pluginId") != PLUGIN:
        raise RuntimeError("插件标识异常。")
    _verify_active(expected, info)
    if skills:
        from maintenance import links

        try:
            links.update(True)
        except (OSError, RuntimeError, ValueError) as exc:
            raise RuntimeError(
                "录音插件已安装。个人技能配置未完成，未继续配置桌面。"
                "请检查目录权限和同名入口。若 ~/.agents/skills/ 下有 .voice-links-* 暂存目录，"
                "请先保留并核对内容。详情见 README.md 的跨窗口维护一节。"
            ) from exc
        _verify_active(expected, info)
    if desktop:
        from desktop import launch, menu as desktop_menu
        from maintenance import desktop_check

        cache_state = desktop_check._cache(launch, desktop_menu)
        if cache_state == "noexec":
            raise RuntimeError(
                "录音插件已安装。临时界面缓存目录不允许执行程序，未更改个人图标。"
                "请核对 XDG_CACHE_HOME，仍可从侧栏或「打开声笺.sh」使用录音面板。"
            )
        if cache_state in ("unsafe", "unavailable"):
            raise RuntimeError(
                "录音插件已安装。临时界面缓存目录或锁文件不可用，未更改个人图标。"
                "请核对 XDG_CACHE_HOME 的路径和权限，仍可从侧栏或「打开声笺.sh」使用录音面板。"
            )
        menu = _run(
            [sys.executable, "-I", "-B", str(BASE / "desktop/menu.py"), "install"],
            timeout=40,
        )
        if menu.returncode:
            cause = menu.stderr.strip()[:480] or "无法创建个人启动图标。"
            raise RuntimeError(
                f"录音插件已安装。输入框按钮配置未完成。{cause}\n"
                "仍可从侧栏或「打开声笺.sh」使用录音面板。"
            )
        _verify_active(expected, info)
    # Other windows can change a profile during a CLI call. Re-read the
    # requested entries without repairing or overwriting independent edits.
    if skills and not links.status().get("ok"):
        raise RuntimeError("个人技能入口已变更。请保留当前设置，核对已执行的安装步骤。")
    if desktop and desktop_check._shortcut(launch, desktop_menu) != "current":
        raise RuntimeError(
            "无法确认个人图标和启动脚本仍与源码一致。请保留当前设置，运行 python3 -IB maintain.py doctor。"
        )
    if desktop:
        # Menu setup can overlap a cache or mount change in another window.
        # Report the observed state without undoing the completed menu work.
        cache_state = desktop_check._cache(launch, desktop_menu)
        if cache_state not in ("ready", "insufficient_space"):
            raise RuntimeError(
                "插件和个人图标已安装，但临时界面缓存已不可用。请核对 XDG_CACHE_HOME 的路径、"
                "权限和执行限制，运行 python3 -IB maintain.py doctor。仍可使用侧栏录音面板。"
            )
    print("声笺已安装并启用，插件文件已核对。", flush=True)
    if skills:
        print("个人技能「维护声笺」和「声笺试录」已接入这份源码。")
    if desktop:
        print(menu.stdout.strip())
        if cache_state == "insufficient_space":
            # An active or abandoned copy may release space at the next start.
            print("临时界面需要超过 920 MiB 可用空间。退出后若空间仍不足，将打开系统原版。")
        print("在「本机」新对话或已有对话中，点绿色麦克风录音，再点停止。附件出现后按回车。")
    else:
        if not skills:
            print("本次仅安装录音插件。")
        print("运行「安装声笺.sh」可同时启用适配版本的输入框按钮。")
        print("设置和本机录音可从「打开声笺.sh」进入。")
    print("麦克风仅在点按后启用。自动清理需要你在 Codex 中单独审阅并信任 SessionEnd。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="安装本机声笺插件")
    parser.add_argument(
        "--desktop", action="store_true", help="同时配置本机个人应用图标和输入框麦克风"
    )
    parser.add_argument("--skills", action="store_true", help="接入本机 Codex 的维护和试录技能")
    args = parser.parse_args()
    try:
        install(args.desktop, args.skills)
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
