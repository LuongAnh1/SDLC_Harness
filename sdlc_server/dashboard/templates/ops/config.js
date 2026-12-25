import { href, html, table } from "./format.js";
import { phaseNames } from "./labels.js";

const draft = new Map();
const restartKeys = new Set();
let writing = false;
let notice = "";
const order = ["phases", "execution", "qa_ux", "acceptance", "target", "api", "sync"]; // Follows a run; the server comes last.

export function configUpdates(sections, draft) {
  const values = {};
  for (const { fields } of sections) {
    for (const field of fields) {
      if (field.editable !== true || !draft.has(field.name)) continue;
      let value = draft.get(field.name);
      if (typeof value === "string") value = value.trim();
      if (field.secret && (!value || value === "********")) continue;
      if (field.kind === "boolean") value = Boolean(value);
      if (field.kind === "integer" && value !== "") value = Number(value);
      if (value !== field.value) values[field.name] = value;
    }
  }
  return values;
}

function configHref(section, run) {
  const params = new URLSearchParams({ section });
  if (run) params.set("run", run);
  return "#/config?" + params;
}

const sources = { default: "mặc định", runtime: "tệp cấu hình", os: "biến môi trường", override: "tham số lệnh" };
const sourceText = source => sources[source] ?? source;
const phaseText = phase => phaseNames[phase] ?? phase;
const display = value => typeof value === "boolean" ? (value ? "Bật" : "Tắt") : value === "" ? "(để trống)" : value;

function pinned(field, lead = "") {
  const entries = Object.entries(field.pinned).filter(([, value]) => value != null);
  if (!entries.length) return "Lần chạy này chưa ghi giá trị";
  const source = phase => sourceText(field.pinned_sources[phase]) || "không rõ nguồn";
  if (entries.every(([, v]) => v === entries[0][1])) {
    const sources = [...new Set(entries.map(([p]) => source(p)))];
    return html`${lead}${display(entries[0][1])} (${sources.length === 1 ? sources[0] :
      entries.map(([p]) => phaseText(p) + ": " + source(p)).join(" · ")})`;
  }
  return entries.map(([p, v]) => phaseText(p) + ": " + display(v) + " (" + source(p) + ")").join(" · ");
}

function fieldRow(field, comparison) {
  const { name, kind } = field;
  const editable = field.editable === true;
  const id = "config-" + name;
  const value = draft.has(name) && editable ? draft.get(name) : field.value;
  const attrs = html`id="${id}" name="${name}" ${editable ? "" : "disabled"}`;
  let input;
  if (field.secret) {
    input = html`<input ${attrs} type="password" autocomplete="new-password"
      placeholder="${field.is_set ? "Đã đặt · để trống để giữ nguyên" : "Chưa đặt"}">`;
  } else if (kind === "boolean") {
    input = html`<label class="config-switch"><input ${attrs} type="checkbox" ${value ? "checked" : ""}>
      <span>${value ? "Đang bật" : "Đang tắt"}</span></label>`;
  } else if (kind === "enum") {
    input = html`<select ${attrs}>${field.options.map(v => html`<option value="${v}" ${v === value ? "selected" : ""}>${v}</option>`)}</select>`;
  } else if (kind === "integer") {
    input = html`<input ${attrs} type="number" value="${value}" ${field.minimum != null ? html`min="${field.minimum}"` : ""}
      ${field.maximum != null ? html`max="${field.maximum}"` : ""}>`;
  } else input = html`<input ${attrs} type="text" value="${value}">`;
  const source = field.bootstrap ? "Chỉ xem, đặt khi bật server" : field.source === "os" ? "Đang khóa: đặt trong biến môi trường" :
    field.source === "default" ? "Giá trị mặc định" : "Lấy từ " + sourceText(field.source);
  return html`<div class="config-field ${comparison?.differs ? "differs" : ""}">
    <div class="config-field-copy"><label for="${id}">${field.label}</label><p>${field.help}</p><code>${name}</code></div>
    <div class="config-control">${input}<span class="config-source">${source}</span>
      ${comparison && kind === "path" && comparison.current !== field.value ? html`<small>Hiện tại: ${display(comparison.current)}</small>` : ""}
      ${comparison && !field.secret ? html`<small class="config-pinned">${pinned(comparison, "Lần chạy dùng: ")}</small>
      ${comparison.differs ? html`<strong class="warn">Khác với hiện tại</strong>` : ""}` : ""}</div>
    ${field.resettable ? html`<button class="config-reset" type="button" data-reset="${name}">Đặt lại</button>` : ""}</div>`;
}

