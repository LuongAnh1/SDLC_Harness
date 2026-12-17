import { empty, fileLink, html, isRunFile, number, table, time } from "./format.js";

const afterApproval = {
  requirement_approval: "Phase 2 Design bắt đầu ngay: Harness gọi Codex thật (Designer và reviewer).",
  design_approval: "Phase 3 Plan bắt đầu ngay: Harness gọi Codex thật (Planner).",
  implementation_plan_review: "Ghim cấu hình Phase 4, đóng băng Requirement, Design, Plan và bắt đầu S0: Harness gọi Codex thật.",
  hoc_base_review: "Base được duyệt, Harness chạy tiếp từ S3: gọi Codex thật.",
  hoc_execution_review: "Run kết thúc ở hoc_execution_approved, không gọi Codex.",
};
const shortActions = {
  continue_run: "Chạy công đoạn tiếp theo, gọi Codex thật, có thể lâu.",
  rerun_qa: "Chạy lại QA từ commit đã chọn.",
  rerun_ux: "Chạy lại UX từ commit đã chọn.",
  resume_execution: "Cho phép thực thi tiếp bằng continue_run.",
  restart_execution: "Cất Phase 4 vào audit và mở lại checkpoint Plan.",
  restart_plan: "Dựng lại Plan: gọi Codex thật (Planner).",
  rerun_qa_review: "Chấm lại vòng QA cuối: gọi Codex thật.",
  adjust_budget: "Đặt giới hạn mới cho ngân sách sửa đã chọn.",
};
const budgets = ["hoc_qa_repairs", "hoc_integration_repairs", "hoc_ux_repairs"];
const runStates = new Map();
const active = op => ["queued", "running"].includes(op.operation_status);

export function approvalMatches(value) {
  return ["duyệt", "approve"].includes(value.trim().normalize("NFC").toLowerCase());
}

export function answerSummary(questions, draft) {
  const answers = Object.create(null), missing = [];
  let recommended = 0;
  for (const q of questions) {
    const choice = draft.get("choice-" + q.id) ?? q.recommended_option;
    const text = choice === "" ? (draft.get("text-" + q.id) ?? "").trim() :
      choice !== q.recommended_option ? choice : "";
    if (text) answers[q.id] = text;
    else if (q.recommended_option || q.suggested_answer?.trim()) recommended++;
    else missing.push(q.id);
  }
  return { answers, missing, recommended, written: Object.keys(answers).length };
}

function questionRow(q, draft) {
  const name = "choice-" + q.id;
  const selected = draft.get(name) ?? (q.recommended_option || undefined);
  const options = (q.options ?? []).map(o => html`<p><label class="tools"><span class="config-switch"><input type="radio" id="${name}-${o.key}" name="${name}"
    value="${o.key}" ${selected === o.key ? "checked" : ""}></span> <span>${o.key}: ${o.answer} ${o.key === q.recommended_option ? "(đề xuất)" : ""}</span></label></p>`);
  return html`<fieldset><legend>${q.id} · ${q.question}</legend>
    <p>${q.category} ${q.proposed_blocking ? html`<strong>Chặn</strong>` : ""}</p>${options}
    ${!q.recommended_option && q.suggested_answer ? html`<p>Gợi ý: ${q.suggested_answer}</p>` : ""}
    <label class="tools"><span class="config-switch"><input type="radio" name="${name}" id="other-${q.id}" value="" ${selected === "" ? "checked" : ""}></span> Câu trả lời khác</label>
    <textarea id="text-${q.id}" name="text-${q.id}" aria-label="Câu trả lời khác cho ${q.id}" rows="2">${draft.get("text-" + q.id) ?? ""}</textarea>
  </fieldset>`;
}

function checkpointFile(runId, ref) {
  if (!ref) return "";
  const path = ref.replaceAll("\\", "/");
  const marker = "/runs/" + runId + "/";
  const relative = ("/" + path).split(marker).at(-1);
  const file = isRunFile(path) ? path : relative;
  return isRunFile(file) ? html`<p>${fileLink(runId, file)}</p>` : html`<p>${ref}</p>`;
}

