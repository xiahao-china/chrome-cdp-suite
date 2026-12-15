# 命名空间隔离、换血、BOSS 防踢循环熔断、断线重连与不关闭用户 Chrome 核心引擎单测

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.tunnel.engine.namespaces import WorkerKickLoopError
from app.tunnel.engine.tunnel_engine import TunnelEngine
from tests.conftest import FakePlaywrightRuntime, make_test_settings


# 验证不同命名空间拥有独立互斥锁：taobao 持有锁阻塞时，gemini 仍可并发立即完成
async def test_namespace_locks_do_not_block_each_other(fake_tunnel) -> None:
    engine, _, _ = fake_tunnel
    taobao_pool = engine.get_namespace("taobao")

    entered_taobao = asyncio.Event()
    release_taobao = asyncio.Event()

    async def hold_taobao_lock() -> None:
        async with taobao_pool.lock:
            entered_taobao.set()
            await release_taobao.wait()

    holder = asyncio.create_task(hold_taobao_lock())
    await entered_taobao.wait()

    # taobao 正在持锁，gemini 命名空间应能无阻塞立即创建页签并执行 eval
    res = await asyncio.wait_for(
        engine.eval_on_page(
            namespace="gemini",
            session_key="chat-1",
            expression="() => 42",
        ),
        timeout=1.0,
    )
    assert res["ok"] is True
    assert res["namespace"] == "gemini"

    release_taobao.set()
    await holder


# 验证 gemini 命名空间支持多会话绑定与 release 后回收进空闲池复用
async def test_gemini_idle_pool_recycling(fake_tunnel) -> None:
    engine, _, browser = fake_tunnel
    ctx = browser.contexts[0]
    initial_pages = len(ctx.pages)

    await engine.ensure_tab(
        namespace="gemini", session_key="s1", url="https://gemini.google.com/app"
    )
    assert len(ctx.pages) == initial_pages + 1

    # release(close=False) 回收进空闲池，不关闭标签页
    await engine.release_tab(namespace="gemini", session_key="s1", close=False)
    assert len(engine.get_namespace("gemini").idle_pool) == 1

    # 新会话 s2 直接复用空闲池中的标签页，不新建额外 Chrome 页签
    await engine.ensure_tab(
        namespace="gemini", session_key="s2", url="https://gemini.google.com/app"
    )
    assert len(ctx.pages) == initial_pages + 1
    assert len(engine.get_namespace("gemini").idle_pool) == 0


# 验证 BOSS 命名空间被反调试踢回 about:blank 达到阈值时触发防循环熔断，且支持显式复位
async def test_boss_kick_loop_circuit_breaker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = FakePlaywrightRuntime()
    monkeypatch.setattr(
        "app.tunnel.engine.tunnel_engine._load_async_playwright",
        lambda: lambda: runtime,
    )
    cfg = make_test_settings(tmp_path)
    cfg.boss_max_unexpected_kicks = 2
    engine = TunnelEngine(
        cfg=cfg, endpoint_resolver=lambda: "ws://127.0.0.1:9222/devtools/browser/test"
    )
    await engine.connect()

    browser = runtime.browsers[-1]
    ctx = browser.contexts[0]
    # 模拟每次打开 zhipin.com 都被反调试脚本踢回 about:blank
    ctx.page_factory_hook = lambda p: setattr(p, "goto_handler", lambda _u: "about:blank")

    with pytest.raises(WorkerKickLoopError) as exc1:
        await engine.ensure_tab(namespace="boss", session_key="default")
    assert exc1.value.kick_count == 1
    assert engine.get_namespace("boss").kick_breaker_tripped is False

    # 第二次被踢即置位熔断器
    with pytest.raises(WorkerKickLoopError) as exc2:
        await engine.ensure_tab(namespace="boss", session_key="default")
    assert exc2.value.kick_count == 2
    assert engine.get_namespace("boss").kick_breaker_tripped is True

    # 恢复正常站点后，复位熔断器即可重新建立 Worker 页
    ctx.page_factory_hook = None
    reset_res = await engine.reset_namespace_breaker("boss")
    assert reset_res["circuit_breaker"]["tripped"] is False
    tab = await engine.ensure_tab(namespace="boss", session_key="default")
    assert tab["url"] == "https://www.zhipin.com/"
    await engine.close()