// What a viewer asks first: which model does which work, and which checks run.
function summary(sections, changed) {
  const fields = new Map(sections.flatMap(s => s.fields.map(f => [f.name, f])));
  const value = name => fields.get(name)?.value;
  const lane = value("SDLC_ACCEPTANCE_LANE"), parallel = value("SDLC_HOC_EXECUTION_MODE") !== "a";
  const role = (label, prefix) => [label, html`<strong>${value(prefix + "_MODEL")}</strong>`, value(prefix + "_EFFORT")];
  return html`<header class="panel-head"><div><h2>Tóm tắt</h2><p>Cấu hình mà lần chạy mới sẽ dùng. Lần chạy đã bắt đầu giữ cấu hình cũ của nó.</p></div></header>
    <div class="config-summary">${table("Mô hình theo việc", ["Việc", "Mô hình", "Mức suy luận"], [
      role("Viết yêu cầu, thiết kế, kế hoạch", "SDLC_PHASE_CODEX"), role("Đánh giá yêu cầu, thiết kế", "SDLC_PHASE_CODEX_REVIEWER"),
      role("Viết mã và kiểm thử", "SDLC_HOC_CODEX"), role("Đánh giá mã", "SDLC_HOC_CODEX_REVIEWER"),
      ...(lane ? [role("Viết bộ nghiệm thu", "SDLC_ACCEPTANCE_CODEX"), role("Đánh giá bộ nghiệm thu", "SDLC_ACCEPTANCE_REVIEWER")] : [])])}
    ${table("Cách chạy", ["Cách chạy", "Đang đặt"], [
      ["Số agent viết mã cùng lúc", parallel ? value("SDLC_HOC_PARALLEL_AGENTS") : 1],
      ["Dừng để duyệt phần nền", display(value("SDLC_HOC_BASE_REVIEW_PAUSE"))],
      ["Kiểm thử theo tiêu chí", lane ? "Được thay bằng nghiệm thu độc lập" : display(value("SDLC_HOC_QA_ENABLED"))],
      ["Nghiệm thu độc lập", display(lane)]])}
    ${changed.length ? html`<h3>Khác với lần chạy đang so</h3>${table("Khác với lần chạy đang so", ["Trường", "Hiện tại", "Lần chạy"],
      changed.map(c => [html`${fields.get(c.name)?.label ?? c.name}<small class="mono">${c.name}</small>`,
        fields.get(c.name)?.secret ? "(đã che)" : display(c.current ?? value(c.name)), fields.get(c.name)?.secret ? "(đã che)" : pinned(c)]))}` : ""}</div>`;
}

function fieldGroup(section, fields) {
  const row = f => fieldRow(f, fields.get(f.name));
  const more = section.fields.filter(f => f.advanced);
  const shown = more.some(f => fields.get(f.name)?.differs || draft.has(f.name)); // Never fold away a difference or an unsaved edit.
  const locked = section.fields.filter(f => f.source === "os" && !f.bootstrap).length;
  return html`<header class="panel-head"><div><h2>${section.label}</h2><p>${section.description}</p></div></header>
    ${locked ? html`<p class="config-locked">${locked} trường đang khóa vì đã đặt trong biến môi trường. Muốn đổi thì sửa ở đó rồi bật lại server.</p>` : ""}
    <form id="config-form" novalidate><fieldset ${writing ? "disabled" : ""}><div class="config-fields">
    ${section.fields.filter(f => !f.advanced).map(row)}</div>
    ${more.length ? html`<details class="config-advanced" ${shown ? "open" : html`data-keep="config-${section.id}"`}>
      <summary>Nâng cao (${more.length})</summary><div class="config-fields">${more.map(row)}</div></details>` : ""}
    <div class="config-actions">
    <button type="button" data-reset-section ${section.fields.some(f => f.editable && f.runtime_value != null) ? "" : "disabled"}>Đặt lại nhóm</button>
    <button class="primary" type="submit" ${section.fields.some(f => f.editable) ? "" : "disabled"}>Lưu thay đổi</button></div></fieldset></form>`;
}

export function configContent(sections, section, run, comparison, roots) {
  const fields = new Map(comparison?.fields?.map(f => [f.name, f]));
  const changed = [...fields.values()].filter(f => f.differs);
  const count = n => run ? html`<small>${n ? n + " khác" : "Giống lần chạy"}</small>` : "";
  return html`${!run ? "" : html`<p class="config-banner">${comparison.known ?
      `Lần chạy ${run} đã ghi cấu hình ở: ${comparison.phases.map(phaseText).join(", ")}. ${changed.length ? changed.length + " trường khác với hiện tại." : "Mọi trường giống hiện tại."}` :
      "Lần chạy này có trước 16-12 nên không lưu cấu hình đã dùng."}</p>
      ${comparison.known && comparison.retired.length ? html`<details data-keep="config-retired"><summary>Trường đã bỏ khỏi Harness (${comparison.retired.length})</summary>
        ${table("Trường đã bỏ", ["Trường", "Lần chạy dùng"], comparison.retired.map(f =>
        [f.name, Object.entries(f.pinned).map(([p, v]) => phaseText(p) + ": " + v).join(" · ")]))}</details>` : ""}`}
    ${restartKeys.size ? html`<p class="config-banner warn">Cần bật lại server để áp dụng: ${[...restartKeys].join(", ")}</p>` : ""}
    <div class="config-layout"><nav class="config-sections" aria-label="Nhóm cấu hình">
      <a href="${configHref("", run)}" aria-current="${section ? "false" : "page"}"><strong>Tóm tắt</strong>${count(changed.length)}</a>
      ${sections.map(s => html`<a href="${configHref(s.id, run)}" aria-current="${section?.id === s.id ? "page" : "false"}"><strong>${s.label}</strong>
      ${count(changed.filter(f => f.section === s.id).length)}</a>`)}</nav>
    <section class="panel config-panel">${section ? fieldGroup(section, fields) : summary(sections, changed)}
    ${section?.id === "api" ? html`<div class="config-summary"><h3>Dữ liệu đang xem</h3>${table("Dữ liệu đang xem", ["Thư mục", "Tồn tại", "Số lần chạy"],
      roots.map(r => [r.root, r.exists ? "Có" : "Không", r.run_count]))}</div>` : ""}</section></div>`;
}

