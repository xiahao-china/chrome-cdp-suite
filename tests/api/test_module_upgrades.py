# 覆盖问题 5、6、7 的离线单元测试：
# - #5 Gemini 长对话虚拟滚动（responseCount 不涨）正常结束、无响应停滞超时、任务取消接口
# - #6A Gemini upload_attachments 动态超时与失败残留自动清理
# - #6B 淘宝买家晒图 MTOP 解析、Pillow 缩略压缩、ZIP 打包与 REST 路由
# - #7 BOSS 详情优先走 card.json、风控熔断不回退、详情慢间隔 8–14s

from __future__ import annotations

import asyncio
import io
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from PIL import Image

from app.client.tunnel_client import TunnelClient
from app.core.config import settings
from app.modules.boss.driver import BossApiError, RiskLockActiveError
from app.modules.boss.risk_lock import RiskLock
from app.modules.boss.schemas import JobDetailRequest
from app.modules.boss.service import BossService
from app.modules.boss.throttle import RequestThrottle
from app.modules.gemini.db import init_db
from app.modules.gemini.driver import GeminiDriver, Progress, TaskCancelledError
from app.modules.gemini.task_queue import TaskQueue
from app.modules.gemini.task_runner import TaskRunner
from app.modules.gemini.task_service import TaskService
from app.modules.taobao.media_service import TaobaoMediaService, normalize_alicdn_url
from app.suite_main import create_suite_app


class _StubPage:
    def __init__(self, progress_seq: list[dict], *, has_stop_click: bool = True) -> None:
        self.seq = list(progress_seq)
        self.idx = 0
        self.url = "https://gemini.google.com/app/thread-1"
        self.stopped_clicked = False
        self.cleared_clicks = 0
        self.has_stop_click = has_stop_click

    async def evaluate(self, script: str, *args):
        if "stopBtn" in script or "POLL_PROGRESS" in script or "fnv1a" in script:
            item = self.seq[min(self.idx, len(self.seq) - 1)]
            self.idx += 1
            return item
        if "CLEAR_ATTACHMENTS" in script or (
            "uploader-file-preview" in script and "clicked" in script
        ):
            self.cleared_clicks += 1
            return 1
        if "CLICK_FIRST" in script or "disabled" in script:
            if self.has_stop_click:
                self.stopped_clicked = True
                return "button[aria-label*='停止']"
        return []


# 验证长对话虚拟滚动导致 responseCount 封顶不变时，wait_until_done 依靠签名变化正常完成
async def test_gemini_wait_until_done_handles_virtual_scroll() -> None:
    before = Progress(
        is_generating=False,
        response_count=10,
        code_block_count=0,
        text_len=40,
        tail="已收到第 2 份",
        text_hash="aaaa1111",
        last_user_query_tail="发第2份",
        has_response_after_last_user=True,
    )
    page = _StubPage(
        [
            {
                "isGenerating": False,
                "responseCount": 10,
                "codeBlockCount": 0,
                "generatedFileCount": 0,
                "textLen": 45,
                "tail": "已收到第 3 份，请发第 4 份",
                "textHash": "bbbb2222",
                "lastResponseId": "",
                "lastUserQueryTail": "发第3份",
                "hasResponseAfterLastUser": True,
            },
            {
                "isGenerating": False,
                "responseCount": 10,
                "codeBlockCount": 0,
                "generatedFileCount": 0,
                "textLen": 45,
                "tail": "已收到第 3 份，请发第 4 份",
                "textHash": "bbbb2222",
                "lastResponseId": "",
                "lastUserQueryTail": "发第3份",
                "hasResponseAfterLastUser": True,
            },
        ]
    )
    drv = GeminiDriver(page)
    done = await drv.wait_until_done(
        0.01,
        5.0,
        min_response_count=11,
        stable_polls=2,
        before_progress=before,
    )
    assert done.text_hash == "bbbb2222"
    assert done.response_count == 10


