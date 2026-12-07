# -*- coding: utf-8 -*-
"""v4 风控加固单元测试：分段冷却限速 + Worker 页定期自然换血 + /health 诊断。"""

from __future__ import annotations

import asyncio
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import cdp_daemon as dm


class _FakePage:
    def __init__(self, url: str = "about:blank") -> None:
        self.url = url
        self._closed = False
        self.close_calls = 0

    def is_closed(self) -> bool:
        return self._closed

    async def goto(self, url: str, **_kwargs) -> None:
        self.url = url

    async def close(self) -> None:
        self._closed = True
        self.close_calls += 1

    async def evaluate(self, _js: str, *_args):
        return {
            "hasMtop": True,
            "hasToken": True,
            "hasBaxia": True,
            "loggedIn": True,
            "url": self.url,
        }


class _FakeContext:
    def __init__(self) -> None:
        self.pages: list[_FakePage] = [_FakePage("https://user-tab.example.com/")]
        self.created_pages: list[_FakePage] = []

    async def new_page(self) -> _FakePage:
        page = _FakePage()
        self.pages.append(page)
        self.created_pages.append(page)
        return page


class TestCdpDaemonHardening(unittest.IsolatedAsyncioTestCase):
    def test_is_sensitive_request_classification(self) -> None:
        # 常规只读查询
        self.assertFalse(dm.is_sensitive_request("GET", api="mtop.relationrecommend.wirelessrecommend.recommend"))
        self.assertFalse(dm.is_sensitive_request("GET", api="mtop.taobao.pcdetail.data.get"))
        self.assertFalse(dm.is_sensitive_request("GET", url="https://shop131282813.taobao.com/i/asynSearch.htm"))

        # 写操作与 orders 翻页
        self.assertTrue(dm.is_sensitive_request("POST", api="mtop.trade.addBag"))
        self.assertTrue(dm.is_sensitive_request("POST", api="mtop.trade.update.bag"))
        self.assertTrue(dm.is_sensitive_request("GET", api="mtop.taobao.order.queryboughtlistV2"))
        self.assertTrue(dm.is_sensitive_request("GET", url="https://buyertrade.taobao.com/trade/itemlist/list_bought_items.htm"))
        self.assertTrue(dm.is_sensitive_request("POST", url="https://www.taobao.com/api/post"))

    async def test_pace_read_vs_sensitive_and_cooldown(self) -> None:
        d = dm.Daemon()
        d.pace_min = 3.0
        d.pace_jitter = 0.0
        d.pace_sensitive_min = 5.0
        d.pace_sensitive_jitter = 0.0
        d.cooldown_min_reqs = 3
        d.cooldown_max_reqs = 3
        d.cooldown_min_s = 15.0
        d.cooldown_max_s = 15.0
        d._window_limit = 3

        sleeps: list[float] = []

        async def fake_sleep(duration: float) -> None:
            sleeps.append(duration)

        d._interruptible_sleep = fake_sleep  # type: ignore[method-assign]

        # 第 1 次请求：无历史时间戳，不等待
        await d._pace(is_sensitive=False)
        self.assertEqual(len(sleeps), 0)
        self.assertEqual(d._window_reqs, 1)

        # 第 2 次（常规读）：按 3.0s 间隔等待
        await d._pace(is_sensitive=False)
        self.assertEqual(len(sleeps), 1)
        self.assertGreater(sleeps[0], 2.5)
        self.assertLessEqual(sleeps[0], 3.05)

        # 第 3 次（写操作 / orders）：按 5.0s 间隔等待
        await d._pace(is_sensitive=True)
        self.assertEqual(len(sleeps), 2)
        self.assertGreater(sleeps[1], 4.5)
        self.assertLessEqual(sleeps[1], 5.05)
        self.assertEqual(d._window_reqs, 3)

        # 第 4 次：达到窗口阈值 3，触发 15.0s 冷却休息并重置窗口计数为 1
        await d._pace(is_sensitive=False)
        self.assertEqual(len(sleeps), 3)
        self.assertAlmostEqual(sleeps[2], 15.0, places=2)
        self.assertEqual(d._cooldown_count, 1)
        self.assertEqual(d._window_reqs, 1)

        # 模拟自然空闲超过冷却上限：窗口计数自动归零，不触发多余冷却
        d._window_reqs = 3
        d.last_request_at = time.time() - 20.0
        await d._pace(is_sensitive=False)
        self.assertEqual(d._cooldown_count, 1, "自然长停顿后不应重复触发冷却")
        self.assertEqual(d._window_reqs, 1)

    async def test_pace_interruptible_on_stop(self) -> None:
        d = dm.Daemon()
        d.stop = True
        with self.assertRaises(asyncio.CancelledError):
            await d._interruptible_sleep(10.0)

    async def test_worker_refresh_by_request_count_and_age(self) -> None:
        ctx = _FakeContext()
        wp = dm.WorkerPages(ctx, max_requests=3, max_age_s=60.0)

        # 1. 冷启动创建（count_request=True -> requests=1）
        p1, origin, created1 = await wp.ensure(dm.WORK_PAGE_URL, "mtop:taobao")
        self.assertTrue(created1)
        self.assertEqual(wp.meta[origin].requests, 1)
        self.assertEqual(wp.refresh_count, 0)

        # 2. 未达阈值继续复用同一页（requests=2, 3）
        p2, _, created2 = await wp.ensure(dm.WORK_PAGE_URL, "mtop:taobao")
        p3, _, created3 = await wp.ensure(dm.WORK_PAGE_URL, "mtop:taobao")
        self.assertFalse(created2)
        self.assertFalse(created3)
        self.assertIs(p2, p1)
        self.assertIs(p3, p1)
        self.assertEqual(wp.meta[origin].requests, 3)

        # 3. 达到 max_requests=3 后下一次获取自动换血
        p4, _, created4 = await wp.ensure(dm.WORK_PAGE_URL, "mtop:taobao")
        self.assertTrue(created4)
        self.assertIsNot(p4, p1)
        self.assertTrue(p1.is_closed())
        self.assertEqual(wp.refresh_count, 1)
        self.assertEqual(wp.meta[origin].requests, 1)

        # 4. 存活时间超过 max_age_s 后下一次获取自动换血
        wp.meta[origin].created_at = time.time() - 120.0
        p5, _, created5 = await wp.ensure(dm.WORK_PAGE_URL, "mtop:taobao")
        self.assertTrue(created5)
        self.assertIsNot(p5, p4)
        self.assertTrue(p4.is_closed())
        self.assertEqual(wp.refresh_count, 2)
        self.assertEqual(wp.meta[origin].requests, 1)

    async def test_health_includes_hardening_diagnostics(self) -> None:
        ctx = _FakeContext()
        d = dm.Daemon()
        mock_browser = MagicMock()
        mock_browser.is_connected.return_value = True
        d.browser = mock_browser
        d.cdp_mode = "active_port"
        d.workers = dm.WorkerPages(ctx, max_requests=40, max_age_s=3000.0)
        await d.workers.ensure(dm.WORK_PAGE_URL, "mtop:taobao")

        status, body = await d.handle_health()
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        self.assertTrue(body["ws_connected"])
        self.assertEqual(body["pages"]["taobao"]["requests"], 1)
        self.assertIsInstance(body["pages"]["taobao"]["age_s"], int)
        self.assertIn("pacing", body)
        self.assertIn("window_reqs", body["pacing"])
        self.assertIn("window_limit", body["pacing"])
        self.assertIn("cooldowns", body["pacing"])
        self.assertEqual(body["worker_refreshes"], 0)


if __name__ == "__main__":
    unittest.main()
