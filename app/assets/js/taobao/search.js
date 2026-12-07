() => {
    const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    const rootSel = '[class*="Content--content"], [class*="contentInner"], #mainsrp-itemlist';
    const root = document.querySelector(rootSel) || document;
    const linkSel = 'a[href*="item.htm"], a[href*="detail.tmall.com"]';
    const links = Array.from(root.querySelectorAll(linkSel));
    const seen = new Set();
    const items = [];
    for (const a of links) {
        const href = a.getAttribute('href') || '';
        if (href.includes('xxc=home_recommend')) continue;
        const m = /[?&]id=(\d+)/.exec(href);
        if (!m) continue;
        const itemId = m[1];
        if (seen.has(itemId)) continue;
        const cardSel = '[class*="doubleCardWrapper"], [class*="card--"], '
            + '[class*="item--"], .item, li';
        const card = a.closest(cardSel) || a;
        const cardText = clean(card.innerText || card.textContent || '');
        if (!cardText || cardText.length < 4) continue;
        seen.add(itemId);

        const titleEl = card.querySelector('[class*="title--"], [class*="Title--"], .title');
        let title = titleEl ? clean(titleEl.textContent) : '';
        if (!title) {
            title = clean(a.getAttribute('title') || a.textContent || '').slice(0, 100);
        }

        const priceMatch = /(?:¥|￥)\s*([0-9]+(?:\.[0-9]+)?)/.exec(cardText);
        const price = priceMatch ? priceMatch[1] : null;

        const salesSel = '[class*="realSales"], [class*="deal"], [class*="sales"]';
        const salesEl = card.querySelector(salesSel);
        const sales = salesEl ? clean(salesEl.textContent) : null;

        const shopSel = '[class*="shopNameText"], [class*="shopName"], .shop a';
        const shopEl = card.querySelector(shopSel);
        const shopName = shopEl ? clean(shopEl.textContent) : null;

        const imgEl = card.querySelector('img');
        const pic = imgEl
            ? imgEl.getAttribute('src') || imgEl.getAttribute('data-src') || ''
            : '';

        items.push({
            itemId,
            title,
            price,
            sales,
            shopName,
            pic: pic.startsWith('//') ? 'https:' + pic : pic,
            url: href.startsWith('//') ? 'https:' + href : href,
            isTmall: href.includes('tmall.com') || cardText.includes('天猫'),
        });
    }
    return { href: location.href, count: items.length, items };
}
