() => {
    const pane = document.querySelector('.job-detail-box, .job-detail-container, .job-detail-body');
    if (!pane) return null;
    const txt = (sel) => {
        const el = pane.querySelector(sel);
        return el ? (el.innerText || el.textContent || '').trim() : '';
    };
    const jobName = txt('.job-name, .name');
    const salaryDesc = txt('.salary');
    const postDescription = txt('.job-sec-text, .job-detail-section .desc');
    const bossTitle = txt('.boss-info-attr, .job-boss-info .name');
    const activeTimeDesc = txt('.boss-active-time');
    const address = txt('.job-address-desc, .location-address');
    const brandName = txt('.company-name, .sider-company .company-name');
    const tags = Array.from(pane.querySelectorAll('.tag-list li, .job-keyword-list li'))
        .map((el) => (el.textContent || '').replace(/\s+/g, ' ').trim())
        .filter(Boolean);
    if (!postDescription && !jobName) return null;
    return {
        jobName,
        salaryDesc,
        postDescription,
        bossTitle,
        activeTimeDesc,
        address,
        brandName,
        jobLabels: tags,
    };
}
