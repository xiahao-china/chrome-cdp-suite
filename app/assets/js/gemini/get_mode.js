
(selectors) => {
  const segSel = (selectors.mode_segmented_button || ['.gem-segmented-button-action']).join(', ');
  const segs = Array.from(document.querySelectorAll(segSel)).filter(el => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  });
  if (segs.length > 0) {
    let mode = 'chat';
    for (const btn of segs) {
      const text = (btn.innerText || '').trim().toLowerCase();
      const parentSelected = !!(
        btn.parentElement && btn.parentElement.classList.contains('gem-segmented-button-selected')
      );
      const selected = btn.getAttribute('aria-pressed') === 'true' || parentSelected;
      if (selected && (text.includes('任务') || text.includes('task'))) {
        mode = 'task';
      }
    }
    return { mode, locked: false, available: ['chat', 'task'] };
  }
  const markerSel = (selectors.task_mode_markers || []).join(', ');
  const isTask = markerSel ? !!document.querySelector(markerSel) : false;
  return { mode: isTask ? 'task' : 'chat', locked: true, available: [] };
}
