
(selectors) => {
  const queryFirst = (list) => {
    for (const sel of list || []) {
      const el = document.querySelector(sel);
      if (el) return el;
    }
    return null;
  };
  const isValidStopEl = (el) => {
    if (!el) return false;
    if (el.closest('bard-sidenav, conversations-list, side-navigation-v2, [data-test-id="conversation"]')) {
      return false;
    }
    const aria = (el.getAttribute('aria-label') || '').trim();
    if (aria.includes('更多选项') || aria.toLowerCase().includes('more options')) {
      return false;
    }
    return true;
  };
  const queryStop = (list) => {
    for (const sel of list || []) {
      const nodes = document.querySelectorAll(sel);
      for (const el of nodes) {
        if (isValidStopEl(el)) return el;
      }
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
  const stopBtn = queryStop(selectors.stop_button);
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
  const footerTerminal = !!(
    footer
    && (
      footer.classList.contains('status-done')
      || footer.classList.contains('status-error')
      || footer.classList.contains('status-failed')
      || footer.classList.contains('status-cancelled')
    )
  );
  const taskPending = !!(footer && !footerTerminal);
  const hasActionBar = !!(
    latest
    && latest.querySelector(
      'message-actions, button[aria-label*="复制"], button[aria-label*="Copy"], button[aria-label*="答得好"], button[aria-label*="Good response"]'
    )
  );
  const mdSel = (selectors.reply_markdown || ['.markdown', 'message-content']).join(', ');
  const mdEl = latest && mdSel ? latest.querySelector(mdSel) : null;
  const mdText = mdEl ? (mdEl.innerText || '').trim() : '';
  const trimmedText = text.trim();
  const isThinkingPlaceholder = /^(正在深入思考|正在思考|思考中|处理中|正在生成|稍等|Thinking|Just a sec|Working|Analyzing|Searching)[.。…\s]*$/i.test(
    mdText || trimmedText
  );
  const hasBusyIndicator = !!(
    latest
    && latest.querySelector('mat-spinner, mat-progress-bar, [aria-busy="true"]')
  );
  const thinkingPending = !!(
    latest
    && !hasActionBar
    && !footerTerminal
    && (
      isThinkingPlaceholder
      || hasBusyIndicator
      || (!mdText && codeBlockCount === 0 && generatedFileCount === 0)
    )
  );
  return {
    isGenerating: !!(stopBtn || taskPending || thinkingPending),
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
