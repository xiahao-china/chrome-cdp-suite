
(selectors) => {
  const queryFirst = (list) => {
    for (const sel of list || []) {
      const el = document.querySelector(sel);
      if (el) return el;
    }
    return null;
  };
  const fnv1a = (str) => {
    let h = 0x811c9dc5;
    for (let i = 0; i < str.length; i++) {
      h ^= str.charCodeAt(i);
      h = Math.imul(h, 0x01000193);
    }
    return (h >>> 0).toString(16).padStart(8, '0');
  };
  const stopBtn = queryFirst(selectors.stop_button);
  const replySel = (selectors.reply_blocks || ['model-response']).join(', ');
  const responses = replySel ? Array.from(document.querySelectorAll(replySel)) : [];
  const latest = responses.length ? responses[responses.length - 1] : null;
  const text = latest ? (latest.innerText || '') : '';
  const userSel = (selectors.user_queries || ['user-query']).join(', ');
  const users = userSel ? Array.from(document.querySelectorAll(userSel)) : [];
  const lastUser = users.length ? users[users.length - 1] : null;
  const lastUserText = lastUser ? (lastUser.innerText || '') : '';
  const hasResponseAfterLastUser = !!(
    lastUser
    && latest
    && (lastUser.compareDocumentPosition(latest) & Node.DOCUMENT_POSITION_FOLLOWING)
  );
  const turnParent = latest ? latest.closest('[data-turn-id]') : null;
  const lastResponseId = latest
    ? (latest.getAttribute('id')
       || (turnParent && turnParent.getAttribute('data-turn-id'))
       || '')
    : '';
  const codeSel = (selectors.code_block || ['code-block']).join(', ');
  const codeBlockCount = latest && codeSel ? latest.querySelectorAll(codeSel).length : 0;
  const genFileSel = (selectors.generated_file || ['generated-file']).join(', ');
  const generatedFileCount = latest && genFileSel ? latest.querySelectorAll(genFileSel).length : 0;
  const footerSel = (selectors.task_status_footer || ['[data-test-id="status-footer"]']).join(', ');
  const footer = latest && footerSel ? latest.querySelector(footerSel) : null;
  const taskPending = !!(
    footer
    && !footer.classList.contains('status-done')
    && !footer.classList.contains('status-error')
    && !footer.classList.contains('status-failed')
    && !footer.classList.contains('status-cancelled')
  );
  return {
    isGenerating: !!(stopBtn || taskPending),
    responseCount: responses.length,
    codeBlockCount,
    generatedFileCount,
    textLen: text.length,
    tail: text.slice(-240),
    textHash: fnv1a(text),
    lastResponseId,
    lastUserQueryTail: lastUserText.slice(-120),
    hasResponseAfterLastUser
  };
}
