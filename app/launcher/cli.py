# 启动器命令行参数解析模块。

from __future__ import annotations

import argparse


# 构建命令行参数解析器
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chrome-cdp-tunnel",
        description="Chrome CDP 三合一全能本地桥接套件（19000 隧道 + 19100 三合一中枢）",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--foreground",
        action="store_true",
        help="在前台阻塞运行三合一中枢（自动复用或拉起 19000 持久化隧道）",
    )
    group.add_argument(
        "--serve",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--tunnel-serve",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    group.add_argument(
        "--tunnel-only",
        action="store_true",
        help="仅启动或检查 19000 持久化 CDP 隧道底座（不拉起 19100 能力中枢）",
    )
    group.add_argument(
        "--status",
        action="store_true",
        help="同时查看 19000 隧道与 19100 三合一中枢运行状态",
    )
    group.add_argument(
        "--stop",
        action="store_true",
        help="停止 19100 三合一能力中枢（默认保留 19000 隧道常驻；加 --all 可连底座一起停止）",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="与 --stop 配合使用：同时停止 19000 持久化隧道（绝不关闭用户 Chrome）",
    )
    parser.add_argument(
        "--no-pause",
        action="store_true",
        help="退出时不等待按键或短暂停留",
    )
    parser.add_argument(
        "--runtime-dir",
        default=None,
        help=argparse.SUPPRESS,
    )
    return parser
