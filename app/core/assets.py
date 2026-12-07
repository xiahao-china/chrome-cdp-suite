# PyInstaller 兼容的前端 JS 资产加载器（开发态与单文件/目录打包态统一入口）。

from __future__ import annotations

import sys
from functools import lru_cache
from pathlib import Path


# 返回静态资产根目录（优先 PyInstaller _MEIPASS 解压目录，否则取源码 app/assets）
def _assets_root() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and meipass:
        return Path(meipass) / "app" / "assets"
    return Path(__file__).resolve().parent.parent / "assets"


# 读取 app/assets/js/<relative_path> 源码并常驻内存缓存
@lru_cache(maxsize=64)
def load_js(relative_path: str) -> str:
    target = (_assets_root() / "js" / relative_path).resolve()
    if not target.is_file():
        raise FileNotFoundError(f"未找到 JS 静态资产: {target}")
    return target.read_text(encoding="utf-8")
