# Gemini 网页驱动使用的 DOM/JS 片段（内部模块，供 page.evaluate 注入执行）。

from __future__ import annotations

# 探测页面基础状态：URL、输入框存在性、登录态、当前模型标签与回复数
CHECK_STATE_JS = """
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
"""

# 向 Quill 富文本编辑器写入多行 prompt，并派发 input 事件激活发送按钮
WRITE_PROMPT_JS = """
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
  const normalized = prompt.replace(/\\r\\n?/g, '\\n');
  for (const line of normalized.split('\\n')) {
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
"""

# 按候选选择器顺序点击首个可见且未禁用的元素，返回命中的选择器
CLICK_FIRST_JS = """
(selectors) => {
  for (const sel of selectors || []) {
    const nodes = document.querySelectorAll(sel);
    for (const el of nodes) {
      const rect = el.getBoundingClientRect();
      const visible = rect.width > 0 && rect.height > 0;
      const disabled = el.disabled || el.getAttribute('aria-disabled') === 'true';
      if (visible && !disabled) {
        el.click();
        return sel;
      }
    }
  }
  return null;
}
"""

# 轮询最新回复的生成进度：停止按钮、任务态状态栏、文本哈希、末轮锚点、代码块与产物数量
POLL_PROGRESS_JS = """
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
"""

# 提取最新一轮 model-response 中的全部代码块（序号、语言标识与原文）
EXTRACT_CODE_JS = """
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
"""

# 遍历最新一轮回复 DOM 树，将标题、列表、表格、引用与代码块还原为 Markdown 文本
EXTRACT_MARKDOWN_JS = """
(selectors) => {
  const replySel = (selectors.reply_blocks || ['model-response']).join(', ');
  const responses = replySel ? Array.from(document.querySelectorAll(replySel)) : [];
  if (!responses.length) return { hasResponse: false, markdown: '' };
  const latest = responses[responses.length - 1];
  const mdSel = (selectors.reply_markdown || ['.markdown', 'message-content']).join(', ');
  const root = (mdSel && latest.querySelector(mdSel)) || latest;
  const langFallbacks = ['.code-block-decoration span', '.header span'];
  const langSel = (selectors.code_lang || langFallbacks).join(', ');
  const codeSel = (selectors.code_text || ['pre code', 'code', 'pre']).join(', ');
  const childrenText = (node, fn) => Array.from(node.childNodes).map(fn).join('');

  function inline(node) {
    if (!node) return '';
    if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
    if (node.nodeType !== Node.ELEMENT_NODE) return '';
    const tag = node.tagName.toLowerCase();
    if (tag === 'br') return '\\n';
    if (tag === 'code') return '`' + (node.textContent || '') + '`';
    if (tag === 'strong' || tag === 'b') return '**' + childrenText(node, inline) + '**';
    if (tag === 'em' || tag === 'i') return '*' + childrenText(node, inline) + '*';
    if (tag === 'del' || tag === 's') return '~~' + childrenText(node, inline) + '~~';
    if (tag === 'a') {
      const href = node.getAttribute('href') || '';
      const txt = childrenText(node, inline).trim() || href;
      return href ? `[${txt}](${href})` : txt;
    }
    if (tag === 'sup' || tag === 'button') return '';
    return childrenText(node, inline);
  }

  function convertTable(table) {
    const rows = Array.from(table.querySelectorAll('tr')).map(tr =>
      Array.from(tr.children).map(cell =>
        inline(cell).replace(/\\s*\\n\\s*/g, '<br>').replace(/\\|/g, '\\\\|').trim()
      )
    );
    if (!rows.length) return '';
    const colCount = Math.max(...rows.map(r => r.length));
    const norm = rows.map(r => { while (r.length < colCount) r.push(''); return r; });
    return [
      '| ' + norm[0].join(' | ') + ' |',
      '| ' + norm[0].map(() => '---').join(' | ') + ' |',
      ...norm.slice(1).map(r => '| ' + r.join(' | ') + ' |')
    ].join('\\n') + '\\n\\n';
  }

  function convertCodeBlock(node, indent = '') {
    const langEl = langSel ? node.querySelector(langSel) : null;
    let lang = langEl ? langEl.textContent.trim().toLowerCase() : '';
    if (lang === 'plaintext' || lang === 'text') lang = 'text';
    if (lang === 'dos' || lang === 'batch') lang = 'cmd';
    const codeEl = codeSel ? node.querySelector(codeSel) : null;
    const code = (codeEl ? codeEl.textContent : '').replace(/\\n$/, '');
    const body = code.split('\\n').map(l => indent + l).join('\\n');
    return `${indent}\\`\\`\\`${lang}\\n${body}\\n${indent}\\`\\`\\`\\n\\n`;
  }

  function convertList(list, indent = '') {
    const ordered = list.tagName.toLowerCase() === 'ol';
    let idx = 1, out = '';
    for (const li of Array.from(list.children)) {
      if (li.tagName.toLowerCase() !== 'li') continue;
      const prefix = ordered ? `${idx++}. ` : '- ';
      let parts = [], extras = [];
      for (const child of Array.from(li.childNodes)) {
        if (child.nodeType === Node.ELEMENT_NODE) {
          const t = child.tagName.toLowerCase();
          if (t === 'ul' || t === 'ol') extras.push(convertList(child, indent + '  '));
          else if (t === 'code-block' || t === 'pre' || child.classList.contains('code-block')) {
            extras.push(convertCodeBlock(child, indent + '  '));
          } else {
            const innerCb = child.querySelector && child.querySelector('code-block, pre');
            if (innerCb) extras.push(convertCodeBlock(innerCb, indent + '  '));
            else { const s = inline(child); if (s) parts.push(s); }
          }
        } else { const s = inline(child); if (s) parts.push(s); }
      }
      out += indent + prefix + parts.join('').trim() + '\\n' + extras.join('');
    }
    return out + (indent === '' ? '\\n' : '');
  }

  function block(node, indent = '') {
    if (!node) return '';
    if (node.nodeType === Node.TEXT_NODE) {
      const t = (node.nodeValue || '').trim();
      return t ? t + '\\n\\n' : '';
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return '';
    const tag = node.tagName.toLowerCase();
    if (tag === 'code-block' || tag === 'pre' || node.classList.contains('code-block')) {
      return convertCodeBlock(node, indent);
    }
    if (/^h[1-6]$/.test(tag)) {
      return '#'.repeat(Number(tag[1])) + ' ' + inline(node).trim() + '\\n\\n';
    }
    if (tag === 'p') { const t = inline(node).trim(); return t ? t + '\\n\\n' : ''; }
    if (tag === 'hr') return '---\\n\\n';
    if (tag === 'blockquote') {
      const inner = childrenText(node, n => block(n)).trim();
      return inner.split('\\n').map(l => '> ' + l).join('\\n') + '\\n\\n';
    }
    if (tag === 'ul' || tag === 'ol') return convertList(node, indent);
    if (tag === 'table') return convertTable(node);
    if (tag === 'table-block' || node.classList.contains('table-block')) {
      const tbl = node.querySelector('table');
      return tbl ? convertTable(tbl) : '';
    }
    const ignored = ['button', 'mat-icon', 'source-footnote', 'sources-carousel-inline'];
    if (ignored.includes(tag)) return '';
    return Array.from(node.childNodes).map(n => block(n, indent)).join('');
  }

  const md = childrenText(root, n => block(n)).replace(/\\n{3,}/g, '\\n\\n').trim();
  return { hasResponse: true, markdown: md };
}
"""

