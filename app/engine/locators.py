# 交互定位器解析与安全下载路径校验模块。

from __future__ import annotations

from pathlib import Path
from typing import Any


# 按 locator_chain 或单层 selector/has_text/nth 构造 Patchright/Playwright Locator
def resolve_action_locator(
    page: Any,
    action: dict[str, Any],
    *,
    default_first: bool = True,
) -> Any:
    raw_chain = action.get("locator_chain")
    if raw_chain:
        steps = list(raw_chain)
    elif action.get("selector"):
        steps = [
            {
                "selector": action.get("selector"),
                "has_text": action.get("has_text"),
                "nth": action.get("nth"),
            }
        ]
    else:
        raise ValueError("交互动作缺少 selector 或 locator_chain")

    loc: Any = page
    for i, step in enumerate(steps):
        sel = str(step.get("selector") or "").strip()
        if not sel:
            raise ValueError("locator_chain 中的 selector 不能为空")
        has_text = step.get("has_text")
        if has_text is not None:
            loc = loc.locator(sel, has_text=has_text)
        else:
            loc = loc.locator(sel)
        nth = step.get("nth")
        if nth is not None:
            loc = loc.last if int(nth) == -1 else loc.nth(int(nth))
        elif default_first and not raw_chain and i == len(steps) - 1:
            loc = loc.first
    return loc


# 校验下载落盘目标路径，严格限制在允许目录内以杜绝路径穿越
def resolve_safe_download_path(save_as: str, allowed_root: Path) -> Path:
    root = allowed_root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    raw_path = Path(save_as)
    candidate = raw_path.resolve() if raw_path.is_absolute() else (root / raw_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"下载目标路径越界，必须位于允许目录内: {root}") from exc
    return candidate
