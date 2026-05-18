"""
feishu-happy 命令行入口。

子命令：
  setup    交互式生成配置文件
  run      启动守护进程（默认子命令）
  stop     停止运行中的守护进程
  status   查看运行状态
  config   查看配置（show / path / edit）
"""
from __future__ import annotations

import argparse
import logging
import os
import signal
import subprocess
import sys
from pathlib import Path

from feishu_happy import __version__, config as cfg_mod


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s  %(levelname)s  %(name)s  %(message)s",
    )


def _cmd_setup(args: argparse.Namespace) -> int:
    cfg_mod.run_setup(force=args.force)
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    # 延迟导入：service 引入 lark_oapi，import 较重；setup 不需要走这段
    from feishu_happy import service

    cfg = cfg_mod.load()
    try:
        service.start(cfg)
    except KeyboardInterrupt:
        print("\n已收到 Ctrl-C，退出。")
        return 0
    return 0


def _read_pid() -> int | None:
    pid_file = Path.home() / ".feishu-happy" / "service.pid"
    if not pid_file.exists():
        return None
    try:
        return int(pid_file.read_text().strip())
    except (ValueError, OSError):
        return None


def _cmd_stop(args: argparse.Namespace) -> int:
    pid = _read_pid()
    if pid is None:
        print("ℹ️  未发现运行中的 feishu-happy 进程。")
        return 0
    try:
        os.kill(pid, signal.SIGTERM)
        print(f"✅ 已发送 SIGTERM 给 PID={pid}")
    except ProcessLookupError:
        print(f"ℹ️  PID={pid} 进程已不存在；清理 PID 文件。")
        try:
            (Path.home() / ".feishu-happy" / "service.pid").unlink()
        except FileNotFoundError:
            pass
    except PermissionError:
        print(f"❌ 无权限停止 PID={pid}（可能不是当前用户启动的）", file=sys.stderr)
        return 1
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    pid = _read_pid()
    if pid is None:
        print("⚪ 未运行")
        return 1
    # 验证进程是否真在跑（kill 0 是探测）
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        print(f"⚪ 未运行（PID 文件残留 {pid}）")
        return 1
    print(f"🟢 运行中 PID={pid}")
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    sub = args.config_action or "show"
    if sub == "show":
        cfg_mod.show()
    elif sub == "path":
        print(cfg_mod.config_path())
    elif sub == "edit":
        editor = os.environ.get("EDITOR", "vi")
        path = cfg_mod.config_path()
        if not path.exists():
            print(f"❌ 配置不存在：{path}\n请先运行 `feishu-happy setup`。", file=sys.stderr)
            return 1
        return subprocess.call([editor, str(path)])
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="feishu-happy",
        description="飞书 ↔ Claude Code CLI 桥接守护进程。",
    )
    parser.add_argument("-V", "--version", action="version", version=f"feishu-happy {__version__}")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出 DEBUG 级别日志")

    subs = parser.add_subparsers(dest="action", required=False)

    p_setup = subs.add_parser("setup", help="交互式生成配置文件")
    p_setup.add_argument("--force", action="store_true", help="覆盖已有配置不询问")
    p_setup.set_defaults(func=_cmd_setup)

    p_run = subs.add_parser("run", help="启动守护进程（前台阻塞）")
    p_run.set_defaults(func=_cmd_run)

    p_stop = subs.add_parser("stop", help="停止运行中的守护进程")
    p_stop.set_defaults(func=_cmd_stop)

    p_status = subs.add_parser("status", help="查看运行状态")
    p_status.set_defaults(func=_cmd_status)

    p_config = subs.add_parser("config", help="查看 / 修改配置")
    p_config.add_argument(
        "config_action",
        nargs="?",
        choices=["show", "path", "edit"],
        default="show",
    )
    p_config.set_defaults(func=_cmd_config)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    _setup_logging(getattr(args, "verbose", False))

    # 默认子命令 = run
    if args.action is None:
        args.func = _cmd_run
        args.action = "run"

    try:
        return args.func(args)
    except SystemExit as exc:
        # config.load() 失败时抛 SystemExit 引导跑 setup
        if exc.code:
            return int(exc.code) if isinstance(exc.code, int) else 1
        return 0


if __name__ == "__main__":
    sys.exit(main())
