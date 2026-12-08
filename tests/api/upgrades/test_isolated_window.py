# 当前窗口新建标签页单测（验证不再通过 Target.createTarget 新建独立窗口）。

from __future__ import annotations

import asyncio


# 验证 TunnelEngine 直接在当前浏览器窗口新建标签页，不触发 Target.createTarget(newWindow=True)
async def test_dedicated_window_and_capture_responses(fake_tunnel) -> None:
    engine, _, browser = fake_tunnel
    sent_targets: list[dict] = []

    class _WindowCdp:
        async def send(self, method: str, params: dict | None = None) -> dict:
            sent_targets.append({"method": method, "params": dict(params or {})})
            return {}

        async def detach(self) -> None:
            pass

    browser.new_browser_cdp_session = lambda: asyncio.sleep(0, result=_WindowCdp())

    info = await engine.ensure_tab(
        namespace="boss", session_key="boss:main", url="https://www.zhipin.com/"
    )
    assert info["created"] is True
    assert not sent_targets
    assert len(engine._automation_pages) == 1
