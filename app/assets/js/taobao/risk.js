() => {
    const href = location.href || '';
    const title = document.title || '';
    const hasLogin = /login\.(taobao|tmall)\.com/i.test(href);
    const sliderSel = [
        '#nc_1_n1z', '.baxia-dialog', '#baxia-dialog-content', '.nc-container', '.sufei-dialog'
    ].join(', ');
    const hasSlider = Boolean(
        /sec\.taobao\.com|punish|deny\.html/i.test(href) || document.querySelector(sliderSel)
    );
    return { href, title, hasLogin, hasSlider };
}
