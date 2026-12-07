
(selectors) => {
  const queryFirst = (list) => {
    for (const sel of list || []) {
      const el = document.querySelector(sel);
      if (el) return el;
    }
    return null;
  };
  const editor = queryFirst(selectors.prompt_input);
  const modeBtn = queryFirst(selectors.model_switcher);
  const signInBtn = queryFirst(selectors.sign_in);
  const replySel = (selectors.reply_blocks || ['model-response']).join(', ');
  const responses = replySel ? document.querySelectorAll(replySel) : [];
  const rawLabel = modeBtn ? (modeBtn.getAttribute('aria-label') || modeBtn.innerText || '') : '';
  return {
    url: location.href,
    hasEditor: !!editor,
    loggedOut: !!signInBtn,
    modeLabel: rawLabel.trim() || null,
    responseCount: responses.length
  };
}
