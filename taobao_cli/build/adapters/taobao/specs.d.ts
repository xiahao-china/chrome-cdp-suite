import type { ExtractedCatalog, InternalSpecs, PublicSpecs, ResolvedSpec, SkuPriceResult, SpecInput } from '../../types.js';
export declare function expandNodes(data: unknown, { maxNodes, maxChildren }?: {
    maxNodes?: number;
    maxChildren?: number;
}): Record<string, unknown>[];
export declare function extractCatalogFromNodes(nodes: readonly Record<string, unknown>[]): ExtractedCatalog;
export declare function extractCatalog(payload: unknown): ExtractedCatalog;
export declare function publicSpecs(specs: InternalSpecs): PublicSpecs;
export declare function resolveSpec(specs: InternalSpecs, input: SpecInput | Record<string, unknown>): ResolvedSpec;
export declare function skuPrice(catalog: Pick<ExtractedCatalog, 'skuCore'>, skuId: string | null | undefined): SkuPriceResult | null;
//# sourceMappingURL=specs.d.ts.map