# 启动器命令行参数解析模块：
# 定义所有对外公开命令（--foreground / --tunnel-only / --status / --stop / --all / --no-pause）
# 以及仅供后台派生子进程使用的内部隐藏参数（--serve / --tunnel-serve / --runtime-dir）。

from __future__ import annotations

import argparse


# 构建命令行参数解析器
def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chrome-cdp-tunnel",
        description="Chrome CDP 三合一全能本地桥接套件（19000 隧道 + 19100 三合一中枢）",
    )
    # 互斥运行模式组：同一时间只能指定一种启动/控制模式（不传参数则为默认后台双进程拉起）
    group = parser.add_mutually_exclusive_group()
    # 前台阻塞运行 19100 三合一中枢（日志直接输出到当前终端，适合本地开发与断点调试）
    group.add_argument(
        "--foreground",
        action="store_true",
        help="在前台阻塞运行三合一中枢（自动复用或拉起 19000 持久化隧道）",
    )
    # [内部隐藏参数] 后台运行 19100 三合一中枢（由主控进程自动派生传入，不对外展示）
    group.add_argument(
        "--serve",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    # [内部隐藏参数] 运行 19000 持久化 CDP 隧道底座（由主控进程或影子 exe 派生传入）
    group.add_argument(
        "--tunnel-serve",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    # 仅后台拉起或复用 19000 持久化隧道，不启动 19100 三合一中枢
    group.add_argument(
        "--tunnel-only",
        action="store_true",
        help="仅启动或检查 19000 持久化 CDP 隧道底座（不拉起 19100 能力中枢）",
    )
    # 查看 19000 隧道与 19100 中枢的运行状态、PID、端口与各能力就绪状态
    group.add_argument(
        "--status",
        action="store_true",
        help="同时查看 19000 隧道与 19100 三合一中枢运行状态",
    )
    # 停止 19100 中枢并释放业务页签（默认保留 19000 常驻，加 --all 可连 19000 一起停）
    group.add_argument(
        "--stop",
        action="store_true",
        help="停止 19100 三合一能力中枢（默认保留 19000 隧道常驻；加 --all 可连底座一起停止）",
    )
    # 配合 --stop 使用：连同 19000 持久化隧道底座一并停止（绝不关闭用户日常 Chrome）
    parser.add_argument(
        "--all",
        action="store_true",
        help="与 --stop 配合使用：同时停止 19000 持久化隧道（绝不关闭用户 Chrome）",
    )
    # 禁用打包态出错时的“按回车键退出”暂停提示（适合脚本/CI 自动化调用）
    parser.add_argument(
        "--no-pause",
        action="store_true",
        help="退出时不等待按键或短暂停留",
    )
    # [内部隐藏参数] 显式传递运行时工作目录，供影子 exe 继承主程序所在目录
    parser.add_argument(
        "--runtime-dir",
        default=None,
        help=argparse.SUPPRESS,
    )
    return parser
