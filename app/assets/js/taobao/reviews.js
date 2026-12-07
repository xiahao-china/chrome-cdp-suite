() => {
    const clean = (s) => String(s || '').replace(/\s+/g, ' ').trim();
    const cardSel = [
        '[class*="Comment--"]',
        '[class*="rate-grid"] tr',
        '[class*="ReviewItem"]',
        '[class*="commentItem"]',
    ].join(', ');
    const cards = Array.from(document.querySelectorAll(cardSel));
    const reviews = [];
    for (const card of cards) {
        const text = clean(card.innerText || card.textContent || '');
        if (!text || text.length < 3) continue;
        const imgs = Array.from(card.querySelectorAll('img'))
            .map((img) => img.getAttribute('src') || img.getAttribute('data-src') || '')
            .filter((u) => /alicdn\.com/i.test(u) && !/avatar|default|tps-\d+-\d+/i.test(u));
        const userEl = card.querySelector('[class*="userName"], [class*="nick"]');
        const skuEl = card.querySelector('[class*="meta"], [class*="sku"]');
        const contentSel = '[class*="content"], [class*="feedback"], .tm-rate-fulltxt';
        const contentEl = card.querySelector(contentSel);
        reviews.push({
            rate_id: card.getAttribute('data-id') || '',
            user_nick: userEl ? clean(userEl.textContent) : '',
            sku_info: skuEl ? clean(skuEl.textContent) : '',
            feedback: contentEl ? clean(contentEl.textContent) : text.slice(0, 300),
            feedback_date: '',
            pictures: imgs,
            local_files: [],
        });
    }
    return reviews;
}
