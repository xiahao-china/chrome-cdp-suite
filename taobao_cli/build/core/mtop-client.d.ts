import { parseBody } from './json-body.js';
import type { CookieStore, FetchLike, MtopClientLike, MtopClientOptions, MtopRequestOptions, ResolvedMtopClientOptions, TaobaoErrorCode } from '../types.js';
export { parseBody };
export declare function appendRequestLog(runtimeDir: string | null | undefined, entry: Record<string, unknown>): Promise<void>;
export declare function appendOperationLog(runtimeDir: string | null | undefined, entry: Record<string, unknown>): Promise<void>;
export declare function withOperationLog<T extends {
    data?: unknown;
}>(runtimeDir: string | null | undefined, operation: string, params: Record<string, unknown>, fallbackCode: TaobaoErrorCode, fn: () => Promise<T>): Promise<T>;
export declare function parseEnvMs(raw: string | undefined, fallback: number): number;
export declare function reserveSlot(runtimeDir: string | null | undefined, minIntervalMs: number, jitterMs: number, signal?: AbortSignal): Promise<void>;
export declare class MtopClient implements MtopClientLike {
    readonly options: ResolvedMtopClientOptions;
    readonly fetch: FetchLike;
    private sessionWarmed;
    constructor(options?: MtopClientOptions);
    warmSession(store: CookieStore, signal?: AbortSignal): Promise<void>;
    request(api: string, version: string, data: Record<string, unknown>, { retry, signal, extraParams, referer, probe, method }?: MtopRequestOptions): Promise<Record<string, unknown>>;
}
//# sourceMappingURL=mtop-client.d.ts.map