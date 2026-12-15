import { escapeHtml as esc } from './editorHtml.js';
import { fencedCodeNodes } from './editorClipboard.js';

// Clipboard/AI fallback for structural Markdown. Rich HTML and literal code keep their own paths.
export function markdownEditorHtml(text) {
  text = String(text || '').replace(/\r\n?/g, '\n');
  if (!/^\s*(?:#{1,6}\s|[-+*]\s+\[[ xX]\]\s)/m.test(text)) return null;
  const fenced = fencedCodeNodes(text);
  if (fenced) {
    let recognized = false;
    const out = [];
    for (const node of fenced) {
      const value = (node.content || []).map(n => n.type === 'hardBreak' ? '\n' : n.text || '').join('');
      if (node.type === 'codeBlock') {
        out.push('<pre><code class="language-' + esc(node.attrs.language || '') + '">' + esc(value) + '</code></pre>');
      } else {
        if (/^ {0,3}(?:`{3,}|~{3,})/m.test(value)) return null; // Preserve an unfinished fence verbatim.
        const html = markdownEditorHtml(value); recognized ||= !!html;
        out.push(html || '<p>' + esc(value).replace(/\n/g, '<br>') + '</p>');
      }
    }
    return recognized ? out.join('') : null;
  }
  const root = document.createElement('div'), stack = [];
  let recognized = false;
  for (const line of text.split('\n')) {
    const heading = /^ {0,3}(#{1,6})\s+(.+)$/.exec(line);
    const task = /^([ \t]*)[-+*]\s+\[([ xX])\]\s*(.*)$/.exec(line);
    const bullet = /^([ \t]*)[-+*]\s+(.+)$/.exec(line);
    recognized ||= !!(heading || task);
    if (task || bullet) {
      const indent = (task || bullet)[1].replace(/\t/g, '  ').length;
      while (stack.length && (stack.at(-1).indent > indent
        || stack.at(-1).indent === indent && stack.at(-1).task !== !!task)) stack.pop();
      if (!stack.length || stack.at(-1).indent < indent) {
        const list = document.createElement('ul');
        if (task) list.dataset.type = 'taskList';
        (stack.at(-1)?.item || root).append(list);
        stack.push({ indent, task: !!task, list });
      }
      const item = document.createElement('li'), body = document.createElement('p');
      if (task) { item.dataset.type = 'taskItem'; item.dataset.checked = String(task[2].toLowerCase() === 'x'); }
      body.textContent = task ? task[3] : bullet[2]; item.append(body);
      stack.at(-1).list.append(item); stack.at(-1).item = item;
    } else {
      stack.length = 0;
      const block = document.createElement(heading ? 'h' + heading[1].length : 'p');
      block.textContent = heading ? heading[2] : line; root.append(block);
    }
  }
  return recognized ? root.innerHTML : null;
}
