# 运行目录推导、终端编码配置、环境变量检查与 19000 底座影子可执行文件准备模块。

from __future__ import annotations

import hashlib
import os
import shutil
import sys
import time
from contextlib import suppress
from pathlib import Path

from app.core.instance_marker import SHADOW_TUNNEL_EXE_NAME


# 强制将标准输出/错误流切换为 UTF-8，避免 Windows PowerShell / cmd 中文输出乱码
def _configure_console_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            with suppress(Exception):
                stream.reconfigure(encoding="utf-8", errors="replace")


# 判断当前标准输入是否挂载在交互式终端
def _is_interactive_tty() -> bool:
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except Exception:
        return False


# 推导服务运行目录：显式参数 > CDP_RUNTIME_DIR > 影子副本自动上溯 > exe 所在目录 / 仓库根目录
def _resolve_runtime_dir(runtime_dir_arg: str | None = None) -> Path:
    if runtime_dir_arg:
        return Path(runtime_dir_arg).expanduser().resolve()
    env_dir = os.environ.get("CDP_RUNTIME_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        if (
            exe.name.lower() == SHADOW_TUNNEL_EXE_NAME
            and len(exe.parents) >= 3
            and exe.parent.name.lower() == "runtime"
            and exe.parent.parent.name.lower() == "data"
        ):
            return exe.parents[2]
        return exe.parent
    return Path(__file__).resolve().parent.parent.parent


# 计算文件 SHA-256 摘要，用于影子副本比对与版本提示
def _compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fp:
        for chunk in iter(lambda: fp.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


# 为 19000 底座准备独立影子可执行文件，避免锁死 dist 下的主程序致使重筑失败
def _prepare_tunnel_shadow_executable(runtime_dir: Path, *, frozen: bool) -> Path:
    src = Path(sys.executable).resolve()
    if not frozen:
        return src
    dst_dir = runtime_dir / "data" / "runtime"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / SHADOW_TUNNEL_EXE_NAME
    src_hash = _compute_file_sha256(src)
    if dst.is_file():
        with suppress(OSError):
            if _compute_file_sha256(dst) == src_hash:
                return dst

    tmp = dst.with_suffix(".exe.tmp")
    shutil.copy2(src, tmp)
    last_exc: OSError | None = None
    for _ in range(3):
        try:
            os.replace(tmp, dst)
            return dst
        except OSError as exc:
            last_exc = exc
            time.sleep(0.3)
    with suppress(OSError):
        tmp.unlink(missing_ok=True)
    if last_exc is not None:
        raise last_exc
    return dst


# 检查环境变量或运行目录 .env 中是否显式指定了 CDP_MODE
def _has_explicit_cdp_mode(runtime_dir: Path) -> bool:
    if os.environ.get("CDP_MODE") or os.environ.get("CDP_TUNNEL_CDP_MODE"):
        return True
    env_file = runtime_dir / ".env"
    if not env_file.is_file():
        return False
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        upper = line.upper()
        if upper.startswith("CDP_MODE=") or upper.startswith("CDP_TUNNEL_CDP_MODE="):
            return True
    return False
