() => {
    const cardSel = '.job-card-box, .job-card-wrapper, li.job-card-wrap';
    const cards = Array.from(document.querySelectorAll(cardSel));
    const items = [];
    for (const card of cards) {
        const linkEl = card.querySelector('a.job-name, a.job-card-left, a[href*="/job_detail/"]');
        const href = linkEl ? (linkEl.getAttribute('href') || '') : '';
        const jobMatch = /\/job_detail\/([^/.?]+)\.html/i.exec(href);
        const encryptJobId = jobMatch ? jobMatch[1] : '';
        let securityId = '';
        let lid = '';
        try {
            const u = new URL(href, location.origin);
            securityId = u.searchParams.get('securityId') || '';
            lid = u.searchParams.get('lid') || '';
        } catch (_e) {}
        if (!encryptJobId && !securityId) continue;

        const txt = (sel) => {
            const el = card.querySelector(sel);
            return el ? (el.textContent || '').replace(/\s+/g, ' ').trim() : '';
        };
        const title = txt('.job-name');
        const salaryDesc = txt('.salary, .job-salary');
        const areaText = txt('.job-area, .job-area-wrapper, .company-location');
        const parts = areaText.split(/[·\s]+/).filter(Boolean);
        const cityName = parts[0] || '';
        const areaDistrict = parts[1] || '';
        const tagEls = Array.from(card.querySelectorAll('.tag-list li, .job-tag-icon ~ span'));
        const tags = tagEls
            .map((el) => (el.textContent || '').replace(/\s+/g, ' ').trim())
            .filter(Boolean);
        const welfareText = txt('.info-desc');
        const welfareList = welfareText
            ? welfareText.split(/[，,、]/).map((s) => s.trim()).filter(Boolean)
            : [];
        const brandName = txt('.company-name a, .company-name, .boss-name');
        const compTags = Array.from(card.querySelectorAll('.company-tag-list li')).map((el) =>
            (el.textContent || '').replace(/\s+/g, ' ').trim()
        ).filter(Boolean);
        const bossName = txt('.info-public, .boss-name');
        const bossOnline = Boolean(card.querySelector('.boss-online-tag, .boss-online-icon'));

        items.push({
            encryptJobId,
            securityId,
            lid,
            jobName: title,
            salaryDesc,
            cityName,
            areaDistrict,
            jobExperience: tags[0] || '',
            jobDegree: tags[1] || '',
            skills: tags.slice(2),
            welfareList,
            jobLabels: tags,
            brandName,
            brandIndustry: compTags[0] || '',
            brandScaleName: compTags[compTags.length - 1] || '',
            bossName,
            bossOnline,
        });
    }
    const nextBtn = document.querySelector('.options-pages a:last-child, .ui-icon-arrow-right');
    const hasMore = Boolean(nextBtn && !nextBtn.classList.contains('disabled'));
    return {
        href: location.href,
        count: items.length,
        hasMore,
        items,
    };
}