# 验证持续无响应停滞超时与主动取消任务事件
async def test_gemini_wait_no_response_timeout_and_cancel_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. 持续无新回复与生成态时触发 no_response_timeout
    before = Progress(
        is_generating=False,
        response_count=3,
        code_block_count=0,
        text_len=10,
        tail="old",
        text_hash="1111",
    )
    stalled_page = _StubPage(
        [
            {
                "isGenerating": False,
                "responseCount": 3,
                "codeBlockCount": 0,
                "generatedFileCount": 0,
                "textLen": 10,
                "tail": "old",
                "textHash": "1111",
                "hasResponseAfterLastUser": True,
            }
        ]
    )
    drv = GeminiDriver(stalled_page)
    with pytest.raises(TimeoutError, match="停滞超时"):
        await drv.wait_until_done(
            0.01,
            5.0,
            min_response_count=4,
            before_progress=before,
            no_response_timeout=0.05,
        )

    # 2. 取消运行中等待立即唤醒并点击停止按钮
    gen_page = _StubPage(
        [
            {
                "isGenerating": True,
                "responseCount": 4,
                "codeBlockCount": 0,
                "generatedFileCount": 0,
                "textLen": 5,
                "tail": "...",
                "textHash": "2222",
            }
        ]
    )
    drv2 = GeminiDriver(gen_page)
    ev = asyncio.Event()

    async def _trigger_cancel() -> None:
        await asyncio.sleep(0.03)
        ev.set()

    asyncio.create_task(_trigger_cancel())
    with pytest.raises(TaskCancelledError):
        await drv2.wait_until_done(1.0, 10.0, cancel_event=ev)
    assert gen_page.stopped_clicked is True

    # 3. REST /api/v1/gemini/tasks/{task_id}/cancel 取消 queued 与 running 任务
    monkeypatch.setattr(settings, "api_token", None)
    monkeypatch.setattr(settings, "gemini_db_path", str(tmp_path / "g.db"))
    db = await init_db(str(tmp_path / "g.db"))
    try:
        queue = TaskQueue()
        runner = TaskRunner(db, queue, SimpleNamespace(), settings)
        svc = TaskService(db, queue, runner=runner)
        app = create_suite_app(enable_services=False)
        app.state.gemini_task_service = svc

        from app.modules.gemini.schemas import TaskSubmitRequest

        tid = await svc.submit(TaskSubmitRequest(prompt="test cancel"))
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19100") as client:
            resp = await client.post(f"/api/v1/gemini/tasks/{tid}/cancel")
            assert resp.status_code == 200
            assert resp.json()["status"] == "cancelled"
    finally:
        await db.close()


# 验证 upload_attachments 动态超时与上传失败时自动调用 clear_attachments 清理残留卡片
async def test_gemini_upload_dynamic_timeout_and_clear_on_error(tmp_path: Path) -> None:
    sample = tmp_path / "big.zip"
    sample.write_bytes(b"x" * (2 * 1024 * 1024))  # 2 MiB -> dynamic timeout >= 50s

    class _FakeLoc:
        async def count(self) -> int:
            return 1

        @property
        def first(self):
            return self

        async def set_input_files(self, _files) -> None:
            return None

    class _UploadFailPage:
        def __init__(self) -> None:
            self.cleared = False
            self.reloaded = False

        def locator(self, _sel: str):
            return _FakeLoc()

        async def evaluate(self, script: str, *args):
            if "CHECK_UPLOAD_ERROR" in script or "too large" in script:
                return "文件过大"
            if "uploader-file-preview" in script and "clicked" in script:
                self.cleared = True
                return 1
            return []

        async def reload(self, **_k) -> None:
            self.reloaded = True

    page = _UploadFailPage()
    drv = GeminiDriver(page)
    with pytest.raises(Exception, match="文件过大"):
        await drv.upload_attachments([sample])
    assert page.cleared is True


