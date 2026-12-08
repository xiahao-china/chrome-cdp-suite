# 淘宝持久化风控锁（fail-closed）：命中滑块/登录跳转后立即锁定，阻止 AI 违规自动重试。

from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi import HTTPException

LOCK_FILENAME = "taobao_risk_lock.json"

UNLOCK_GUIDANCE = (
    "已触发淘宝风控锁，禁止自动重试；请在当前 Chrome 窗口手动完成滑块/登录验证并静置 1–2 分钟，"
    "确认恢复后由用户显式调用 taobao_clear_risk_lock"
    "（或 POST /api/v1/taobao/risk-lock/clear）解锁。"
)


# 返回淘宝风控锁文件路径
def lock_path(runtime_dir: Path) -> Path:
    return runtime_dir / LOCK_FILENAME


# 原子写入风控锁 JSON（临时文件 + os.replace，避免半截文件）
def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tb_risk_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(json.dumps(payload, ensure_ascii=False, indent=2))
            fp.flush()
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


# 读取当前淘宝风控锁状态（锁文件损坏时 fail-closed 视为已锁定）
def lock_status(runtime_dir: Path) -> dict[str, Any]:
    path = lock_path(runtime_dir)
    if not path.exists():
        return {"locked": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid lock payload")
        return {
            "locked": True,
            "reason": str(data.get("reason") or "TAOBAO_RISK"),
            "detail": str(data.get("detail") or ""),
            "locked_at": data.get("locked_at"),
        }
    except Exception:
        return {
            "locked": True,
            "reason": "CORRUPT_RISK_LOCK",
            "detail": "淘宝风控锁文件损坏，按安全策略阻断请求",
            "locked_at": None,
        }


# 触发并持久化写入淘宝风控锁
def trip_lock(runtime_dir: Path, *, reason: str, detail: str) -> dict[str, Any]:
    payload = {
        "locked": True,
        "reason": reason,
        "detail": detail,
        "locked_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
    }
    _write_json_atomic(lock_path(runtime_dir), payload)
    return payload


# 显式清除淘宝风控锁（仅在用户人工完成验证后调用）
def clear_lock(runtime_dir: Path) -> dict[str, Any]:
    path = lock_path(runtime_dir)
    had_lock = path.exists()
    path.unlink(missing_ok=True)
    return {
        "ok": True,
        "cleared": had_lock,
        "risk_lock": {"locked": False},
    }


# 校验当前未处于淘宝风控锁定状态；已锁定时直接抛 HTTP 423 阻断（不触碰浏览器）
def assert_not_locked(runtime_dir: Path) -> None:
    st = lock_status(runtime_dir)
    if st.get("locked"):
        detail = st.get("detail") or st.get("reason") or "风控验证"
        raise HTTPException(
            status_code=423,
            detail=f"淘宝风控锁生效中（{detail}）。{UNLOCK_GUIDANCE}",
        )
