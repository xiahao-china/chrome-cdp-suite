() => {
    const href = location.href || '';
    const title = document.title || '';
    const rawBody = document.body && document.body.innerText ? document.body.innerText : '';
    const text = rawBody.slice(0, 1500);
    const sliderSel = [
        '.verify-slider', '#verify-slider', '.geetest_widget', '.nc-container', '.captcha-box'
    ].join(', ');
    const hasSlider = Boolean(document.querySelector(sliderSel));
    return { href, title, snippet: text, hasSlider };
}