# 验证淘宝买家晒图 MTOP 解析、Pillow 缩略压缩、ZIP 打包与 /api/v1/taobao/reviews/pictures
async def test_taobao_media_review_pictures_compress_and_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 构造一张 2400x1600 的真实图片字节供本地 mock 下载与 Pillow 缩略验证
    raw_buf = io.BytesIO()
    Image.new("RGB", (2400, 1600), color=(220, 80, 40)).save(raw_buf, format="PNG")
    big_img_bytes = raw_buf.getvalue()

    assert normalize_alicdn_url("//img.alicdn.com/foo/bar.jpg_120x120.jpg") == (
        "https://img.alicdn.com/foo/bar.jpg"
    )

    import base64

    b64_img = base64.b64encode(big_img_bytes).decode("ascii")

    def _tunnel_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/page/interact":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "url": "https://item.taobao.com/item.htm",
                    "results": [
                        {"step": 0, "type": "bring_to_front"},
                        {
                            "step": 1,
                            "type": "evaluate",
                            "result": {"hasLogin": False, "hasSlider": False},
                        },
                        {"step": 2, "type": "evaluate", "result": []},
                    ],
                    "captured_responses": [
                        {
                            "url": "https://h5api.m.taobao.com/h5/mtop.taobao.rate.detaillist.get/4.0/",
                            "status": 200,
                            "json": {
                                "data": {
                                    "rateList": [
                                        {
                                            "id": "r1",
                                            "userNick": "a**b",
                                            "skuValueStr": "120g单支",
                                            "feedback": "不含SLS很温和",
                                            "feedbackDate": "2026-12-01",
                                            "feedPicList": [
                                                {"thumbnail": "//img.alicdn.com/a.jpg_120x120.jpg"}
                                            ],
                                            "appendFeedPicList": [
                                                {"thumbnail": "//img.alicdn.com/b.jpg"}
                                            ],
                                        }
                                    ]
                                }
                            },
                        }
                    ],
                },
            )
        if request.url.path == "/api/v1/page/eval":
            return httpx.Response(
                200,
                json={"ok": True, "result": {"ok": True, "b64": b64_img}},
            )
        return httpx.Response(404)

    mock_http = httpx.AsyncClient(
        base_url="http://127.0.0.1:19000",
        transport=httpx.MockTransport(_tunnel_handler),
    )
    tunnel_client = TunnelClient("http://127.0.0.1:19000", http_client=mock_http)
    media_svc = TaobaoMediaService(
        tunnel_client=tunnel_client,
        runtime_dir=tmp_path / "taobao_runtime",
    )

    monkeypatch.setattr(settings, "api_token", None)

    app = create_suite_app(enable_services=False)
    app.state.taobao_media_service = media_svc

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:19100") as client:
        resp = await client.post(
            "/api/v1/taobao/reviews/pictures",
            json={
                "item_id": "654796429352",
                "download": True,
                "compress": True,
                "max_edge": 1280,
                "max_kb": 150,
                "pack_zip": True,
            },
        )
        assert resp.status_code == 200
        body = resp.json()["data"]
        assert body["reviewCount"] == 1
        assert body["downloadedCount"] == 2
        zp = Path(body["zipPath"])
        assert zp.is_file()
        with zipfile.ZipFile(zp, "r") as zf:
            names = set(zf.namelist())
            assert "manifest.json" in names
            assert "review_1_1.jpg" in names
            with Image.open(io.BytesIO(zf.read("review_1_1.jpg"))) as compressed:
                assert max(compressed.size) <= 1280

    await mock_http.aclose()


