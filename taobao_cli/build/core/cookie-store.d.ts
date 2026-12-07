import type { CookieStore, CookieSummary } from '../types.js';
export declare function cookieStorePath(runtimeDir?: string | null): string;
export declare function rootCookiePath(): string;
export declare function loadCookies(runtimeDir?: string | null): Promise<CookieStore>;
export declare function saveCookies(store: CookieStore, runtimeDir?: string | null): Promise<void>;
export declare function cookieHeader(store: CookieStore): string;
export declare function mergeSetCookies(store: CookieStore, setCookieLines?: readonly string[]): boolean;
export declare function mergeCookieString(store: CookieStore, text: string): number;
export declare function cookieSummary(store: CookieStore): CookieSummary;
//# sourceMappingURL=cookie-store.d.ts.map