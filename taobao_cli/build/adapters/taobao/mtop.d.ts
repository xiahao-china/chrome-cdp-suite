import type { BatchCallbacks, BatchData, BatchInput, CartAddData, CartAddOptions, CartListData, CartRemoveData, DetailData, ExtractedCatalog, FetchedCatalog, InternalSpecs, MtopClientLike, MtopClientOptions, OrdersData, OrdersOptions, PublicSpecs, RawSkuInfoEntry, ReviewSummaryData, SdkResult, SearchData, SearchOptions, SkuPriceResult, SpecInput, StoreRecord } from '../../types.js';
export declare function buildStoreRecord(sellerNode: Record<string, unknown> | null | undefined, storeNode: Record<string, unknown> | null | undefined): StoreRecord | null;
export declare function buildMtopSpecs(itemId: string, catalog: Pick<ExtractedCatalog, 'skuBase'>): InternalSpecs;
export declare function recordPrice(record: RawSkuInfoEntry | null | undefined): SkuPriceResult | null;
export interface MtopAdapterOptions extends MtopClientOptions {
    client?: MtopClientLike;
}
export declare class MtopAdapter {
    readonly options: MtopAdapterOptions & {
        runtimeDir: string | null;
    };
    readonly client: MtopClientLike;
    constructor(options?: MtopAdapterOptions);
    withLog<T extends {
        data?: unknown;
    }>(operation: string, params: Record<string, unknown>, fn: () => Promise<T>): Promise<T>;
    search(keyword: string, options?: SearchOptions, signal?: AbortSignal): Promise<SdkResult<SearchData>>;
    fetchCatalog(itemId: string, signal?: AbortSignal): Promise<FetchedCatalog>;
    getSpecs(itemId: string, _options?: Record<string, unknown>, signal?: AbortSignal): Promise<SdkResult<PublicSpecs>>;
    detailFromCatalog(catalog: FetchedCatalog, itemId: string, spec: SpecInput): SdkResult<DetailData>;
    enrichStoreFans(catalog: FetchedCatalog, signal?: AbortSignal): Promise<FetchedCatalog>;
    getDetail(itemId: string, spec: SpecInput, _options?: Record<string, unknown>, signal?: AbortSignal): Promise<SdkResult<DetailData>>;
    getOrders(options?: OrdersOptions, signal?: AbortSignal): Promise<SdkResult<OrdersData>>;
    private fetchCartPayload;
    getCartList(signal?: AbortSignal): Promise<SdkResult<CartListData>>;
    addToCart(itemId: string, { skuId, quantity }?: CartAddOptions, signal?: AbortSignal): Promise<SdkResult<CartAddData>>;
    removeFromCart(cartId: string, signal?: AbortSignal): Promise<SdkResult<CartRemoveData>>;
    getReviewSummary(itemId: string, signal?: AbortSignal): Promise<SdkResult<ReviewSummaryData>>;
    batch(input: BatchInput, signal?: AbortSignal, { onProgress }?: BatchCallbacks): Promise<SdkResult<BatchData>>;
}
//# sourceMappingURL=mtop.d.ts.map