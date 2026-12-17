import { artifactLink, empty, html, lockBadge, table } from "./format.js";

export function section(title, headings, rows) {
  return html`<section class="sheet"><h3>${title}</h3>${rows.length ? table(title, headings, rows) : empty("Chưa có dữ liệu.")}</section>`;
}
const joined = values => values?.join(", ") || "—";

function attempts(id, title, record) {
  return section(title, ["Lần", "Số lỗi", "Artifact"], (record?.attempts || []).map(a =>
    [a.attempt, a.issues?.length, artifactLink(id, a.artifact ?? a.json_ref)]));
}

export function questions(documents) {
  const answers = new Map((documents.answers || []).map(a => [a.question_id, a]));
  return section("Câu hỏi và câu trả lời", ["ID", "Câu hỏi", "Nhóm", "Chặn", "Phương án", "Câu trả lời", "Nguồn", "Người trả lời"],
    (documents.questions || []).map(q => {
      const id = q.question_id ?? q.id;
      const a = answers.get(id);
      return [id, q.question, q.category ?? q.group, q.proposed_blocking == null ? "—" : q.proposed_blocking ? "Có" : "Không",
        (q.options || []).map(o => html`<div>${o.key}: ${o.answer}</div>`), a?.answer ?? "Chưa trả lời", a?.source, a?.answered_by];
    }));
}

function requirement(id, flow, documents) {
  const rounds = [...(flow.rounds || []), ...(flow.answered_rounds || [])];
  return html`${section("Các vòng Requirement", ["Vòng", "Loại", "Bản thảo", "Lỗi khung", "Review", "Góp ý"],
    rounds.map(r => [r.round, r.kind, artifactLink(id, r.markdown_artifact), r.frame_issues?.length, r.review?.status,
      artifactLink(id, r.review?.feedback_artifact ?? r.review?.feedback_ref)]))}
    ${attempts(id, "Lần sinh câu hỏi", flow.questions)}${questions(documents)}${attempts(id, "Chuyển JSON", flow.conversion)}`;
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

export async function phaseTab(ctx) {
  const { flow, approved, documents } = await readPhase(ctx, ctx.tab);
  const render = { requirement, design, plan }[ctx.tab];
  return html`<h2>${ctx.tab[0].toUpperCase() + ctx.tab.slice(1)} ${lockBadge(approved)}</h2>
    ${flow ? render(ctx.id, flow, documents) : empty("Run chưa tới phase này")}`;
}
