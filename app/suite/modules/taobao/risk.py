# 淘宝页面风控检测与被动抓包解析辅助函数

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from app.core.assets import load_js

_TB_CHECK_RISK_JS = load_js("taobao/risk.js")

# 检查淘宝页面是否命中登录跳转或滑块/安全校验，命中时抛出 423
def check_tb_risk(risk_info: dict[str, Any] | None) -> None:
    if not isinstance(risk_info, dict):
        return
    if risk_info.get("hasLogin"):
        raise HTTPException(
            status_code=423,
            detail="淘宝页面跳转到登录页，请在当前 Chrome 窗口内完成扫码/账号登录后再解锁重试。",
        )
    if risk_info.get("hasSlider"):
        raise HTTPException(
            status_code=423,
            detail="淘宝页面出现滑块/安全校验，请在当前 Chrome 窗口内手动完成验证后再解锁重试。",
        )

# 从 interact 返回的 captured_responses 中筛选包含指定 URL 片段的 JSON 负载
def pick_captured_payloads(res: dict[str, Any], fragment: str) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    for item in res.get("captured_responses") or []:
        if fragment in str(item.get("url") or ""):
            payload = item.get("json")
            if isinstance(payload, dict):
                matched.append(payload)
    return matched

# 从被动捕获到的 pcdetail / detail 响应提取结构化 SKU 与价格对照
def extract_sku_from_passive(captured_list: list[dict[str, Any]]) -> dict[str, Any] | None:
    for payload in reversed(captured_list):
        data = payload.get("data")
        if not isinstance(data, dict):
            continue
        sku_base = data.get("skuBase")
        sku_core = data.get("skuCore")
        if isinstance(sku_base, dict) and isinstance(sku_core, dict):
            return {"skuBase": sku_base, "skuCore": sku_core, "raw": data}
    return None

# 向后兼容私有别名导出
_check_tb_risk = check_tb_risk
_pick_captured_payloads = pick_captured_payloads
_extract_sku_from_passive = extract_sku_from_passive
