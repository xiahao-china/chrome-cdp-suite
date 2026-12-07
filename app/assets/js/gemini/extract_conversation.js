
(selectors) => {
  const userSel = (selectors.user_queries || ['user-query']).join(', ');
  const replySel = (selectors.reply_blocks || ['model-response']).join(', ');
  const mdSel = (selectors.reply_markdown || ['.markdown', 'message-content']).join(', ');
  const cbSel = (selectors.code_block || ['code-block']).join(', ');
  const langFallbacks = ['.code-block-decoration span', '.header span'];
  const langSel = (selectors.code_lang || langFallbacks).join(', ');
  const codeSel = (selectors.code_text || ['pre code', 'code', 'pre']).join(', ');

  const nodes = Array.from(document.querySelectorAll(`${userSel}, ${replySel}`));
  return nodes.map((el, idx) => {
    const tag = el.tagName.toLowerCase();
    if (tag === 'user-query') {
      const lines = Array.from(el.querySelectorAll('.query-text-line'));
      let text = '';
      if (lines.length > 0) {
        text = lines.map(l => (l.innerText || '').trim()).filter(Boolean).join('\n');
      } else {
        const qt = el.querySelector('.query-text');
        const clone = (qt || el).cloneNode(true);
        clone.querySelectorAll('.cdk-visually-hidden').forEach(n => n.remove());
        text = (clone.innerText || clone.textContent || '').trim();
      }
      return { index: idx, role: 'user', text, codeBlocks: [] };
    }
    const mdRoot = (mdSel && el.querySelector(mdSel)) || el;
    const text = (mdRoot.innerText || '').trim();
    const blocks = Array.from(el.querySelectorAll(cbSel)).map((cb, bi) => {
      const langEl = langSel ? cb.querySelector(langSel) : null;
      const codeEl = codeSel ? cb.querySelector(codeSel) : null;
      return {
        idx: bi,
        lang: langEl ? langEl.textContent.trim() : '',
        code: codeEl ? codeEl.textContent : ''
      };
    });
    return { index: idx, role: 'model', text, codeBlocks: blocks };
  });
}
