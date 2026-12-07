
({ itemSelectors, limit }) => {
  const sel = (itemSelectors || ['[data-test-id="conversation"]']).join(', ');
  const items = Array.from(document.querySelectorAll(sel));
  const out = [];
  for (const el of items) {
    if (out.length >= limit) break;
    const a = el.matches('a[href*="/app/"]') ? el : el.querySelector('a[href*="/app/"]');
    const href = a ? a.getAttribute('href') : null;
    if (!href) continue;
    const threadId = href.split('/app/').pop().replace(/\/+$/, '');
    const title = ((a && a.innerText) || el.innerText || '').replace(/\s+/g, ' ').trim();
    const active = el.classList.contains('selected')
      || !!(a && (
        a.classList.contains('selected')
        || a.getAttribute('aria-current') === 'page'
        || location.pathname === href
      ));
    out.push({ threadId, title, href, active });
  }
  return out;
}
