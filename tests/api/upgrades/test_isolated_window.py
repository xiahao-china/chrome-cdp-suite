# 后台静默新建标签页与防抢焦点单测（验证 background=True 且默认不触发 bring_to_front）。

from __future__ import annotations

import asyncio
from pathlib import Path


# 验证默认后台静默模式：通过 Target.createTarget(background=True) 开页且不抢占用户焦点
async def test_dedicated_window_and_capture_responses(fake_tunnel, tmp_path: Path) -> None:
    engine, _, browser = fake_tunnel
    sent_targets: list[dict] = []
    front_calls: list[str] = []

    class _WindowCdp:
        async def send(self, method: str, params: dict | None = None) -> dict:
            sent_targets.append({"method": method, "params": dict(params or {})})
            if method == "Target.createTarget":
                new_p = await browser.contexts[0].new_page()
                new_p.bring_to_front = lambda: asyncio.sleep(0, result=front_calls.append("front"))
                return {"targetId": f"tgt-{id(new_p)}"}
            return {}

        async def detach(self) -> None:
            pass

    browser.new_browser_cdp_session = lambda: asyncio.sleep(0, result=_WindowCdp())

    info = await engine.ensure_tab(
        namespace="boss", session_key="boss:main", url="https://www.zhipin.com/"
    )
    assert info["created"] is True
    assert sent_targets and sent_targets[0]["method"] == "Target.createTarget"
    assert sent_targets[0]["params"].get("background") is True
    assert "newWindow" not in sent_targets[0]["params"]
    assert len(engine._automation_pages) == 1
    assert front_calls == []

    # 即使业务层传入 bring_to_front=True 与 bring_to_front 动作，默认后台模式下也不应抢焦点
    res = await engine.interact_on_page(
        namespace="boss",
        session_key="boss:main",
        actions=[{"type": "bring_to_front"}],
        allowed_download_root=tmp_path,
        bring_to_front=True,
    )
    assert res["ok"] is True
    assert res["results"][0]["skipped"] is True
    assert front_calls == []