# 提取当前页面的完整多轮对话历史（user-query 与 model-response 按 DOM 顺序排列）
EXTRACT_CONVERSATION_JS = """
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
        text = lines.map(l => (l.innerText || '').trim()).filter(Boolean).join('\\n');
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
"""

# 读取侧边栏历史对话列表（提取 threadId、标题、href 与激活态）
LIST_CONVERSATIONS_JS = """
({ itemSelectors, limit }) => {
  const sel = (itemSelectors || ['[data-test-id="conversation"]']).join(', ');
  const items = Array.from(document.querySelectorAll(sel));
  const out = [];
  for (const el of items) {
    if (out.length >= limit) break;
    const a = el.matches('a[href*="/app/"]') ? el : el.querySelector('a[href*="/app/"]');
    const href = a ? a.getAttribute('href') : null;
    if (!href) continue;
    const threadId = href.split('/app/').pop().replace(/\\/+$/, '');
    const title = ((a && a.innerText) || el.innerText || '').replace(/\\s+/g, ' ').trim();
    const active = el.classList.contains('selected')
      || !!(a && (
        a.classList.contains('selected')
        || a.getAttribute('aria-current') === 'page'
        || location.pathname === href
      ));
    out.push({ threadId, title, href, active });
  }
  return out;
}
"""

# 读取当前会话模式（chat / task）以及模式切换按钮是否已锁定
GET_MODE_JS = """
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
"""