function processLabel(pending, action) {
  return pending.process_actions?.includes(action) ? html`<p>Chạy nền (tiến trình riêng)</p>` : "";
}

function approvalForm(pending, draft, disabled, error) {
  const cp = pending.pending_checkpoint;
  const name = "confirm-" + cp.checkpoint_id;
  const value = draft.get(name) ?? "";
  return html`<form class="sheet" data-action="approve_checkpoint"><h2>Duyệt checkpoint</h2>${processLabel(pending, "approve_checkpoint")}
    <p><code>${cp.checkpoint_id}</code> · ${cp.type}</p>
    ${checkpointFile(pending.run_id, cp.artifact_path)}${checkpointFile(pending.run_id, cp.review_projection_ref)}
    ${cp.counts ? table("Số lượng", ["Mục", "Số lượng"], Object.entries(cp.counts).map(([k, n]) => [k, number(n)])) : ""}
    ${cp.review_limit_reached ? html`<p class="config-banner warn">Đã đạt giới hạn vòng review.</p>` : ""}
    <h3>Sau khi duyệt</h3><p>${afterApproval[cp.type] ?? "Harness chạy bước tiếp theo của run."}</p>
    <label>Gõ "duyệt" hoặc "approve" để duyệt<input id="${name}" name="${name}" autocomplete="off" value="${value}"></label>
    <button type="submit" class="primary" ${disabled || !approvalMatches(value) ? "disabled" : ""}>Duyệt</button> <output>${error}</output></form>`;
}

export function shortArguments(action, draft, reruns = {}) {
  if (action === "continue_run") return {};
  const reason = (draft.get("reason-" + action) ?? "").trim();
  if (!reason) return null;
  if (action === "rerun_qa" || action === "rerun_ux") {
    const picker = reruns[action], sha = draft.get("commit-" + action);
    if (!picker?.available) return null;
    if (!sha) return { reason };
    return picker.commits.some(c => c.valid && c.sha === sha) ? { reason, from_commit: sha } : null;
  }
  if (action !== "adjust_budget") return { reason };
  const budget_id = draft.get("budget_id") ?? budgets[0];
  const raw = (draft.get("limit") ?? "").trim(), limit = Number(raw);
  return raw && Number.isSafeInteger(limit) && limit >= 0 && budgets.includes(budget_id) ? { reason, budget_id, limit } : null;
}

function shortForm(action, draft, disabled, error, pending, reruns) {
  const reason = "reason-" + action;
  return html`<form class="sheet" data-action="${action}"><h2>${action}</h2><p>${shortActions[action]}</p>${processLabel(pending, action)}
    ${reruns[action] ? html`<label>Commit bắt đầu<select name="commit-${action}" id="commit-${action}">
      <option value="">Giữ H như hiện tại</option>${reruns[action].commits.map(c => html`<option value="${c.sha}"
        ${c.valid ? "" : "disabled"} ${draft.get("commit-" + action) === c.sha ? "selected" : ""}>${c.short} · ${c.subject} · ${time(c.committed_at)}${c.valid ? "" : " · " + c.reason}</option>`)}</select></label>${reruns[action].error ? html`<p role="alert">${reruns[action].error}</p>` : ""}` : ""}
    ${action === "adjust_budget" ? html`<label>Ngân sách<select name="budget_id" id="budget_id">${budgets.map(b =>
      html`<option value="${b}" ${b === (draft.get("budget_id") ?? budgets[0]) ? "selected" : ""}>${b}</option>`)}</select></label>
      <label>Giới hạn mới<input type="number" id="limit" name="limit" min="0" step="1" required value="${draft.get("limit") ?? ""}"></label>` : ""}
    ${action !== "continue_run" ? html`<label>Lý do<textarea id="${reason}" name="${reason}" rows="2" required>${draft.get(reason) ?? ""}</textarea></label>` : ""}
    <button type="submit" ${disabled || !shortArguments(action, draft, reruns) ? "disabled" : ""}>Gửi ${action}</button> <output>${error}</output></form>`;
}

