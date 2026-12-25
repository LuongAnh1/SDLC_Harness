import { html, table } from "./format.js";

export function inline(text) {
  const parts = [];
  let end = 0;
  // Consume code and link/image syntax as literals before considering emphasis.
  const tokens = /(\x60+)([^\x60]+?)\1|!?\[[^\]]*\]\([^)\n]*\)|\*\*([^*\n]+)\*\*|\*([^*\n]+)\*/g;
  for (const m of text.matchAll(tokens)) {
    parts.push(text.slice(end, m.index));
    if (m[1]) parts.push(html`<code>${m[2]}</code>`);
    else if (m[3]) parts.push(html`<strong>${m[3]}</strong>`);
    else if (m[4]) parts.push(html`<em>${m[4]}</em>`);
    else parts.push(m[0]);
    end = m.index + m[0].length;
  }
  return html`${parts}${text.slice(end)}`;
}

const listItem = /^(\s*)([-*]|\d+\.)\s+(.+)$/;
const cells = line => line.trim().replace(/^\||\|$/g, "").split("|").map(s => s.trim());
const divider = line => line?.includes("|") && cells(line).every(s => /^:?-{3,}:?$/.test(s));
const heading = /^(#{1,6})\s+(.+)$/;
const fence = /^\s*(\x60{3,})/;
const rule = /^\s*-{3,}\s*$/;

export function markdown(source) {
  const lines = source.replace(/\r\n?/g, "\n").split("\n");
  let i = 0;
  function list(depth) {
    const first = lines[i].match(listItem);
    const indent = first[1].length;
    const ordered = /^\d/.test(first[2]);
    const items = [];
    while (i < lines.length) {
      const row = lines[i].match(listItem);
      if (!row || row[1].length !== indent || /^\d/.test(row[2]) !== ordered) break;
      i++;
      const text = [row[3]], nested = [];
      // Wrapped lines of an item are indented under it.
      while (/^\s/.test(lines[i] ?? "") && lines[i].trim() && lines[i].search(/\S/) > indent && !listItem.test(lines[i]) && !fence.test(lines[i])) text.push(lines[i++].trim());
      while (depth === 0 && (lines[i]?.match(listItem)?.[1].length ?? 0) > indent) nested.push(list(1));
      items.push(html`<li>${inline(text.join(" "))}${nested}</li>`);
    }
    return ordered ? html`<ol start="${parseInt(first[2], 10)}">${items}</ol>` : html`<ul>${items}</ul>`;
  }

  const blocks = [];
  while (i < lines.length) {
    const line = lines[i++];
    if (!line.trim()) continue;
    const mark = line.match(fence);
    const title = line.match(heading);
    if (mark) {
      const body = [];
      while (i < lines.length) {
        const next = lines[i++];
        if (/^\x60+$/.test(next.trim()) && next.trim().length >= mark[1].length) break;
        body.push(next);
      }
      blocks.push(html`<pre><code>${body.join("\n")}</code></pre>`);
    } else if (title) {
      const level = title[1].length;
      blocks.push(html`<h${level}>${inline(title[2])}</h${level}>`);
    } else if (rule.test(line)) {
      blocks.push(html`<hr>`);
    } else if (line.includes("|") && divider(lines[i])) {
      i++;
      const rows = [];
      while (lines[i]?.includes("|")) rows.push(cells(lines[i++]).map(inline));
      blocks.push(table("Bảng Markdown", cells(line).map(inline), rows));
    } else if (listItem.test(line)) {
      i--;
      blocks.push(list(0));
    } else if (/^>\s?/.test(line)) {
      const quote = [line];
      while (lines[i]?.startsWith(">")) quote.push(lines[i++]);
      blocks.push(html`<blockquote>${inline(quote.map(q => q.replace(/^>\s?/, "")).join(" "))}</blockquote>`);
    } else {
      const paragraph = [line];
      while (lines[i]?.trim() && !heading.test(lines[i]) && !fence.test(lines[i]) && !rule.test(lines[i])
             && !listItem.test(lines[i]) && !lines[i].startsWith(">") && !divider(lines[i + 1])) paragraph.push(lines[i++]);
      blocks.push(html`<p>${inline(paragraph.join(" "))}</p>`);
    }
  }
  return html`<article class="markdown">${blocks}</article>`;
}