# 读取已展开的模型选择菜单中的模型档位与思考深度选项
READ_MODEL_MENU_JS = """
(selectors) => {
  const menuSel = (selectors.model_menu || ['[data-test-id="gem-mode-menu"]']).join(', ');
  let menu = null;
  for (const s of (selectors.model_menu || [])) {
    const el = document.querySelector(s);
    if (el && el.getBoundingClientRect().height > 0) { menu = el; break; }
  }
  if (!menu && menuSel) menu = document.querySelector(menuSel);
  if (!menu) return null;

  const options = [];
  const thinkingLevels = [];
  for (const item of Array.from(menu.querySelectorAll('gem-menu-item[role="menuitemradio"]'))) {
    const testId = item.getAttribute('data-test-id');
    const selected = item.getAttribute('aria-checked') === 'true'
      || item.classList.contains('selected');
    const disabled = item.hasAttribute('disabled')
      || item.getAttribute('aria-disabled') === 'true'
      || (testId || '').includes('upsell');
    const entry = {
      label: (item.innerText || '').replace(/\\s+/g, ' ').trim(),
      testId,
      selected,
      disabled
    };
    if (testId && testId.startsWith('bard-mode-option-')) options.push(entry);
    else thinkingLevels.push(entry);
  }
  return { options, thinkingLevels };
}
"""

# 按关键词匹配并点击模型菜单中首个可用的目标档位项
SELECT_MODEL_OPTION_JS = """
(keywords) => {
  const sel = 'gem-menu-item[role="menuitemradio"], [role="menuitem"], [role="option"], mat-option';
  const candidates = Array.from(document.querySelectorAll(sel));
  for (const el of candidates) {
    const testId = (el.getAttribute('data-test-id') || '').toLowerCase();
    const disabled = el.hasAttribute('disabled')
      || el.getAttribute('aria-disabled') === 'true'
      || testId.includes('upsell');
    if (disabled) continue;
    const text = (el.innerText || el.getAttribute('aria-label') || '').toLowerCase();
    const haystack = `${text} ${testId}`;
    if (!haystack.trim()) continue;
    if (keywords.some((kw) => haystack.includes(kw))) {
      el.click();
      return (el.innerText || el.getAttribute('aria-label') || testId).replace(/\\s+/g, ' ').trim();
    }
  }
  return null;
}
"""

# 读取输入框上方已挂载附件预览卡片的名称、类型与加载中状态
ATTACHMENTS_STATE_JS = """
(selectors) => {
  const previews = Array.from(document.querySelectorAll('uploader-file-preview')).map(el => {
    const isLoading = !!el.querySelector('.gem-attachment-content.loading, mat-spinner');
    const isImage = !!el.querySelector('gem-media-attachment, img.gem-attachment-style-img');
    const nameEl = el.querySelector('.gem-attachment-text');
    const name = (nameEl ? nameEl.innerText : el.innerText || '').replace(/\\s+/g, ' ').trim();
    return { name, isImage, loading: isLoading };
  });
  return previews;
}
"""

# 清理输入框上方残留的附件预览卡片（逐个点击删除/移除按钮）
CLEAR_ATTACHMENTS_JS = """
() => {
  let clicked = 0;
  const btnSel = [
    'button[aria-label*="移除"]',
    'button[aria-label*="删除"]',
    'button[aria-label*="Remove"]',
    'button[aria-label*="Delete"]',
    '[data-test-id*="remove"]',
    'button'
  ].join(', ');
  const previews = Array.from(document.querySelectorAll('uploader-file-preview'));
  for (const card of previews) {
    const btn = card.querySelector(btnSel);
    if (btn) {
      btn.click();
      clicked += 1;
    }
  }
  return clicked;
}
"""

# 检测页面 Toast / Alert 中是否出现附件上传失败或格式不支持提示
CHECK_UPLOAD_ERROR_JS = """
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
      const text = (el.innerText || '').replace(/\\s+/g, ' ').trim();
      const lowered = text.toLowerCase();
      if (text && errKeywords.some((kw) => lowered.includes(kw))) {
        return text;
      }
    }
  }
  return null;
}
"""

# 采集当前视口的综合状态快照（草稿文本、附件、发送按钮状态与对话轮数）
VIEWPORT_SNAPSHOT_JS = """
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
    name: (el.innerText || '').replace(/\\s+/g, ' ').trim(),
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
"""

# 列出最新一轮回复中任务模式生成的可下载产物卡片元信息
LIST_GENERATED_FILES_JS = """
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
    const name = (rawTitle || rawText).replace(/\\s+/g, ' ').trim();
    const fileType = typeEl ? (typeEl.innerText || '').trim() : '';
    return { index, name, fileType };
  });
}
"""
