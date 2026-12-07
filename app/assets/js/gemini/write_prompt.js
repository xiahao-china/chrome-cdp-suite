
({ prompt, promptSelectors }) => {
  const queryFirst = (list) => {
    for (const sel of list || []) {
      const el = document.querySelector(sel);
      if (el) return el;
    }
    return null;
  };
  const editor = queryFirst(promptSelectors);
  if (!editor) return { ok: false, error: 'editor not found' };
  editor.focus();
  editor.replaceChildren();
  const normalized = prompt.replace(/\r\n?/g, '\n');
  for (const line of normalized.split('\n')) {
    const p = document.createElement('p');
    if (line === '') p.appendChild(document.createElement('br'));
    else p.textContent = line;
    editor.appendChild(p);
  }
  const ev = new InputEvent('input', {
    bubbles: true,
    cancelable: true,
    inputType: 'insertText'
  });
  editor.dispatchEvent(ev);
  return { ok: true, sentLen: normalized.length };
}
