() => {
    const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    const pickTxt = (sels) => {
        for (const s of sels) {
            const el = document.querySelector(s);
            if (el) {
                const t = clean(el.innerText || el.textContent || '');
                if (t) return t;
            }
        }
        return '';
    };
    const title = pickTxt([
        '[class*="mainTitle"]',
        '[class*="ItemTitle--"] h1',
        'h1[class*="title"]',
        '.tb-main-title',
        'h1',
    ]);
    const priceText = pickTxt([
        '[class*="highlightPrice"] [class*="text"]',
        '[class*="priceText"]',
        '[class*="SecurityPrice"] [class*="text"]',
        '.tm-price',
        '.tb-rmb-num',
        '[class*="Price--"] [class*="text"]',
    ]);
    const stockText = pickTxt([
        '[class*="quantity"] [class*="stock"]',
        '[class*="Stock--"]',
        '#J_EmStock',
        '#J_SpanStock',
    ]);
    const shopName = pickTxt([
        '[class*="shopName"]',
        '[class*="ShopHeader"] [class*="title"]',
        '.tb-shop-name a',
        '.slogo-shopname',
    ]);

    document
        .querySelectorAll('[data-cdp-sku-opt]')
        .forEach((el) => el.removeAttribute('data-cdp-sku-opt'));
    const skuGroupSel = [
        '[class*="skuItem--"]',
        '[class*="SkuContent--"] [class*="skuItem"]',
        '.J_TSaleProp',
        'dl[class*="sku"]',
    ].join(', ');
    const groupNodes = Array.from(document.querySelectorAll(skuGroupSel));
    const groups = [];
    groupNodes.forEach((grp, gIdx) => {
        const gLabelSel = '[class*="labelText"], [class*="propName"], dt, [class*="skuTitle"]';
        const gLabelEl = grp.querySelector(gLabelSel);
        const groupName = gLabelEl
            ? clean(gLabelEl.textContent).replace(/[：:]\s*$/, '')
            : `规格${gIdx + 1}`;
        const optSel = '[class*="valueItem"], li[data-value], button, [role="option"]';
        const optEls = Array.from(grp.querySelectorAll(optSel)).filter((el) => {
            const txt = clean(el.textContent);
            return txt.length > 0 && txt.length < 120;
        });
        const values = [];
        optEls.forEach((opt, vIdx) => {
            const marker = `${gIdx}_${vIdx}`;
            opt.setAttribute('data-cdp-sku-opt', marker);
            const cls = String(opt.className || '');
            const selected =
                /select|active|current|checked/i.test(cls) ||
                opt.getAttribute('aria-checked') === 'true' ||
                opt.getAttribute('aria-selected') === 'true';
            const disabled =
                /disabled|outOfStock/i.test(cls) ||
                opt.hasAttribute('disabled') ||
                opt.getAttribute('aria-disabled') === 'true';
            values.push({
                marker,
                label: clean(opt.textContent),
                selected,
                disabled,
                dataValue: opt.getAttribute('data-value') || null,
            });
        });
        if (values.length > 0) {
            groups.push({ groupIndex: gIdx, name: groupName, values });
        }
    });

    const dsrSel = '[class*="shopScore"], [class*="dsr"], .shopdsr-item';
    const dsrNodes = Array.from(document.querySelectorAll(dsrSel))
        .map((el) => clean(el.textContent))
        .filter(Boolean);

    const rvSel = '[class*="Comment--"], [class*="rate-grid"] tr, [class*="ReviewItem"]';
    const reviews = Array.from(document.querySelectorAll(rvSel))
        .slice(0, 15)
        .map((el) => clean(el.innerText || el.textContent || ''))
        .filter((t) => t.length > 4);

    return {
        href: location.href,
        isTmall: location.hostname.includes('tmall.com'),
        title,
        priceText,
        stockText,
        shopName,
        dsr: dsrNodes,
        groups,
        reviews,
    };
}
