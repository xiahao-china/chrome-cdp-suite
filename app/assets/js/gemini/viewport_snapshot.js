
(selectors) => {
  const queryFirst = (list) => {
    for (const sel of list || []) {
      const nodes = document.querySelectorAll(sel);
      for (const el of nodes) {
        const r = el.getBoundingClientRect();
        if (r.width > 0 && r.height > 0) return el;
      }
    }
    return null;
  };
  const editor = queryFirst(selectors.prompt_input);
  const modeBtn = queryFirst(selectors.model_switcher);
  const sendBtn = queryFirst(selectors.send_button);
  const stopBtn = queryFirst(selectors.stop_button);
  const rawLabel = modeBtn ? (modeBtn.getAttribute('aria-label') || modeBtn.innerText || '') : '';
  const attachments = Array.from(document.querySelectorAll('uploader-file-preview')).map(el => ({
    name: (el.innerText || '').replace(/\s+/g, ' ').trim(),
    loading: !!el.querySelector('.gem-attachment-content.loading, mat-spinner')
  }));
  const canSend = !!(
    sendBtn
    && !sendBtn.disabled
    && sendBtn.getAttribute('aria-disabled') !== 'true'
  );
  return {
    url: location.href,
    modelLabel: rawLabel.trim() || null,
    editorText: editor ? (editor.innerText || '').trim() : '',
    attachmentCount: attachments.length,
    attachments,
    canSend,
    isGenerating: !!stopBtn,
    userQueryCount: document.querySelectorAll('user-query').length,
    responseCount: document.querySelectorAll('model-response').length
  };
}
