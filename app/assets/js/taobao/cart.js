() => {
    const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    document
        .querySelectorAll('[data-cdp-cart-del]')
        .forEach((el) => el.removeAttribute('data-cdp-cart-del'));
    const rowSel = [
        '[class*="trade-cart-item"]',
        '.item-holder',
        '[class*="cartItem--"]',
        '[id^="J_Item_"]',
    ].join(', ');
    const rows = Array.from(document.querySelectorAll(rowSel));
    const items = [];
    rows.forEach((row, idx) => {
        const text = clean(row.innerText || row.textContent || '');
        if (!text) return;
        const link = row.querySelector('a[href*="item.htm"], a[href*="detail.tmall.com"]');
        const href = link ? (link.getAttribute('href') || '') : '';
        const idMatch = /[?&]id=(\d+)/.exec(href);
        const itemId = idMatch ? idMatch[1] : null;
        const rawId =
            row.getAttribute('data-cartid') ||
            (row.id ? row.id.replace(/^J_Item_/, '') : '') ||
            row.getAttribute('data-id') ||
            '';
        const cartId = /^\d+$/.test(rawId) ? rawId : (itemId || String(idx));
        const titleEl = row.querySelector('[class*="itemTitle"], .item-title, a[title]');
        const fallbackTitle = clean(link?.textContent || '');
        const title = titleEl
            ? clean(titleEl.textContent || titleEl.getAttribute('title') || '')
            : fallbackTitle;
        const skuEl = row.querySelector('[class*="skuInfo"], .sku-line, [class*="prop"]');
        const skuText = skuEl ? clean(skuEl.textContent) : null;
        const priceMatch = /(?:¥|￥)\s*([0-9]+(?:\.[0-9]+)?)/.exec(text);
        const qtyInput = row.querySelector('input[type="text"], input.text-amount');
        const quantity = qtyInput ? Number.parseInt(qtyInput.value || '1', 10) : 1;
        const cb = row.querySelector('input[type="checkbox"]');
        const delBtn = Array.from(row.querySelectorAll('a, button, span')).find((el) =>
            clean(el.textContent) === '删除'
        );
        if (delBtn) delBtn.setAttribute('data-cdp-cart-del', cartId);
        items.push({
            cartId,
            itemId,
            title,
            skuText,
            priceText: priceMatch ? priceMatch[1] : null,
            quantity: Number.isInteger(quantity) ? quantity : 1,
            isChecked: cb ? Boolean(cb.checked) : false,
            url: href,
        });
    });
    return { href: location.href, count: items.length, items };
}
