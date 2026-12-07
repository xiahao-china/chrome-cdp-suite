
(selectors) => {
  const replySel = (selectors.reply_blocks || ['model-response']).join(', ');
  const responses = replySel ? Array.from(document.querySelectorAll(replySel)) : [];
  if (!responses.length) return [];
  const latest = responses[responses.length - 1];
  const cardSel = (selectors.generated_file || ['generated-file']).join(', ');
  const nameSel = (selectors.generated_file_name || ['.file-name-lr']).join(', ');
  const typeSel = (selectors.generated_file_type || ['.file-type-lr']).join(', ');
  const cards = cardSel ? Array.from(latest.querySelectorAll(cardSel)) : [];
  return cards.map((card, index) => {
    const nameEl = nameSel ? card.querySelector(nameSel) : null;
    const typeEl = typeSel ? card.querySelector(typeSel) : null;
    const rawTitle = nameEl ? (nameEl.getAttribute('title') || '') : '';
    const rawText = nameEl ? (nameEl.innerText || '') : '';
    const name = (rawTitle || rawText).replace(/\s+/g, ' ').trim();
    const fileType = typeEl ? (typeEl.innerText || '').trim() : '';
    return { index, name, fileType };
  });
}