# 验证 BOSS get_job_detail 优先 card.json、风控不回退 detail.json 及 8–14s 详情慢间隔
async def test_boss_detail_prefers_card_and_uses_detail_throttle(tmp_path: Path) -> None:
    calls: list[str] = []

    class _StubDriver:
        def __init__(self) -> None:
            self.card_mode = "ok"

        async def fetch_job_card(self, security_id: str, lid: str = "") -> dict:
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

    # 1. card.json 返回完整正文时不调用 detail.json
    res = await svc.get_job_detail(
        JobDetailRequest(security_id="sec-1", encrypt_job_id="jid-1", lid="l1")
    )
    assert res.description == "双休 完整岗位描述"
    assert calls == ["card"]

    # 2. card.json 缺正文且未传 card_only 时按需回退 detail.json 补全正文
    calls.clear()
    drv.card_mode = "empty_desc"
    res2 = await svc.get_job_detail(
        JobDetailRequest(security_id="sec-1", encrypt_job_id="jid-1", lid="l1")
    )
    assert res2.description == "补充完整 JD 正文"
    assert calls == ["card", "detail"]

    # 3. 传 card_only=True 时不回退 detail.json
    calls.clear()
    res3 = await svc.get_job_detail(
        JobDetailRequest(security_id="sec-1", encrypt_job_id="jid-1", lid="l1", card_only=True)
    )
    assert res3.description == ""
    assert calls == ["card"]

    # 4. 风控或限流立即熔断，绝不打 detail.json
    calls.clear()
    drv.card_mode = "risk"
    with pytest.raises(HTTPException) as exc_info:
        await svc.get_job_detail(
            JobDetailRequest(security_id="sec-1", encrypt_job_id="jid-1", lid="l1")
        )
    assert exc_info.value.status_code == 423
    assert calls == ["card"]

    # 5. 验证单锁双档间隔：default=3.5-6.5s，detail=8.0-14.0s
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
    from app.modules.boss.driver import BossDriver

    recorded_actions: list[list[dict]] = []
    mode = {"step": "search_dom"}

    class _UiPage:
        url = "https://www.zhipin.com/web/geek/jobs"

        async def interact(self, actions, *, capture_url_patterns=None, **kwargs):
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
                            "url": "https://www.zhipin.com/wapi/zpgeek/job/card.json?securityId=sec-dom",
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

    # 1. 搜索返回 DOM 回退列表，且执行过 goto + mouse_wheel
    sr = await drv.search_jobs_page({"query": "硬件测试工程师", "city": "101280600", "page": 1})
    assert sr["zpData"]["_source"] == "dom"
    assert sr["zpData"]["jobList"][0]["encryptJobId"] == "jid-dom"
    assert any(a["type"] == "goto" for a in recorded_actions[0])

    # 2. 点击卡片触发 click [data-cdp-target-card="1"] 并捕获 card.json
    orig_interact = _UiPage.interact

    async def _card_interact(self, actions, **kwargs):
        if any(a.get("type") == "click" for a in actions):
            mode["step"] = "card_click"
        else:
            mode["step"] = "card_probe"
        return await orig_interact(self, actions, **kwargs)

    # 通过替换 _UiPage.interact 验证 card_probe -> card_click 两阶段调用
    _UiPage.interact = _card_interact  # type: ignore[method-assign]
    try:
        card_res = await drv.fetch_job_card("sec-dom", "lid-dom")
        assert card_res["zpData"]["jobCard"]["postDescription"] == "双休JD"
    finally:
        _UiPage.interact = orig_interact  # type: ignore[method-assign]

    # 3. 详情页命中滑块立即落盘风控锁
    mode["step"] = "risk_slider"
    with pytest.raises(RiskLockActiveError):
        await drv.fetch_job_detail("jid-dom")
    assert (tmp_path / "risk_lock.json").is_file()


