({ securityId, lid, encryptJobId }) => {
    document
        .querySelectorAll('[data-cdp-target-card]')
        .forEach((el) => el.removeAttribute('data-cdp-target-card'));
    const cardSel = '.job-card-box, .job-card-wrapper, li.job-card-wrap';
    const cards = Array.from(document.querySelectorAll(cardSel));
    for (const card of cards) {
        const a = card.querySelector('a.job-name, a.job-card-left, a[href*="/job_detail/"]');
        const href = a ? (a.getAttribute('href') || '') : '';
        if (encryptJobId && href.includes(encryptJobId)) {
            card.setAttribute('data-cdp-target-card', '1');
            return { found: true, href };
        }
        if (securityId && href.includes(securityId)) {
            card.setAttribute('data-cdp-target-card', '1');
            return { found: true, href };
        }
        if (lid && href.includes(lid)) {
            card.setAttribute('data-cdp-target-card', '1');
            return { found: true, href };
        }
    }
    return { found: false, href: '' };
}
