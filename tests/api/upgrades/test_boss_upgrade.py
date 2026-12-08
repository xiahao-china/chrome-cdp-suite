# BOSS 卡片优先、慢节流与 Playwright UI 点击驱动单测。

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.suite.modules.boss.api.schemas import JobDetailRequest
from app.suite.modules.boss.driver.driver import BossApiError, BossDriver, RiskLockActiveError
from app.suite.modules.boss.risk.risk_lock import RiskLock
from app.suite.modules.boss.risk.throttle import RequestThrottle
from app.suite.modules.boss.service.service import BossService


# 验证 BOSS get_job_detail 优先 card.json、风控不回退 detail.json 及 8–14s 详情慢间隔
async def test_boss_detail_prefers_card_and_uses_detail_throttle(tmp_path: Path) -> None:
    calls: list[str] = []

    class _StubDriver:
        def __init__(self) -> None:
            self.card_mode = "ok"

        async def fetch_job_card(self, security_id: str, lid: str = "") -> dict:
            _ = lid
            calls.append("card")
            if self.card_mode == "risk":
                raise RiskLockActiveError(
                    "locked",
                    lock=RiskLock(reason="CODE_37_RISK", platform_code=37, locked_at=1.0),
                )
            if self.card_mode == "rate":
                raise BossApiError("rate", code=9, rate_limited=True)
            desc = "双休 完整岗位描述" if self.card_mode == "ok" else ""
            return {
                "zpData": {
                    "jobCard": {
                        "encryptJobId": "jid-1",
                        "securityId": security_id,
                        "jobName": "硬件测试工程师",
                        "brandName": "示例公司",
                        "salaryDesc": "12-18K",
                        "cityName": "深圳",
                        "postDescription": desc,
                    }
                }
            }

        async def fetch_job_detail(self, encrypt_job_id: str) -> dict:
            calls.append("detail")
            return {
                "zpData": {
                    "jobInfo": {
                        "encryptId": encrypt_job_id,
                        "jobName": "硬件测试工程师",
                        "salaryDesc": "12-18K",
                        "postDescription": "补充完整 JD 正文",
                    },
                    "brandComInfo": {"brandName": "示例公司"},
                }
            }

    drv = _StubDriver()
    throttle = RequestThrottle(
        delay_min=3.5,
        delay_max=6.5,
        detail_delay_min=8.0,
        detail_delay_max=14.0,
    )
    svc = BossService(SimpleNamespace(), throttle, drv, data_dir=tmp_path)

    res = await svc.get_job_detail(
        JobDetailRequest(security_id="sec-1", encrypt_job_id="jid-1", lid="l1")
    )
    assert res.description == "双休 完整岗位描述"
    assert calls == ["card"]

    calls.clear()
    drv.card_mode = "empty_desc"
    res2 = await svc.get_job_detail(
        JobDetailRequest(security_id="sec-1", encrypt_job_id="jid-1", lid="l1")
    )
    assert res2.description == "补充完整 JD 正文"
    assert calls == ["card", "detail"]

    calls.clear()
    res3 = await svc.get_job_detail(
        JobDetailRequest(security_id="sec-1", encrypt_job_id="jid-1", lid="l1", card_only=True)
    )
    assert res3.description == ""
    assert calls == ["card"]

    calls.clear()
    drv.card_mode = "risk"
    with pytest.raises(HTTPException) as exc_info:
        await svc.get_job_detail(
            JobDetailRequest(security_id="sec-1", encrypt_job_id="jid-1", lid="l1")
        )
    assert exc_info.value.status_code == 423
    assert calls == ["card"]

    sleeps: list[float] = []
    now_clock = [10.0]

    async def _fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        now_clock[0] += sec

    rt = RequestThrottle(
        delay_min=3.5,
        delay_max=6.5,
        detail_delay_min=8.0,
        detail_delay_max=14.0,
        batch_min_count=10,
        batch_max_count=10,
        sleep_fn=_fake_sleep,
        monotonic_fn=lambda: now_clock[0],
        uniform_fn=lambda a, _b: a,
        randint_fn=lambda a, _b: a,
    )
    await rt.run(lambda: asyncio.sleep(0), profile="default")
    await rt.run(lambda: asyncio.sleep(0), profile="default")
    await rt.run(lambda: asyncio.sleep(0), profile="detail")
    assert sleeps == [3.5, 8.0]


