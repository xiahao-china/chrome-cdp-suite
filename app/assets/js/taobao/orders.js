() => {
    const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    const boxSel = '.js-order-container, [class*="trade-order-main"], [data-id][class*="order"]';
    const containers = Array.from(document.querySelectorAll(boxSel));
    const orders = [];
    for (const box of containers) {
        const text = clean(box.innerText || box.textContent || '');
        if (!text) continue;
        const oidMatch = /(\d{14,22})/.exec(text);
        const orderId = oidMatch ? oidMatch[1] : (box.getAttribute('data-id') || '');
        const itemSel = 'a[href*="item.htm"], a[href*="detail.tmall.com"]';
        const itemLinks = Array.from(box.querySelectorAll(itemSel));
        const items = [];
        const seenTitle = new Set();
        for (const a of itemLinks) {
            const title = clean(a.textContent || a.getAttribute('title') || '');
            if (!title || seenTitle.has(title)) continue;
            seenTitle.add(title);
            const href = a.getAttribute('href') || '';
            const im = /[?&]id=(\d+)/.exec(href);
            items.push({ itemId: im ? im[1] : null, title, url: href });
        }
        orders.push({
            orderId,
            summaryText: text.slice(0, 400),
            items,
        });
    }
    return { href: location.href, count: orders.length, orders };
}
