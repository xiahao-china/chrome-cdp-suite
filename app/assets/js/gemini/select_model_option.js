
(keywords) => {
  const sel = 'gem-menu-item[role="menuitemradio"], [role="menuitem"], [role="option"], mat-option';
  const candidates = Array.from(document.querySelectorAll(sel));
  for (const el of candidates) {
    const testId = (el.getAttribute('data-test-id') || '').toLowerCase();
    const disabled = el.hasAttribute('disabled')
      || el.getAttribute('aria-disabled') === 'true'
      || testId.includes('upsell');
    if (disabled) continue;
    const text = (el.innerText || el.getAttribute('aria-label') || '').toLowerCase();
    const haystack = `${text} ${testId}`;
    if (!haystack.trim()) continue;
    if (keywords.some((kw) => haystack.includes(kw))) {
      el.click();
      return (el.innerText || el.getAttribute('aria-label') || testId).replace(/\s+/g, ' ').trim();
    }
  }
  return null;
}
