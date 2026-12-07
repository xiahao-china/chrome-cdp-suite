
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
    if (tag === 'br') return '\n';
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
        inline(cell).replace(/\s*\n\s*/g, '<br>').replace(/\|/g, '\\|').trim()
      )
    );
    if (!rows.length) return '';
    const colCount = Math.max(...rows.map(r => r.length));
    const norm = rows.map(r => { while (r.length < colCount) r.push(''); return r; });
    return [
      '| ' + norm[0].join(' | ') + ' |',
      '| ' + norm[0].map(() => '---').join(' | ') + ' |',
      ...norm.slice(1).map(r => '| ' + r.join(' | ') + ' |')
    ].join('\n') + '\n\n';
  }

  function convertCodeBlock(node, indent = '') {
    const langEl = langSel ? node.querySelector(langSel) : null;
    let lang = langEl ? langEl.textContent.trim().toLowerCase() : '';
    if (lang === 'plaintext' || lang === 'text') lang = 'text';
    if (lang === 'dos' || lang === 'batch') lang = 'cmd';
    const codeEl = codeSel ? node.querySelector(codeSel) : null;
    const code = (codeEl ? codeEl.textContent : '').replace(/\n$/, '');
    const body = code.split('\n').map(l => indent + l).join('\n');
    return `${indent}\`\`\`${lang}\n${body}\n${indent}\`\`\`\n\n`;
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
      out += indent + prefix + parts.join('').trim() + '\n' + extras.join('');
    }
    return out + (indent === '' ? '\n' : '');
  }

  function block(node, indent = '') {
    if (!node) return '';
    if (node.nodeType === Node.TEXT_NODE) {
      const t = (node.nodeValue || '').trim();
      return t ? t + '\n\n' : '';
    }
    if (node.nodeType !== Node.ELEMENT_NODE) return '';
    const tag = node.tagName.toLowerCase();
    if (tag === 'code-block' || tag === 'pre' || node.classList.contains('code-block')) {
      return convertCodeBlock(node, indent);
    }
    if (/^h[1-6]$/.test(tag)) {
      return '#'.repeat(Number(tag[1])) + ' ' + inline(node).trim() + '\n\n';
    }
    if (tag === 'p') { const t = inline(node).trim(); return t ? t + '\n\n' : ''; }
    if (tag === 'hr') return '---\n\n';
    if (tag === 'blockquote') {
      const inner = childrenText(node, n => block(n)).trim();
      return inner.split('\n').map(l => '> ' + l).join('\n') + '\n\n';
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

  const md = childrenText(root, n => block(n)).replace(/\n{3,}/g, '\n\n').trim();
  return { hasResponse: true, markdown: md };
}
