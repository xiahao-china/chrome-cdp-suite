
(selectors) => {
  const menuSel = (selectors.model_menu || ['[data-test-id="gem-mode-menu"]']).join(', ');
  let menu = null;
  for (const s of (selectors.model_menu || [])) {
    const el = document.querySelector(s);
    if (el && el.getBoundingClientRect().height > 0) { menu = el; break; }
  }
  if (!menu && menuSel) menu = document.querySelector(menuSel);
  if (!menu) return null;

  const options = [];
  const thinkingLevels = [];
  for (const item of Array.from(menu.querySelectorAll('gem-menu-item[role="menuitemradio"]'))) {
    const testId = item.getAttribute('data-test-id');
    const selected = item.getAttribute('aria-checked') === 'true'
      || item.classList.contains('selected');
    const disabled = item.hasAttribute('disabled')
      || item.getAttribute('aria-disabled') === 'true'
      || (testId || '').includes('upsell');
    const entry = {
      label: (item.innerText || '').replace(/\s+/g, ' ').trim(),
      testId,
      selected,
      disabled
    };
    if (testId && testId.startsWith('bard-mode-option-')) options.push(entry);
    else thinkingLevels.push(entry);
  }
  return { options, thinkingLevels };
}
