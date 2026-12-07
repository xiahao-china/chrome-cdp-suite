
() => {
  let clicked = 0;
  const btnSel = [
    'button[aria-label*="移除"]',
    'button[aria-label*="删除"]',
    'button[aria-label*="Remove"]',
    'button[aria-label*="Delete"]',
    '[data-test-id*="remove"]',
    'button'
  ].join(', ');
  const previews = Array.from(document.querySelectorAll('uploader-file-preview'));
  for (const card of previews) {
    const btn = card.querySelector(btnSel);
    if (btn) {
      btn.click();
      clicked += 1;
    }
  }
  return clicked;
}