const missingText = ids => ids.length ? "Cần trả lời: " + ids.join(", ") : "";

export function actionContent(pending, operations, draft, busy = "", notice = "", error = null, reruns = {}) {
  if (!pending.writable) return empty("Run thuộc runtime root khác server này nên chỉ đọc. Muốn thao tác, anh source env.sh của root đó rồi bật server với --runtime-root <root>.");
  const errorFor = action => error?.action === action ? error.message : "";
  const allowed = pending.allowed_next_actions;
  const cp = pending.pending_checkpoint;
  const questions = cp?.questions;
  const ask = pending.status === "waiting_requirement_clarification" && allowed.includes("answer_markdown_questions") && Array.isArray(questions);
  const missing = ask ? answerSummary(questions, draft).missing : [];
  return html`<section id="owner-actions"><h2>Hành động</h2>
    <p role="status" id="action-notice">${notice}</p>
    <p id="action-busy">${busy ? "Đang chạy " + busy + "." : ""}</p>
    ${ask ? html`<form class="sheet" data-action="answer_markdown_questions"><h2>Trả lời câu hỏi Phase 1</h2>${processLabel(pending, "answer_markdown_questions")}
      ${questions.map(q => questionRow(q, draft))}<p role="status" id="missing-answers">${missingText(missing)}</p>
      <button type="submit" class="primary" ${busy || missing.length ? "disabled" : ""}>Gửi câu trả lời</button> <output>${errorFor("answer_markdown_questions")}</output></form>` : ""}
    ${cp?.checkpoint_id && allowed.includes("approve_checkpoint") ? approvalForm(pending, draft, busy, errorFor("approve_checkpoint")) : ""}
    ${Object.keys(shortActions).filter(a => allowed.includes(a)).map(a => shortForm(a, draft, busy, errorFor(a), pending, reruns))}
    <section class="sheet"><h2>Thao tác gần đây</h2>${operations.length ? table("Thao tác gần đây",
      ["Lệnh", "Trạng thái", "Tiến trình", "Lúc tạo", "Lúc xong", "Mã lỗi"], operations.map(o =>
        [o.command, o.operation_status === "interrupted" && o.error_code === "operation_killed" ? "đã dừng ngay" : o.operation_status,
          o.process ? html`${o.process.pid} · ${fileLink(pending.run_id, o.process.log, "Xem log")}` : "server", time(o.created_at), time(o.finished_at), o.error_code ?? "—"])) : empty("Chưa có thao tác.")}</section></section>`;
}

// The operation belongs to the server even when the owner leaves this tab.
async function watch(state, receipt, request, refreshRun) {
  if (state.operation) return;
  state.operation = receipt.operation_id;
  for (;;) {
    await new Promise(resolve => setTimeout(resolve, 2000));
    let op;
    try {
      op = await request("GET", "/operations/" + encodeURIComponent(state.operation));
    } catch (err) {
      state.notice = err.message;
      refreshRun();
      if (err.status >= 400 && err.status < 500) break;
      continue;
    }
    if (active(op)) continue;
    if (op.operation_status === "succeeded") {
      state.notice = "Đã xong " + op.command + " · " + (op.result?.status ?? op.operation_status);
      state.draft.clear();
    } else {
      state.notice = (op.error?.error_code ?? op.operation_status) + ": " + (op.error?.message ?? "Thao tác đã dừng.");
    }
    break;
  }
  state.operation = null;
  refreshRun();
}

