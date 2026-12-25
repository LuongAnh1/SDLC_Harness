import { diffLines } from "./artifact.js";
import { href, html, panelBodies, panelTabs, pickPanel, table, time } from "./format.js";
import { phaseNames, promptLabel, promptOrder } from "./labels.js";
import { markdown } from "./markdown.js";

const drafts = new Map();
const notices = new Map();
const slotPattern = /\{\{[A-Z0-9_]+\}\}/g;
let writing = false;
let picked = {}; // The open panel survives a rebuild of the page, not a change of prompt.

function promptHref(id, view, compare) {
  const params = new URLSearchParams({ id });
  if (view) params.set("view", view);
  if (compare) params.set("compare", compare);
  return "#/prompts?" + params;
}

const versionLabel = n => n == null || n === "default" ? "Mặc định" : "v" + n;

export function slotCheck(text, expected) {
  const actual = [...new Set(text.match(slotPattern))].sort();
  const missing = expected.filter(s => !actual.includes(s));
  const extra = actual.filter(s => !expected.includes(s));
  return [missing.length && "Thiếu chỗ tự điền: " + missing.join(", "), extra.length && "Thừa chỗ tự điền: " + extra.join(", ")]
    .filter(Boolean).join("; ") || "Đủ các chỗ Harness tự điền";
}

function marked(text) {
  // markdown() has escaped the text; a slot name holds only capitals, digits and underscores.
  return html([String(markdown(text)).replace(slotPattern, "<mark>$&</mark>")]);
}

function comparison(before, after, compare, view) {
  before = before.replaceAll("\r\n", "\n");
  after = after.replaceAll("\r\n", "\n");
  if (before === after) return diffLines({ identical: true });
  const a = before.split("\n"), b = after.split("\n");
  let start = 0, endA = a.length, endB = b.length;
  while (start < endA && start < endB && a[start] === b[start]) start++;
  while (start < endA && start < endB && a[endA - 1] === b[endB - 1]) { endA--; endB--; }
  const lines = ["--- " + versionLabel(compare), "+++ " + versionLabel(view), ...a.slice(Math.max(0, start - 3), start).map(s => " " + s)];
  // Align unchanged lines within the edit. Bound the matrix for large, completely rewritten prompts.
  const height = endA - start + 1, width = endB - start + 1;
  const lengths = height * width <= 1000000 ? new Uint32Array(height * width) : null;
  if (lengths) {
    for (let i = endA - 1; i >= start; i--) {
      for (let j = endB - 1; j >= start; j--) {
        const k = (i - start) * width + j - start;
        lengths[k] = a[i] === b[j] ? 1 + lengths[k + width + 1] : Math.max(lengths[k + 1], lengths[k + width]);
      }
    }
  }
  let i = start, j = start;
  while (i < endA || j < endB) {
    const k = (i - start) * width + j - start;
    if (i < endA && j < endB && a[i] === b[j]) { lines.push(" " + a[i++]); j++; }
    else if (i < endA && (j === endB || !lengths || lengths[k + width] >= lengths[k + 1])) lines.push("-" + a[i++]);
    else lines.push("+" + b[j++]);
  }
  lines.push(...a.slice(endA, endA + 3).map(s => " " + s));
  return diffLines({ diff: lines.join("\n") });
}

function sidebar(prompts, id) {
  return html`<nav class="sheet prompt-index" aria-label="Prompt theo giai đoạn">${["requirement", "design", "plan"].map((phase, i) =>
    html`<h3>${i + 1}. ${phaseNames[phase]}</h3><ol>${prompts.filter(p => p.phase === phase).sort(promptOrder).map(p =>
      html`<li><a href="${promptHref(p.id)}" aria-current="${p.id === id ? "page" : "false"}">${promptLabel(p.id)}${
        p.active == null && !p.default_changed ? "" : html`<small>Đang dùng bản sửa ${versionLabel(p.active)}${p.default_changed ? " · Mặc định đã đổi" : ""}</small>`}</a></li>`)}</ol>`)}
    <h3>4. ${phaseNames.execution}</h3><p>Không có mẫu cố định để sửa ở đây. Harness ghép prompt riêng cho từng lượt, từ việc được giao, tệp được phép sửa
    và lỗi của lượt trước.</p><p>Xem prompt đã gửi: mở lần chạy, bấm “Xem lượt này”, chọn tab Prompt.</p></nav>`;
}

