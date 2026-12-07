import { TaobaoError, requireId, checkAbort, getErrorCode, getErrorMessage } from '../../core/errors.js';
import { parsePrice } from '../../core/money.js';
import { MtopClient, withOperationLog, appendRequestLog } from '../../core/mtop-client.js';
import { normalizeUrl } from '../../core/url.js';
import { expandNodes, extractCatalogFromNodes, resolveSpec, publicSpecs, skuPrice } from './specs.js';
import { assertOrdersPayload } from './orders.js';
import { assertCartPayload, buildRemoveUpdateData } from './cart.js';
const ORDER_TAB_PATTERN = /^[a-z_]{2,20}$/;
// 订单接口挂在「已买到的宝贝」页面上下文；网关要求登录请求标记（ecode=1）。
const ORDER_REQUEST = {
    extraParams: { ecode: '1', AntiCreep: 'true', AntiFlood: 'true', LoginRequest: 'true', ttid: '##h5' },
    referer: 'https://buyertrade.taobao.com/trade/itemlist/list_bought_items.htm',
};
const ORDER_API = ['mtop.taobao.order.queryboughtlistV2', '1.0'];
// 评价计数接口：只要汇总字段，rateList 内容丢弃。
const RATE_API = ['mtop.taobao.rate.detaillist.get', '4.0'];
// 购物车内容接口：挂在 H5 购物车页面上下文，同样要求登录请求标记（ecode=1）。
const CART_API = ['mtop.trade.query.bag', '5.0'];
// addBag 3.1：购物车加购 MTOP 写接口（支持单品与多 SKU 规格），POST + ecode=1。
const ADD_BAG_API = ['mtop.trade.addBag', '3.1'];
// update.bag 4.0：购物车统一写接口（删除/改数量/勾选等），dinamicx 链接协议，POST。
const UPDATE_BAG_API = ['mtop.trade.update.bag', '4.0'];
const CART_REQUEST = {
    extraParams: { ecode: '1', AntiCreep: 'true', AntiFlood: 'true', LoginRequest: 'true', ttid: '##h5' },
    referer: 'https://main.m.taobao.com/cart/index.html',
};
const SORTS = {
    default: '',
    'price-asc': 'price-asc',
    'price-desc': 'price-desc',
    sales: 'sale-desc',
};
const clean = (value) => String(value || '').replace(/\s+/g, ' ').trim();
const stripTags = (value) => clean(String(value || '')
    .replace(/<[^>]+>/g, '')
    .replace(/&amp;/g, '&').replace(/&lt;/g, '<').replace(/&gt;/g, '>')
    .replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&nbsp;/g, ' '));
const ITEM_KEYS = ['itemId', 'item_id', 'id'];
const looksLikeItem = (row) => Boolean(row && typeof row === 'object'
    && ITEM_KEYS.some(key => /^\d{6,}$/.test(String(row[key] ?? ''))));
