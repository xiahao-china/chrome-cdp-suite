
(selectors) => {
  for (const sel of selectors || []) {
    const nodes = document.querySelectorAll(sel);
    for (const el of nodes) {
      const rect = el.getBoundingClientRect();
      const visible = rect.width > 0 && rect.height > 0;
      const disabled = el.disabled || el.getAttribute('aria-disabled') === 'true';
      if (visible && !disabled) {
        el.click();
        return sel;
      }
    }
  }
  return null;
}