export async function configPage(ctx, write, refresh) {
  const run = ctx.params.get("run") || "";
  if (run && !/^[A-Za-z0-9_-]+$/.test(run)) throw new Error("Run ID không hợp lệ.");
  const [snapshot, { roots }, { runs }, comparison] = await Promise.all([ctx.json("/config"), ctx.json("/ops/roots"),
    ctx.json("/ops/runs?limit=200"), run ? ctx.json("/runs/" + encodeURIComponent(run) + "/config") : null]);
  const sections = snapshot.sections.toSorted((a, b) => order.indexOf(a.id) - order.indexOf(b.id));
  const section = sections.find(s => s.id === ctx.params.get("section"));
  ctx.show("heading", html`<h1>Cấu hình</h1><p>Trùng nhau thì lấy nơi đứng trước: ${snapshot.precedence.toReversed().map(s => s !== "runtime" ? sourceText(s) : "trang này" + (snapshot.path.startsWith("<") ? "" : ` (${snapshot.path})`)).join(", ")}.</p>`);
  ctx.show("controls", html`<label class="filter">So với lần chạy<select id="config-run"><option value="">Không so</option>
    ${run && !runs.some(r => r.run_id === run) ? html`<option selected value="${run}">${run}</option>` : ""}
    ${runs.map(r => html`<option value="${r.run_id}" ${run === r.run_id ? "selected" : ""}>${r.run_id} · ${r.use_case}</option>`)}</select></label>`);
  ctx.show("content", configContent(sections, section, run, comparison, roots));
  document.getElementById("config-run").onchange = e => { location.hash = configHref(section?.id ?? "", e.target.value); };
  const last = notice; // A write result is shown once, not again on every later section switch.
  notice = "";
  if (!section) return last;
  const form = document.getElementById("config-form");
  for (const field of section.fields) {
    if (field.secret && field.editable) form.elements.namedItem(field.name).value = draft.get(field.name) ?? "";
  }
  form.oninput = form.onchange = ({ target }) => {
    if (!target.name || target.disabled) return;
    const checkbox = target.type === "checkbox";
    draft.set(target.name, checkbox ? target.checked : target.value);
    if (checkbox) target.nextElementSibling.textContent = target.checked ? "Đang bật" : "Đang tắt";
  };
  async function mutate(method, path, payload, names) {
    if (writing) return;
    writing = true;
    form.querySelector("fieldset").disabled = true;
    try {
      const { mutation } = await write(method, path, payload);
      for (const name of names) draft.delete(name);
      for (const key of mutation.restart_keys) restartKeys.add(key);
      notice = (method === "PUT" ? "Đã lưu: " : "Đã đặt lại: ") + mutation.changed_keys.join(", ");
    } catch (err) {
      notice = err.message;
    } finally {
      writing = false;
      form.querySelector("fieldset").disabled = false;
      if (location.hash.split("?")[0] === "#/config") await refresh();
    }
  }
  form.onsubmit = e => {
    e.preventDefault();
    const values = configUpdates(snapshot.sections, draft);
    if (Object.keys(values).length) return mutate("PUT", "/config", { values }, Object.keys(values));
    document.getElementById("message").textContent = "Không có giá trị nào thay đổi.";
  };
  form.onclick = e => {
    const button = e.target.closest("button[data-reset], button[data-reset-section]");
    if (!button || writing) return;
    const name = button.dataset.reset;
    if (window.confirm("Bỏ giá trị đã lưu của “" + (name ? section.fields.find(f => f.name === name).label : section.label) + "” và dùng lại giá trị mặc định?")) {
      return mutate("POST", "/config/reset", name ? { keys: [name] } : { section: section.id },
        name ? [name] : section.fields.filter(f => f.editable).map(f => f.name));
    }
  };
  return last;
}
