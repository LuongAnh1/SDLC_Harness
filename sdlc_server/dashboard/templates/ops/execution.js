import { artifactLink, empty, href, html, isRunFile, journalSummary, number, table, time } from "./format.js";
import { markdown } from "./markdown.js";
import { section } from "./phases.js";

const joined = values => values?.join(", ") || "—";
const active = header => Boolean(header.run_locked || header.hoc_call_active);
const epoch = row => row.ux_epoch ?? row.qa_epoch;
const when = row => time(row.at ?? row.ended_at ?? row.finished_at ?? row.merged_at ?? row.started_at ?? row.received_at);

function statusLabel(status, header) {
  if (status === "started") return active(header) ? "Đang chạy" : "Dừng giữa chừng";
  return { not_started: "Chưa chạy", stopped: "Đã dừng", done: "Xong", abandoned: "Bị thay bởi lần sau" }[status];
}

function codexTurns(rows) {
  let minutes = 0, tokens = 0;
  const items = rows.map(r => {
    const duration = (Date.parse(r.ended_at) - Date.parse(r.started_at)) / 60000;
    const count = r.usage?.total_tokens;
    if (Number.isFinite(duration)) minutes += duration;
    if (Number.isFinite(count)) tokens += count;
    return [r.agent_id, r.role, r.turn_kind, epoch(r), time(r.started_at), number(duration), number(count),
      [r.error, r.transport_failed && "Lỗi transport", r.format_only && "Chỉ sửa format"].filter(Boolean).join(" · ")];
  });
  items.push(["Tổng", rows.length + " lượt", "", "", "", number(minutes), number(tokens), ""]);
  return section("Lượt Codex", ["Agent", "Vai", "Loại lượt", "Epoch", "Bắt đầu", "Phút", "Token", "Lỗi"], items);
}

function stopDetail(r) {
  return [r.reason, r.stopped_reason, r.type === "BudgetExtended" && `${r.previous} → ${r.limit}`,
    r.type === "TurnAlert" && `${r.minutes} phút`, r.type === "AcceptanceWait" && r.status].filter(Boolean).join(" · ");
}

function gate(id, value) {
  if (!value) return "—";
  return html`${value.ok ? "Qua" : "Trượt"} · ${value.stage} ${value.log_ref ? artifactLink(id, value.log_ref, "Log") : ""}`;
}

function work(id, take) {
  return html`${section("Kết quả lượt", ["Agent", "Nhóm", "Loại lượt", "Bước / route", "Kết quả", "Gate", "Số file", "Nguyên nhân"],
    take("TurnChecked").map(r => [r.agent_id, joined(r.groups), r.turn_kind, [r.step, r.route_id].filter(Boolean).join(" / "),
      r.result, gate(id, r.gate), r.files?.length, r.causes?.map(c => html`<div>${c.file}: ${c.cause}</div>`)]))}
    ${section("Merge", ["Agent", "SHA", "Kết quả", "Gate", "Giữ / Thả", "Thời điểm"], take("MergeStarted", "MergeFinished").map(r =>
      [r.agent_id, r.sha?.slice(0, 10), r.result ?? "Bắt đầu", gate(id, r.gate),
        r.type === "MergeFinished" ? `${r.held?.length ?? 0} / ${r.released?.length ?? 0}` : "—", when(r)]))}
    ${section("Test viết trước", ["Agent", "File", "Expect", "Trạng thái", "Proves / Lý do"],
      take("TestFirstChecked", "TestFirstSkipped").flatMap(r => r.files?.length ?
        r.files.map(f => [r.agent_id, f.path, f.expect, f.status, f.proves]) :
        [[r.agent_id, "—", "—", r.type === "TestFirstSkipped" ? "Bỏ qua" : "0 file", r.reason]]))}
    ${section("Mở rộng phạm vi", ["Agent", "Nhóm", "File"], take("ScopeExtended").map(r => [r.agent_id, joined(r.groups), joined(r.files)]))}
    ${section("Tranh chấp test", ["Agent", "File", "Why", "Reason"], take("TestDispute").map(r => [r.agent_id, r.file, r.why, r.reason]))}`;
}

