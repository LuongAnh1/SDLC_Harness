import { active, artifactLink, empty, href, html, lockBadge, panelBodies, panelTabs, table } from "./format.js";
import { phaseNames } from "./labels.js";
import { markdown } from "./markdown.js";
import { criteriaPanel, item, readRunFile, reviewStatList, reviewStats, runFile } from "./review.js";

export function section(title, headings, rows) {
  return html`<section class="sheet"><h3>${title}</h3>${rows.length ? table(title, headings, rows) : empty("Chưa có dữ liệu.")}</section>`;
}
const joined = values => values?.join(", ") || "—";

function attempts(id, title, record) {
  return section(title, ["Lần", "Số lỗi", "Tệp"], (record?.attempts || []).map(a =>
    [a.attempt, a.issues?.length, artifactLink(id, runFile(id, a.artifact) ?? a.json_ref, (a.artifact ?? a.json_ref)?.split("/").at(-1))]));
}

const sources = { recommended_option: "Theo phương án đề xuất", suggested_answer: "Theo câu gợi ý", owner: "Chủ dự án chọn khác hoặc tự viết" };

function questionState(q, answer) {
  if (answer) return answer.answered_by === "owner" ? "Chủ dự án trả lời" : "Agent tự quyết";
  return q.proposed_disposition === "deferred_to_design" ? "Để lại cho Thiết kế" : "Chưa trả lời";
}

// The trace adds the questions agents settled after the owner answered; before it exists the first list is all there is.
export function questions(documents, trace) {
  const answers = new Map([...(documents.answers ?? []), ...(trace?.decisions ?? [])].map(a => [a.question_id, a]));
  return (trace?.questions ?? documents.questions ?? []).map(q => {
    const id = q.id ?? q.question_id, a = answers.get(id);
    return item("question", id, q.question ?? id, [["Trả lời", a?.answer], ["Bối cảnh", q.context],
      ["Phương án", q.options?.length && html`<ul>${q.options.map(o => html`<li>${o.answer}${o.key === q.recommended_option ? html` <em>đề xuất</em>` : ""}</li>`)}</ul>`],
      ["Gợi ý", !a && q.suggested_answer], ["Cách trả lời", a && (sources[a.source] ?? "")], ["Vì sao", q.reason], ["Liên quan", q.affects?.join(", ")]], questionState(q, a));
  });
}

const kinds = { draft: "Viết bản đầu tiên", revise: "Sửa theo góp ý", frame_fix: "Sửa lỗi cấu trúc", answers: "Đưa câu trả lời của chủ dự án vào" };
const verdicts = { ok: ["ok", "Đạt"], needs_fix: ["warn", "Cần sửa"] };

function process(id, rounds, feedback, answered, running) {
  return html`<ol class="rounds">${rounds.map((r, i) => {
    const issues = r.frame_issues?.length;
    const [tone, verdict] = issues ? ["warn", `${issues} lỗi cấu trúc`] : verdicts[r.review?.status] ?? ["idle", running && i === rounds.length - 1 ? "Chờ đánh giá" : "Không đánh giá lại"];
    const text = feedback[i], points = text?.match(/^\d+\. /gm)?.length;
    const file = runFile(id, r.markdown_artifact), before = runFile(id, rounds[i - 1]?.markdown_artifact);
    return html`${r.kind === "answers" ? html`<li class="round-owner"><strong>Chủ dự án trả lời${answered ? ` ${answered} câu hỏi` : ""}</strong></li>` : ""}
      <li class="round-${tone}"><p><small>Bản ${i + 1}</small> <span class="round-verdict">${verdict}${points && !issues ? ` · ${points} góp ý` : ""}</span></p>
      <h3>${kinds[r.kind] ?? r.kind}</h3>
      <p>${file ? artifactLink(id, file, "Đọc bản này") : r.markdown_artifact}${file && before ? html` · <a href="${href(id, "artifact", { path: file, compare: before })}">Xem chỗ đã đổi</a>` : ""}</p>
      ${text ? html`<details data-keep="feedback-${i}"><summary>Góp ý của agent đánh giá</summary>${markdown(text)}</details>` : ""}</li>`;
  })}</ol>`;
}

