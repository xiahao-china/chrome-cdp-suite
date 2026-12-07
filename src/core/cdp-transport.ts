// CDP 混合传输层：把 MTOP 调用与页面/资源请求转发给常驻 cdp_daemon.py（127.0.0.1:19222）。
// 请求由真实 Chrome 淘宝/天猫标签页上下文发出：Baxia 自动注入 bx-* 三件套、
// tfstk/isg 由页面脚本正常轮换、真实 TLS 指纹——风控压力≈真人浏览。
// 降级策略：Fail-Fast，daemon 不在线直接报错，绝不静默回退纯 HTTP（避免裸会话污染风控分）。

import { TaobaoError, checkAbort, getErrorMessage } from './errors.js';
import type { FetchLike, MtopRequestOptions, ResponseLike } from '../types.js';

const DEFAULT_DAEMON_URL = 'http://127.0.0.1:19222';
const DAEMON_START_CMD =
  '"D:/项目/ai-guidance-packs/AI热插拔skill/gemini-web-bridge/.venv/Scripts/python.exe" '
  + 'D:/项目/taobao-script-search/tools/cdp_daemon.py';

function timeoutPadMs(fallback: number): number {
  const raw = process.env.TAOBAO_CDP_TIMEOUT_PAD_MS;
  if (raw === undefined || raw === '') return fallback;
  const num = Number(raw);
  return Number.isFinite(num) && num >= 0 ? num : fallback;
}

export function daemonBaseUrl(): string {
  return (process.env.TAOBAO_CDP_URL || DEFAULT_DAEMON_URL).replace(/\/+$/, '');
}

/** TAOBAO_TRANSPORT=http 强制走旧纯 HTTP 通道；其余值（默认）走 CDP。 */
export function isCdpTransport(): boolean {
  return process.env.TAOBAO_TRANSPORT !== 'http';
}

// MTOP 失败 ret 码 → 现有错误分类（与 mtop-client.ts 的 RISK/AUTH 正则同口径）。
const RISK_PATTERN = /RGV587|FAIL_SYS_USER_VALIDATE|FAIL_SYS_ILLEGAL_ACCESS|ANTI_CREEP|PUNISH/i;
const AUTH_PATTERN = /FAIL_SYS_SESSION_EXPIRED|SESSION_EXPIRED|NOT_LOGIN|FAIL_SYS_LOGIN_REQUIRED|SESSION_TIMEOUT/i;
const TOKEN_PATTERN = /FAIL_SYS_TOKEN_EXOIRED|FAIL_SYS_TOKEN_EMPTY|FAIL_SYS_TOKEN_ILLEGAL|TOKEN_EXPIRED/i;

function createRequestSignal(
  timeoutMs: number,
  signal?: AbortSignal,
): { fetchSignal: AbortSignal; isTimedOut: () => boolean; cleanup: () => void } {
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  if (!signal) {
    return { fetchSignal: timeoutSignal, isTimedOut: () => timeoutSignal.aborted, cleanup: () => {} };
  }
  if (typeof AbortSignal.any === 'function') {
    return {
      fetchSignal: AbortSignal.any([timeoutSignal, signal]),
      isTimedOut: () => timeoutSignal.aborted && !signal.aborted,
      cleanup: () => {},
    };
  }
  const controller = new AbortController();
  let timedOut = false;
  const onExternalAbort = (): void => controller.abort(signal.reason);
  const timer = setTimeout(() => {
    timedOut = true;
    controller.abort(new DOMException('The operation was aborted due to timeout', 'TimeoutError'));
  }, timeoutMs);
  if (signal.aborted) {
    onExternalAbort();
  } else {
    signal.addEventListener('abort', onExternalAbort, { once: true });
  }
  return {
    fetchSignal: controller.signal,
    isTimedOut: () => timedOut && !signal.aborted,
    cleanup: () => {
      clearTimeout(timer);
      signal.removeEventListener('abort', onExternalAbort);
    },
  };
}

