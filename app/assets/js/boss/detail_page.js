() => {
    const txt = (sel) => {
        const el = document.querySelector(sel);
        return el ? (el.innerText || el.textContent || '').trim() : '';
    };
    const jobName = txt('.job-banner .name h1, .job-banner .name');
    const salaryDesc = txt('.job-banner .salary, .salary');
    const postDescription = txt('.job-sec-text, .detail-section-item .text');
    const address = txt('.location-address, .job-address-desc');
    const brandName = txt('.sider-company .company-name a, .sider-company .company-name');
    const activeTimeDesc = txt('.boss-active-time');
    const bossName = txt('.job-boss-info h2.name, .boss-info .name');
    const bossTitle = txt('.job-boss-info .boss-info-attr');
    const tags = Array.from(document.querySelectorAll('.job-banner p span, .job-keyword-list li'))
        .map((el) => (el.textContent || '').replace(/\s+/g, ' ').trim())
        .filter(Boolean);
    return {
        href: location.href,
        jobName,
        salaryDesc,
        postDescription,
        address,
        brandName,
        activeTimeDesc,
        bossName,
        bossTitle,
        skills: tags,
    };
}