function pipeline(id, take) {
  return html`${section("Pipeline", ["Bước", "Lần", "Trạng thái", "Bước pipeline trượt", "Chỉ trượt browser", "Log", "Thời điểm"],
    take("PipelineFinished", "PipelineRepairStarted").map(r => r.type === "PipelineRepairStarted" ?
      ["Sửa pipeline", r.round, "Bắt đầu", "—", "—", "—", when(r)] :
      [r.step, r.attempt, r.status, joined(r.stages?.filter(s => s.status !== "passed").map(s => s.stage_id)),
        r.browser_only_failure == null ? "—" : r.browser_only_failure ? "Có" : "Không", artifactLink(id, r.log_ref), when(r)]))}
    ${section("Yêu cầu sửa", ["Route", "Unit", "Check trượt", "Bằng chứng"], take("FixRequested").flatMap(r =>
      r.requests?.length ? r.requests.map(q => [r.route_id, q.unit, q.failing_check, artifactLink(id, q.evidence)]) :
        r.findings?.length ? r.findings.map(f => [r.route_id, joined(f.units), [f.finding_id, f.test].filter(Boolean).join(" · "), f.problem]) :
        [[r.route_id, "—", "—", journalSummary(r)]]))}`;
}

function findings(rows, take, shown) {
  const review = rows.findLast(r => r.type === "FinalReview");
  if (review?.findings?.length) shown([review]);
  const byId = new Map(review?.findings?.map(f => [f.finding_id, { ...f }]));
  const results = new Map();
  for (const r of rows.filter(r => ["FindingTest", "FindingDisposition", "FindingRecheck"].includes(r.type))) {
    results.set(JSON.stringify([r.finding_id, r.type, r.phase]), r);
  }
  for (const r of shown([...results.values()].sort((a, b) => a.line - b.line))) {
    if (!byId.has(r.finding_id)) byId.set(r.finding_id, {});
    const f = byId.get(r.finding_id);
    if (r.type === "FindingTest") {
      if (["red", "green", "coverage"].includes(r.phase)) f[r.phase] = r.status;
      if (r.test) f.test = r.test;
    } else if (r.type === "FindingDisposition") {
      f.units ??= r.units;
      f.result = r.result;
    } else f.recheck = r.verdict;
  }
  return html`${section("Finding", ["F-n", "Unit", "Vấn đề", "Test", "Đỏ", "Xanh", "Phủ", "Kết luận", "Recheck"],
    [...byId].map(([id, f]) => [id, joined(f.units), f.problem, f.test || f.untestable_reason, f.red, f.green, f.coverage, f.result, f.recheck]))}
    ${section("Vòng sửa finding", ["Vòng", "Finding", "Lý do"], take("FindingRepairStarted").map(r =>
      [r.round, joined(r.finding_ids), joined(r.reasons)]))}`;
}

function evidence(id, rows) {
  function reference(path) {
    if (!isRunFile(path)) return path;
    const dir = path.split("/").slice(0, -1).join("/");
    return html`<div>${artifactLink(id, path)} · <a href="${href(id, "files", { dir })}">Thư mục</a></div>`;
  }
  return section("Chạy evidence", ["Epoch", "Bước", "Tag", "Trạng thái", "Spec trượt", "Bằng chứng"], rows.map(r =>
    [epoch(r), r.step, r.tag, r.status, joined(r.failed_specs ?? r.specs), [r.ref, r.first_ref, r.rerun_ref].filter(Boolean).map(reference)]));
}

const resources = rows => section("Tài nguyên", ["Epoch", "Bước", "Loại", "Chi tiết"],
  rows.map(r => [epoch(r), r.step, r.type, journalSummary(r)]));

