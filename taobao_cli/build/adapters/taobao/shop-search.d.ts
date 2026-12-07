import type { FetchLike, ParsedShopRef, ParsedShopSearchPage, SdkResult, ShopRefInput, ShopSearchData, ShopSearchOptions } from '../../types.js';
export declare function parseShopRef(ref: ShopRefInput): ParsedShopRef;
export declare function extractWid(page: string): string | null;
export declare function extractFontUrl(page: string): string | null;
export declare function parseShopSearch(body: string, fontMap: ReadonlyMap<number, string> | null): ParsedShopSearchPage;
export declare function parseJsonp(raw: string): string | null;
export interface ShopSearchAdapterOptions {
    runtimeDir?: string | null;
    timeoutMs?: number;
    fetch?: FetchLike;
}
export declare class ShopSearchAdapter {
    readonly options: {
        runtimeDir: string | null;
        timeoutMs: number;
    };
    minIntervalMs: number;
    jitterMs: number;
    readonly fetch: FetchLike;
    constructor(options?: ShopSearchAdapterOptions);
    withLog<T extends {
        data?: unknown;
    }>(operation: string, params: Record<string, unknown>, fn: () => Promise<T>): Promise<T>;
    fetchPage(url: string, { referer, signal, pace, accept }?: {
        referer?: string;
        signal?: AbortSignal;
        pace?: boolean;
        accept?: string;
    }): Promise<string>;
    shopSearch(keyword: string, shopRef: ShopRefInput, options?: ShopSearchOptions, signal?: AbortSignal): Promise<SdkResult<ShopSearchData>>;
}
//# sourceMappingURL=shop-search.d.ts.map