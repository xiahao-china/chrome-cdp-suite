# -*- coding: utf-8 -*-
"""CDP 常驻守护进程 v3 —— taobao-script-search 持久化混合传输层后端。

架构：
  CLI (taobao.mjs / bin) --HTTP(127.0.0.1:19222)--> 本守护进程 --CDP WS(持久长连接)--> 真实 Chrome
  - /mtop     : 在淘宝/天猫常驻页上下文调 window.lib.mtop.request（Baxia 自动注入 bx-*，真实 TLS 指纹）
  - /fetch    : page/xhr 双模式代理（店铺页、asynSearch、价格字体等）
  - /cookie   : 读取常驻页 document.cookie（供 CLI 取 _tb_token_ 等）
  - /health   : 就绪状态与诊断信息（pid / cdp_mode / ws_connected / pages）
  - /shutdown : 优雅退出（仅关闭自建 worker 页，绝不调用 browser.close()）

启动与管理：
  - 默认无参启动 : 无锁防重检查（.runtime/cdp-daemon.pid + Win32 进程扫描），已在跑则提示并退出码 0；
                   未运行则以后台无窗口进程（--serve）拉起，日志写 .runtime/cdp-daemon.log，
                   待 HTTP 19222 就绪后自退出。
  - --foreground : 前台阻塞运行（实时输出控制台日志，仍遵守防重标记）
  - --status     : 查看后台运行状态与健康诊断
  - --stop       : 优雅停止后台实例并清理标记
  - --no-pause   : 失败或结束时不等待按键/短暂停留
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import signal
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# 允许以 `python tools/cdp_daemon.py` 直接运行并导入同目录小模块
_TOOLS_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _TOOLS_DIR.parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

from cdp_endpoint import is_tcp_listening, resolve_cdp_target
from cdp_instance import (
    RunningInstance,
    find_all_running_instances,
    find_existing_instance,
    is_process_alive,
    remove_pid_marker,
    resolve_runtime_paths,
    terminate_process,
    write_pid_marker,
)

# ── 运行配置与常量 ─────────────────────────────────────────────────────────────
HOST_BIND = os.environ.get("CDP_DAEMON_HOST", "127.0.0.1")
PORT = int(os.environ.get("CDP_DAEMON_PORT", "19222"))

WORK_PAGE_URL = "https://www.taobao.com/"
TMALL_SEED_URL = "https://detail.tmall.com/item.htm?id=764380714057"
PAGE_READY_TIMEOUT_S = 15
def _env_float(name: str, default: float, *aliases: str) -> float:
    for key in (name, *aliases):
        raw = os.environ.get(key)
        if raw is not None and raw.strip() != "":
            try:
                val = float(raw)
                if val >= 0:
                    return val
            except ValueError:
                pass
    return default


def _env_int(name: str, default: int, *aliases: str) -> int:
    for key in (name, *aliases):
        raw = os.environ.get(key)
        if raw is not None and raw.strip() != "":
            try:
                val = int(raw)
                if val >= 0:
                    return val
            except ValueError:
                pass
    return default


WORKER_MAX = 6                                # 懒加载 worker 页上限（LRU 淘汰）
PACE_MIN = _env_float("TAOBAO_PACE_MIN", 3.0)                                         # 常规读操作 3–5.5s
PACE_JITTER = _env_float("TAOBAO_PACE_JITTER", 2.5)
PACE_MIN_WRITE = _env_float("TAOBAO_PACE_MIN_SENSITIVE", 5.0, "TAOBAO_PACE_MIN_WRITE")      # 写操作与 orders 5–9s
PACE_JITTER_WRITE = _env_float("TAOBAO_PACE_JITTER_SENSITIVE", 4.0, "TAOBAO_PACE_JITTER_WRITE")
COOLDOWN_MIN_REQS = _env_int("TAOBAO_COOLDOWN_MIN_REQS", 12)                          # 每连续 12–15 次请求冷却一次
COOLDOWN_MAX_REQS = _env_int("TAOBAO_COOLDOWN_MAX_REQS", 15)
COOLDOWN_MIN_S = _env_float("TAOBAO_COOLDOWN_MIN_S", 15.0)                            # 冷却休息 15–30s
COOLDOWN_MAX_S = _env_float("TAOBAO_COOLDOWN_MAX_S", 30.0)
WORKER_MAX_REQUESTS = _env_int("TAOBAO_WORKER_MAX_REQUESTS", 40)                      # 单 worker 页换血请求上限
WORKER_MAX_AGE_S = _env_float("TAOBAO_WORKER_MAX_AGE_S", 3000.0)                      # 单 worker 页换血存活上限（50 分钟）


def is_sensitive_request(method: str = "GET", *, api: str = "", url: str = "") -> bool:
    """判断是否为写操作或高权重隐私接口（cart-add / cart-remove / orders 翻页）。"""
    if str(method).upper() == "POST":
        return True
    api_l = str(api).lower()
    if any(k in api_l for k in ("addbag", "update.bag", "queryboughtlist")):
        return True
    url_l = str(url).lower()
    if any(k in url_l for k in ("buyertrade.taobao.com", "list_bought_items")):
        return True
    return False

_MAX_LOG_BYTES = 5 * 1024 * 1024              # 后台日志轮转阈值 5 MiB
_CDP_CONNECT_TIMEOUT_MS = 180_000             # 首次允许弹窗窗口 180s
_CDP_RECONNECT_TIMEOUT_MS = 60_000            # 断线自动重连窗口 60s
_BG_READY_TIMEOUT_SEC = 195.0                 # 略大于首次 CDP 授权窗口，确保能等到 19222 就绪

MTOP_EVAL_JS = r"""
async (payload) => {
  const {
    api,
    v = '1.0',
    data = {},
    method = 'GET',
    needLogin = false,
    timeoutMs = 15000,
    extraParams = {}
  } = payload;

  if (!window.lib || !window.lib.mtop || typeof window.lib.mtop.request !== 'function') {
    return {
      ok: false,
      error_type: 'NO_MTOP_SDK',
      ret: [],
      data: null,
      error_message: 'window.lib.mtop.request is not available on current page'
    };
  }

  const isPost = String(method).toUpperCase() === 'POST';

  const reqParams = {
    api,
    v,
    data: typeof data === 'string' ? JSON.parse(data) : data,
    type: isPost ? 'POST' : 'GET',
    dataType: isPost ? 'originaljson' : 'jsonp',
    ecode: needLogin ? 1 : 0,
    sessionOption: 'AutoLoginOnly',
    H5Request: true,
    timeout: timeoutMs,
    ...extraParams
  };

  if (needLogin) {
    reqParams.needLogin = true;
    reqParams.LoginRequest = true;
  }

  let timer;
  const timeoutPromise = new Promise((resolve) => {
    timer = setTimeout(() => {
      resolve({
        ok: false,
        error_type: 'TIMEOUT',
        ret: [],
        data: null,
        error_message: `mtop.request timed out after ${timeoutMs}ms`
      });
    }, timeoutMs + 1000);
  });

  const mtopPromise = Promise.resolve()
    .then(() => window.lib.mtop.request(reqParams))
    .then((res) => {
      const ret = Array.isArray(res?.ret) ? res.ret : [];
      // 与 CLI 侧同口径：取 :: 前段判定（兼容裸 "SUCCESS" 无前缀的接口）
      const isSuccess = ret.some((r) => String(r).split('::')[0] === 'SUCCESS');
      return {
        ok: isSuccess,
        error_type: isSuccess ? null : 'MTOP_RET_ERROR',
        ret,
        data: res?.data ?? null,
        error_message: isSuccess ? null : ret.join(' | ')
      };
    })
    .catch((err) => {
      const ret = Array.isArray(err?.ret) ? err.ret : [];
      const msg = ret.length > 0
        ? ret.join(' | ')
        : (err?.message || String(err));
      return {
        ok: false,
        error_type: ret.length > 0 ? 'MTOP_RET_ERROR' : 'JS_EXCEPTION',
        ret,
        data: err?.data ?? null,
        error_message: msg
      };
    });

  try {
    return await Promise.race([mtopPromise, timeoutPromise]);
  } finally {
    clearTimeout(timer);
  }
}
"""

READY_EVAL_JS = r"""
() => ({
  hasMtop: Boolean(window.lib && window.lib.mtop && typeof window.lib.mtop.request === 'function'),
  hasToken: document.cookie.includes('_m_h5_tk='),
  hasBaxia: Boolean(window.__baxia__ || window.baxiaCommon || window.AWSC),
  loggedIn: document.cookie.includes('unb=') || document.cookie.includes('tracknick='),
  cookie: document.cookie,
  url: location.href,
  webdriver: navigator.webdriver
})
"""


@dataclass
class WorkerMeta:
    created_at: float
    requests: int = 0


class WorkerPages:
    """按 origin 管理 worker 标签页；全部由本进程 new_page() 创建，绝不碰用户既有页面。
    支持按请求数（max_requests）与存活时长（max_age_s）定期自然换血，刷新 et_f.js/baxia/isg。
    """

    def __init__(
        self,
        ctx: Any,
        *,
        max_requests: int | None = None,
        max_age_s: float | None = None,
    ) -> None:
        self.ctx = ctx
        self.pages: dict[str, Any] = {}       # origin -> page
        self.order: list[str] = []            # LRU 序
        self.meta: dict[str, WorkerMeta] = {} # origin -> WorkerMeta
        self.max_requests = WORKER_MAX_REQUESTS if max_requests is None else max_requests
        self.max_age_s = WORKER_MAX_AGE_S if max_age_s is None else max_age_s
        self.refresh_count = 0

    async def _safe_close_page(self, page: Any) -> None:
        if page is None:
            return
        with suppress(Exception):
            if page.is_closed():
                return
            # 防止关闭 Windows Chrome 最后一个标签页导致整个浏览器退出
            open_pages = [p for p in self.ctx.pages if not p.is_closed()]
            if len(open_pages) <= 1:
                await self.ctx.new_page()
            await page.close()

    async def _close_lru(self) -> None:
        while len(self.pages) >= WORKER_MAX and self.order:
            old = self.order.pop(0)
            page = self.pages.pop(old, None)
            self.meta.pop(old, None)
            await self._safe_close_page(page)

    def _needs_refresh(self, origin: str, now: float) -> tuple[bool, str]:
        info = self.meta.get(origin)
        if info is None:
            return False, ""
        age_s = max(0.0, now - info.created_at)
        if self.max_requests > 0 and info.requests >= self.max_requests:
            return True, f"requests={info.requests}/{self.max_requests}"
        if self.max_age_s > 0 and age_s >= self.max_age_s:
            return True, f"age={int(age_s)}s/{int(self.max_age_s)}s"
        return False, ""

    async def ensure(self, url: str, purpose: str, *, count_request: bool = True) -> tuple[Any, str, bool]:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        now = time.time()
        page = self.pages.get(origin)
        if page is not None and not page.is_closed():
            should_refresh, reason = self._needs_refresh(origin, now)
            if should_refresh:
                print(f"[daemon] worker[{origin}] refreshing ({reason}, {purpose})", flush=True)
                self.pages.pop(origin, None)
                self.meta.pop(origin, None)
                if origin in self.order:
                    self.order.remove(origin)
                await self._safe_close_page(page)
                self.refresh_count += 1
            else:
                if origin in self.order:
                    self.order.remove(origin)
                self.order.append(origin)
                if origin not in self.meta:
                    self.meta[origin] = WorkerMeta(created_at=now, requests=0)
                if count_request:
                    self.meta[origin].requests += 1
                return page, origin, False
        if origin in self.pages:
            self.pages.pop(origin, None)
            self.meta.pop(origin, None)
            if origin in self.order:
                self.order.remove(origin)
        await self._close_lru()
        page = await self.ctx.new_page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception:
            # 页面加载失败（登录墙/超时）不阻断：上下文已在目标 origin，fetch/cookie 仍可用
            pass
        self.pages[origin] = page
        self.order.append(origin)
        self.meta[origin] = WorkerMeta(created_at=time.time(), requests=1 if count_request else 0)
        print(f"[daemon] worker[{origin}] created ({purpose}) -> {page.url[:70]}", flush=True)
        return page, origin, True

    async def close_all(self) -> None:
        for _, page in list(self.pages.items()):
            await self._safe_close_page(page)
        self.pages.clear()
        self.order.clear()
        self.meta.clear()


class Daemon:
    def __init__(
        self,
        *,
        host: str = HOST_BIND,
        port: int = PORT,
        marker_path: Path | None = None,
        log_path: Path | None = None,
        run_mode: str = "foreground",
    ) -> None:
        self.host = host
        self.port = port
        self.marker_path = marker_path
        self.log_path = log_path
        self.run_mode = run_mode

        self._pw: Any = None
        self.browser: Any = None
        self.ctx: Any = None
        self.workers: WorkerPages | None = None
        self.cdp_mode: str | None = None
        self.cdp_target: str | None = None

        self.lock = asyncio.Lock()          # 全局单并发（限速 + worker 池互斥）
        self._connect_lock = asyncio.Lock() # CDP 连接与重连串行锁
        self.pace_min = PACE_MIN
        self.pace_jitter = PACE_JITTER
        self.pace_sensitive_min = PACE_MIN_WRITE
        self.pace_sensitive_jitter = PACE_JITTER_WRITE
        self.cooldown_min_reqs = COOLDOWN_MIN_REQS
        self.cooldown_max_reqs = max(COOLDOWN_MIN_REQS, COOLDOWN_MAX_REQS)
        self.cooldown_min_s = COOLDOWN_MIN_S
        self.cooldown_max_s = max(COOLDOWN_MIN_S, COOLDOWN_MAX_S)
        self.last_request_at = 0.0
        self._window_reqs = 0
        self._window_limit = self._next_window_limit()
        self._cooldown_count = 0
        self.started_at = time.time()
        self.mtop_count = 0
        self.fetch_count = 0
        self.stop = False

    def _next_window_limit(self) -> int:
        if self.cooldown_min_reqs <= 0:
            return 0
        return random.randint(self.cooldown_min_reqs, max(self.cooldown_min_reqs, self.cooldown_max_reqs))

    async def _interruptible_sleep(self, duration: float) -> None:
        if duration <= 0:
            return
        deadline = time.monotonic() + duration
        while True:
            if self.stop:
                raise asyncio.CancelledError("daemon stopping")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            await asyncio.sleep(min(0.5, remaining))

    # ── CDP 连接保活与断线自动重连 ──
    def _is_ws_connected(self) -> bool:
        if self.browser is None:
            return False
        is_conn = getattr(self.browser, "is_connected", None)
        if callable(is_conn):
            try:
                return bool(is_conn())
            except Exception:
                return False
        return not getattr(self.browser, "closed", False)

    async def _reset_disconnected_state(self) -> None:
        """清理失效连接状态与 Playwright driver；绝不调用 browser.close() 以免关闭用户 Chrome。"""
        pw, self._pw = self._pw, None
        self.browser = None
        self.ctx = None
        self.workers = None
        if pw is not None:
            with suppress(Exception):
                await pw.stop()

    async def _connect_cdp(self, *, is_reconnect: bool = False) -> None:
        from playwright.async_api import async_playwright

        async with self._connect_lock:
            if self._is_ws_connected() and self.ctx is not None and self.workers is not None:
                return
            if self._pw is not None or self.browser is not None:
                await self._reset_disconnected_state()

            cdp_mode, target = resolve_cdp_target()
            timeout_ms = _CDP_RECONNECT_TIMEOUT_MS if is_reconnect else _CDP_CONNECT_TIMEOUT_MS
            action = "reconnecting" if is_reconnect else "connecting"
            print(f"[daemon] {action} ({cdp_mode}) -> {target}", flush=True)
            if cdp_mode == "active_port" and not is_reconnect:
                print(">>> 若 Chrome 弹出「允许远程调试吗？」，请点击「允许 / Allow」（此连接常驻，之后零弹窗）", flush=True)

            pw = await async_playwright().start()
            try:
                browser = await pw.chromium.connect_over_cdp(target, timeout=timeout_ms)
                if not browser.contexts:
                    raise RuntimeError("已连接 Chrome CDP，但未发现任何可用 BrowserContext")
                ctx = browser.contexts[0]
            except Exception:
                with suppress(Exception):
                    await pw.stop()
                raise

            self._pw = pw
            self.browser = browser
            self.ctx = ctx
            self.workers = WorkerPages(ctx)
            self.cdp_mode = cdp_mode
            self.cdp_target = target
            print(f"[daemon] CONNECTED (mode={cdp_mode})", flush=True)

            if self.marker_path is not None and self.log_path is not None:
                with suppress(Exception):
                    write_pid_marker(
                        self.marker_path,
                        mode=self.run_mode,
                        host=self.host,
                        port=self.port,
                        log_file=self.log_path,
                        cdp_mode=self.cdp_mode,
                    )

    async def ensure_connected(self) -> None:
        if self._is_ws_connected() and self.ctx is not None and self.workers is not None:
            return
        print("[daemon] 检测到 Chrome CDP 连接已断开，尝试自动重连...", flush=True)
        await self._connect_cdp(is_reconnect=True)

    # ── 分段冷却限速护栏（读 3–5.5s / 写与 orders 5–9s / 连续 12–15 次冷却 15–30s）──
    async def _pace(self, is_sensitive: bool = False) -> None:
        now = time.time()
        # 若自然空闲已超过完整冷却上限，重置连续窗口计数，避免无谓人工休息
        if (
            self.last_request_at > 0
            and self.cooldown_max_s > 0
            and (now - self.last_request_at) >= self.cooldown_max_s
        ):
            self._window_reqs = 0

        if self._window_limit > 0 and self._window_reqs >= self._window_limit:
            rest = random.uniform(self.cooldown_min_s, max(self.cooldown_min_s, self.cooldown_max_s))
            print(
                f"[daemon] cooldown: 连续 {self._window_reqs} 次请求达到阈值"
                f"（{self._window_limit}），冷却休息 {rest:.1f}s...",
                flush=True,
            )
            await self._interruptible_sleep(rest)
            self._cooldown_count += 1
            self._window_limit = self._next_window_limit()
            self._window_reqs = 1
            self.last_request_at = time.time()
            return

        gap = (
            random.uniform(self.pace_sensitive_min, self.pace_sensitive_min + self.pace_sensitive_jitter)
            if is_sensitive
            else random.uniform(self.pace_min, self.pace_min + self.pace_jitter)
        )
        if self.last_request_at > 0:
            wait = self.last_request_at + gap - now
            if wait > 0:
                await self._interruptible_sleep(wait)
        self.last_request_at = time.time()
        self._window_reqs += 1

    # ── 就绪检查 ──
    async def _ensure_ready(self, page: Any, timeout_s: float = PAGE_READY_TIMEOUT_S) -> dict[str, Any]:
        deadline = time.time() + timeout_s
        last: dict[str, Any] = {}
        while time.time() < deadline:
            try:
                last = await page.evaluate(READY_EVAL_JS)
                # baxia 未初始化时不放行（首条请求漏 bx_et 风险）；超时兜底由调用方 hasMtop 判断
                if last.get("hasMtop") and last.get("hasToken") and last.get("hasBaxia"):
                    return last
            except Exception as e:
                last = {"error": str(e)[:120]}
            await asyncio.sleep(1.0)
        return last

    async def _rebuild(self, old_page: Any, seed: str, purpose: str) -> Any | None:
        """关闭旧页并在同 origin 重建；若底层 CDP 断线则自动重连后重建。"""
        if not self._is_ws_connected():
            try:
                await self.ensure_connected()
            except Exception as e:
                print(f"[daemon] reconnect during rebuild failed: {e}", flush=True)
                return None
        if self.workers is None:
            return None
        await self.workers._safe_close_page(old_page)
        for origin, page in list(self.workers.pages.items()):
            if page is old_page:
                self.workers.pages.pop(origin, None)
                self.workers.meta.pop(origin, None)
                if origin in self.workers.order:
                    self.workers.order.remove(origin)
        try:
            new_page, _, _ = await self.workers.ensure(seed, purpose + ":rebuild", count_request=False)
            return new_page
        except Exception as e:
            print(f"[daemon] rebuild failed: {e}", flush=True)
            return None

    # ── /mtop ──
    async def handle_mtop(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        api = str(body.get("api", "")).strip()
        if not api:
            return 400, {
                "ok": False, "error_type": "BAD_REQUEST", "ret": [], "data": None,
                "error_message": "api is required",
            }
        version = str(body.get("v") or "1.0")
        data = body.get("data") or {}
        method = str(body.get("method") or "GET")
        need_login = bool(body.get("needLogin", False))
        timeout_ms = int(body.get("timeoutMs") or 15000)
        extra = body.get("extraParams") or {}
        raw_domain = str(body.get("domain") or "").lower()
        referer = str(body.get("referer") or "")
        # 先取 raw_domain 再回退，避免 "taobao" 默认值覆盖 tmall 分支
        domain = raw_domain or ("tmall" if "tmall.com" in referer else "taobao")

        async with self.lock:
            started = time.time()
            try:
                await self.ensure_connected()
            except Exception as e:
                return 200, {
                    "ok": False, "error_type": "NETWORK_ERROR", "ret": [], "data": None,
                    "error_message": f"CDP reconnect failed: {e}",
                }
            assert self.workers is not None
            seed = TMALL_SEED_URL if domain == "tmall" else WORK_PAGE_URL
            page, origin, created = await self.workers.ensure(seed, f"mtop:{domain}")
            if created:
                # 冷启动缓冲：等 fireyejs / et_f.js 完成 baxia 初始化，避免首条请求漏注入 bx_et
                await asyncio.sleep(2.0)
            info = await self._ensure_ready(page, 8 if not created else PAGE_READY_TIMEOUT_S)
            if not info.get("hasMtop"):
                return 200, {
                    "ok": False, "error_type": "NO_MTOP_SDK", "ret": [], "data": None,
                    "error_message": f"mtop sdk not ready on {origin}: {json.dumps(info, ensure_ascii=False)[:200]}",
                }
            await self._pace(is_sensitive=is_sensitive_request(method, api=api))
            eval_payload = {
                "api": api, "v": version, "data": data, "method": method,
                "needLogin": need_login, "timeoutMs": timeout_ms, "extraParams": extra,
            }
            try:
                result = await asyncio.wait_for(
                    page.evaluate(MTOP_EVAL_JS, eval_payload),
                    timeout=timeout_ms / 1000 + 5,
                )
            except Exception as e:
                # 页面崩溃/断线：GET 自动重建并重试 1 次，POST 不重试（防重复加购）
                new_page = None
                if method.upper() != "POST":
                    new_page = await self._rebuild(page, seed, f"mtop:{domain}")
                if new_page is not None:
                    await self._pace(False)
                    try:
                        result = await asyncio.wait_for(
                            new_page.evaluate(MTOP_EVAL_JS, eval_payload),
                            timeout=timeout_ms / 1000 + 5,
                        )
                    except Exception as e2:
                        return 200, {
                            "ok": False, "error_type": "NETWORK_ERROR", "ret": [], "data": None,
                            "error_message": f"rebuild retry failed: {e2}",
                        }
                else:
                    return 200, {
                        "ok": False, "error_type": "NETWORK_ERROR", "ret": [], "data": None,
                        "error_message": f"page evaluate failed: {e}",
                    }
            self.mtop_count += 1
            result = result if isinstance(result, dict) else {
                "ok": False, "error_type": "JS_EXCEPTION", "ret": [], "data": None,
                "error_message": str(result)[:300],
            }
            result["elapsed_ms"] = int((time.time() - started) * 1000)
            result["domain"] = domain
            return 200, result

    # ── /fetch ──
    async def handle_fetch(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        url = str(body.get("url", "")).strip()
        if not url.startswith("http"):
            return 400, {"ok": False, "error_message": "url is required"}
        mode = str(body.get("mode") or "page")  # page | xhr
        method = str(body.get("method") or "GET")
        headers = body.get("headers") or {}
        req_body = body.get("body")
        timeout_ms = int(body.get("timeoutMs") or 20000)

        async with self.lock:
            started = time.time()
            try:
                await self.ensure_connected()
            except Exception as e:
                return 200, {"ok": False, "error_message": f"CDP reconnect failed: {e}"}
            assert self.workers is not None and self.ctx is not None
            await self._pace(is_sensitive=is_sensitive_request(method, url=url))
            try:
                if mode == "page":
                    # 临时页模式：严禁复用 MTOP 常驻 worker（goto 会摧毁常驻页的 lib.mtop/baxia 上下文）
                    page = await self.ctx.new_page()
                    try:
                        try:
                            resp = await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                        except Exception as e:
                            return 200, {"ok": False, "error_message": f"goto failed: {e}"}
                        html = await page.content()
                        status = resp.status if resp else 0
                        self.fetch_count += 1
                        return 200, {
                            "ok": True, "status": status, "finalUrl": page.url,
                            "bodyText": html, "alreadyDecoded": True,
                            "headers": {}, "elapsed_ms": int((time.time() - started) * 1000),
                        }
                    finally:
                        await self.workers._safe_close_page(page)

                parts = urlsplit(url)
                is_cdn = parts.netloc.endswith("alicdn.com")
                if is_cdn:
                    seed = WORK_PAGE_URL
                elif "tmall.com" in parts.netloc:
                    seed = (
                        TMALL_SEED_URL
                        if parts.netloc in ("detail.tmall.com", "www.tmall.com")
                        else f"{parts.scheme}://{parts.netloc}/"
                    )
                elif "taobao.com" in parts.netloc:
                    seed = (
                        WORK_PAGE_URL
                        if parts.netloc == "www.taobao.com"
                        else f"{parts.scheme}://{parts.netloc}/"
                    )
                else:
                    seed = url
                page, _, created = await self.workers.ensure(seed, f"fetch:{mode}")
                if created:
                    await asyncio.sleep(2.0)
                forbidden = {
                    "cookie", "host", "user-agent", "referer", "origin",
                    "content-length", "connection", "x-tb-fetch-mode",
                }
                safe_headers = {
                    k: v for k, v in (headers or {}).items()
                    if str(k).lower() not in forbidden
                }
                fetch_js = """async ({url, method, headers, body, omitCreds}) => {
                    const opt = {
                        method,
                        headers: headers || {},
                        credentials: omitCreds ? 'omit' : 'include'
                    };
                    if (body != null && String(method).toUpperCase() !== 'GET') opt.body = body;
                    try {
                        const resp = await fetch(url, opt);
                        const hdrs = {};
                        resp.headers.forEach((v, k) => { hdrs[k] = v; });
                        const buf = await resp.arrayBuffer();
                        const bytes = new Uint8Array(buf);
                        let bin = '';
                        for (let i = 0; i < bytes.length; i += 8192) {
                            bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 8192));
                        }
                        const bodyB64 = btoa(bin);
                        return { status: resp.status, headers: hdrs, bodyB64, finalUrl: resp.url };
                    } catch (e) {
                        return { status: 0, error: String(e) };
                    }
                }"""
                result = await asyncio.wait_for(
                    page.evaluate(fetch_js, {
                        "url": url, "method": method, "headers": safe_headers,
                        "body": req_body, "omitCreds": is_cdn,
                    }),
                    timeout=timeout_ms / 1000 + 5,
                )
                self.fetch_count += 1
                if result.get("error"):
                    return 200, {"ok": False, "error_message": result["error"]}
                return 200, {
                    "ok": True,
                    "status": result.get("status", 0),
                    "finalUrl": result.get("finalUrl", url),
                    "bodyB64": result.get("bodyB64"),
                    "headers": result.get("headers") or {},
                    "alreadyDecoded": False,
                    "elapsed_ms": int((time.time() - started) * 1000),
                }
            except Exception as e:
                return 200, {"ok": False, "error_message": f"fetch failed: {e}"}

    # ── /cookie ──
    async def handle_cookie(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        domain = str(body.get("domain") or "taobao").lower()
        seed = TMALL_SEED_URL if domain == "tmall" else WORK_PAGE_URL
        async with self.lock:
            try:
                await self.ensure_connected()
            except Exception as e:
                return 200, {"ok": False, "error_message": f"CDP reconnect failed: {e}"}
            assert self.workers is not None
            page, _, created = await self.workers.ensure(seed, f"cookie:{domain}")
            if created:
                await asyncio.sleep(1.5)
            try:
                cookie = await page.evaluate("() => document.cookie")
                return 200, {"ok": True, "domain": domain, "cookie": cookie}
            except Exception as e:
                return 200, {"ok": False, "error_message": str(e)}

    # ── /health ──
    async def handle_health(self) -> tuple[int, dict[str, Any]]:
        ws_connected = self._is_ws_connected()
        pages: dict[str, dict[str, Any]] = {}
        for name, seed in (("taobao", WORK_PAGE_URL), ("tmall", TMALL_SEED_URL)):
            parts = urlsplit(seed)
            origin = f"{parts.scheme}://{parts.netloc}"
            page = self.workers.pages.get(origin) if (ws_connected and self.workers) else None
            meta = self.workers.meta.get(origin) if self.workers else None
            entry: dict[str, Any] = {
                "ready": False,
                "hasMtop": False,
                "loggedIn": False,
                "url": None,
                "requests": meta.requests if meta else 0,
                "age_s": int(max(0.0, time.time() - meta.created_at)) if meta else None,
            }
            if page and not page.is_closed():
                try:
                    info = await asyncio.wait_for(page.evaluate(READY_EVAL_JS), timeout=5)
                    entry.update({
                        "ready": bool(info.get("hasMtop") and info.get("hasToken")),
                        "hasMtop": bool(info.get("hasMtop")),
                        "loggedIn": bool(info.get("loggedIn")),
                        "url": info.get("url"),
                    })
                except Exception:
                    pass
            pages[name] = entry
        return 200, {
            "ok": True,
            "pid": os.getpid(),
            "cdp_mode": self.cdp_mode,
            "ws_connected": ws_connected,
            "pages": pages,
            "busy": self.lock.locked(),
            "mtopCount": self.mtop_count,
            "fetchCount": self.fetch_count,
            "uptime_s": int(time.time() - self.started_at),
            "pacing": {
                "window_reqs": self._window_reqs,
                "window_limit": self._window_limit,
                "cooldowns": self._cooldown_count,
            },
            "worker_refreshes": self.workers.refresh_count if self.workers else 0,
        }

    # ── 极简 asyncio HTTP 服务（JSON-only，Connection: close）──
    async def serve_http(self) -> None:
        async def client_connected(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                request_line = await asyncio.wait_for(reader.readline(), timeout=300)
                if not request_line:
                    return
                parts = request_line.decode("latin-1").strip().split()
                if len(parts) < 3:
                    return
                method, path = parts[0], parts[1]
                headers: dict[str, str] = {}
                while True:
                    line = await reader.readline()
                    if line in (b"\r\n", b"\n", b""):
                        break
                    k, _, v = line.decode("latin-1").partition(":")
                    headers[k.strip().lower()] = v.strip()
                length = int(headers.get("content-length") or 0)
                payload = await reader.readexactly(length) if length else b""
                status, body = await self.route(method, path, payload)
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
                writer.write(
                    (
                        f"HTTP/1.1 {status} OK\r\n"
                        "Content-Type: application/json; charset=utf-8\r\n"
                        f"Content-Length: {len(data)}\r\n"
                        "Connection: close\r\n\r\n"
                    ).encode("latin-1")
                )
                writer.write(data)
                await writer.drain()
            except (asyncio.IncompleteReadError, asyncio.TimeoutError, ConnectionError):
                pass
            except Exception as e:
                print(f"[daemon] http err: {e}", flush=True)
            finally:
                with suppress(Exception):
                    writer.close()

        server = await asyncio.start_server(client_connected, self.host, self.port)
        print(f"[daemon] HTTP listening on http://{self.host}:{self.port}", flush=True)
        async with server:
            await server.serve_forever()

    async def route(self, method: str, path: str, payload: bytes) -> tuple[int, dict[str, Any]]:
        try:
            body = json.loads(payload.decode("utf-8")) if payload else {}
        except Exception:
            body = {}
        try:
            if path == "/health" and method == "GET":
                return await self.handle_health()
            if path == "/mtop" and method == "POST":
                return await self.handle_mtop(body)
            if path == "/fetch" and method == "POST":
                return await self.handle_fetch(body)
            if path == "/cookie" and method == "POST":
                return await self.handle_cookie(body)
            if path == "/shutdown" and method == "POST":
                self.stop = True
                return 200, {"ok": True, "message": "shutting down"}
            return 404, {"ok": False, "error_message": f"no route {method} {path}"}
        except Exception as e:
            return 500, {
                "ok": False, "error_type": "DAEMON_INTERNAL",
                "error_message": f"{type(e).__name__}: {e}",
            }

    # ── 主流程 ──
    async def run(self) -> None:
        await self._connect_cdp(is_reconnect=False)

        async def warm() -> None:
            try:
                async with self.lock:
                    await self.ensure_connected()
                    assert self.workers is not None
                    page, _, _ = await self.workers.ensure(WORK_PAGE_URL, "startup:taobao", count_request=False)
                    info = await self._ensure_ready(page)
                print(
                    f"[daemon] taobao work page ready: hasMtop={info.get('hasMtop')} "
                    f"loggedIn={info.get('loggedIn')} url={str(info.get('url'))[:60]}",
                    flush=True,
                )
            except Exception as e:
                print(f"[daemon] warm failed: {e}", flush=True)

        http_task = asyncio.create_task(self.serve_http())
        warm_task = asyncio.create_task(warm())

        # 兼容旧 cdp_task.json capture 通道（R1/R2/R3 采集复用）
        task_file = Path(r"C:/tmp/cdp_task.json")
        done_file = Path(r"C:/tmp/cdp_task.done")
        running_file = Path(r"C:/tmp/cdp_task.running")

        try:
            while not self.stop:
                try:
                    if task_file.exists():
                        task_file.replace(running_file)
                        cfg = json.loads(running_file.read_text(encoding="utf-8"))
                        if cfg.get("task") == "shutdown":
                            done_file.write_text(json.dumps({"status": "shutdown"}), encoding="utf-8")
                            running_file.unlink(missing_ok=True)
                            break
                        if cfg.get("task") == "capture":
                            await self.ensure_connected()
                            await run_capture(self.ctx, cfg)
                            done_file.write_text(
                                json.dumps({"status": "ok", "output": cfg.get("output")}),
                                encoding="utf-8",
                            )
                            running_file.unlink(missing_ok=True)
                except Exception as e:
                    print(f"[daemon] task channel err: {e}", flush=True)
                await asyncio.sleep(1)
        finally:
            warm_task.cancel()
            http_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await warm_task
            with suppress(asyncio.CancelledError, Exception):
                await http_task
            if self.workers is not None and self._is_ws_connected():
                with suppress(Exception):
                    await self.workers.close_all()
            # 绝不调用 browser.close()，仅停止 Playwright driver，保持用户日常 Chrome 不受影响
            await self._reset_disconnected_state()
            print("[daemon] shutdown, browser untouched", flush=True)


# ── capture 通道（沿用反爬调研采集逻辑）─────────────────────────────────────────
RISK_KW = [
    "baxia", "awsc", "punish", "x5sec", "umid", "fireye", "sufei",
    "ynuf.aliapp.org", "g.alicdn.com/AWSC", "g.alicdn.com/sd/baxia", "umdcv4",
]
BEACON_KW = ["fourier.taobao.com", "log.mmstat.com", "g.alicdn.com/alilog"]
MTOP_KW = ["h5api.m.taobao.com", "h5api.m.tmall.com", "acs.m.taobao.com"]
SENSITIVE_KEYS = {"sign", "bx-ua", "bx-umidtoken", "x-mini-wua", "x-sgext", "x-sign"}


def mask_url(u: str) -> str:
    t = u
    for k in SENSITIVE_KEYS | {"sign"}:
        t = re.sub(rf"([?&]{k}=)([^&]{{12}})[^&]*", r"\g<1>\g<2>...[masked]", t)
    return t


def categorize(url: str, status: int, rtype: str) -> str | None:
    ul = url.lower()
    if any(k in ul for k in MTOP_KW):
        return "P0_mtop"
    if rtype == "document" and ("taobao.com" in ul or "tmall.com" in ul):
        return "P0_document"
    if any(k in ul for k in RISK_KW):
        return "P1_risk"
    if any(k in ul for k in BEACON_KW):
        return "P1_beacon"
    if status and status not in range(200, 300) and status not in (301, 302, 304):
        return "P2_error"
    return None


async def run_capture(ctx: Any, cfg: dict[str, Any]) -> None:
    all_requests: list[dict[str, Any]] = []
    tasks: list[asyncio.Task[Any]] = []
    sampled: list[dict[str, Any]] = []
    cat_counts: dict[str, int] = {}

    async def sample(req: Any, resp: Any) -> None:
        try:
            cat = categorize(req.url, resp.status, req.resource_type)
            if not cat:
                return
            caps = {"P0_mtop": 10, "P0_document": 5, "P1_risk": 12, "P1_beacon": 4, "P2_error": 10}
            if cat_counts.get(cat, 0) >= caps.get(cat, 5):
                return
            cat_counts[cat] = cat_counts.get(cat, 0) + 1
            try:
                req_h = dict(await req.all_headers())
            except Exception:
                req_h = {}
            try:
                resp_h = dict(await resp.all_headers())
            except Exception:
                resp_h = {}
            try:
                body = req.post_data
            except Exception:
                body = None
            rtext = ""
            try:
                ct = (resp.headers or {}).get("content-type", "")
                if any(x in ct for x in ("json", "text", "javascript", "html")):
                    rtext = (await resp.text())[:2000]
            except Exception:
                rtext = ""
            sampled.append({
                "category": cat, "url": mask_url(req.url), "method": req.method,
                "status": resp.status, "requestHeaders": req_h,
                "responseHeaders": resp_h, "requestBody": body,
                "responseBodySnippet": rtext,
            })
        except Exception as e:
            sampled.append({"category": "sample_error", "error": str(e)[:200], "url": mask_url(req.url)})

    page = await ctx.new_page()
    page.on("response", lambda r: (
        all_requests.append({
            "url": mask_url(r.request.url), "method": r.request.method,
            "status": r.status, "resourceType": r.request.resource_type,
        }),
        len(sampled) < 40 and tasks.append(asyncio.create_task(sample(r.request, r))),
    ))
    page.on("requestfailed", lambda r: all_requests.append({
        "url": mask_url(r.url), "method": r.method, "status": "FAILED",
        "resourceType": r.resource_type, "failure": r.failure,
    }))
    t0 = time.monotonic()
    await page.goto(cfg["url"], wait_until="domcontentloaded", timeout=30000)
    for t, top in cfg.get("scrolls", []):
        delay = t - (time.monotonic() - t0)
        if delay > 0:
            await asyncio.sleep(delay)
        await page.evaluate(f"window.scrollTo({{ top: {top}, behavior: 'smooth' }})")
    if cfg.get("url2"):
        delay = cfg.get("url2At", 25) - (time.monotonic() - t0)
        if delay > 0:
            await asyncio.sleep(delay)
        await page.goto(cfg["url2"], wait_until="domcontentloaded", timeout=30000)
    remain = cfg.get("duration", 45) - (time.monotonic() - t0)
    if remain > 0:
        await asyncio.sleep(remain)
    env = await page.evaluate(READY_EVAL_JS)
    await asyncio.gather(*tasks, return_exceptions=True)
    slim = [
        r for r in all_requests
        if r["resourceType"] not in ("image", "font", "stylesheet")
        and not (r["status"] == "FAILED" and "mmstat.com" in r["url"])
    ]
    out = Path(cfg["output"])
    out.write_text(json.dumps({
        "meta": {
            "label": cfg.get("label", "capture"), "targetUrl": cfg["url"],
            "capturedAt": time.strftime("%Y-%m-%dT%H:%M:%S+08:00"),
            "durationSeconds": cfg.get("duration", 45),
            "totalRequests": len(all_requests), "slimRequests": len(slim),
            "sampledCount": len(sampled),
        },
        "envSnapshot": env, "sampledDetails": sampled, "allRequests": slim,
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    print(
        f"[daemon] capture saved {out} ({out.stat().st_size}B, sampled={len(sampled)}, "
        f"cats={dict(Counter(s.get('category') for s in sampled))})",
        flush=True,
    )
    await page.close()


# ── 后台拉起与 CLI 管理（--foreground / --serve / --status / --stop / --no-pause）──
def _is_interactive_tty() -> bool:
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except Exception:
        return False


def _rotate_log_if_needed(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.is_file() and log_path.stat().st_size > _MAX_LOG_BYTES:
        backup = log_path.with_suffix(".log.1")
        with suppress(OSError):
            backup.unlink(missing_ok=True)
            log_path.replace(backup)


def _read_new_log_tail(log_path: Path, offset: int, max_chars: int = 1200) -> str:
    if not log_path.is_file():
        return ""
    try:
        with log_path.open("rb") as fp:
            fp.seek(max(offset, 0))
            chunk = fp.read()
        text = chunk.decode("utf-8", errors="replace").strip()
        return text[-max_chars:] if len(text) > max_chars else text
    except OSError:
        return ""


def _probe_health(host: str, port: int, timeout: float = 2.0) -> dict[str, Any] | None:
    url = f"http://{host}:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status == 200:
                return json.loads(resp.read().decode("utf-8"))
    except Exception:
        pass
    return None


def _request_graceful_shutdown(host: str, port: int, timeout: float = 2.5) -> bool:
    url = f"http://{host}:{port}/shutdown"
    req = urllib.request.Request(url, data=b"{}", method="POST", headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _print_banner(
    *,
    host: str,
    port: int,
    pid: int,
    background: bool,
    log_path: Path | None = None,
    cdp_mode: str | None = None,
) -> None:
    print("=" * 60)
    print("Taobao CDP Daemon 已在后台就绪" if background else "Taobao CDP Daemon 已就绪")
    print(f"  运行目录 : {_PROJECT_ROOT}")
    print(f"  进程 PID : {pid}")
    print(f"  健康检查 : http://{host}:{port}/health")
    print(f"  CDP 模式 : {cdp_mode or os.environ.get('TAOBAO_CDP_MODE', 'auto')}")
    if log_path is not None:
        print(f"  后台日志 : {log_path}")
    print("  常用管理 : --status 查看状态 | --stop 停止服务 | --foreground 前台排障")
    print("=" * 60)


def _format_existing_notice(inst: RunningInstance, host: str, port: int) -> str:
    h = inst.host or host
    p = inst.port or port
    source_desc = "运行标记" if inst.source == "pid_file" else "系统进程"
    return (
        f"[daemon] 检测到 Taobao CDP Daemon 已在运行"
        f"（PID: {inst.pid}, 来源: {source_desc}, 健康检查: http://{h}:{p}/health），"
        "不重复启动，直接退出。（可用 --status 查看详情，--stop 停止）"
    )


def _spawn_background_server(
    host: str,
    port: int,
    marker_path: Path,
    log_path: Path,
) -> RunningInstance | None:
    _rotate_log_if_needed(log_path)
    offset = log_path.stat().st_size if log_path.is_file() else 0

    cmd = [sys.executable, str(Path(__file__).resolve()), "--serve"]
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"

    popen_kwargs: dict[str, Any] = {
        "cwd": str(_PROJECT_ROOT),
        "env": env,
        "stdin": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    print(
        "[daemon] 正在后台启动 Taobao CDP Daemon..."
        "（如 Chrome 弹出「允许远程调试吗？」，请点击「允许 / Allow」）",
        flush=True,
    )
    with log_path.open("ab") as log_fp:
        popen_kwargs["stdout"] = log_fp
        popen_kwargs["stderr"] = subprocess.STDOUT
        proc = subprocess.Popen(cmd, **popen_kwargs)

    deadline = time.monotonic() + _BG_READY_TIMEOUT_SEC
    while time.monotonic() < deadline:
        if is_tcp_listening(host, port):
            inst = find_existing_instance(marker_path)
            return inst or RunningInstance(
                pid=proc.pid,
                source="spawned",
                host=host,
                port=port,
                log_file=str(log_path),
            )
        exit_code = proc.poll()
        if exit_code is not None:
            detail = _read_new_log_tail(log_path, offset)
            remove_pid_marker(marker_path, expected_pid=proc.pid)
            msg = f"后台守护进程启动失败（退出码 {exit_code}）。"
            if detail:
                msg = f"{msg}\n{detail}"
            raise RuntimeError(msg)
        time.sleep(0.25)

    timed_out_marker = find_existing_instance(marker_path)
    if timed_out_marker is not None and timed_out_marker.pid != proc.pid:
        terminate_process(timed_out_marker.pid, timeout=3.0)
    terminate_process(proc.pid, timeout=3.0)
    remove_pid_marker(marker_path)
    detail = _read_new_log_tail(log_path, offset)
    msg = f"等待后台守护进程监听就绪超时（{int(_BG_READY_TIMEOUT_SEC)}s）：{host}:{port}"
    if detail:
        msg = f"{msg}\n{detail}"
    raise TimeoutError(msg)


def _run_server(host: str, port: int, marker_path: Path, log_path: Path, *, mode: str) -> int:
    existing = find_existing_instance(marker_path)
    if existing is not None:
        print(_format_existing_notice(existing, host, port))
        return 0

    if is_tcp_listening(host, port):
        raise RuntimeError(
            f"端口 {host}:{port} 已被其他程序占用，请检查占用进程或通过 CDP_DAEMON_PORT 修改端口。"
        )

    write_pid_marker(
        marker_path,
        mode=mode,
        host=host,
        port=port,
        log_file=log_path,
        cdp_mode=os.environ.get("TAOBAO_CDP_MODE", "auto"),
    )

    daemon = Daemon(host=host, port=port, marker_path=marker_path, log_path=log_path, run_mode=mode)

    def _on_signal(_signum: int, _frame: Any) -> None:
        daemon.stop = True

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            with suppress(OSError, ValueError):
                signal.signal(sig, _on_signal)

    try:
        if mode == "foreground":
            _print_banner(host=host, port=port, pid=os.getpid(), background=False)
        asyncio.run(daemon.run())
        return 0
    finally:
        remove_pid_marker(marker_path, expected_pid=os.getpid())


def _handle_status(host: str, port: int, marker_path: Path, log_path: Path) -> int:
    inst = find_existing_instance(marker_path)
    if inst is None:
        if is_tcp_listening(host, port):
            print(f"[daemon] 未发现运行中的 Taobao CDP Daemon，但端口 {host}:{port} 已被其他程序占用。")
            return 1
        print("[daemon] Taobao CDP Daemon 当前未运行。")
        return 0

    h = inst.host or host
    p = inst.port or port
    health = _probe_health(h, p)
    print(f"[daemon] Taobao CDP Daemon 正在运行 (PID: {inst.pid}, 来源: {inst.source})")
    print(f"  健康检查 : http://{h}:{p}/health")
    print(f"  日志路径 : {inst.log_file or log_path}")
    if inst.started_at:
        print(f"  启动时间 : {inst.started_at}")
    if health:
        tb_ready = bool((health.get("pages") or {}).get("taobao", {}).get("ready"))
        print(
            f"  实时诊断 : cdp_mode={health.get('cdp_mode')} "
            f"ws_connected={health.get('ws_connected')} "
            f"taobao_ready={tb_ready} "
            f"mtop={health.get('mtopCount')} fetch={health.get('fetchCount')} "
            f"uptime={health.get('uptime_s')}s"
        )
    else:
        print("  实时诊断 : HTTP /health 暂不可达（可能仍在初始化或等待 Chrome 授权）")
    return 0


def _handle_stop(host: str, port: int, marker_path: Path) -> int:
    instances = find_all_running_instances(marker_path)
    if not instances:
        remove_pid_marker(marker_path)
        print("[daemon] 当前未检测到正在运行的 Taobao CDP Daemon 实例。")
        return 0

    # 优先走 HTTP /shutdown 优雅退出（安全关闭自建 worker 页、绝不触碰用户 Chrome）
    target_host = instances[0].host or host
    target_port = instances[0].port or port
    if _request_graceful_shutdown(target_host, target_port):
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if all(not is_process_alive(inst.pid) for inst in instances):
                break
            time.sleep(0.15)

    stopped_pids: list[int] = []
    for inst in instances:
        if not is_process_alive(inst.pid):
            stopped_pids.append(inst.pid)
        elif terminate_process(inst.pid, timeout=5.0):
            stopped_pids.append(inst.pid)

    remove_pid_marker(marker_path)
    print(f"[daemon] 已停止运行中的实例（PID: {', '.join(map(str, stopped_pids))}）。")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cdp_daemon.py",
        description="Taobao CDP 常驻守护进程启动与管理工具",
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--foreground", action="store_true", help="在前台阻塞运行并直接输出日志")
    group.add_argument("--serve", action="store_true", help=argparse.SUPPRESS)
    group.add_argument("--status", action="store_true", help="查看当前守护进程状态与诊断信息")
    group.add_argument("--stop", action="store_true", help="停止后台守护进程并清理标记")
    parser.add_argument("--no-pause", action="store_true", help="失败或退出时不等待按键")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    marker_path, log_path = resolve_runtime_paths(_PROJECT_ROOT)
    interactive = not args.no_pause and _is_interactive_tty()

    try:
        if args.status:
            return _handle_status(HOST_BIND, PORT, marker_path, log_path)
        if args.stop:
            return _handle_stop(HOST_BIND, PORT, marker_path)
        if args.serve:
            return _run_server(HOST_BIND, PORT, marker_path, log_path, mode="serve")
        if args.foreground:
            return _run_server(HOST_BIND, PORT, marker_path, log_path, mode="foreground")

        # 默认无参启动：查标记 -> 已在跑则提示并退出码 0；未运行则后台拉起并等 19222 就绪后自退出
        existing = find_existing_instance(marker_path)
        if existing is not None:
            print(_format_existing_notice(existing, HOST_BIND, PORT))
            return 0

        if is_tcp_listening(HOST_BIND, PORT):
            raise RuntimeError(
                f"端口 {HOST_BIND}:{PORT} 已被其他程序占用，请检查占用进程或通过 CDP_DAEMON_PORT 修改端口。"
            )

        ready_inst = _spawn_background_server(HOST_BIND, PORT, marker_path, log_path)
        health = _probe_health(HOST_BIND, PORT)
        _print_banner(
            host=HOST_BIND,
            port=PORT,
            pid=ready_inst.pid if ready_inst else os.getpid(),
            background=True,
            log_path=log_path,
            cdp_mode=(health or {}).get("cdp_mode") or (ready_inst.cdp_mode if ready_inst else None),
        )
        return 0
    except KeyboardInterrupt:
        print("\n[daemon] 收到中断信号，已停止。")
        return 0
    except BaseException as exc:
        if isinstance(exc, SystemExit) and exc.code in (None, 0):
            return 0
        print(f"\n[daemon] 启动失败: {exc}", file=sys.stderr)
        if interactive and not args.serve and not args.no_pause:
            with suppress(EOFError):
                input("按回车键退出...")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