async function daemonPost<T>(path: string, body: unknown, timeoutMs: number, signal?: AbortSignal): Promise<T> {
  checkAbort(signal);
  const { fetchSignal, isTimedOut, cleanup } = createRequestSignal(timeoutMs, signal);
  let response: Response;
  try {
    response = await fetch(`${daemonBaseUrl()}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
      signal: fetchSignal,
    });
  } catch (error: unknown) {
    if (signal?.aborted) throw new TaobaoError('CANCELLED', '任务已取消。');
    if (isTimedOut()) {
      throw new TaobaoError(
        'NETWORK_ERROR',
        `CDP daemon 请求超时（${timeoutMs}ms，${daemonBaseUrl()}${path}）。`
        + `请检查守护进程状态（${DAEMON_START_CMD} --status）及 .runtime/cdp-daemon.log，`
        + `或确认 Chrome 远程调试连接是否正常。原因：${getErrorMessage(error)}`,
        { errorType: 'TIMEOUT' },
      );
    }
    throw new TaobaoError(
      'NETWORK_ERROR',
      `CDP daemon 未运行或无法连接（${daemonBaseUrl()}）。`
      + `请先启动守护进程（默认无锁防重并在后台常驻，须用带 Playwright 的 Python 环境：${DAEMON_START_CMD}），`
      + `首次如弹出「允许远程调试吗？」请在 Chrome 点一次「允许 / Allow」。`
      + `排查可用 --status 查看诊断、--stop 重启、--foreground 前台看日志，或访问 GET ${daemonBaseUrl()}/health。`
      + `如需显式回退纯 HTTP 请设 TAOBAO_TRANSPORT=http（须另配 cookie.json）。原因：${getErrorMessage(error)}`,
    );
  } finally {
    cleanup();
  }
  if (!response.ok) {
    const text = await response.text().catch(() => '');
    throw new TaobaoError('NETWORK_ERROR', `CDP daemon HTTP ${response.status}：${text.slice(0, 300)}`);
  }
  return await response.json() as T;
}

interface DaemonMtopResult {
  ok: boolean;
  ret: string[];
  data: Record<string, unknown> | null;
  error_type: string | null;
  error_message: string | null;
  elapsed_ms?: number;
}

/** 经 daemon 在真实页面上下文调 window.lib.mtop.request，返回 MTOP data 字段（与 MtopClient.request 同口径）。 */
export async function cdpMtopRequest(
  api: string,
  version: string,
  data: Record<string, unknown>,
  options: MtopRequestOptions = {},
  cliTimeoutMs = 15000,
): Promise<Record<string, unknown>> {
  const extra = options.extraParams || {};
  const payload = {
    api,
    v: version,
    data,
    method: options.method || 'GET',
    // 登录态接口由页面 Cookie 自动携带；sessionOption=AutoLoginOnly 保证失效时 reject 而非跳转登录页
    // ecode=1 的强登录接口（订单/收藏等）自动升 needLogin，让页面侧带 ecode:1 请求
    needLogin: Number(extra.ecode) === 1 || String(extra.needLogin) === 'true',
    timeoutMs: cliTimeoutMs,
    extraParams: extra,
    referer: options.referer || '',
  };
  const result = await daemonPost<DaemonMtopResult>('/mtop', payload, cliTimeoutMs + timeoutPadMs(30000), options.signal);
  const ret = Array.isArray(result.ret) ? result.ret.map(String) : [];
  const codes = ret.map(value => value.split('::')[0] ?? '');
  if (result.ok && codes.some(code => code === 'SUCCESS')) return result.data ?? {};
  if (ret.some(code => RISK_PATTERN.test(code))) {
    throw new TaobaoError('RISK_CONTROL',
      `触发淘宝风控拦截（${ret.join('; ')}）。请在 Chrome 常驻淘宝标签页手动划一次滑块后重试；若连续触发请放慢节奏。`,
      { ret });
  }
  if (ret.some(code => AUTH_PATTERN.test(code))) {
    throw new TaobaoError('AUTH_REQUIRED',
      `淘宝登录态失效（${ret.join('; ')}）。请在 Chrome 常驻标签页重新登录淘宝后重试。`, { ret });
  }
  if (ret.some(code => TOKEN_PATTERN.test(code))) {
    // lib-mtop 通常已在页面内自动重签；仍冒泡到此处时交由上层 retry 一次
    throw new TaobaoError('NETWORK_ERROR', `MTOP 令牌异常（${ret.join('; ')}），可重试。`, { ret, tokenRetry: true });
  }
  if (result.error_type === 'TIMEOUT' || result.error_type === 'NO_MTOP_SDK' || result.error_type === 'NETWORK_ERROR') {
    throw new TaobaoError('NETWORK_ERROR', `CDP 通道异常：${result.error_message}`, { errorType: result.error_type });
  }
  throw new TaobaoError('MTOP_ERROR', `MTOP 返回错误：${ret.join('; ') || result.error_message || 'HTTP 层失败'}`, { ret });
}

interface DaemonFetchResult {
  ok: boolean;
  status: number;
  finalUrl: string;
  bodyText?: string | null;
  bodyB64?: string | null;
  headers: Record<string, string>;
  alreadyDecoded?: boolean;
  error_message?: string;
  elapsed_ms?: number;
}

class CdpResponseLike implements ResponseLike {
  readonly alreadyDecoded: boolean;
  constructor(
    private readonly result: DaemonFetchResult,
    private readonly utf8Bytes: Uint8Array,
  ) {
    this.alreadyDecoded = Boolean(result.alreadyDecoded);
  }
  get ok(): boolean { return this.result.status >= 200 && this.result.status < 300; }
  get status(): number { return this.result.status; }
  get headers() {
    const h = this.result.headers || {};
    return {
      get(name: string): string | null {
        const hit = Object.entries(h).find(([k]) => k.toLowerCase() === name.toLowerCase());
        return hit ? hit[1] : null;
      },
      getSetCookie(): string[] { return []; }, // Cookie 由浏览器接管，CLI 侧无需回写
    };
  }
  async text(): Promise<string> { return this.result.bodyText ?? new TextDecoder().decode(this.utf8Bytes); }
  async arrayBuffer(): Promise<ArrayBuffer> {
    return this.utf8Bytes.buffer.slice(this.utf8Bytes.byteOffset, this.utf8Bytes.byteOffset + this.utf8Bytes.byteLength) as ArrayBuffer;
  }
}

/**
 * FetchLike 的 CDP 实现：所有 HTTP 请求改由 daemon 在真实浏览器 worker 页上下文发出。
 * - Accept 含 text/html 且无 body 的 GET → page 模式（真导航，拿完整 DOM；店铺页/订单页）
 * - 其余 → xhr 模式（worker 页内同源 fetch；asynSearch JSONP、价格字体等）
 * 响应体已由 Chrome 按 charset 正确解码：调用方须跳过 GBK 二次解码（见 alreadyDecoded）。
 */
export function createCdpFetchLike(): FetchLike {
  return async (input, init = {}) => {
    const url = String(input);
    const headers = (init.headers || {}) as Record<string, string>;
    const accept = headers.Accept || headers.accept || '';
    const method = (init.method || 'GET').toUpperCase();
    // asynSearch.htm 为 JSONP 接口，即使携带 Accept: text/html 也必须走 xhr 取原始字节，
    // 防止 Chrome page.goto() 把 JSONP 包裹进 <html><body><pre>...</pre></body></html>。
    const isXhrOnlyUrl = /asynSearch\.htm/i.test(url);
    const mode: 'page' | 'xhr' = (!isXhrOnlyUrl && !init.body && method === 'GET' && /text\/html/i.test(accept)) ? 'page' : 'xhr';
    const timeoutMs = Number(new URL(url).searchParams.get('__timeoutMs') || 0) || 20000;
    const result = await daemonPost<DaemonFetchResult>('/fetch', {
      url, mode, method,
      headers: { ...headers, 'X-TB-Fetch-Mode': mode },  // daemon 侧剥除，仅透传 UA/Accept 等
      body: init.body != null ? String(init.body) : null,
      timeoutMs,
    }, timeoutMs + timeoutPadMs(15000), init.signal as AbortSignal | undefined);
    if (!result.ok) {
      throw new TaobaoError('NETWORK_ERROR', `CDP fetch 失败：${result.error_message || 'unknown'}`);
    }
    // xhr 模式 daemon 回传原始字节（alreadyDecoded=false），GBK/UTF-8 解码权在调用方；
    // page 模式 daemon 已由 Chrome 按 charset 解码成 UTF-8 HTML（alreadyDecoded=true）
    const utf8Bytes = result.bodyB64
      ? new Uint8Array(Buffer.from(result.bodyB64, 'base64'))
      : new TextEncoder().encode(result.bodyText ?? '');
    const syntheticHeaders: Record<string, string> = { ...result.headers };
    if (result.finalUrl && result.finalUrl !== url) syntheticHeaders['x-final-url'] = result.finalUrl;
    return new CdpResponseLike({ ...result, headers: syntheticHeaders }, utf8Bytes);
  };
}

/** 从 daemon 常驻页 document.cookie 中取单个 Cookie 值（如 _tb_token_）。 */
export async function readDaemonCookie(name: string, domain: 'taobao' | 'tmall' = 'taobao'): Promise<string | null> {
  const result = await daemonPost<{ ok: boolean; cookie?: string }>('/cookie', { domain }, 15000);
  if (!result.ok || !result.cookie) return null;
  for (const pair of result.cookie.split('; ')) {
    const eq = pair.indexOf('=');
    if (eq > 0 && pair.slice(0, eq) === name) return pair.slice(eq + 1);
  }
  return null;
}
