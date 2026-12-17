import { html, table } from "./format.js";

const draft = new Map();
const restartKeys = new Set();
let writing = false;
let notice = "";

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

const sourceText = source => ({ default: "mặc định", os: "OS env", override: "lời gọi" })[source] ?? source;
const display = value => typeof value === "boolean" ? (value ? "Bật" : "Tắt") : value === "" ? "(rỗng)" : value;

function pinned(field) {
  const entries = Object.entries(field.pinned).filter(([, value]) => value != null);
  if (!entries.length) return "Chưa có lúc ghim";
  const source = phase => sourceText(field.pinned_sources[phase]) || "không rõ nguồn";
  if (entries.every(([, v]) => v === entries[0][1])) {
    const sources = [...new Set(entries.map(([p]) => source(p)))];
    return html`Đã ghim: ${display(entries[0][1])} (${sources.length === 1 ? sources[0] :
      entries.map(([p]) => p + ": " + source(p)).join(" · ")})`;
  }
  return entries.map(([p, v]) => p + ": " + display(v) + " (" + source(p) + ")").join(" · ");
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
  const source = field.bootstrap ? "bootstrap · chỉ đọc" : field.source === "os" ? "OS env · đã khóa" : sourceText(field.source);
  return html`<div class="config-field ${comparison?.differs ? "differs" : ""}">
    <div class="config-field-copy"><label for="${id}">${field.label}</label><code>${name}</code><p>${field.help}</p></div>
    <div class="config-control">${input}<span class="config-source">${source}</span>
      ${comparison && kind === "path" && comparison.current !== field.value ? html`<small>Hiện tại: ${display(comparison.current)}</small>` : ""}
      ${comparison && !field.secret ? html`<small class="config-pinned">${pinned(comparison)}</small>
      ${comparison.differs ? html`<strong class="warn">Khác hiện tại</strong>` : ""}` : ""}</div>
    ${field.resettable ? html`<button class="config-reset" type="button" data-reset="${name}">Đặt lại</button>` : ""}</div>`;
}

export function configContent(sections, section, run, comparison, roots) {
  const fields = new Map(comparison?.fields?.map(f => [f.name, f]));
  const changed = [...fields.values()].filter(f => f.differs);
  return html`<section class="sheet"><h2>Runtime root của trang ops</h2>
    ${table("Runtime root của trang ops", ["Root", "Tồn tại", "Số run"], roots.map(r => [r.root, r.exists ? "Có" : "Không", r.run_count]))}
    <p>Đổi danh sách ở trường SDLC_OPS_RUNTIME_ROOTS (nhóm Server và trang ops), cần khởi động lại server.</p></section>
    ${!run ? "" : html`<section class="sheet">${comparison.known ?
      html`So với run ${run} (bản kê: ${comparison.phases.join(", ")}): ${changed.length} trường khác cấu hình hiện tại của server.
      ${comparison.retired.length ? table("Trường đã bỏ", ["Trường đã bỏ", "Giá trị đã ghim"], comparison.retired.map(f =>
        [f.name, Object.entries(f.pinned).map(([p, v]) => p + ": " + v).join(" · ")])) : ""}` :
      "Run này tạo trước bản kê phiên bản: không có cấu hình đã ghim."}</section>`}
    ${restartKeys.size ? html`<p class="config-banner warn">Cần khởi động lại server: ${[...restartKeys].join(", ")}</p>` : ""}
    <div class="config-layout"><nav class="config-sections" aria-label="Nhóm cấu hình">${sections.map(s => html`
      <a href="${configHref(s.id, run)}" aria-current="${section.id === s.id ? "page" : "false"}"><strong>${s.label}</strong>
      <small>${s.fields.length} trường${run ? " · " + changed.filter(f => f.section === s.id).length + " khác" : ""}</small></a>`)}</nav>
    <section class="panel config-panel"><header class="panel-head"><div><h2>${section.label}</h2><p>${section.description}</p></div></header>
    <form id="config-form" novalidate><fieldset ${writing ? "disabled" : ""}><div class="config-fields">
    ${section.fields.map(f => fieldRow(f, fields.get(f.name)))}</div><div class="config-actions">
    <button type="button" data-reset-section ${section.fields.some(f => f.editable && f.runtime_value != null) ? "" : "disabled"}>Đặt lại nhóm</button>
    <button class="primary" type="submit">Lưu thay đổi</button></div></fieldset></form></section></div>`;
}

export async function configPage(ctx, write, refresh) {
  const run = ctx.params.get("run") || "";
  if (run && !/^[A-Za-z0-9_-]+$/.test(run)) throw new Error("Run ID không hợp lệ.");
  const [snapshot, { roots }, { runs }, comparison] = await Promise.all([ctx.json("/config"), ctx.json("/ops/roots"),
    ctx.json("/ops/runs?limit=200"), run ? ctx.json("/runs/" + encodeURIComponent(run) + "/config") : null]);
  const section = snapshot.sections.find(s => s.id === ctx.params.get("section")) ?? snapshot.sections[0];
  ctx.show("heading", html`<h1>Cấu hình</h1><p>${snapshot.path} · ${snapshot.precedence.join(" → ")}</p>`);
  ctx.show("controls", html`<label class="filter">So với run<select id="config-run"><option value="">Không so</option>
    ${run && !runs.some(r => r.run_id === run) ? html`<option selected value="${run}">${run}</option>` : ""}
    ${runs.map(r => html`<option value="${r.run_id}" ${run === r.run_id ? "selected" : ""}>${r.run_id} · ${r.use_case}</option>`)}</select></label>`);
  ctx.show("content", configContent(snapshot.sections, section, run, comparison, roots));
  document.getElementById("config-run").onchange = e => { location.hash = configHref(section.id, e.target.value); };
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
    if (window.confirm("Đặt lại " + (name || section.label) + " về nguồn có ưu tiên thấp hơn?")) {
      return mutate("POST", "/config/reset", name ? { keys: [name] } : { section: section.id },
        name ? [name] : section.fields.filter(f => f.editable).map(f => f.name));
    }
  };
  const shown = notice; // A write result is shown once, not again on every later section switch.
  notice = "";
  return shown;
}
