import { empty, fileLink, href, html, number, pretty, table } from "./format.js";

export function imageUrl(blob) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(new Error("Không đọc được ảnh PNG."));
    reader.readAsDataURL(blob);
  });
}

export function formatText(path, text) {
  if (/\.json$/i.test(path)) return pretty(JSON.parse(text));
  if (/\.jsonl$/i.test(path)) return text.split(/\r?\n/).filter(Boolean).map(line => JSON.stringify(JSON.parse(line))).join("\n");
  return text;
}

export async function files(ctx) {
  const path = ctx.params.get("path") || "";
  const parts = path.split("/");
  if (path && parts.some(p => !p || p === "." || p === "..")) throw new Error("Đường dẫn file không hợp lệ.");
  const dir = path ? parts.slice(0, -1).join("/") : ctx.params.get("dir") || "";
  const crumbs = dir.split("/").filter(Boolean);
  ctx.show("controls", html`<nav class="crumbs" aria-label="Thư mục của run"><a href="${href(ctx.id, "files")}">Gốc</a>
    ${crumbs.map((part, i) => html` / <a href="${href(ctx.id, "files", { dir: crumbs.slice(0, i + 1).join("/") })}">${part}</a>`)}
    ${path ? " / " + parts.at(-1) : ""}</nav>`);
  if (path) {
    const response = await ctx.response(ctx.base + "/files/" + parts.map(encodeURIComponent).join("/"));
    let preview;
    if (response.headers.get("Content-Type")?.startsWith("image/png")) {
      preview = html`<img class="evidence" alt="${parts.at(-1)}" src="${await imageUrl(await response.blob())}">`;
    } else {
      preview = html`<pre>${formatText(path, await response.text())}</pre>`;
    }
    return html`<section class="sheet"><h2>${parts.at(-1)}</h2>${preview}</section>`;
  }
  const data = await ctx.json(ctx.base + "/files?" + new URLSearchParams({ dir }));
  return html`<section class="sheet"><h2>Nội dung thư mục</h2>${data.files.length ? table("Nội dung thư mục",
    ["Tên", "Loại", "Kích thước"], data.files.map(f => {
      const child = [dir, f.name].filter(Boolean).join("/");
      const folder = f.type === "directory";
      return [folder ? html`<a href="${href(ctx.id, "files", { dir: child })}">${f.name}/</a>` : fileLink(ctx.id, child, f.name),
        folder ? "Thư mục" : "File", folder ? "—" : number(f.size) + " B"];
    })) : empty("Thư mục trống.")}</section>`;
}