# 验证 BOSS Playwright UI 驱动：列表点击卡片 + 被动抓包 + DOM 回退 + 滑块/code 37 自动落锁
async def test_boss_driver_uses_dom_click_and_trips_risk_lock(tmp_path: Path) -> None:
    recorded_actions: list[list[dict]] = []
    mode = {"step": "search_dom"}

    class _UiPage:
        url = "https://www.zhipin.com/web/geek/jobs"

        async def interact(self, actions, *, capture_url_patterns=None, **kwargs):
            _ = (capture_url_patterns, kwargs)
            recorded_actions.append(list(actions))
            if mode["step"] == "search_dom":
                return {
                    "ok": True,
                    "url": "https://www.zhipin.com/web/geek/jobs?query=Python",
                    "results": [
                        {"step": 0},
                        {"step": 1},
                        {"step": 2},
                        {"step": 3},
                        {"step": 4},
                        {"step": 5},
                        {"step": 6},
                        {
                            "step": 7,
                            "result": {
                                "href": "https://www.zhipin.com/web/geek/jobs",
                                "hasSlider": False,
                                "snippet": "",
                            },
                        },
                        {
                            "step": 8,
                            "result": {
                                "hasMore": True,
                                "items": [
                                    {
                                        "encryptJobId": "jid-dom",
                                        "securityId": "sec-dom",
                                        "lid": "lid-dom",
                                        "jobName": "硬件测试工程师",
                                        "salaryDesc": "15-20K",
                                        "cityName": "深圳",
                                    }
                                ],
                            },
                        },
                    ],
                    "captured_responses": [],
                }
            if mode["step"] == "card_probe":
                return {
                    "ok": True,
                    "url": "https://www.zhipin.com/web/geek/jobs",
                    "results": [
                        {"step": 0},
                        {"step": 1, "result": {"found": True, "href": "/job_detail/jid-dom.html"}},
                        {"step": 2, "result": {"href": "https://www.zhipin.com/web/geek/jobs"}},
                    ],
                }
            if mode["step"] == "card_click":
                return {
                    "ok": True,
                    "url": "https://www.zhipin.com/web/geek/jobs",
                    "results": [
                        {"step": 0},
                        {"step": 1},
                        {"step": 2},
                        {"step": 3},
                        {"step": 4},
                        {"step": 5, "result": {"href": "https://www.zhipin.com/web/geek/jobs"}},
                        {"step": 6, "result": None},
                    ],
                    "captured_responses": [
                        {
                            "url": (
                                "https://www.zhipin.com/wapi/zpgeek/job/card.json"
                                "?securityId=sec-dom"
                            ),
                            "status": 200,
                            "json": {
                                "code": 0,
                                "zpData": {"jobCard": {"postDescription": "双休JD"}},
                            },
                        }
                    ],
                }
            return {
                "ok": True,
                "url": "https://www.zhipin.com/web/common/error.html?code=37",
                "results": [
                    {"step": 0},
                    {"step": 1},
                    {"step": 2},
                    {"step": 3},
                    {"step": 4},
                    {"step": 5},
                    {
                        "step": 6,
                        "result": {
                            "href": "https://www.zhipin.com/web/geek/jobs",
                            "hasSlider": True,
                            "snippet": "安全验证",
                        },
                    },
                    {"step": 7, "result": None},
                ],
                "captured_responses": [],
            }

    class _UiBrowser:
        def is_worker_ready(self) -> bool:
            return True

        def worker_url(self) -> str:
            return "https://www.zhipin.com/web/geek/jobs"

        async def ensure_worker_page(self) -> _UiPage:
            return _UiPage()

        async def get_zhipin_cookies(self) -> list[dict]:
            return [{"name": "wt2", "value": "1"}, {"name": "__zp_stoken__", "value": "abc"}]

        def record_worker_request(self) -> None:
            pass

    fast_throttle = RequestThrottle(
        delay_min=0.0,
        delay_max=0.0,
        detail_delay_min=0.0,
        detail_delay_max=0.0,
        batch_min_count=10,
        batch_max_count=10,
    )
    drv = BossDriver(_UiBrowser(), fast_throttle, data_dir=tmp_path)

    sr = await drv.search_jobs_page({"query": "硬件测试工程师", "city": "101280600", "page": 1})
    assert sr["zpData"]["_source"] == "dom"
    assert sr["zpData"]["jobList"][0]["encryptJobId"] == "jid-dom"
    assert any(a["type"] == "goto" for a in recorded_actions[0])

    orig_interact = _UiPage.interact

    async def _card_interact(self, actions, **kwargs):
        if any(a.get("type") == "click" for a in actions):
            mode["step"] = "card_click"
        else:
            mode["step"] = "card_probe"
        return await orig_interact(self, actions, **kwargs)

    _UiPage.interact = _card_interact  # type: ignore[method-assign]
    try:
        card_res = await drv.fetch_job_card("sec-dom", "lid-dom")
        assert card_res["zpData"]["jobCard"]["postDescription"] == "双休JD"
    finally:
        _UiPage.interact = orig_interact  # type: ignore[method-assign]

    mode["step"] = "risk_slider"
    with pytest.raises(RiskLockActiveError):
        await drv.fetch_job_detail("jid-dom")
    assert (tmp_path / "risk_lock.json").is_file()
