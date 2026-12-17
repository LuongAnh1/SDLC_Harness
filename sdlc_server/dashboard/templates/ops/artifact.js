import { artifactLink, empty, href, html, isRunFile, lockBadge } from "./format.js";
import { formatText, imageUrl } from "./files.js";
import { markdown } from "./markdown.js";
import { readPhase } from "./phases.js";

const textDiff = /\.(?:md|jsonl?|txt|mmd|diff)$/i;
const basename = path => path.split("/").at(-1);
const order = new Intl.Collator("en", { numeric: true });

export function family(path) {
  return path.replace(/(?:_(?:rev|r|a)\d+)+(?=\.[^.\/]+$)/i, "");
}

export function diffLines(result) {
  if (result.identical) return empty("Hai bản giống nhau");
  return html`${result.truncated ? html`<p>Diff đã được rút gọn.</p>` : ""}
    <pre class="diff">${result.diff.replace(/\n$/, "").split("\n").map((line, i) => {
      const style = i < 2 ? "diff-header" : line.startsWith("+") ? "diff-add" : line.startsWith("-") ? "diff-remove" : "";
      return html`<span class="${style}">${line}</span>`;
    })}</pre>`;
}

function download(blob, filename) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

export async function artifact(ctx, header) {
  const path = ctx.params.get("path");
  if (path && !isRunFile(path)) throw new Error("Đường dẫn artifact không hợp lệ.");
  const locked = new Map();
  const approvals = await Promise.all(["requirement", "design", "plan"].map(p => readPhase(ctx, p)));
  for (const { approved } of approvals) {
    for (const p of approved?.paths || []) locked.set(p, approved);
  }
  let previous;
  const choices = [];
  const nav = Object.entries(header.phases).map(([phase, { artifacts }]) => {
    const families = new Map();
    for (const { path: p } of artifacts) {
      const key = family(p);
      if (!families.has(key)) families.set(key, []);
      families.get(key).push(p);
      if (p !== path && textDiff.test(p)) choices.push(p);
    }
    const groups = [...families].map(([name, versions]) => {
      versions.sort(order.compare);
      const index = versions.indexOf(path);
      if (index > 0) previous = versions[index - 1];
      const links = versions.map(p => html`<li>${p === path ? html`<strong aria-current="page">${basename(p)}</strong>` :
        artifactLink(ctx.id, p, basename(p))} ${lockBadge(locked.get(p))}</li>`);
      if (versions.length === 1) return links;
      return html`<li><details data-keep="${name}" ${index >= 0 ? "open" : ""}><summary>${basename(name)} (${versions.length})</summary>
        <ul>${links}</ul></details></li>`;
    });
    return html`<details data-keep="artifact-${phase}" ${artifacts.some(a => a.path === path) ? "open" : ""}>
      <summary>${phase} (${artifacts.length})</summary><ul>${groups}</ul></details>`;
  });

  let body = empty("Chọn artifact để xem nội dung.");
  if (path) {
    const url = ctx.base + "/files/" + path.split("/").map(encodeURIComponent).join("/");
    const file = await ctx.cached(url, async () => {
      const blob = await (await ctx.response(url)).blob();
      if (blob.type.startsWith("image/png")) return { blob, image: await imageUrl(blob) };
      return { blob, text: formatText(path, await blob.text()) };
    });
    ctx.download = () => download(file.blob, basename(path));
    const md = /\.md$/i.test(path);
    const raw = ctx.params.get("raw") === "1";
    const toggle = Object.fromEntries(ctx.params);
    if (raw) delete toggle.raw;
    else toggle.raw = "1";
    const compare = ctx.params.get("compare") ?? previous;
    let comparison = "";
    if (textDiff.test(path)) {
      if (compare && (!isRunFile(compare) || !textDiff.test(compare))) throw new Error("Bản so sánh không hợp lệ.");
      const diffUrl = ctx.base + "/hoc/diff?" + new URLSearchParams({ a: compare, b: path });
      comparison = html`<section><h3>So sánh phiên bản</h3><label>Bản đối chiếu
        <select id="artifact-compare"><option value="">Chọn file</option>
        ${choices.sort(order.compare).map(p => html`<option value="${p}" ${compare === p ? "selected" : ""}>${p}</option>`)}</select></label>
        ${compare ? diffLines(await ctx.cached(diffUrl, () => ctx.json(diffUrl))) : ""}</section>`;
    }
    const content = file.image ? html`<img class="evidence" src="${file.image}" alt="${basename(path)}">` :
      md && !raw ? markdown(file.text) : html`<pre>${file.text}</pre>`;
    body = html`<h2>${basename(path)}</h2><p class="mono">${path}</p>${lockBadge(locked.get(path))}
      <div class="artifact-actions"><button id="artifact-download" type="button">Tải bản gốc</button>
      ${md ? html`<a href="${href(ctx.id, "artifact", toggle)}">${raw ? "Xem Markdown" : "Xem chữ gốc"}</a>` : ""}</div>
      ${comparison}${comparison && compare ? html`<details data-keep="artifact-body"><summary>Nội dung file</summary>${content}</details>` : content}`;
  }
  return html`<div class="artifact-layout"><nav aria-label="Artifact theo phase" class="sheet artifact-index"><h2>Artifact</h2>${nav}</nav>
    <section class="sheet artifact-reader">${body}</section></div>`;
}