function qa(id, rows, take, shown) {
  const turns = rows.filter(r => r.type === "QaTurnStarted" || r.type === "QaTurnChecked");
  const lastCheck = new Map();
  const key = r => JSON.stringify([r.qa_epoch, r.step]);
  for (const r of turns) if (r.type === "QaTurnChecked") lastCheck.set(key(r), r.line);
  const reviews = rows.filter(r => r.type === "QaReview");
  const latest = reviews.reduce((max, r) => Math.max(max, r.qa_epoch), -1);
  const verdicts = new Map();
  for (const r of reviews.filter(r => r.qa_epoch === latest)) {
    for (const v of r.verdicts || []) verdicts.set(JSON.stringify([v.sc, v.ac]), { row: r, verdict: v });
  }
  shown([...verdicts.values()].map(item => item.row));
  return html`${section("Nhóm SC", ["Epoch", "Bước", "Vai", "SC", "Trạng thái", "Lỗi"],
    shown(turns.filter(r => r.type === "QaTurnChecked" || !(lastCheck.get(key(r)) > r.line))).map(r =>
      [r.qa_epoch, r.step, r.role, joined(r.group), r.status ?? "Chưa có kết quả", r.issues?.map(i => html`<div>${i.code}: ${i.detail}</div>`)]))}
    ${evidence(id, take("QaEvidenceRun", "QaFlakyRerun"))}
    ${section("SC × AC" + (latest >= 0 ? " · epoch " + latest : ""), ["SC", "AC", "Kết luận", "Vấn đề"],
      [...verdicts.values()].map(({ verdict: v }) => [v.sc, v.ac, v.verdict, v.problem]))}
    ${section("Sửa QA", ["Epoch", "Bước", "Loại", "Vòng", "SC", "Lý do"], take("QaRepairStarted", "QaReviewRerun").map(r =>
      [r.qa_epoch, r.step, r.type, r.round, joined(r.group), r.reason ?? r.scope]))}
    ${resources(take("QaResources", "QaSlots", "QaCalibration", "QaBrowserQueue", "QaMemoryWait", "QaPaused"))}`;
}

function acceptance(id, rows, take, shown) {
  const triage = new Map(rows.filter(r => r.type === "AccTriage").map(r => [r.qa_epoch, r]));
  return html`${evidence(id, take("AccEvidenceRun"))}
    ${section("Phân loại check", ["Epoch", "Check", "Verdict", "Unit", "Problem"], shown([...triage.values()].filter(r => r.verdicts?.length)).flatMap(r =>
      (r.verdicts || []).map(v => [r.qa_epoch, v.check, v.verdict, v.unit, v.problem])))}
    ${section("Review adapter", ["Epoch", "Revision", "Layer", "Action", "Verdict", "Problem"],
      take("AccAdapterReview", "AccAdapterAcceptedWithFindings").flatMap(r => r.findings?.length ?
        r.findings.map(f => [r.qa_epoch, r.revision, f.layer, f.action, f.verdict, f.problem]) :
        [[r.qa_epoch, r.revision, "—", "—", "0 finding", "—"]]))}
    ${section("Sửa", ["Epoch", "Bước", "Loại", "Vòng", "Số verdict", "Hành động"], take("AccRepairStarted", "AccAction").map(r =>
      [r.qa_epoch, r.step, r.type, r.round, r.verdicts?.length, r.repair]))}
    ${resources(take("AccResources", "AccSlots", "AccCalibration", "AccBrowserQueue"))}`;
}

function ux(id, rows, take, shown) {
  const review = shown(rows.filter(r => r.type === "UxReview" && (r.findings?.length || r.outside_web?.length)));
  return html`${evidence(id, take("UxEvidenceRun", "UxFlakyRerun"))}
    ${section("Dossier", ["Epoch", "Bước", "Tài liệu"], take("UxDossier").map(r => [r.ux_epoch, r.step, artifactLink(id, r.ref)]))}
    ${section("Finding UX", ["Epoch", "ID", "Trang", "Bước", "Vấn đề", "Đề xuất"], review.flatMap(r =>
      (r.findings || []).map(f => [r.ux_epoch, f.id, f.page, f.step, f.problem, f.proposal])))}
    ${section("Ngoài phạm vi web", ["Epoch", "Trang", "Vấn đề"], review.flatMap(r =>
      (r.outside_web || []).map(f => [r.ux_epoch, f.page, f.problem])))}
    ${section("Vòng sửa", ["Epoch", "Bước", "Loại", "Vòng", "Phạm vi"], take("UxRoundStarted", "UxRepairStarted").map(r =>
      [r.ux_epoch, r.step, r.type, r.round, r.scope]))}
    ${section("Kết quả sửa", ["Epoch", "Bước", "Loại", "ID", "Trạng thái", "Số file", "Bằng chứng"],
      take("UxCommit", "UxFixAnswer", "UxTurnChecked").flatMap(r => r.type === "UxCommit" && r.rows?.length ?
        r.rows.map(f => [r.ux_epoch, r.step, r.type, f.id, f.status, f.files?.length, artifactLink(id, f.evidence)]) :
        [[r.ux_epoch, r.step, r.type, "—", r.status ?? joined(r.rows?.map(f => f.status)), r.files?.length, "—"]]))}`;
}