function versionsTable(p) {
  const rows = [{ version: null, sha256: p.default_sha256 }, ...p.versions.slice().reverse()].map(v => {
    const repo = v.version == null;
    const selected = p.active === v.version;
    const invalid = v.intact === false || Boolean(v.placeholder_errors?.length);
    const labels = [selected && "Đang dùng", v.same_as_default && "Giống mặc định", v.made_from_old_default && !v.same_as_default && "Tạo từ bản mặc định cũ",
      v.placeholder_errors?.length && "Lệch chỗ tự điền: " + v.placeholder_errors.join("; "), v.intact === false && "Tệp hỏng"].filter(Boolean);
    const key = v.version ?? "default";
    return [html`${versionLabel(key)}<small class="mono">${v.sha256.slice(0, 12)}</small>`, v.note ?? "", repo ? "" : time(v.created_at),
      labels.join(" · "), html`<div class="tools"><a href="${promptHref(p.id, key)}">Xem</a>
      <button type="button" data-use="${key}" ${selected || invalid ? "disabled" : ""}>${repo ? "Dùng bản mặc định" : "Dùng bản này"}</button>
      ${repo ? "" : html`<button type="button" data-export="${key}" ${invalid ? "disabled" : ""}>Ghi vào mã nguồn</button>`}</div>`];
  });
  return table("Phiên bản", ["Phiên bản", "Ghi chú", "Tạo lúc", "Trạng thái", "Thao tác"], rows);
}

export function promptContent(prompts, p, view, text, compare, otherText) {
  const draft = drafts.get(p.id) ?? { text: text ?? "", note: "" };
  const unreadable = html`<p class="warn">Không đọc được nội dung phiên bản.</p>`;
  const panels = [
    ["content", "Nội dung", html`${text == null ? unreadable : marked(text)}
      <details data-keep="prompt-technical"><summary>Thông tin kỹ thuật</summary><p>Tệp <code>${p.id}</code> · SHA mặc định <code>${p.default_sha256.slice(0, 12)}</code></p>
      <p>Chỗ Harness tự điền: ${p.placeholders.length ? p.placeholders.map(s => html`<code>${s}</code> `) : "không có"}</p></details>`],
    ["edit", "Soạn bản mới", html`<form id="prompt-form"><fieldset ${writing ? "disabled" : ""}>
      <p>Bắt đầu từ bản ${versionLabel(view)}. Lưu xong thì bản mới nằm ở Phiên bản, chọn dùng thì mới có hiệu lực.${
        draft.text.startsWith("# ") ? " Giữ nguyên dòng tiêu đề đầu tiên, trang Tổng quan dựa vào đó để biết agent đang làm việc gì." : ""}</p>
      <label>Nội dung prompt<textarea name="text" rows="14" spellcheck="false">${draft.text}</textarea></label>
      <p id="prompt-check" role="status">${slotCheck(draft.text, p.placeholders)}</p>
      <label>Ghi chú<input type="text" name="note" maxlength="500" value="${draft.note}"></label>
      <div class="tools"><button type="button" id="prompt-discard">Bỏ nháp</button>
      <button class="primary" type="submit">Lưu thành phiên bản mới</button></div></fieldset></form>`],
    ["versions", `Phiên bản (${p.versions.length + 1})`, html`<fieldset id="prompt-actions" ${writing ? "disabled" : ""}>${versionsTable(p)}</fieldset>
      <h3>So sánh</h3><label>So bản ${versionLabel(view)} với <select id="prompt-compare"><option value="">Không so</option>
      ${["default", ...p.versions.map(v => String(v.version))].map(n =>
        html`<option value="${n}" ${compare === n ? "selected" : ""}>${versionLabel(n)}</option>`)}</select></label>
      ${!compare ? "" : text == null || otherText == null ? unreadable : comparison(otherText, text, compare, view)}`],
    ["usage", `Lần chạy đã dùng (${p.usage.length})`, html`<p>Chỉ tính các lần chạy từ 16-12, khi Harness bắt đầu lưu phiên bản prompt.</p>
      ${table("Lần chạy đã dùng", ["Lần chạy", "Bản đã dùng", "So với hiện tại"], p.usage.map(r =>
        [html`<a href="${href(r.run_id, "manifest")}">${r.run_id}</a><small>${r.root}</small>`,
          html`${r.source === "custom" ? "Bản sửa v" + r.version : "Mặc định"}<small class="mono">${r.sha256?.slice(0, 12)}</small>`,
          r.matches === "store_version" ? "Bản v" + r.version + " trong kho này" :
            r.matches === "current_default" ? "Giống mặc định hiện tại" : "Không còn trong kho này"]))}`],
  ];
  return html`<div class="artifact-layout">${sidebar(prompts, p.id)}<section class="sheet prompt-reader">
    <h2>${promptLabel(p.id)}</h2><p class="muted">Giai đoạn ${phaseNames[p.phase]} · Đang xem bản ${versionLabel(view)}${
      view === String(p.active ?? "default") ? " (đang dùng)" : ""}</p>
    ${p.default_changed ? html`<p class="config-banner warn">Bản mặc định đã đổi sau khi tạo v${p.active}: so lại rồi chọn lại.</p>` : ""}
    ${panelTabs(panels, "prompt-tab")}${panelBodies(panels)}</section></div>`;
}

