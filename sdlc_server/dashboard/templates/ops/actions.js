import { empty, fileLink, href, html, number, panelBodies, panelTabs, pickPanel, table, time } from "./format.js";
import { budgetLabel, checkpointLabel, commandLabel, operationLabel, statusLabel } from "./labels.js";
import { loadReview, reviewPanels, reviewStatList, reviewStats } from "./review.js";

const afterApproval = {
  requirement_approval: "Harness chuyển sang giai đoạn 2, Thiết kế, và gọi agent ngay.",
  design_approval: "Harness chuyển sang giai đoạn 3, Lập kế hoạch, và gọi agent ngay.",
  implementation_plan_review: "Harness khóa bản yêu cầu, thiết kế, kế hoạch và cấu hình, rồi bắt đầu viết mã ngay.",
  hoc_base_review: "Các agent bắt đầu viết mã song song trên phần nền này.",
  hoc_execution_review: "Lần chạy hoàn thành, không gọi thêm agent.",
};
const shortActions = {
  continue_run: "Chạy công đoạn tiếp theo. Gọi agent thật, có thể lâu.",
  rerun_qa: "Chạy lại kiểm thử từ commit đã chọn.",
  rerun_ux: "Chạy lại phần giao diện từ commit đã chọn.",
  resume_execution: "Cho phép thực thi tiếp, sau đó bấm Chạy tiếp.",
  restart_execution: "Cất kết quả giai đoạn 4 và quay lại bước duyệt kế hoạch.",
  restart_plan: "Dựng lại kế hoạch. Gọi agent thật.",
  rerun_qa_review: "Chấm lại vòng kiểm thử cuối. Gọi agent thật.",
  adjust_budget: "Đặt giới hạn mới cho số lần sửa đã chọn.",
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

function questionRow(q, draft, index) {
  const name = "choice-" + q.id;
  const selected = draft.get(name) ?? (q.recommended_option || undefined);
  const options = (q.options ?? []).map(o => html`<label class="option"><input type="radio" id="${name}-${o.key}" name="${name}"
    value="${o.key}" ${selected === o.key ? "checked" : ""}><span>${o.answer}${o.key === q.recommended_option ? html` <em>đề xuất</em>` : ""}</span></label>`);
  return html`<fieldset class="question ${options.length ? "" : "question-open"}"><legend><span class="question-number">Câu ${index + 1}</span> ${q.question}</legend>
    ${q.context ? html`<p class="question-context">${q.context}</p>` : ""}${options}
    ${!q.recommended_option && q.suggested_answer ? html`<p class="question-hint">Gợi ý: ${q.suggested_answer} <em>Để trống thì dùng gợi ý này.</em></p>` : ""}
    <label class="option option-other"><input type="radio" name="${name}" id="other-${q.id}" value="" ${selected === "" ? "checked" : ""}><span>Câu trả lời khác</span></label>
    <textarea id="text-${q.id}" name="text-${q.id}" aria-label="Câu trả lời khác cho câu ${index + 1}" rows="2">${draft.get("text-" + q.id) ?? ""}</textarea>
    <small class="mono">${q.id}</small></fieldset>`;
}

function processLabel(pending, action) {
  return pending.process_actions?.includes(action) ? html`<p class="muted">Chạy nền, tắt server không ảnh hưởng.</p>` : "";
}

function hero(kicker, title, text, extra = "", tone = "wait") {
  return html`<section class="now now-${tone}"><div><p class="now-kicker">${kicker}</p><h2>${title}</h2><p>${text}</p></div>${extra}</section>`;
}

function approvalForm(pending, draft, disabled, error, review) {
  const cp = pending.pending_checkpoint;
  const name = "confirm-" + cp.checkpoint_id;
  const value = draft.get(name) ?? "";
  const panels = reviewPanels(pending.run_id, cp, review ?? {});
  return html`${hero("Cần quyết định", capital(checkpointLabel(cp.type)), "Agent đã làm xong và đang dừng. Harness chỉ đi tiếp khi chủ dự án duyệt.", reviewStatList(reviewStats(cp, review?.trace)))}
    ${cp.review_limit_reached ? html`<p class="config-banner warn">Đã đạt giới hạn vòng đánh giá, bản này có thể còn góp ý chưa sửa.</p>` : ""}
    <section class="sheet review">${panelTabs(panels, "review-tab")}${panelBodies(panels)}
    <form class="submit-bar" data-action="approve_checkpoint"><p><strong>Sau khi duyệt:</strong> ${afterApproval[cp.type] ?? "Harness chạy bước tiếp theo."}</p>
      <output>${error}</output><label for="${name}">Gõ "duyệt" để xác nhận</label><input id="${name}" name="${name}" autocomplete="off" value="${value}">
      <button type="submit" class="primary" ${disabled || !approvalMatches(value) ? "disabled" : ""}>Duyệt</button></form></section>`;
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
  return html`<form class="sheet" data-action="${action}"><h2>${commandLabel(action)}</h2><p>${shortActions[action]}</p>${processLabel(pending, action)}
    ${reruns[action] ? html`<label>Commit bắt đầu<select name="commit-${action}" id="commit-${action}">
      <option value="">Giữ mã như hiện tại</option>${reruns[action].commits.map(c => html`<option value="${c.sha}"
        ${c.valid ? "" : "disabled"} ${draft.get("commit-" + action) === c.sha ? "selected" : ""}>${c.short} · ${c.subject} · ${time(c.committed_at)}${c.valid ? "" : " · " + c.reason}</option>`)}</select></label>${reruns[action].error ? html`<p role="alert">${reruns[action].error}</p>` : ""}` : ""}
    ${action === "adjust_budget" ? html`<label>Loại sửa<select name="budget_id" id="budget_id">${budgets.map(b =>
      html`<option value="${b}" ${b === (draft.get("budget_id") ?? budgets[0]) ? "selected" : ""}>${budgetLabel(b)}</option>`)}</select></label>
      <label>Giới hạn mới<input type="number" id="limit" name="limit" min="0" step="1" required value="${draft.get("limit") ?? ""}"></label>` : ""}
    ${action !== "continue_run" ? html`<label>Lý do<textarea id="${reason}" name="${reason}" rows="2" required>${draft.get(reason) ?? ""}</textarea></label>` : ""}
    <button type="submit" ${disabled || !shortArguments(action, draft, reruns) ? "disabled" : ""}>${commandLabel(action)}</button> <output>${error}</output></form>`;
}

const capital = text => text[0].toUpperCase() + text.slice(1);
function answerProgress(questions, draft) {
  const { missing, recommended, written } = answerSummary(questions, draft);
  return [`${questions.length} câu`, `${recommended} theo đề xuất`, `${written} chọn hoặc viết khác`,
    missing.length ? "Cần trả lời: " + missing.map(id => "câu " + (questions.findIndex(q => q.id === id) + 1)).join(", ") : ""].filter(Boolean).join(" · ");
}

export function actionContent(pending, operations, draft, busy = "", notice = "", error = null, reruns = {}, review = null) {
  if (!pending.writable) return empty("Lần chạy này nằm ở nơi lưu dữ liệu khác nên chỉ xem được. Muốn thao tác thì bật server với --runtime-root trỏ vào nơi đó.");
  const errorFor = action => error?.action === action ? error.message : "";
  const allowed = pending.allowed_next_actions;
  const cp = pending.pending_checkpoint;
  const questions = cp?.questions;
  const ask = pending.status === "waiting_requirement_clarification" && allowed.includes("answer_markdown_questions") && Array.isArray(questions);
  const missing = ask ? answerSummary(questions, draft).missing : [];
  const approve = cp?.checkpoint_id && allowed.includes("approve_checkpoint");
  const short = Object.keys(shortActions).filter(a => allowed.includes(a));
  const idle = !ask && !approve && !short.length;
  const closed = pending.status === "cancelled";
  return html`<section id="owner-actions">
    <p role="status" id="action-notice">${notice}</p>
    <p id="action-busy">${busy && !idle ? "Đang chạy: " + commandLabel(busy) + "." : ""}</p>
    ${idle ? hero(busy ? "Đang chạy" : closed ? "Đã đóng" : "Đang nghỉ", closed ? "Lần chạy đã đóng" : "Hiện không có việc nào cần chủ dự án",
      closed ? "Muốn trả lời hoặc duyệt tiếp thì bấm “Mở lại lần chạy” ở đầu trang." : busy ? "Harness sẽ dừng lại khi cần trả lời hoặc duyệt." : "Lần chạy không chờ quyết định nào.",
      html`<a class="button-link" href="${href(pending.run_id)}">Xem Tổng quan</a>`, busy ? "live" : "idle") : ""}
    ${ask ? html`${hero("Cần quyết định", `Trả lời ${questions.length} câu hỏi về yêu cầu`, "Agent hỏi những điểm use case chưa nói rõ. Harness chỉ hỏi một lượt, câu nào để nguyên thì lấy phương án đề xuất.")}
      <form class="sheet" data-action="answer_markdown_questions">
      ${questions.map((q, i) => questionRow(q, draft, i))}<div class="submit-bar"><p role="status" id="missing-answers">${answerProgress(questions, draft)}</p>
      <output>${errorFor("answer_markdown_questions")}</output><button type="submit" class="primary" ${busy || missing.length ? "disabled" : ""}>Gửi câu trả lời</button></div></form>` : ""}
    ${approve ? approvalForm(pending, draft, busy, errorFor("approve_checkpoint"), review) : ""}
    ${short.map(a => shortForm(a, draft, busy, errorFor(a), pending, reruns))}
    <details class="sheet" data-keep="operations"><summary>Thao tác gần đây</summary>${operations.length ? table("Thao tác gần đây",
      ["Lệnh", "Trạng thái", "Tiến trình", "Lúc tạo", "Lúc xong", "Mã lỗi"], operations.map(o =>
        [commandLabel(o.command), o.operation_status === "interrupted" && o.error_code === "operation_killed" ? "Đã dừng ngay" : operationLabel(o.operation_status),
          o.process ? html`${o.process.pid} · ${fileLink(pending.run_id, o.process.log, "Xem log")}` : "server", time(o.created_at), time(o.finished_at), o.error_code ?? "—"])) : empty("Chưa có thao tác.")}</details></section>`;
}

// The operation belongs to the server even when the owner leaves this tab.
export async function watch(state, receipt, request, refreshRun) {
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
      state.notice = "Đã xong: " + commandLabel(op.command) + ". " + statusLabel(op.result?.status ?? op.operation_status);
      state.draft.clear();
    } else {
      state.error = op.error?.error_code ?? op.operation_status;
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
  const cp = pending.pending_checkpoint;
  const review = pending.writable && cp?.checkpoint_id ? await loadReview(ctx, cp) : null;
  ctx.check();
  if (!runStates.has(ctx.id)) runStates.set(ctx.id, { draft: new Map(), notice: "" });
  const state = runStates.get(ctx.id), draft = state.draft;
  const checkpoint = cp?.checkpoint_id ?? null;
  if (state.checkpoint !== checkpoint) {
    draft.delete("confirm-" + state.checkpoint);
    state.panel = null;
    state.checkpoint = checkpoint;
  }
  const refreshRun = () => {
    if (location.hash.split(/[/?]/)[2] === ctx.id) refresh();
  };
  const current = history.operations.find(active);
  if (current && !state.sending) void watch(state, current, request, refreshRun);
  const busy = state.sending || current?.command || state.operation || (header.run_locked ? "một bước của Harness" : "");
  ctx.show("content", actionContent(pending, history.operations, draft, busy, state.notice, state.formError, reruns, review));
  if (!pending.writable) return;
  const root = document.getElementById("owner-actions");
  const showPanel = key => pickPanel(root, key ?? root.querySelector("[data-panel]")?.dataset.panel);
  showPanel(state.panel);
  root.onclick = ({ target }) => {
    const key = target.closest("[data-panel]")?.dataset.panel;
    if (!key) return;
    showPanel(state.panel = key);
    const box = root.querySelector(".review");
    if (box.getBoundingClientRect().top < 0) box.scrollIntoView();
  };
  function argsFor(action) {
    if (action === "answer_markdown_questions") {
      const { answers, missing } = answerSummary(cp.questions, draft);
      root.querySelector("#missing-answers").textContent = answerProgress(cp.questions, draft);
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
      if (!window.confirm(`Gửi ${number(cp.questions.length)} câu: ${number(written)} chọn hoặc viết khác, ${number(recommended)} theo đề xuất. Sau khi gửi, agent cập nhật bản yêu cầu và không hỏi lại.`)) return;
    } else if (action !== "approve_checkpoint" && !window.confirm(commandLabel(action) + "\n" + shortActions[action])) return;

    const body = { action, requested_by: "owner", sync_mode: "mock", arguments: args };
    const signature = JSON.stringify(body);
    if (state.retry?.signature !== signature) state.retry = { signature, key: crypto.randomUUID() };
    state.sending = action;
    state.notice = "";
    state.formError = null;
    form.querySelector("output").textContent = "";
    root.querySelectorAll("button").forEach(button => { button.disabled = true; });
    root.querySelector("#action-busy").textContent = "Đang gửi: " + commandLabel(action) + "…";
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