function otherRows(title, key, rows) {
  return html`<details class="sheet" data-keep="${key}"><summary>${title} (${rows.length})</summary>
    ${table(title, ["Dòng", "Loại", "Agent", "Chi tiết"], rows.map(r => [r.line, r.type, r.agent_id, journalSummary(r)]))}</details>`;
}

export async function execution(ctx, header) {
  const url = ctx.base + "/hoc/stages";
  const { stages, unassigned } = await (active(header) ? ctx.json(url) : ctx.cached(url, () => ctx.json(url)));
  const keys = Object.keys(stages);
  const current = ["S0", "S1", "S2"].includes(header.stage) ? "S0-S2" : header.stage;
  const key = ctx.params.get("stage") ?? (keys.includes(current) ? current : keys.filter(k => stages[k].spans.length).at(-1) ?? "S0-S2");
  if (!Object.hasOwn(stages, key)) throw new Error("Đường dẫn trang ops không hợp lệ.");
  const nav = html`<nav aria-label="Stage thực thi" class="stage-nav">${keys.map(k =>
    html`<a href="${href(ctx.id, "execution", { stage: k })}" aria-current="${key === k ? "page" : "false"}">${k}
    <small>${statusLabel(stages[k].status, header)}</small></a>`)}</nav>`;
  const { rows, spans, documents } = stages[key];
  const before = unassigned.length ? otherRows("Sự kiện chưa gán stage", "unassigned", unassigned) : "";
  const notice = key === "S0-S2" && header.status === "waiting_hoc_base_review" ? "Đang chờ owner duyệt checkpoint base" :
    key === "S6" && header.status === "waiting_hoc_execution_review" ? "Đang chờ owner duyệt checkpoint cuối" : "";
  const heading = html`${nav}${notice ? html`<p>${notice}</p>` : ""}`;
  const missing = !spans.length ? empty("Stage chưa chạy ở run này") : "";
  if (!spans.length && !rows.length && !documents.length) return html`${heading}${missing}${before}`;
  const remaining = new Set(rows);
  function shown(selected) {
    for (const row of selected) remaining.delete(row);
    return selected;
  }
  const take = (...types) => shown(rows.filter(r => types.includes(r.type)));
  const common = html`${section("Các lần chạy", ["Stage", "Epoch", "Bắt đầu", "Kết thúc", "Trạng thái", "Số lần dừng"],
    spans.map(s => [s.stage, s.epoch, time(s.started_at), time(s.ended_at), statusLabel(s.status, header), s.stops]))}
    ${codexTurns(take("TurnMeasured"))}
    ${section("Dừng và tiếp tục", ["Thời điểm", "Loại", "Agent", "Chi tiết"],
      take("AgentStopped", "ExecutionResumed", "BudgetExtended", "TurnAlert", "TurnStopped", "AcceptanceWait").map(r =>
        [when(r), r.type, r.agent_id, stopDetail(r)]))}
    ${section("Tài liệu", ["File"], documents.map(p => [artifactLink(ctx.id, p)]))}`;
  const specific = [];
  if (["S0-S2", "S3", "S4", "S5"].includes(key)) specific.push(work(ctx.id, take));
  if (["S4", "S5"].includes(key)) specific.push(pipeline(ctx.id, take));
  if (key === "S5") specific.push(findings(rows, take, shown));
  if (key === "SQ") specific.push(qa(ctx.id, rows, take, shown));
  if (key === "SA") specific.push(acceptance(ctx.id, rows, take, shown));
  if (key === "SU") specific.push(ux(ctx.id, rows, take, shown));
  const report = "hoc_execution/hoc_execution_report_v1.md";
  if (key === "S6" && documents.includes(report)) {
    const path = ctx.base + "/files/" + report;
    specific.push(html`<section class="sheet"><h3>Báo cáo cuối</h3>${markdown(await ctx.cached("execution:" + path,
      async () => (await ctx.response(path)).text()))}</section>`);
  }
  return html`${heading}${missing}${common}${specific}${otherRows("Sự kiện khác", "other-" + key, [...remaining])}${before}`;
}
