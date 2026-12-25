const entities = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const numbers = new Intl.NumberFormat("vi-VN", { maximumFractionDigits: 2 });
const dates = new Intl.DateTimeFormat("vi-VN", { dateStyle: "short", timeStyle: "medium" });

export function escapeHtml(value) {
  return String(value ?? "—").replace(/[&<>"']/g, c => entities[c]);
}

// Only fragments built from literal templates may contribute markup.
class Fragment extends String {}
function insert(value) {
  if (value instanceof Fragment) return String(value);
  if (Array.isArray(value)) return value.map(insert).join("");
  return escapeHtml(value);
}
export function html(parts, ...values) {
  return new Fragment(parts.reduce((out, part, i) => out + part + (i < values.length ? insert(values[i]) : ""), ""));
}

export function number(value) {
  return Number.isFinite(value) ? numbers.format(value) : "—";
}
export function time(value) {
  if (value == null || value === "") return "—";
  const date = new Date(typeof value === "number" ? value * 1000 : value);
  return Number.isNaN(date.getTime()) ? "—" : dates.format(date);
}
export function duration(seconds) {
  if (!Number.isFinite(seconds)) return "—";
  const s = Math.max(0, Math.round(seconds)), m = Math.floor(s / 60);
  if (!m) return s + " giây";
  return m < 60 ? `${m} phút ${s % 60} giây` : `${Math.floor(m / 60)} giờ ${m % 60} phút`;
}
export function sourceLabel(source) {
  return ({ default: "Mặc định", custom: "Bản sửa" })[source] ?? "Không rõ phiên bản";
}
// Buttons and panels of one tabbed area. pickPanel shows a panel in place, without another request.
export function panelTabs(panels, prefix) {
  return html`<div class="panel-tabs">${panels.map(([key, label]) =>
    html`<button type="button" id="${prefix}-${key}" data-panel="${key}">${label}</button>`)}</div>`;
}
export function panelBodies(panels) {
  return html`${panels.map(([key, label, body]) => html`<section data-panel-body="${key}" aria-label="${label}">${body}</section>`)}`;
}
export function pickPanel(root, key) {
  for (const b of root.querySelectorAll("[data-panel]")) b.setAttribute("aria-pressed", b.dataset.panel === key);
  for (const s of root.querySelectorAll("[data-panel-body]")) s.hidden = s.dataset.panelBody !== key;
}
export function active(header) {
  return Boolean(header?.run_locked || header?.hoc_call_active);
}
export function cadence(header) {
  return active(header) ? 5000 : 30000;
}
export function checkpoint(cp) {
  return cp ? [cp.kind, cp.id].filter(Boolean).join(" · ") : "—";
}
// A zero beside unmetered turns means "not recorded", not "nothing spent".
export function metered(row, key) {
  return row?.unmetered_turns && !row[key] ? "—" : number(row?.[key]);
}
export function shortage(row) {
  return row?.unmetered_turns ? `Thiếu số đo · ${number(row.unmetered_turns)} lượt` : "";
}
export function table(label, headings, rows) {
  return html`<div class="scroll"><table aria-label="${label}"><thead><tr>${headings.map(h =>
    html`<th scope="col">${h}</th>`)}</tr></thead><tbody>${rows.map(row =>
    html`<tr>${row.map(cell => html`<td>${cell}</td>`)}</tr>`)}</tbody></table></div>`;
}
export function href(id, tab = "", params = {}) {
  const query = new URLSearchParams(params).toString();
  return "#/runs" + (id ? "/" + encodeURIComponent(id) : "") + (tab ? "/" + tab : "") + (query ? "?" + query : "");
}
export function fileLink(id, path, label = path) {
  return html`<a href="${href(id, "files", { path })}">${label}</a>`;
}
export function artifactLink(id, path, label = path) {
  return isRunFile(path) ? html`<a href="${href(id, "artifact", { path })}">${label}</a>` : html`${label}`;
}
export function isRunFile(path) {
  return typeof path === "string" && !path.split("/").some(part => !part || part === "." || part === "..") &&
    !/[\\:*?"<>|\x00-\x1f]/.test(path) &&
    /^(?:(?:artifacts|hoc_execution(?:_inputs)?|(?:requirement|design|plan)_execution|acceptance|prompts)\/.+\.(?:md|jsonl?|txt|log|html|png|mmd|diff)|state\.json|events\.jsonl)$/i.test(path);
}
export function lockBadge(approved) {
  return approved ? html`<span class="lock-badge">Đã khóa bởi checkpoint · ${time(approved.at)}</span>` : html``;
}
export function pretty(value) {
  return JSON.stringify(value, null, 2);
}
export function empty(message) {
  return html`<p class="empty">${message}</p>`;
}
export function journalSummary(row) {
  const fields = Object.entries(row).filter(([key]) =>
    !["type", "agent_id", "stage", "version", "started_at", "ended_at", "received_at"].includes(key));
  return fields.map(([k, v]) => `${k}: ${typeof v === "object" ? JSON.stringify(v) : v}`)
    .join(" · ").replace(/\s+/g, " ").slice(0, 180) || "—";
}