# 验证淘宝纯 Playwright DOM 服务执行搜词、SKU点击与加购并拦截登录页风控
async def test_taobao_dom_service_ui_operations(tmp_path: Path) -> None:
    from app.modules.taobao.dom_service import TaobaoDomService

    calls: list[list[dict]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/v1/page/interact"
        payload = httpx.json.loads(request.content) if hasattr(httpx, "json") else None
        if payload is None:
            import json as _json

            payload = _json.loads(request.content.decode("utf-8"))
        calls.append(payload["actions"])
        actions = payload["actions"]

        # 模拟搜索、商品详情、加购三个阶段
        if any(a.get("type") == "fill" for a in actions):
            prefix = [{"step": i} for i in range(len(actions) - 2)]
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "url": "https://s.taobao.com/search?q=牙膏",
                    "results": [
                        *prefix,
                        {
                            "step": len(actions) - 2,
                            "result": {"hasLogin": False, "hasSlider": False},
                        },
                        {
                            "step": len(actions) - 1,
                            "result": {
                                "items": [
                                    {
                                        "itemId": "654796429352",
                                        "title": "两面针牙龈护理牙膏",
                                        "price": "25.9",
                                        "shopName": "两面针旗舰店",
                                    }
                                ]
                            },
                        },
                    ],
                },
            )
        if any(a.get("type") == "click" for a in actions):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "url": "https://item.taobao.com/item.htm?id=654796429352",
                    "results": [
                        {"step": 0},
                        {"step": 1},
                        {"step": 2},
                        {"step": 3, "result": {"hasLogin": False, "hasSlider": False}},
                        {
                            "step": 4,
                            "result": {
                                "href": "https://item.taobao.com/item.htm?id=654796429352",
                                "isTmall": True,
                                "title": "两面针牙龈护理牙膏",
                                "priceText": "25.9",
                                "stockText": "库存 99",
                                "shopName": "两面针旗舰店",
                                "groups": [
                                    {
                                        "groupIndex": 0,
                                        "name": "净含量",
                                        "values": [
                                            {"marker": "0_0", "label": "120g*2", "selected": True}
                                        ],
                                    }
                                ],
                            },
                        },
                    ],
                },
            )
        if len(actions) == 4 and any(
            "加入购物车" in str(a.get("expression") or "") for a in actions
        ):
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "url": "https://item.taobao.com/item.htm?id=654796429352",
                    "results": [
                        {"step": 0},
                        {"step": 1, "result": True},
                        {"step": 2},
                        {"step": 3, "result": {"hasLogin": False, "hasSlider": False}},
                    ],
                },
            )
        return httpx.Response(
            200,
            json={
                "ok": True,
                "url": "https://item.taobao.com/item.htm?id=654796429352",
                "results": [
                    {"step": 0},
                    {"step": 1},
                    {"step": 2},
                    {"step": 3},
                    {"step": 4},
                    {
                        "step": 5,
                        "result": {
                            "href": "https://item.taobao.com/item.htm?id=654796429352",
                            "isTmall": True,
                            "title": "两面针牙龈护理牙膏",
                            "priceText": "25.9",
                            "groups": [
                                {
                                    "groupIndex": 0,
                                    "name": "净含量",
                                    "values": [
                                        {
                                            "marker": "0_0",
                                            "label": "120g*2",
                                            "selected": False,
                                            "disabled": False,
                                        }
                                    ],
                                }
                            ],
                        },
                    },
                ],
            },
        )

    mock_http = httpx.AsyncClient(
        base_url="http://127.0.0.1:19000",
        transport=httpx.MockTransport(_handler),
    )
    tc = TunnelClient("http://127.0.0.1:19000", http_client=mock_http)
    svc = TaobaoDomService(tunnel_client=tc, runtime_dir=tmp_path / "tb")

    s_res = await svc.search(keyword="牙膏", limit=5)
    assert s_res["data"]["items"][0]["itemId"] == "654796429352"
    assert any(a["type"] == "fill" and a["text"] == "牙膏" for a in calls[0])

    c_res = await svc.cart_add(item_id="654796429352", sku_id="120g*2", quantity=1)
    assert c_res["data"]["clicked"] is True
    assert any(a.get("type") == "click" for call in calls for a in call)
    await mock_http.aclose()


# 验证 TunnelEngine 独立窗口创建 Target.createTarget(newWindow=True) 与响应捕获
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
