import type { FetchLike, MtopRequestOptions } from '../types.js';
export declare function daemonBaseUrl(): string;
/** TAOBAO_TRANSPORT=http 强制走旧纯 HTTP 通道；其余值（默认）走 CDP。 */
export declare function isCdpTransport(): boolean;
/** 经 daemon 在真实页面上下文调 window.lib.mtop.request，返回 MTOP data 字段（与 MtopClient.request 同口径）。 */
export declare function cdpMtopRequest(api: string, version: string, data: Record<string, unknown>, options?: MtopRequestOptions, cliTimeoutMs?: number): Promise<Record<string, unknown>>;
/**
 * FetchLike 的 CDP 实现：所有 HTTP 请求改由 daemon 在真实浏览器 worker 页上下文发出。
 * - Accept 含 text/html 且无 body 的 GET → page 模式（真导航，拿完整 DOM；店铺页/订单页）
 * - 其余 → xhr 模式（worker 页内同源 fetch；asynSearch JSONP、价格字体等）
 * 响应体已由 Chrome 按 charset 正确解码：调用方须跳过 GBK 二次解码（见 alreadyDecoded）。
 */
export declare function createCdpFetchLike(): FetchLike;
/** 从 daemon 常驻页 document.cookie 中取单个 Cookie 值（如 _tb_token_）。 */
export declare function readDaemonCookie(name: string, domain?: 'taobao' | 'tmall'): Promise<string | null>;
//# sourceMappingURL=cdp-transport.d.ts.map