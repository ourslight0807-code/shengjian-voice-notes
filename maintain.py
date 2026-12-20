#!/usr/bin/python3 -IB
"""Codex entry point for 声笺 maintenance. Only explicit subcommands mutate state."""

from __future__ import annotations

import argparse
import io
import json
from pathlib import Path
import re
import resource
import signal
import termios
import sys

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))


class PrivateParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        # In particular, only the explicit --live option may start services.
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message):
        # argparse includes rejected values, which may be clip IDs or trial text.
        report = {
            "ok": False,
            "error": "命令或参数无效。",
            "hint": "用 --help 查看用法。sample 的附件编号和 compare 的文本只通过标准输入提交。",
        }
        print(json.dumps(report, ensure_ascii=False, indent=2))
        self.exit(2)


def arguments():
    from maintenance.verify import SUITES

    parser = PrivateParser(description="声笺 · 本机 Codex 维护。每条命令输出一份 JSON。")
    p = parser.add_subparsers(dest="cmd", required=True)
    doctor = p.add_parser("doctor", help="核对版本、源码、缓存、启动器和个人技能")
    doctor.add_argument(
        "--live",
        action="store_true",
        help="从当前受信目录启动临时 app-server，仅查询技能、工具、钩子与模型目录",
    )
    skill = p.add_parser("skills", help="只管理本项目的两个 Codex 用户技能链接")
    skill.add_argument("action", choices=("status", "install", "remove"))
    verify = p.add_parser("verify", help="在临时副本上运行隔离合成测试")
    verify.add_argument("suite", choices=SUITES)
    verify.add_argument("--progress", action="store_true", help="在标准错误输出当前测试组名")
    sample = p.add_parser("sample", help="标准输入仅接收一条当前测试附件编号，输出汇总指标")
    sample.add_argument("--synthetic", action="store_true", help="只检测包内合成样本")
    p.add_parser("compare", help="从标准输入接收 reference 和 hypothesis，输出文本差异计数")
    package = p.add_parser("package", help="按审核清单生成不含个人数据或 Git 历史的新 ZIP")
    package.add_argument("output", type=Path)
    package.add_argument("--expect", help="与 verify 返回的源码指纹不同时停止发布")
    return parser.parse_args()


def private_input(limit):
    """One private line on a PTY. Piped JSON may contain newlines."""
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if not sys.stdin.isatty():
        return sys.stdin.buffer.read(limit + 1)
    fd = sys.stdin.fileno()
    before = termios.tcgetattr(fd)
    quiet = termios.tcgetattr(fd)
    quiet[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.IEXTEN)
    quiet[6][termios.VMIN], quiet[6][termios.VTIME] = 1, 0
    try:
        termios.tcsetattr(fd, termios.TCSAFLUSH, quiet)
        print("已关闭回显。请用一行输入，按回车提交。", file=sys.stderr, flush=True)
        raw = sys.stdin.buffer.readline(limit + 1)
        # A long paste can arrive in pieces. Keep echo off while discarding
        # its tail, but retain only enough bytes to reject the oversized line.
        tail = raw
        while tail and not tail.endswith(b"\n"):
            tail = sys.stdin.buffer.readline(4096)
        return raw
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, before)


def run(args):
    if args.cmd == "doctor":
        from maintenance import doctor

        return doctor.check(Path.cwd(), live=args.live)
    if args.cmd == "skills":
        from maintenance import links

        if args.action == "status":
            return links.status()
        return links.update(args.action == "install")
    if args.cmd == "verify":
        from maintenance import verify

        def progress(line):
            print(line, file=sys.stderr, flush=True)

        return verify.run(args.suite, progress=progress if args.progress else None)
    if args.cmd == "sample":
        from maintenance import audio

        if args.synthetic:
            return audio.synthetic_check()
        raw = private_input(34)
        if not re.fullmatch(rb"[0-9a-f]{32}(?:\r?\n)?", raw):
            raise ValueError("标准输入仅接受本次测试的一条声笺附件编号。")
        return audio.inspect_clip(raw.decode().rstrip())
    if args.cmd == "compare":
        from maintenance.compare import MAX_BYTES, compare, read_pair

        return compare(**read_pair(io.BytesIO(private_input(MAX_BYTES))))
    if args.cmd == "package":
        from maintenance import bundle

        return bundle.build(args.output, expect=args.expect)
    raise ValueError("未知操作。")


def main():
    try:
        result = run(arguments())
    except (KeyboardInterrupt, termios.error):
        result = {"ok": False, "error": "已取消或无法关闭回显，未继续。"}
    except FileExistsError:
        result = {"ok": False, "error": "目标已存在，未覆盖。"}
    except ValueError as exc:
        # Only our own fixed Chinese explanations. Do not echo data from JSON,
        # arbitrary subprocess exceptions, filenames or argument payloads.
        safe = type(exc) is ValueError and re.fullmatch(r"[一-鿿].{0,110}", str(exc))
        result = {"ok": False, "error": str(exc) if safe else "输入或文件校验未通过。"}
    except (OSError, RuntimeError, ImportError, KeyError, TypeError, SyntaxError) as exc:
        result = {
            "ok": False,
            "error": type(exc).__name__,
            "hint": "请核对依赖、文件权限、并行修改和完整源码。",
        }
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    # -B prevents writes only. Read the reviewed sources even when a stale
    # timestamp-based .pyc exists beside a local maintenance module.
    sys.dont_write_bytecode = True
    sys.pycache_prefix = "/dev/null"
    # Unwind terminal settings, subprocess groups and temporary directories.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    raise SystemExit(main())
