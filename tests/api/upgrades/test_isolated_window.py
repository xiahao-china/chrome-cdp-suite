# 独立监督 Chrome 窗口创建与静态 JS 资产加载单测。

from __future__ import annotations

import asyncio


# 验证 TunnelEngine 独立窗口创建 Target.createTarget(newWindow=True)
async def test_dedicated_window_and_capture_responses(fake_tunnel) -> None:
    engine, _, browser = fake_tunnel
    sent_targets: list[dict] = []

    class _WindowCdp:
        async def send(self, method: str, params: dict | None = None) -> dict:
            sent_targets.append({"method": method, "params": dict(params or {})})
            if method == "Target.createTarget":
                new_p = await browser.contexts[0].new_page()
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
    assert sent_targets[0]["params"]["newWindow"] is True
