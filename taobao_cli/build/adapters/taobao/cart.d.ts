import type { CartListData } from '../../types.js';
export declare function extractCart(payload: unknown): CartListData;
export declare function assertCartPayload(payload: unknown): CartListData;
export declare function parseAddCartResult(text: string): {
    cartQuantity?: string;
    cartPrice?: string;
    [key: string]: unknown;
} | null;
export declare function buildRemoveUpdateData(payload: Record<string, unknown>, cartId: string): {
    params: string;
};
//# sourceMappingURL=cart.d.ts.map