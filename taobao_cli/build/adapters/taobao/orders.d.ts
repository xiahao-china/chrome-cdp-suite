import type { OrderRecord, OrdersPagination } from '../../types.js';
export declare function mapOrder(group: Record<string, unknown>): OrderRecord;
export declare function extractOrders(payload: unknown): {
    orders: OrderRecord[];
    pagination: OrdersPagination;
};
export declare function assertOrdersPayload(payload: unknown): {
    orders: OrderRecord[];
    pagination: OrdersPagination;
};
//# sourceMappingURL=orders.d.ts.map