
(selectors) => {
  const replySel = (selectors.reply_blocks || ['model-response']).join(', ');
  const responses = replySel ? Array.from(document.querySelectorAll(replySel)) : [];
  if (!responses.length) return { hasResponse: false, blocks: [] };
  const latest = responses[responses.length - 1];
  const cbSel = (selectors.code_block || ['code-block']).join(', ');
  const langFallbacks = ['.code-block-decoration span', '.header span'];
  const langSel = (selectors.code_lang || langFallbacks).join(', ');
  const codeSel = (selectors.code_text || ['pre code', 'code', 'pre']).join(', ');
  const blocks = Array.from(latest.querySelectorAll(cbSel)).map((cb, i) => {
    const langEl = langSel ? cb.querySelector(langSel) : null;
    const codeEl = codeSel ? cb.querySelector(codeSel) : null;
    return {
      idx: i,
      lang: langEl ? langEl.textContent.trim() : '',
      code: codeEl ? codeEl.textContent : ''
    };
  });
  return { hasResponse: true, blocks };
}