# 验证底层 CDP 断线自动重连，且优雅退出只关闭自建页、绝不调用 browser.close()、绝不关用户标签页
async def test_reconnect_and_never_close_user_chrome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runtime = FakePlaywrightRuntime()
    monkeypatch.setattr(
        "app.tunnel.engine.tunnel_engine._load_async_playwright",
        lambda: lambda: runtime,
    )
    cfg = make_test_settings(tmp_path)
    engine = TunnelEngine(
        cfg=cfg, endpoint_resolver=lambda: "ws://127.0.0.1:9222/devtools/browser/test"
    )
    await engine.connect()
    first_browser = runtime.browsers[-1]

    # 模拟断线
    first_browser._connected = False
    assert engine.connected is False

    # 下一次操作自动触发重连
    await engine.ensure_tab(namespace="gemini", session_key="t1")
    assert engine.connected is True
    assert len(runtime.connect_calls) == 2
    second_browser = runtime.browsers[-1]
    owned_tab = second_browser.contexts[0].pages[-1]

    # 优雅退出底座：自建页关闭，用户日常页保留，browser.close() 从未被调用
    await engine.close()
    assert owned_tab.is_closed() is True
    assert second_browser.user_page.is_closed() is False
    assert second_browser.close_called is False
    assert first_browser.close_called is False
    assert runtime.stop_count >= 2


# 验证 NamespaceThrottle 动作结束后记时保证净间隔、权重触发冷却，以及连接后重置下载行为
async def test_throttle_post_completion_and_connect_resets_download_behavior(
    tmp_path: Path, monkeypatch
) -> None:
    from app.tunnel.engine.throttle import NamespaceThrottle

    clock = {"t": 100.0}
    sleeps: list[float] = []

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock["t"] += sec

    th = NamespaceThrottle(
        enabled=True,
        delay_min=4.0,
        delay_max=4.0,
        cooldown_min_reqs=4,
        cooldown_max_reqs=4,
        cooldown_min_s=20.0,
        cooldown_max_s=20.0,
        sleep_fn=_fake_sleep,
        monotonic_fn=lambda: clock["t"],
        uniform_fn=lambda a, _b: a,
        randint_fn=lambda a, _b: a,
    )
    # 第 1 次请求耗时 7 秒（> delay_max=4.0），完成后调用 mark_request_completed
    await th.wait_before_request(weight=3)
    clock["t"] += 7.0
    th.mark_request_completed()

    # 立刻发起第 2 次请求：因为完成时间刚刷新，必须严格等待完整净间隔 4.0s
    await th.wait_before_request(weight=1)
    assert sleeps == [4.0]
    th.mark_request_completed()

    # 累计权重已达 3 + 1 = 4，第 3 次请求应触发 20.0s 分段冷却
    await th.wait_before_request(weight=1)
    assert sleeps == [4.0, 20.0]

    # 验证 connect_cdp 优先以 no_defaults=True 建立连接，且全程不触发 Browser.setDownloadBehavior
    cdp_calls: list[tuple[str, dict]] = []

    class _CdpStub:
        async def send(self, method: str, params: dict | None = None) -> dict:
            cdp_calls.append((method, dict(params or {})))
            return {}

        async def detach(self) -> None:
            pass

    runtime = FakePlaywrightRuntime()
    monkeypatch.setattr(
        "app.tunnel.engine.tunnel_engine._load_async_playwright",
        lambda: lambda: runtime,
    )
    cfg = make_test_settings(tmp_path)
    engine = TunnelEngine(
        cfg=cfg, endpoint_resolver=lambda: "ws://127.0.0.1:9222/devtools/browser/test"
    )
    orig_connect = runtime.chromium.connect_over_cdp

    async def _connect_with_cdp(
        target: str, timeout: float = 30000, no_defaults: bool | None = None
    ):
        b = await orig_connect(target, timeout=timeout, no_defaults=no_defaults)
        b.new_browser_cdp_session = lambda: asyncio.sleep(0, result=_CdpStub())
        return b

    runtime.chromium.connect_over_cdp = _connect_with_cdp
    await engine.connect()
    assert runtime.connect_kwargs[-1]["no_defaults"] is True
    assert cdp_calls == []
    await engine.close()
    assert cdp_calls == []

    # 兼容验证：当旧版驱动不支持 no_defaults 参数（抛 TypeError）时，回退重置为 default
    legacy_calls: list[tuple[str, dict]] = []

    class _LegacyCdpStub:
        async def send(self, method: str, params: dict | None = None) -> dict:
            legacy_calls.append((method, dict(params or {})))
            return {}

        async def detach(self) -> None:
            pass

    async def _legacy_connect(target: str, timeout: float = 30000):
        b = await orig_connect(target, timeout=timeout)
        b.new_browser_cdp_session = lambda: asyncio.sleep(0, result=_LegacyCdpStub())
        return b

    runtime.chromium.connect_over_cdp = _legacy_connect
    await engine.connect()
    assert ("Browser.setDownloadBehavior", {"behavior": "default"}) in legacy_calls
    await engine.close()