export async function promptsPage(ctx, write, refresh) {
  const { prompts } = await ctx.json("/prompts");
  const id = ctx.params.get("id") ?? [...prompts].sort(promptOrder)[0]?.id;
  if (!prompts.some(p => p.id === id)) throw new Error("Prompt không có trong danh mục.");
  const api = "/prompts/" + encodeURIComponent(id);
  const p = await ctx.json(api);
  const view = ctx.params.get("view") ?? String(p.active ?? "default");
  const compare = ctx.params.get("compare") || "";
  async function read(n) {
    if (!n) return null;
    if (n === "default") return p.default_text;
    const version = p.versions.find(v => String(v.version) === n);
    if (!version) throw new Error("Phiên bản không có trong kho.");
    try {
      return (await ctx.json(api + "/versions/" + n)).text;
    } catch (err) {
      if (version.intact || err.name === "AbortError") throw err;
      return null;
    }
  }
  const viewed = read(view);
  const [text, other] = await Promise.all([viewed, compare === view ? viewed : read(compare)]);
  ctx.show("heading", html`<h1>Prompt giao việc cho agent</h1><p>Mỗi bước, Harness gửi cho agent một prompt soạn sẵn. Bản chọn dùng có hiệu lực
    với giai đoạn bắt đầu sau đó, giai đoạn đang chạy giữ bản cũ.</p>`);
  ctx.show("content", promptContent(prompts, p, view, text, compare, other));
  const reader = document.querySelector(".prompt-reader");
  if (picked.id !== id) picked = { id, key: compare ? "versions" : "content" };
  pickPanel(reader, picked.key);
  reader.querySelector(".panel-tabs").onclick = e => {
    if (e.target.dataset.panel) pickPanel(reader, picked.key = e.target.dataset.panel);
  };
  const form = document.getElementById("prompt-form");
  const actions = document.getElementById("prompt-actions");
  const editor = form.elements.namedItem("text"), note = form.elements.namedItem("note");
  editor.value = drafts.get(id)?.text ?? text ?? "";
  note.value = drafts.get(id)?.note ?? "";
  const check = () => { document.getElementById("prompt-check").textContent = slotCheck(editor.value, p.placeholders); };
  form.oninput = () => { drafts.set(id, { text: editor.value, note: note.value }); check(); };
  document.getElementById("prompt-compare").onchange = e => { location.hash = promptHref(id, view, e.target.value); };
  document.getElementById("prompt-discard").onclick = () => {
    drafts.delete(id);
    editor.value = text ?? "";
    note.value = "";
    check();
  };
  async function mutate(method, suffix, payload) {
    if (writing) return;
    writing = true;
    actions.disabled = form.querySelector("fieldset").disabled = true;
    const origin = location.hash;
    let next;
    try {
      const result = await write(method, api + suffix, payload);
      if (suffix === "/versions") {
        drafts.delete(id);
        picked = { id, key: "versions" };
        next = promptHref(id, result.saved);
        notices.set(id, `Đã lưu v${result.saved}. Bản đang dùng chưa đổi: bấm Dùng bản này để áp dụng.`);
      } else if (suffix === "/export") notices.set(id, `Đã ghi ra ${result.exported}. Chưa commit.`);
      else notices.set(id, "Đang dùng: " + versionLabel(result.active) + ".");
    } catch (err) {
      notices.set(id, err.message);
    } finally {
      writing = false;
      actions.disabled = form.querySelector("fieldset").disabled = false;
      if (next && location.hash === origin && location.hash !== next) location.hash = next;
      else if (location.hash.split("?")[0] === "#/prompts") await refresh();
    }
  }
  form.onsubmit = e => {
    e.preventDefault();
    return mutate("POST", "/versions", { text: editor.value, note: note.value });
  };
  actions.onclick = e => {
    if (e.target.closest("a")) picked.key = "content"; // "Xem" opens the text of that version.
    const button = e.target.closest("button");
    if (!button || button.disabled || writing) return;
    if (button.hasAttribute("data-use")) {
      const n = button.dataset.use;
      if (window.confirm(`Dùng ${n === "default" ? "bản mặc định" : versionLabel(n)} của “${promptLabel(id)}” cho các giai đoạn bắt đầu từ bây giờ?`))
        return mutate("PUT", "/active", { version: n === "default" ? null : Number(n) });
    } else if (button.hasAttribute("data-export")) {
      const n = Number(button.dataset.export);
      const file = `sdlc_harness/agents/${p.phase}/prompts/${id}`;
      if (window.confirm(`Ghi v${n} đè lên ${file} trong repo Harness? File đổi ngay; anh tự xem diff và commit.`))
        return mutate("POST", "/export", { version: n });
    }
  };
  const notice = notices.get(id) ?? "";
  notices.delete(id);
  return notice;
}
