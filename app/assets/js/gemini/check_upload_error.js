
() => {
  const sels = [
    'mat-snack-bar-container',
    '.mat-mdc-snack-bar-label',
    '[role="alert"]'
  ];
  const errKeywords = [
    'unsupported', 'not supported', 'too large', 'exceed', 'failed', 'error',
    '无法上传', '不支持', '过大', '超出', '失败', '错误'
  ];
  for (const sel of sels) {
    for (const el of document.querySelectorAll(sel)) {
      const r = el.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) continue;
      const text = (el.innerText || '').replace(/\s+/g, ' ').trim();
      const lowered = text.toLowerCase();
      if (text && errKeywords.some((kw) => lowered.includes(kw))) {
        return text;
      }
    }
  }
  return null;
}