async function requirement(ctx, flow, documents, header) {
  const id = ctx.id, rounds = [...(flow.rounds || []), ...(flow.answered_rounds || [])];
  const latest = runFile(id, rounds.findLast(r => r.markdown_artifact)?.markdown_artifact);
  const traceFile = header.phases?.requirement.artifacts.findLast(a => /^requirement_trace_v1_r\d+\.json$/.test(a.name))?.path;
  const [trace, text, ...feedback] = await Promise.all([traceFile ? readRunFile(ctx, traceFile, "json") : null,
    latest ? readRunFile(ctx, latest) : null, ...rounds.map(r => r.review?.feedback_artifact ? readRunFile(ctx, r.review.feedback_artifact) : null)]);
  const list = questions(documents, trace);
  const panels = [["process", `Quá trình (${rounds.length} bản)`, process(id, rounds, feedback, documents.answers?.length, active(header))], criteriaPanel(trace),
    list.length && ["questions", `Câu hỏi (${list.length})`, list],
    ["document", "Toàn văn", html`${text ? markdown(text) : empty("Chưa đọc được bản yêu cầu.")}${latest ? html`<p>${artifactLink(id, latest, "Mở tệp gốc")}</p>` : ""}`],
    ["technical", "Kỹ thuật", html`${attempts(id, "Lần soạn câu hỏi", flow.questions)}${attempts(id, "Lần chuyển thành dữ liệu truy vết", flow.conversion)}
      ${traceFile ? html`<p>${artifactLink(id, traceFile, "Mở dữ liệu truy vết")}</p>` : ""}`]].filter(Boolean);
  const open = trace?.questions.filter(q => q.status === "open").map(q => q.id);
  return html`${trace ? html`<section class="sheet phase-stats">${reviewStatList(reviewStats({ open_questions: open }, trace))}</section>` : ""}
    <section class="sheet review">${panelTabs(panels, "phase-tab")}${panelBodies(panels)}</section>`;
}

function design(id, flow) {
  const link = path => artifactLink(id, path);
  const review = flow.review || {};
  const groups = (review.groups || []).map((sc, i) => ["group-" + (i + 1), joined(sc)]);
  const reviewers = [...groups, ["global", "—"], ["final", "—"]];
  const rereview = flow.rereview || {};
  return html`${section("Bản thảo Design", ["Bản", "Artifact", "Lỗi khung"], (flow.drafts || []).map((d, i) =>
    [i + 1, link(d.artifact), d.frame_issues?.length]))}
    ${section("Review vòng 1", ["Nhóm", "SC", "Trạng thái", "Artifact"], reviewers.map(([key, sc]) => {
      const turn = review.turns?.[key];
      return [key, sc, turn?.done ? "Đã xong" : "Chưa xong", link(turn?.artifact ?? turn?.attempts?.at(-1)?.artifact ?? review[key]?.artifact)];
    }))}
    <section class="sheet"><h3>Finding sau review</h3><p>${joined(review.final?.findings)}</p></section>
    ${section("Các lần sửa", ["Lần", "Số finding", "Bản trước", "Bản sau", "Phản hồi", "Diff"], (flow.revisions || []).map(r =>
      [r.revision, r.findings?.length, link(r.before_artifact), link(r.attempts?.at(-1)?.artifact),
       link(r.response_artifact ?? r.response_ref), link(r.diff_artifact)]))}
    ${section("Review lại", ["Finding", "Kết quả"], Object.entries(rereview.final?.fix_checks || {}))}
    <p>Finding còn lại · ${joined(rereview.remaining)}</p>${attempts(id, "Chuyển JSON", flow.conversion)}`;
}

function plan(id, flow, { graph }) {
  const tasks = graph ? [["Base", graph.base], ...graph.groups.map(g => [g.group_id, g]), ["Tích hợp", graph.integration]] : [];
  return html`${graph ? html`<p class="facts">k = ${graph.k} · ${graph.units} unit · ${graph.edges} cạnh · ${graph.conflicts} xung đột</p>
    ${section("Phân công", ["Nhóm", "Unit", "Số file", "Test", "Test mới", "Trọng số"], tasks.map(([name, task]) =>
      [name, joined(task.units), task.files?.length, task.tests?.length, task.new_tests?.length, task.weight]))}
    ${section("Agent", ["Agent", "Nhóm", "Tải"], graph.agents.map(a => [a.agent_id, joined(a.groups), a.load]))}` : empty("Chưa có đồ thị Plan.")}
    ${section("Lượt Planner", ["Lượt", "Artifact"], (flow.planner || []).map((p, i) => [i + 1, artifactLink(id, p.artifact)]))}
    ${section("File cuối", ["Loại", "Artifact"], Object.entries(flow.final || {}).map(([k, p]) => [k, artifactLink(id, p)]))}`;
}

export function readPhase(ctx, phase) {
  const url = ctx.base + "/hoc/phases/" + phase;
  return ctx.cached(url, () => ctx.json(url));
}

export async function phaseTab(ctx, header) {
  // A running phase rewrites its flow record without touching state, so the header-keyed cache would go stale.
  const { flow, status, approved, documents } = await (active(header) ? ctx.json(ctx.base + "/hoc/phases/" + ctx.tab) : readPhase(ctx, ctx.tab));
  return html`<h2>${phaseNames[ctx.tab]} ${lockBadge(approved)}</h2>
    ${flow ? ctx.tab === "requirement" ? await requirement(ctx, flow, documents, header) : { design, plan }[ctx.tab](ctx.id, flow, documents) : empty(status === "current" ? "Chưa có bản nháp. Agent đang làm lượt đầu, xong thì kết quả hiện ở đây. Theo dõi ở Tổng quan." : "Lần chạy chưa tới giai đoạn này.")}`;
}