function collectRows(data) {
    if (Array.isArray(data?.itemsArray))
        return data.itemsArray;
    const nested = data?.data;
    if (Array.isArray(nested?.itemsArray))
        return nested.itemsArray;
    for (const node of expandNodes(data, { maxNodes: 2000, maxChildren: 200 })) {
        for (const value of Object.values(node)) {
            if (Array.isArray(value) && value.length && value.some(looksLikeItem)) {
                return value;
            }
        }
    }
    return [];
}
function mapItem(row) {
    const itemId = String(row.itemId ?? row.item_id ?? row.id ?? '');
    if (!/^\d+$/.test(itemId))
        return null;
    const priceObj = row.price && typeof row.price === 'object' ? row.price : null;
    const priceText = priceObj
        ? (priceObj.priceText ?? null)
        : (row.showPrice ?? row.view_price ?? row.priceText ?? (typeof row.price === 'string' ? row.price : null)) ?? null;
    const seller = row.seller && typeof row.seller === 'object' ? row.seller : null;
    const shopName = row.shopName ?? row.nick ?? row.shop_nick ?? seller?.shopName ?? null;
    const salesText = row.view_sales ?? row.salesText ?? row.sales ?? null;
    return {
        itemId,
        title: stripTags(row.title),
        priceText: priceText === null || priceText === undefined ? null : String(priceText),
        shopName: shopName === null || shopName === undefined ? null : String(shopName),
        salesText: salesText === null || salesText === undefined ? null : String(salesText),
        url: `https://item.taobao.com/item.htm?id=${itemId}`,
        imageUrl: normalizeUrl(row.picUrl ?? row.pic_path ?? row.imageUrl ?? row.pic),
    };
}
// 店铺信誉块：sellerNode = pcdetail 顶层 seller（DSR 三项），
// storeNode = componentsVO.storeCardVO（质量三评分/综合分/信用等级/标签）。
// h5 getdetail 路径两者皆无 → 返回 null，detail 输出如实标 store:null。
export function buildStoreRecord(sellerNode, storeNode) {
    const sellerTypeRaw = sellerNode?.sellerType ?? storeNode?.sellerType ?? null;
    const sellerType = typeof sellerTypeRaw === 'string' ? sellerTypeRaw : null;
    const dsr = Array.isArray(sellerNode?.evaluates)
        ? sellerNode.evaluates.map(entry => ({
            type: typeof entry.type === 'string' ? entry.type : null,
            title: clean(entry.title),
            score: clean(entry.score),
            levelText: typeof entry.levelText === 'string' ? clean(entry.levelText) : null,
        }))
        : null;
    const scores = Array.isArray(storeNode?.evaluates)
        ? storeNode.evaluates.map(entry => ({
            title: clean(entry.title),
            score: clean(entry.score),
        }))
        : null;
    const labels = Array.isArray(storeNode?.labelList)
        ? storeNode.labelList
            .map(entry => clean(entry?.contentDesc))
            .filter(Boolean)
        : null;
    if (!sellerType && !dsr && !scores && !labels)
        return null;
    const creditLevel = storeNode?.creditLevel;
    return {
        sellerType,
        isTmall: sellerType === 'B',
        dsr,
        scores,
        overallScore: typeof storeNode?.overallScore === 'string' ? clean(storeNode.overallScore) : null,
        creditLevel: typeof creditLevel === 'string' || typeof creditLevel === 'number' ? creditLevel : null,
        labels,
    };
}
// 与 DOM 版 buildSpecs 输出同构，但组/值全部来自 skuBase，无 DOM 参与。
export function buildMtopSpecs(itemId, catalog) {
    const props = Array.isArray(catalog.skuBase?.props) ? catalog.skuBase.props : [];
    const groups = props.map((prop, index) => ({
        groupId: String(prop.pid),
        name: clean(prop.name),
        index,
        values: (prop.values || []).map((value, valueIndex) => ({
            valueId: String(value.vid),
            label: clean(value.name),
            available: true,
            index: valueIndex,
        })),
    }));
    const nativeSkus = Array.isArray(catalog.skuBase?.skus) ? catalog.skuBase.skus : [];
    const variants = nativeSkus.flatMap(sku => {
        if (!sku.skuId || String(sku.skuId) === '0')
            return [];
        const selections = (sku.propPath || '').split(';').filter(Boolean).map(pair => {
            const [groupId = '', valueId = ''] = pair.split(':');
            return { groupId, valueId };
        });
        if (selections.length !== groups.length)
            return [];
        const label = selections.map(selection => {
            const group = groups.find(g => g.groupId === selection.groupId);
            return group?.values.find(v => v.valueId === selection.valueId)?.label;
        }).join(' / ');
        // 只用存在性校验判定 label 有效性；不做 'undefined' 字符串判断，
        // 否则真实规格名恰好含该词时会被误杀。
        if (selections.some(selection => !groups.find(g => g.groupId === selection.groupId)?.values.some(v => v.valueId === selection.valueId)))
            return [];
        return [{ specId: `sku:${sku.skuId}`, skuId: String(sku.skuId), selections, label }];
    });
    const firstSku = nativeSkus[0];
    if (!variants.length && !groups.length && nativeSkus.length === 1 && firstSku?.skuId && String(firstSku.skuId) !== '0') {
        variants.push({ specId: `sku:${firstSku.skuId}`, skuId: String(firstSku.skuId), selections: [], label: '默认规格' });
    }
    // 无规格组的单 SKU 商品沿用 DOM 版的 mode，保证 kind=default 可解析。
    const mode = groups.length ? (variants.length ? 'variants' : 'select-by-groups') : 'single-variant';
    return { itemId, groups, variants, mode };
}
function defaultPrice(catalog) {
    const record = catalog.skuCore?.sku2info?.['0'];
    return recordPrice(record);
}
// skuPrice 依赖 parsePrice 对「title + 价格」整串的解析；MTOP 返回里
// priceTitle 有时是「淘金币可抵」之类的文案，直接单解析 priceText 兜底。
export function recordPrice(record) {
    const text = record?.price?.priceText;
    if (typeof text !== 'string')
        return null;
    const price = parsePrice([text]);
    return price ? { ...price, basis: 'api-displayed', stock: record?.quantity ?? null } : null;
}
function skuPriceLoose(catalog, skuId) {
    if (!skuId || skuId === '0')
        return null;
    return skuPrice(catalog, skuId) || recordPrice(catalog.skuCore?.sku2info?.[skuId]);
}
export class MtopAdapter {
    options;
    client;
    constructor(options = {}) {
        this.options = { runtimeDir: null, ...options };
        this.client = options.client || new MtopClient(options);
    }
    // 操作日志包装器：每次业务查询落一行（查询类型/入参/完整业务结果或错误），
    // 与 mtop-client 的 HTTP 请求日志互补。日志是旁路，写失败不影响查询本身。
    async withLog(operation, params, fn) {
        return withOperationLog(this.options.runtimeDir, operation, params, 'MTOP_ERROR', fn);
    }
    async search(keyword, options = {}, signal) {
        if (typeof keyword !== 'string' || !keyword.trim())
            throw new TaobaoError('INVALID_ARGUMENT', '关键词不能为空。');
        keyword = keyword.trim();
        const params = { page: 1, limit: 20, sort: 'default', ...options };
        if (!Number.isInteger(params.page) || params.page < 1 || !Number.isInteger(params.limit) || params.limit < 1 || params.limit > 48 || !(params.sort in SORTS)) {
            throw new TaobaoError('INVALID_ARGUMENT', 'page 须为正整数，limit 为 1–48，sort 为 default/price-asc/price-desc/sales。');
        }
        return this.withLog('search', { keyword, ...params }, async () => {
            const data = await this.client.request('mtop.taobao.wsearch.appsearch', '1.0', {
                q: keyword, search_action: 'initiative', page: String(params.page),
                n: String(params.limit), sversion: '9.9.9', ...(SORTS[params.sort] ? { sort: SORTS[params.sort] } : {}),
            }, { signal });
            const items = collectRows(data).map(mapItem).filter((item) => item !== null).slice(0, params.limit);
            if (!items.length)
                throw new TaobaoError('NO_RESULTS', '搜索接口未返回商品数据；可能是关键词无结果或返回结构变化。');
            return {
                data: {
                    keyword, page: params.page, sort: params.sort,
                    items: items.map(item => ({
                        ...item,
                        priceSummary: { ...(parsePrice([item.priceText]) || { amount: null, display: item.priceText }), scope: 'item-summary' },
                    })),
                    total: null,
                },
                meta: { provider: 'mtop-http', observedAt: new Date().toISOString() },
            };
        });
    }
    // 详情接口双保险：PC pcdetail 优先（实测含完整 skuBase/skuCore/店铺信誉/shopUrl，
    // H5 getdetail 6.0 实测 360/360 缺 skuBase 均回退到 pcdetail，反转顺序可少打一半请求并降低风控暴露），
    // 拿不到 skuBase/skuCore 时再降级 H5 接口。
    // 接口级失败（MTOP_ERROR/NETWORK_ERROR）同样降级到备用接口；取消、鉴权与风控错误直接上抛。
    // 商品标题/店铺名与规格数据可能分布在不同层级，同一次响应里一并深搜提取。
    // 注意：若降级到 H5 路径，响应里没有店铺信誉节点，store 为 null。
    async fetchCatalog(itemId, signal) {
        const attempts = [
            ['mtop.taobao.pcdetail.data.get', '1.0', {
                    id: itemId, detail_v: '3.3.2',
                    exParams: JSON.stringify({ id: itemId, domain: 'https://item.taobao.com', path_name: '/item.htm' }),
                }],
            ['mtop.taobao.detail.getdetail', '6.0', { id: itemId, exParams: JSON.stringify({ id: itemId }) }],
        ];
        let lastError = null;
        for (let idx = 0; idx < attempts.length; idx++) {
            const attempt = attempts[idx];
            if (!attempt)
                continue;
            const [api, version, data] = attempt;
            const nextApi = attempts[idx + 1]?.[0] ?? null;
            let payload;
            try {
                payload = await this.client.request(api, version, data, { signal });
            }
            catch (error) {
                // 取消/登录态失效/风控拦截都不值得换接口再试：前两者与接口无关，
                // RGV587 风控按请求指纹拦，PC 与 H5 接口走同一个网关指纹。
                const code = getErrorCode(error);
                if (code === 'CANCELLED' || code === 'AUTH_REQUIRED' || code === 'RISK_CONTROL')
                    throw error;
                lastError = error;
                if (nextApi) {
                    const now = Date.now();
                    await appendRequestLog(this.options.runtimeDir, {
                        t: now, ts: new Date(now).toISOString(), api: 'catalog-fallback',
                        itemId, fromApi: api, toApi: nextApi, ok: false, reason: getErrorCode(error, 'MTOP_ERROR'),
                    });
                }
                continue;
            }
            const nodes = expandNodes(payload, { maxNodes: 2000, maxChildren: 200 });
            const catalog = extractCatalogFromNodes(nodes);
            if (catalog.skuBase || catalog.skuCore) {
                // item 对象不一定带 itemId 字段；skuBase/props 值对象只有 name，不会误匹配。
                // 店铺字段在不同响应层级名称不一，复用同一趟展开的 nodes 按优先级取出。
                // sellerNode：B 店带 shopName；C 店（集市/个人转卖）只有 sellerNick+sellerType+evaluates。
                // storeNode：B 店 storeCardVO 带 labelList+evaluates；C 店只剩 sellerType+creditLevel（无 evaluates）。
                let itemNode = null;
                let sellerNode = null;
                let storeNode = null;
                let shopIds = null;
                let shopUrl = null;
                for (const node of nodes) {
                    if (!itemNode && typeof node.title === 'string' && stripTags(node.title).length > 1)
                        itemNode = node;
                    if (!sellerNode) {
                        if (typeof node.shopName === 'string' && node.shopName)
                            sellerNode = node;
                        else if (Array.isArray(node.evaluates) && node.sellerType)
                            sellerNode = node;
                        else if (typeof node.shopNameText === 'string' && node.shopNameText)
                            sellerNode = node;
                        else if (typeof node.nick === 'string' && node.nick)
                            sellerNode = node;
                    }
                    if (!storeNode) {
                        if (Array.isArray(node.labelList) && Array.isArray(node.evaluates))
                            storeNode = node;
                        else if (node.sellerType && node.creditLevel != null && !Array.isArray(node.evaluates))
                            storeNode = node;
                    }
                    // seller 节点带数字型 sellerId+shopId（仅 pcdetail 路径），供粉丝数串联查询用。
                    if (!shopIds && node.sellerId != null && node.shopId != null) {
                        shopIds = { sellerId: String(node.sellerId), shopId: String(node.shopId) };
                    }
                    // 店铺 URL（pcdetail 路径，如 https://shop131282813.taobao.com/category.htm）：
                    // 店铺内搜索（shop-search）凭它定位子域名；C 店可能只有 pcShopUrl。
                    if (!shopUrl) {
                        if (typeof node.shopUrl === 'string' && node.shopUrl)
                            shopUrl = node.shopUrl;
                        else if (typeof node.pcShopUrl === 'string' && node.pcShopUrl) {
                            shopUrl = node.pcShopUrl.startsWith('//') ? `https:${node.pcShopUrl}` : node.pcShopUrl;
                        }
                    }
                    if (itemNode && sellerNode && storeNode && shopIds && shopUrl)
                        break;
                }
                const shop = (shopIds || shopUrl)
                    ? { ...(shopIds ?? {}), ...(shopUrl ? { shopUrl } : {}) }
                    : null;
                const resolvedShopName = sellerNode
                    ? (sellerNode.shopName || sellerNode.shopNameText || sellerNode.nick || sellerNode.sellerNick || null)
                    : null;
                return {
                    ...catalog,
                    sourceApi: api,
                    shop,
                    item: {
                        title: typeof itemNode?.title === 'string' ? itemNode.title : null,
                        images: Array.isArray(itemNode?.images) ? itemNode.images : null,
                        shopName: resolvedShopName != null ? String(resolvedShopName) : null,
                    },
                    store: buildStoreRecord(sellerNode, storeNode),
                };
            }
            if (nextApi) {
                const now = Date.now();
                await appendRequestLog(this.options.runtimeDir, {
                    t: now, ts: new Date(now).toISOString(), api: 'catalog-fallback',
                    itemId, fromApi: api, toApi: nextApi, ok: false, reason: 'missing-sku',
                });
            }
        }
        // 两次尝试都没解析出规格数据：明确按失效商品报错，不返回空壳 catalog。
        throw new TaobaoError('ITEM_UNAVAILABLE', '商品已失效、下架或接口未返回数据。', lastError ? { lastFallbackError: getErrorMessage(lastError) } : null);
    }
    async getSpecs(itemId, _options = {}, signal) {
        requireId(itemId);
        return this.withLog('specs', { itemId }, async () => {
            const catalog = await this.fetchCatalog(itemId, signal);
            const specs = buildMtopSpecs(itemId, catalog);
            return { data: publicSpecs(specs), meta: { provider: 'mtop-http', observedAt: new Date().toISOString() } };
        });
    }
    // 从已拉取的 catalog 解析单规格详情；batch 用它复用同商品的 catalog，避免重复请求。
    detailFromCatalog(catalog, itemId, spec) {
        const specs = buildMtopSpecs(itemId, catalog);
        const selection = resolveSpec(specs, spec);
        // 指定了具体 SKU 时只认 sku2info 里该 SKU 的价，缺失就明确报错；
        // 仅 default 模式（无 skuId）才允许回退到商品默认价——杜绝把引流价冒充规格价。
        const price = selection.skuId ? skuPriceLoose(catalog, selection.skuId) : defaultPrice(catalog);
        if (!price) {
            const code = selection.skuId ? 'SKU_PRICE_UNCONFIRMED' : 'DEFAULT_PRICE_UNCONFIRMED';
            throw new TaobaoError(code, selection.skuId
                ? '接口未返回该规格的价格，无法核验；不返回猜测值。'
                : '接口未返回商品默认价格，无法核验。');
        }
        const imageUrls = Array.isArray(catalog.item?.images) ? catalog.item.images.map(String) : [];
        return {
            data: {
                itemId, specId: selection.specId, skuId: selection.skuId,
                specLabel: selection.label, selections: selection.selections,
                title: catalog.item?.title ? stripTags(catalog.item.title) : null,
                url: `https://item.taobao.com/item.htm?id=${itemId}`,
                shopName: catalog.item?.shopName || null,
                shop: catalog.shop ?? null,
                store: catalog.store ?? null,
                price: {
                    amount: price.amount, currency: price.currency, basis: price.basis, display: price.display,
                    scope: selection.skuId ? 'selected-spec' : 'item-default', observedAt: new Date().toISOString(),
                },
                stock: price.stock ?? null, shipping: null,
                attributes: specs.groups.map(group => ({ name: group.name, values: group.values.map(value => value.label) })),
                description: null, imageUrls,
                selectedLabels: selection.expected.map(value => value.label),
            },
            meta: {
                provider: selection.skuId ? 'mtop-http-sku' : 'mtop-http-default',
                observedAt: new Date().toISOString(),
                priceEvidence: selection.skuId ? 'sku-id-map' : 'default-sku',
                coverage: { stock: price.stock != null, shipping: false, attributes: specs.groups.length > 0, description: false, store: Boolean(catalog.store) },
            },
        };
    }
    // 店铺级增强信息（粉丝数/金牌卖家）：pcdetail 响应本身不含这些字段，
    // 需凭 seller 节点的 sellerId+shopId 额外调一次 impression.logo.get（走全局限速）。
    // 粉丝数是店铺选择的关键依据，因此 detail 串联查询；失败不打断 detail——
    // 它是增强字段，拿不到就保持原 store 不变。取消/鉴权/风控错误照常上抛。
    async enrichStoreFans(catalog, signal) {
        const { sellerId, shopId } = catalog.shop ?? {};
        if (!sellerId || !shopId)
            return catalog;
        let payload;
        try {
            payload = await this.client.request('mtop.taobao.shop.impression.logo.get', '1.0', { sellerId, shopId }, { signal });
        }
        catch (error) {
            const code = getErrorCode(error);
            if (code === 'CANCELLED' || code === 'AUTH_REQUIRED' || code === 'RISK_CONTROL')
                throw error;
            return catalog;
        }
        const result = payload?.result;
        if (!result || result.fansNum == null)
            return catalog;
        const fans = {
            fansNum: typeof result.fansNum === 'number' ? result.fansNum : String(result.fansNum),
            ifHideFansNum: Boolean(result.ifHideFansNum),
            goldenSeller: Boolean(result.goldenSeller),
        };
        const baseStore = catalog.store ?? {
            sellerType: null, isTmall: false, dsr: null, scores: null, overallScore: null, creditLevel: null, labels: null,
        };
        catalog.store = { ...baseStore, ...fans };
        return catalog;
    }
    async getDetail(itemId, spec, _options = {}, signal) {
        requireId(itemId);
        return this.withLog('detail', { itemId, spec: spec ?? null }, async () => {
            const catalog = await this.fetchCatalog(itemId, signal);
            await this.enrichStoreFans(catalog, signal);
            return this.detailFromCatalog(catalog, itemId, spec);
        });
    }
    // 购物记录（已买到的宝贝）。服务端固定每页 15 条；page 为正整数，
    // pages（1–50，默认 1）支持从 page 起连续翻页合并（页间隔走全局限速），
    // tab 为订单页签（all/...），缺省 all。
    async getOrders(options = {}, signal) {
        const params = { page: 1, pages: 1, tab: 'all', ...options };
        if (!Number.isInteger(params.page) || params.page < 1) {
            throw new TaobaoError('INVALID_ARGUMENT', 'page 须为正整数。');
        }
        if (!Number.isInteger(params.pages) || params.pages < 1 || params.pages > 50) {
            throw new TaobaoError('INVALID_ARGUMENT', 'pages 须为 1–50 的整数。');
        }
        if (!ORDER_TAB_PATTERN.test(params.tab)) {
            throw new TaobaoError('INVALID_ARGUMENT', 'tab 须为 2–20 位小写字母/下划线（已验证的值：all；其他页签码未经实测）。');
        }
        return this.withLog('orders', { page: params.page, pages: params.pages, tab: params.tab }, async () => {
            const fetchOne = async (pageNo) => {
                const payload = await this.client.request(ORDER_API[0], ORDER_API[1], {
                    spm: 'a2141.7756461.2.6', page: pageNo, tabCode: params.tab, appVersion: '1.0', appName: 'tborder',
                }, { signal, ...ORDER_REQUEST });
                return assertOrdersPayload(payload);
            };
            if (params.pages === 1) {
                const { orders, pagination } = await fetchOne(params.page);
                return {
                    data: { page: params.page, tab: params.tab, orders, pagination },
                    meta: { provider: 'mtop-http-orders', observedAt: new Date().toISOString() },
                };
            }
            // 连续翻页：逐页请求合并。空页即止；有分页元数据时到 totalPage 提前收尾；
            // 翻过最后一页时接口会抛 NO_RESULTS——非首轮捕获后视为正常到末页，保留已拉取数据。
            const merged = [];
            let lastPagination = null;
            for (let offset = 0; offset < params.pages; offset++) {
                let pageResult;
                try {
                    pageResult = await fetchOne(params.page + offset);
                }
                catch (error) {
                    if (getErrorCode(error) === 'NO_RESULTS' && offset > 0 && lastPagination)
                        break;
                    throw error;
                }
                lastPagination = pageResult.pagination;
                merged.push(...pageResult.orders);
                const totalPage = pageResult.pagination.totalPage;
                if (!pageResult.orders.length || (typeof totalPage === 'number' && Number.isInteger(totalPage) && params.page + offset >= totalPage))
                    break;
            }
            if (!lastPagination)
                throw new TaobaoError('NO_RESULTS', '订单接口未返回订单数据。');
            return {
                data: { page: params.page, tab: params.tab, orders: merged, pagination: lastPagination },
                meta: { provider: 'mtop-http-orders', observedAt: new Date().toISOString() },
            };
        });
    }
    // 购物车原始组件树（内部公共请求）：getCartList / addToCart 回读 / removeFromCart 共用，
    // 避免写操作内部回读时在操作日志里多写一条嵌套的 cart-list 记录。
    async fetchCartPayload(signal) {
        return this.client.request(CART_API[0], CART_API[1], {
            isPage: true, extStatus: 0, netType: 0,
            exParams: JSON.stringify({ mergeCombo: true, version: '1.1.1', globalSell: 1 }),
        }, { signal, ...CART_REQUEST });
    }
    // 购物车内容（只读）。返回条目列表 + 店铺列表 + 结算汇总；
    // 与 orders 同为登录态接口，走 ecode=1 请求标记。
    async getCartList(signal) {
        return this.withLog('cart-list', {}, async () => {
            const payload = await this.fetchCartPayload(signal);
            const cart = assertCartPayload(payload);
            return {
                data: cart,
                meta: { provider: 'mtop-http-cart', observedAt: new Date().toISOString() },
            };
        });
    }
    // 加入购物车（写操作）：mtop.trade.addBag 3.1 (POST) + 回读 query.bag 核对。
    // 2026-12-07 真机验证：兼容单品与多 SKU 规格（cartFrom=taobao_client），
    // 返回 cartId / cartQuantity，全程复用 MtopClient 限速、日志与风控/登录态错误分类。
    async addToCart(itemId, { skuId = null, quantity = 1 } = {}, signal) {
        requireId(itemId);
        if (!Number.isInteger(quantity) || quantity < 1 || quantity > 999) {
            throw new TaobaoError('INVALID_ARGUMENT', 'quantity 须为 1–999 的整数。');
        }
        if (skuId != null && !/^\d+$/.test(String(skuId))) {
            throw new TaobaoError('INVALID_ARGUMENT', 'skuId 须为纯数字（specs 命令输出的 skuId）。');
        }
        return this.withLog('cart-add', { itemId, skuId: skuId ?? null, quantity }, async () => {
            checkAbort(signal);
            const addBagData = {
                itemId: String(itemId),
                quantity: String(quantity),
                cartFrom: 'taobao_client',
                ...(skuId ? { skuId: String(skuId) } : {}),
            };
            const result = await this.client.request(ADD_BAG_API[0], ADD_BAG_API[1], addBagData, {
                signal,
                ...CART_REQUEST,
                referer: `https://item.taobao.com/item.htm?id=${itemId}`,
                method: 'POST',
            });
            const cartId = result.cartId != null && /^\d+$/.test(String(result.cartId))
                ? String(result.cartId)
                : null;
            const parsedQty = Number.parseInt(String(result.cartQuantity ?? ''), 10);
            const cartQuantity = Number.isFinite(parsedQty) ? parsedQty : null;
            // 回读核对：优先按 addBag 返回的 cartId 精确匹配，其次按 itemId + skuId 匹配。
            const cart = assertCartPayload(await this.fetchCartPayload(signal));
            const entry = (cart.items || []).find(item => (cartId && item.cartId === cartId)
                || (item.itemId === String(itemId)
                    && (skuId ? item.sku?.skuId === String(skuId) : item.sku === null || item.sku === undefined)));
            return {
                data: {
                    cartId: entry?.cartId ?? cartId,
                    itemId: String(itemId),
                    skuId: skuId ?? null,
                    quantity,
                    added: true,
                    cartQuantity,
                    entryFound: Boolean(entry),
                    entry: entry ?? null,
                },
                meta: {
                    provider: 'mtop-http-cart-add',
                    observedAt: new Date().toISOString(),
                    verification: entry ? 'query-bag-confirmed' : 'not-in-current-page',
                    note: entry ? undefined : 'mtop.trade.addBag 已返回成功，但 query.bag 当前页未出现该条目——购物车可能分页或待生效，请人工核对。',
                },
            };
        });
    }
    // 删除购物车条目（写操作）：mtop.trade.update.bag 4.0（dinamicx 链接协议）。
    // 流程 = query.bag 拉新树（取 linkage 签名与组件）→ 构造删除 payload POST
    // update.bag → 回读 query.bag 核对条目消失。共 3 次请求，全程走限速。
    // 删除不可逆；契约详见 cart.js buildRemoveUpdateData 注释（官方 bundle 逆向
    // + 2026-11-14 真实探针验证）。
    async removeFromCart(cartId, signal) {
        requireId(String(cartId), 'cartId');
        return this.withLog('cart-remove', { cartId }, async () => {
            const payload = await this.fetchCartPayload(signal);
            const keyname = `item_${cartId}`;
            const components = (payload?.data && typeof payload.data === 'object' ? payload.data : {});
            const trigger = components[keyname];
            if (!trigger || trigger.tag !== 'item') {
                throw new TaobaoError('NO_RESULTS', `购物车中不存在条目 ${cartId}（可能已删除或 cartId 失效）。可用 cart-list 查看当前条目及其 cartId。`);
            }
            const updateData = buildRemoveUpdateData(payload, cartId);
            await this.client.request(UPDATE_BAG_API[0], UPDATE_BAG_API[1], updateData, {
                signal, ...CART_REQUEST, method: 'POST',
            });
            // 回读核对：update.bag 响应结构与 query.bag 不同，条目删除与否以回读为准。
            const verify = await this.fetchCartPayload(signal);
            const after = (verify?.data && typeof verify.data === 'object' ? verify.data : {});
            const entryGone = !(after[keyname] && after[keyname].tag === 'item');
            return {
                data: {
                    cartId: String(cartId),
                    itemId: trigger.fields?.itemId != null ? String(trigger.fields.itemId) : null,
                    title: typeof trigger.fields?.title === 'string' ? trigger.fields.title : null,
                    removed: true,
                    entryGone,
                    remainingCount: Object.values(after).filter(c => c?.tag === 'item').length,
                },
                meta: {
                    provider: 'mtop-http-cart-remove', observedAt: new Date().toISOString(),
                    verification: entryGone ? 'query-bag-confirmed' : 'entry-still-present',
                    note: entryGone ? undefined : 'update.bag 已返回成功但回读仍见该条目——可能是分页/生效延迟，请人工核对。',
                },
            };
        });
    }
    // 评价计数（1 次请求，rateList 内容丢弃）。total 是平台封顶值（2000/1000 等），
    // 真实数量级以 totalFuzzy 模糊文本为准；foldedDefault 为折叠的默认好评数，
    // 占比高提示刷单嫌疑。平台已隐藏差评数（hideBadCount），无中差评分项可取。
    async getReviewSummary(itemId, signal) {
        requireId(itemId);
        return this.withLog('review-summary', { itemId }, async () => {
            const payload = await this.client.request(RATE_API[0], RATE_API[1], {
                auctionNumId: itemId, currentPage: '1', pageSize: '10', orderType: '',
            }, { signal, referer: `https://item.taobao.com/item.htm?id=${itemId}` });
            // 汇总字段实测为字符串（"2000"/"1629"），统一转数字；解析不了保持 null。
            const toCount = (value) => {
                const num = Number(value);
                return Number.isFinite(num) && String(value).trim() !== '' ? num : null;
            };
            const total = toCount(payload?.total);
            const folded = toCount(payload?.foldCount);
            const fuzzy = [payload?.totalFuzzy, payload?.fuzzyRateCount]
                .find((value) => typeof value === 'string' && value.length > 0) || null;
            return {
                data: {
                    itemId,
                    total,
                    totalFuzzy: fuzzy,
                    foldedDefault: folded,
                    foldedRatio: total && folded !== null ? `${Math.round((folded / total) * 100)}%` : null,
                    note: 'total 为平台封顶值，真实数量级见 totalFuzzy；foldedDefault 为折叠的默认好评数，占比高提示刷单嫌疑。',
                },
                meta: { provider: 'mtop-http-rate', observedAt: new Date().toISOString() },
            };
        });
    }
    // 批量执行：单项失败不影响其余项；但登录态失效（AUTH_REQUIRED）或风控拦截
    // （RISK_CONTROL）会立即终止整批——那两种状态下继续请求只会逐项重复失败
    // 并持续累积坏指纹（登录态体检：不带坏状态去撞接口）。
    async batch(input, signal, { onProgress } = {}) {
        return this.withLog('batch', {
            searches: (input.searches || []).length,
            products: (input.products || []).length,
        }, async () => {
            const results = [];
            const isFatal = (error) => {
                const code = getErrorCode(error);
                return code === 'AUTH_REQUIRED' || code === 'RISK_CONTROL';
            };
            let aborted = null;
            const toAbort = (error) => isFatal(error) ? { code: getErrorCode(error, 'MTOP_ERROR'), message: getErrorMessage(error) } : null;
            const emitProgress = async () => {
                if (!onProgress)
                    return;
                const failed = results.filter(item => 'error' in item).length;
                await onProgress({
                    results: [...results],
                    total: results.length,
                    succeeded: results.length - failed,
                    failed,
                    ...(aborted ? { aborted } : {}),
                });
            };
            for (const entry of input.searches || []) {
                if (aborted)
                    break;
                const { keyword, options } = typeof entry === 'string' ? { keyword: entry, options: {} } : entry;
                try {
                    results.push({ kind: 'search', keyword, result: await this.search(keyword, options, signal) });
                }
                catch (error) {
                    results.push({ kind: 'search', keyword, error: { code: getErrorCode(error, 'MTOP_ERROR'), message: getErrorMessage(error) } });
                    if (!aborted)
                        aborted = toAbort(error);
                }
                await emitProgress();
            }
            for (const product of input.products || []) {
                if (aborted)
                    break;
                const specs = Array.isArray(product.specs) && product.specs.length ? product.specs : [null];
                // 同商品只拉一次 catalog，多规格在内存里复用——否则 N 个规格 = N 次详情请求。
                let catalog = null;
                try {
                    requireId(product.itemId);
                    catalog = await this.fetchCatalog(product.itemId, signal);
                }
                catch (error) {
                    const errSummary = { code: getErrorCode(error, 'MTOP_ERROR'), message: getErrorMessage(error) };
                    for (const spec of specs) {
                        results.push(spec
                            ? { kind: 'detail', itemId: product.itemId, error: errSummary }
                            : { kind: 'specs', itemId: product.itemId, error: errSummary });
                    }
                    if (!aborted)
                        aborted = toAbort(error);
                    await emitProgress();
                    continue;
                }
                for (const spec of specs) {
                    try {
                        if (spec) {
                            results.push({ kind: 'detail', itemId: product.itemId, result: this.detailFromCatalog(catalog, product.itemId, spec) });
                        }
                        else {
                            results.push({
                                kind: 'specs',
                                itemId: product.itemId,
                                result: { data: publicSpecs(buildMtopSpecs(product.itemId, catalog)), meta: { provider: 'mtop-http', observedAt: new Date().toISOString() } },
                            });
                        }
                    }
                    catch (error) {
                        const errSummary = { code: getErrorCode(error, 'MTOP_ERROR'), message: getErrorMessage(error) };
                        results.push(spec
                            ? { kind: 'detail', itemId: product.itemId, error: errSummary }
                            : { kind: 'specs', itemId: product.itemId, error: errSummary });
                        if (isFatal(error)) {
                            if (!aborted)
                                aborted = toAbort(error);
                            break;
                        }
                    }
                }
                await emitProgress();
            }
            const failed = results.filter(item => 'error' in item).length;
            const finalAborted = aborted;
            return {
                data: {
                    results, total: results.length, succeeded: results.length - failed, failed,
                    ...(finalAborted ? {
                        aborted: finalAborted,
                        note: `批量在第 ${results.length} 项后提前终止（${finalAborted.code}）：登录态失效或风控拦截时继续执行只会逐项重复失败，剩余条目未执行。处理后重跑即可。`,
                    } : {}),
                },
                meta: { provider: 'mtop-http', observedAt: new Date().toISOString() },
            };
        });
    }
}
//# sourceMappingURL=mtop.js.map