import { empty, fileLink, html, isRunFile, number } from "./format.js";
import { countLabel } from "./labels.js";
import { inline, markdown } from "./markdown.js";

// Checkpoints store repo-relative paths; the files route wants run-relative ones.
export function runFile(runId, ref) {
  const path = ref?.replaceAll("\\", "/") ?? "";
  const file = isRunFile(path) ? path : ("/" + path).split("/runs/" + runId + "/").at(-1);
  return isRunFile(file) ? file : null;
}

// A missing file must not take the page down: the links next to the preview still work.
export async function readRunFile(ctx, ref, kind = "text") {
  const file = runFile(ctx.id, ref);
  if (!file) return null;
  const url = ctx.base + "/files/" + file.split("/").map(encodeURIComponent).join("/");
  try {
    return await ctx.cached("review:" + url, async () => (await ctx.response(url))[kind]());
  } catch {
    ctx.check();
    return null;
  }
}

export async function loadReview(ctx, cp) {
  const [trace, text] = await Promise.all([/\.json$/i.test(cp.artifact_path) ? readRunFile(ctx, cp.artifact_path, "json") : null, readRunFile(ctx, cp.review_projection_ref)]);
  return { trace, text };
}

const byOwner = d => d.answered_by === "owner";
const ids = values => [...new Set(values ?? [])].join(", ");

function note(tag, title, body, reason, id) {
  return html`<li><span class="review-tag">${tag}</span> <small class="mono">${id}</small><h3>${inline(title)}</h3>
    ${body ? html`<p>${inline(body)}</p>` : ""}${reason ? html`<p class="muted"><strong>Vì sao:</strong> ${inline(reason)}</p>` : ""}</li>`;
}

export function item(keep, id, title, rows, tag = "") {
  return html`<details class="review-item" data-keep="${keep}-${id}"><summary><span class="mono">${id}</span> <strong>${inline(title)}</strong>${tag ? html` <em>${tag}</em>` : ""}</summary>
    <dl>${rows.filter(([, v]) => v).map(([k, v]) => html`<div><dt>${k}</dt><dd>${typeof v === "string" ? inline(v) : v}</dd></div>`)}</dl></details>`;
}

export function criteriaPanel(trace) {
  const criteria = trace?.acceptance_criteria ?? [];
  return criteria.length && ["criteria", `Tiêu chí chấp nhận (${criteria.length})`, criteria.map(c =>
    item("criterion", c.id, c.title, [["Kết quả mong đợi", c.text], ["Phía API", c.api], ["Trên giao diện", c.web], ["Lấy từ use case", ids(c.covers)], ["Theo câu trả lời", ids(c.decided_by)]]))];
}

export function reviewStats(cp, trace) {
  if (!trace?.acceptance_criteria) return Object.entries(cp.counts ?? {}).filter(([, n]) => n != null).map(([k, n]) => [n, countLabel(k)]);
  const owner = trace.decisions.filter(byOwner).length;
  return [[trace.uc_clauses.length, "mệnh đề của use case"], [trace.acceptance_criteria.length, "tiêu chí chấp nhận"],
    [trace.implied_obligations.length, "yêu cầu suy ra thêm"], [owner, "chủ dự án quyết"],
    [trace.decisions.length - owner, "agent tự quyết"], [cp.open_questions?.length ?? 0, "để lại cho Thiết kế"]];
}

export function reviewPanels(runId, cp, { trace, text } = {}) {
  const questions = new Map((trace?.questions ?? []).map(q => [q.id, q]));
  const decisions = trace?.decisions ?? trace?.design_decisions_from_questions ?? [];
  const minor = new Map((cp.minor_findings ?? []).map(f => [f.id, f]));
  const attention = [
    ...decisions.filter(d => !byOwner(d)).map(d => {
      const q = questions.get(d.question_id);
      return note("Agent tự quyết", q?.question ?? "Quyết định cho " + d.question_id, d.answer, d.reason ?? q?.reason, d.id);
    }),
    ...(cp.open_questions ?? []).map(id => note("Để lại cho Thiết kế", questions.get(id)?.question ?? id,
      questions.get(id)?.suggested_answer && "Hướng gợi ý: " + questions.get(id).suggested_answer, questions.get(id)?.why_it_is_safe, id)),
    ...(cp.open_findings?.length ? [note("Góp ý chưa xử lý xong", `${cp.open_findings.length} góp ý của agent đánh giá vẫn còn mở`, "Nội dung nằm trong bản đánh giá, xem ở tab Thiết kế.", "", ids(cp.open_findings))] : []),
    ...[...minor.values()].map(f => html`<li><span class="review-tag">Góp ý nhỏ</span> <small class="mono">${f.id}</small>${markdown(f.text ?? "")}</li>`),
  ];
  const units = trace?.units ?? [], choices = trace?.design_decisions ?? [];
  const answered = decisions.filter(byOwner);
  const link = (ref, label) => ref ? html`<p>${runFile(runId, ref) ? fileLink(runId, runFile(runId, ref), label) : ref}</p>` : "";
  return [
    attention.length && ["attention", `Cần xem kỹ (${attention.length})`, html`<ul class="review-notes">${attention}</ul>`],
    criteriaPanel(trace),
    units.length && ["units", `Đơn vị thiết kế (${units.length})`, units.map(u =>
      item("unit", u.id, u.title, [["Tệp", ids(u.files)], ["Phục vụ tiêu chí", ids(u.serves)], ["Dùng đơn vị", ids(u.uses)]]))],
    choices.length && ["choices", `Lựa chọn thiết kế (${choices.length})`, choices.map(d =>
      item("choice", d.id, d.title, [["Chọn", d.decision], ["Vì sao", d.reason], ["Cách khác", d.alternatives]]))],
    answered.length && ["answers", `Chủ dự án đã quyết (${answered.length})`, answered.map(d =>
      item("answer", d.question_id, questions.get(d.question_id)?.question ?? d.question_id, [["Trả lời", d.answer]]))],
    ["document", "Toàn văn", html`${text ? markdown(text) : empty("Không đọc được bản cần duyệt tại đây, mở tệp ở dưới.")}
      ${link(cp.review_projection_ref, "Mở tệp cần duyệt")}${link(cp.artifact_path, "Mở dữ liệu truy vết")}`],
  ].filter(Boolean);
}

export function reviewStatList(stats) {
  return stats.length ? html`<dl class="review-stats">${stats.map(([n, label]) => html`<div><dt>${label}</dt><dd>${number(n)}</dd></div>`)}</dl>` : "";
}
