import type { CliEnvelope, OperationMeta, TaobaoErrorCode } from '../types.js';
export declare class TaobaoError extends Error {
    readonly code: TaobaoErrorCode;
    readonly details: unknown;
    constructor(code: TaobaoErrorCode, message: string, details?: unknown);
}
export declare function checkAbort(signal?: AbortSignal): void;
export declare function getErrorCode(error: unknown, fallback?: TaobaoErrorCode): string;
export declare function getErrorMessage(error: unknown): string;
export declare function failure(operation: string, error: unknown, meta?: OperationMeta | Record<string, never>): CliEnvelope<null, OperationMeta | Record<string, never>>;
export declare function requireId(value: unknown, name?: string): string;
//# sourceMappingURL=errors.d.ts.map