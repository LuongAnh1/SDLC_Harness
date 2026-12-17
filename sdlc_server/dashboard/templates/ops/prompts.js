import { diffLines } from "./artifact.js";
import { href, html, table, time } from "./format.js";

const drafts = new Map();
const notices = new Map();
const slotPattern = /\{\{[A-Z0-9_]+\}\}/g;
let writing = false;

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
  return [missing.length && "Thiếu: " + missing.join(", "), extra.length && "Thừa: " + extra.join(", ")]
    .filter(Boolean).join("; ") || "Chỗ điền: đủ";
}

function marked(text) {
  return html`<pre>${text.split(/(\{\{[A-Z0-9_]+\}\})/).map((s, i) => i % 2 ? html`<mark>${s}</mark>` : s)}</pre>`;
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
  return html`<nav class="sheet prompt-index" aria-label="Prompt theo phase">${["requirement", "design", "plan"].map(phase =>
    html`<h3>${phase[0].toUpperCase() + phase.slice(1)}</h3><ul>${prompts.filter(p => p.phase === phase).map(p =>
      html`<li><a href="${promptHref(p.id)}" aria-current="${p.id === id ? "page" : "false"}">${p.id}</a>
      <small>${versionLabel(p.active)} · ${p.used_by} run${p.default_changed ? " · Mặc định đã đổi" : ""}</small></li>`)}</ul>`)}</nav>`;
}

function versionsTable(p) {
  const rows = [{ version: null, sha256: p.default_sha256 }, ...p.versions.slice().reverse()].map(v => {
    const repo = v.version == null;
    const selected = p.active === v.version;
    const invalid = v.intact === false || Boolean(v.placeholder_errors?.length);
    const labels = [selected && "Đang dùng", v.same_as_default && "Giống mặc định", v.made_from_old_default && !v.same_as_default && "Tạo từ bản mặc định cũ",
      v.placeholder_errors?.length && "Lệch chỗ điền: " + v.placeholder_errors.join("; "), v.intact === false && "File hỏng"].filter(Boolean);
    const key = v.version ?? "default";
    return [repo ? "Mặc định (repo)" : versionLabel(key), v.sha256.slice(0, 12), v.note ?? "", repo ? "" : time(v.created_at),
      labels.join(" · "), html`<div class="tools"><a href="${promptHref(p.id, key)}">Xem</a>
      <button type="button" data-use="${key}" ${selected || invalid ? "disabled" : ""}>${repo ? "Dùng bản mặc định" : "Dùng bản này"}</button>
      ${repo ? "" : html`<button type="button" data-export="${key}" ${invalid ? "disabled" : ""}>Xuất ra repo</button>`}</div>`];
  });
  return table("Phiên bản", ["Phiên bản", "SHA", "Ghi chú", "Tạo lúc", "Trạng thái", "Hành động"], rows);
}

export function promptContent(prompts, p, view, text, compare, otherText) {
  const draft = drafts.get(p.id) ?? { text: text ?? "", note: "" };
  return html`<div class="artifact-layout">${sidebar(prompts, p.id)}<section class="sheet prompt-reader">
    <h2>${p.id}</h2><p>${p.phase} · SHA mặc định ${p.default_sha256.slice(0, 12)}</p>
    <p>${p.placeholders.length ? p.placeholders.map(s => html`<code>${s}</code> `) : "Không có chỗ điền"}</p>
    ${p.default_changed ? html`<p class="config-banner warn">Bản mặc định trong repo đã đổi sau khi tạo v${p.active}: so lại rồi chọn lại.</p>` : ""}
    <fieldset id="prompt-actions" ${writing ? "disabled" : ""}><legend>Phiên bản</legend>${versionsTable(p)}</fieldset>
    <h3>Nội dung · ${versionLabel(view)}</h3>
    <label>So với <select id="prompt-compare"><option value="">Không so</option>
    ${["default", ...p.versions.map(v => String(v.version))].map(n =>
      html`<option value="${n}" ${compare === n ? "selected" : ""}>${versionLabel(n)}</option>`)}</select></label>
    ${text == null || (compare && otherText == null) ? html`<p class="warn">Không đọc được nội dung phiên bản.</p>` :
      compare ? comparison(otherText, text, compare, view) : marked(text)}
    <h3>Soạn phiên bản mới</h3><form id="prompt-form"><fieldset ${writing ? "disabled" : ""}>
    <label>Nội dung prompt<textarea name="text" rows="14" spellcheck="false">${draft.text}</textarea></label>
    <label>Ghi chú<input type="text" name="note" maxlength="500" value="${draft.note}"></label>
    <p id="prompt-check" role="status">${slotCheck(draft.text, p.placeholders)}</p>
    <div class="tools"><button type="button" id="prompt-discard">Bỏ nháp</button>
    <button class="primary" type="submit">Lưu thành phiên bản mới</button></div></fieldset></form>
    <h3>Run đã dùng</h3><p>Chỉ tính run có bản kê (tạo từ 16-12).</p>
    ${table("Run đã dùng", ["Run", "Root", "Phase", "Nguồn", "SHA", "Đối chiếu"], p.usage.map(r =>
      [html`<a href="${href(r.run_id, "manifest")}">${r.run_id}</a>`, r.root, r.phase, r.source === "custom" ? "Bản sửa v" + r.version : "Mặc định",
        r.sha256?.slice(0, 12), r.matches === "store_version" ? "Bản v" + r.version + " trong kho này" :
          r.matches === "current_default" ? "Giống mặc định hiện tại" : "Không còn trong kho này"]))}</section></div>`;
}

export async function promptsPage(ctx, write, refresh) {
  const { store, prompts } = await ctx.json("/prompts");
  const id = ctx.params.get("id") ?? prompts[0]?.id;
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
  ctx.show("heading", html`<h1>Prompt Phase 1–3</h1><p>Kho bản sửa: ${store}. Bản chọn dùng áp cho phase bắt đầu sau đó;
    run đang chạy giữ bản đã ghim. Prompt Phase 4 nằm trong code, chưa sửa ở đây.</p>`);
  ctx.show("content", promptContent(prompts, p, view, text, compare, other));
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
    const button = e.target.closest("button");
    if (!button || button.disabled || writing) return;
    if (button.hasAttribute("data-use")) {
      const n = button.dataset.use;
      if (window.confirm(`Dùng ${n === "default" ? "bản mặc định" : versionLabel(n)} của ${id} cho các phase bắt đầu từ bây giờ?`))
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
