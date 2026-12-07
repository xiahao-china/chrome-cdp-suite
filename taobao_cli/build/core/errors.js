export class TaobaoError extends Error {
    code;
    details;
    constructor(code, message, details = null) {
        super(message);
        this.name = 'TaobaoError';
        this.code = code;
        this.details = details;
    }
}
export function checkAbort(signal) {
    if (signal?.aborted)
        throw new TaobaoError('CANCELLED', '任务已取消。');
}
export function getErrorCode(error, fallback = 'INTERNAL_ERROR') {
    if (error && typeof error === 'object' && 'code' in error && typeof error.code === 'string') {
        return error.code;
    }
    return fallback;
}
export function getErrorMessage(error) {
    if (error instanceof Error)
        return error.message;
    if (error && typeof error === 'object' && 'message' in error)
        return String(error.message ?? error);
    return String(error);
}
export function failure(operation, error, meta = {}) {
    const details = error && typeof error === 'object' && 'details' in error
        ? error.details ?? null
        : null;
    return {
        ok: false,
        operation,
        data: null,
        error: {
            code: getErrorCode(error, 'INTERNAL_ERROR'),
            message: getErrorMessage(error).trim(),
            details,
        },
        meta,
    };
}
export function requireId(value, name = 'itemId') {
    if (typeof value !== 'string' || !/^\d+$/.test(value)) {
        throw new TaobaoError('INVALID_ARGUMENT', `${name} 必须为数字字符串。`);
    }
    return value;
}
//# sourceMappingURL=errors.js.map