export async function actionsTab(ctx, header, request, refresh) {
  if (!header.writable) {
    ctx.show("content", actionContent(header));
    return;
  }
  const [pending, history] = await Promise.all([ctx.json(ctx.base + "/hoc/pending"), ctx.json(ctx.base + "/operations?limit=10")]);
  const reruns = Object.fromEntries(await Promise.all(["qa", "ux"]
    .filter(kind => pending.allowed_next_actions.includes("rerun_" + kind))
    .map(async kind => {
      try {
        return ["rerun_" + kind, await ctx.json(ctx.base + "/hoc/rerun-commits?kind=" + kind)];
      } catch (err) {
        ctx.check();
        return ["rerun_" + kind, { available: false, commits: [], error: err.message }];
      }
    })));
  ctx.check();
  if (!runStates.has(ctx.id)) runStates.set(ctx.id, { draft: new Map(), notice: "" });
  const state = runStates.get(ctx.id), draft = state.draft;
  const cp = pending.pending_checkpoint;
  const checkpoint = cp?.checkpoint_id ?? null;
  if (state.checkpoint !== checkpoint) {
    draft.delete("confirm-" + state.checkpoint);
    state.checkpoint = checkpoint;
  }
  const refreshRun = () => {
    if (location.hash.split(/[/?]/)[2] === ctx.id) refresh();
  };
  const current = history.operations.find(active);
  if (current && !state.sending) void watch(state, current, request, refreshRun);
  const busy = state.sending || current?.command || state.operation || (header.run_locked ? "thao tác đang giữ khóa run" : "");
  ctx.show("content", actionContent(pending, history.operations, draft, busy, state.notice, state.formError, reruns));
  if (!pending.writable) return;
  const root = document.getElementById("owner-actions");
  function argsFor(action) {
    if (action === "answer_markdown_questions") {
      const { answers, missing } = answerSummary(cp.questions, draft);
      root.querySelector("#missing-answers").textContent = missingText(missing);
      return missing.length ? null : { answers };
    }
    if (action === "approve_checkpoint") {
      return approvalMatches(draft.get("confirm-" + checkpoint) ?? "") ? { checkpoint_id: checkpoint } : null;
    }
    return shortArguments(action, draft, reruns);
  }
  root.oninput = root.onchange = ({ target }) => {
    const form = target.form;
    if (!form || !target.name) return;
    draft.set(target.name, target.value);
    if (target.name.startsWith("text-")) {
      const id = target.name.slice(5);
      draft.set("choice-" + id, "");
      document.getElementById("other-" + id).checked = true;
    }
    form.querySelector("button").disabled = Boolean(busy || state.sending || state.operation || !argsFor(form.dataset.action));
  };
  root.onsubmit = async event => {
    event.preventDefault();
    const form = event.target, action = form.dataset.action;
    if (busy || state.sending || state.operation || !pending.allowed_next_actions.includes(action) || !form.reportValidity()) return;
    const args = argsFor(action);
    if (!args) return;
    if (action === "answer_markdown_questions") {
      const { written, recommended } = answerSummary(cp.questions, draft);
      if (!window.confirm(`Gửi ${number(cp.questions.length)} câu: anh viết ${number(written)}, lấy đề xuất ${number(recommended)}. Sau khi gửi, Refiner viết lại bản Requirement (gọi Codex thật).`)) return;
    } else if (action !== "approve_checkpoint" && !window.confirm(action + " · " + ctx.id + "\n" + shortActions[action])) return;

    const body = { action, requested_by: "owner", sync_mode: "mock", arguments: args };
    const signature = JSON.stringify(body);
    if (state.retry?.signature !== signature) state.retry = { signature, key: crypto.randomUUID() };
    state.sending = action;
    state.notice = "";
    state.formError = null;
    form.querySelector("output").textContent = "";
    root.querySelectorAll("button").forEach(button => { button.disabled = true; });
    root.querySelector("#action-busy").textContent = "Đang gửi " + action + "…";
    try {
      const receipt = await request("POST", ctx.base + "/actions", body, { "Idempotency-Key": state.retry.key });
      state.retry = null;
      void watch(state, receipt, request, refreshRun);
    } catch (err) {
      if (err.status >= 400 && err.status < 500) state.retry = null;
      state.formError = { action, message: err.message };
      form.querySelector("output").textContent = err.message;
    } finally {
      state.sending = "";
      refreshRun();
    }
  };
}
