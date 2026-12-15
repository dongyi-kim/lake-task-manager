// Editor-only normalization between Jira-rendered HTML and TipTap's document model.
import { markdownEditorHtml } from './editorMarkdown.js';

const SEC_ONELINE = /^\s*={3,}\s*(.+?)\s*={3,}\s*$/;
const P_BLOCK = /<p\b[^>]*>([\s\S]*?)<\/p>/gi;
const TAGS = /<[^>]*>/g;

export function liftSections(html) {
  if (!html || html.indexOf("===") < 0) return html;
  return html.replace(P_BLOCK, (whole, inner) => {
    if (inner.indexOf("===") < 0) return whole;
    const lines = inner.split(/<br\s*\/?>/i);
    const isSection = (line) => SEC_ONELINE.test(line.replace(TAGS, "").trim());
    if (!lines.some(isSection)) return whole;

    const output = [];
    let buffer = [];
    const flush = () => {
      const body = buffer.join("<br>");
      if (body.replace(TAGS, "").trim()) output.push("<p>" + body + "</p>");
      buffer = [];
    };
    for (const line of lines) {
      const match = SEC_ONELINE.exec(line.replace(TAGS, "").trim());
      if (match) {
        flush();
        output.push('<div class="sec-title-node">' + match[1] + "</div>");
      } else {
        buffer.push(line);
      }
    }
    flush();
    return output.join("");
  });
}

export function liftCheckboxes(html) {
  if (!html || !/<input\b/i.test(html)) return html;
  const doc = new DOMParser().parseFromString(html, 'text/html');
  for (const paragraph of doc.querySelectorAll('p')) {
    if (paragraph.closest('pre, code, ul[data-type="taskList"]')) continue;
    const inputs = [...paragraph.querySelectorAll('input[type="checkbox"]')];
    if (!inputs.length) continue;
    const fragment = doc.createDocumentFragment(), list = doc.createElement('ul');
    list.dataset.type = 'taskList';
    const range = doc.createRange();
    range.setStart(paragraph, 0); range.setEndBefore(inputs[0]);
    const prefix = paragraph.cloneNode(false); prefix.append(range.cloneContents());
    if (prefix.textContent.trim() || prefix.querySelector('img,a')) fragment.append(prefix);
    inputs.forEach((input, index) => {
      const item = doc.createElement('li'), body = doc.createElement('p');
      item.dataset.type = 'taskItem'; item.dataset.checked = String(input.hasAttribute('checked'));
      range.setStartAfter(input);
      if (inputs[index + 1]) range.setEndBefore(inputs[index + 1]);
      else range.setEnd(paragraph, paragraph.childNodes.length);
      body.append(range.cloneContents());
      while (body.lastChild?.nodeName === 'BR') body.lastChild.remove();
      item.append(body); list.append(item);
    });
    fragment.append(list); paragraph.replaceWith(fragment);
  }
  return doc.body.innerHTML;
}

export function normalizeAiHtml(html) {
  html = String(html || '');
  if (!/<[a-z][\w:-]*(?:\s|>)/i.test(html)) html = markdownEditorHtml(html) || html;
  const doc = new DOMParser().parseFromString(liftCheckboxes(html), 'text/html');
  for (const item of doc.querySelectorAll('li[data-checked]')) {
    if (item.closest('pre, code')) continue;
    item.dataset.type = 'taskItem';
    item.dataset.checked = String(item.dataset.checked).toLowerCase() === 'true' ? 'true' : 'false';
    if (item.parentElement?.tagName === 'UL') item.parentElement.dataset.type = 'taskList';
    if (!item.querySelector('p, div')) {
      const body = doc.createElement('p'); body.append(...item.childNodes); item.append(body);
    }
  }
  return doc.body.innerHTML;
}
