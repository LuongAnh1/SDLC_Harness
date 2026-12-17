import { checkpoint, empty, fileLink, href, html, pretty, sourceLabel, table, time } from "./format.js";

export const tabs = { overview: "Tổng quan", actions: "Hành động", requirement: "Requirement", design: "Design", plan: "Plan", execution: "Thực thi", artifact: "Artifact",
  cost: "Chi phí", eval: "Eval", journal: "Nhật ký", turns: "Lượt", manifest: "Phiên bản", files: "File" };
const phaseNames = { requirement: "Requirement", design: "Design", plan: "Plan", execution: "Thực thi" };
const phaseStates = { done: "Đã xong", current: "Hiện tại", not_started: "Chưa bắt đầu" };

const clock = value => new Date(value).toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" });

export function stopMessage(mode, pid) {
  return mode === "now" ? `Giết tiến trình ${pid} và mọi tiến trình con (Codex, Docker, Playwright). Lượt đang chạy mất phần dở. Sau đó chạy tiếp bằng continue_run; nếu đang ở SQ hoặc SU thì rerun_qa hoặc rerun_ux.` :
    "Run dừng trước lượt Codex kế tiếp; lượt đang chạy được làm xong. Chạy tiếp bằng continue_run.";
}

export function stopControls(run) {
  const process = run.active_process, request = run.stop_request;
  return html`${process || run.run_locked ? html`<p>${process ? html`Đang chạy <code>${process.command}</code> từ ${clock(process.started_at)} (tiến trình ${process.pid}) · ${fileLink(run.run_id, process.log, "Xem log")}` : "Đang chạy ngoài trang (CLI)"}</p>` : ""}
    ${request ? html`<p role="status">Đã yêu cầu dừng lúc ${clock(request.requested_at)}: ${request.reason}. Run dừng khi lượt Codex đang chạy xong.</p>` : ""}
    ${run.writable && run.run_locked && !request && process?.command !== "acceptance_lane" ? html`<button data-stop="after_turn">Dừng sau lượt này</button>` : ""}
    ${run.writable && process ? html`<button data-stop="now">Dừng ngay</button>` : ""}`;
}

export function header(ctx, run) {
  const fields = [["Phase / Stage", [run.current_phase, run.stage].filter(Boolean).join(" / ")],
    ["Checkpoint đang chờ", checkpoint(run.pending_checkpoint)], ["Khóa run", run.run_locked ? "Harness đang giữ khóa" : "Đang rảnh"],
    ["Lỗi cuối", typeof run.last_error === "object" && run.last_error ? pretty(run.last_error) : run.last_error ?? "—"]];
  ctx.show("heading", html`<a href="#/runs" class="back">← Danh sách run</a>
    <div class="title-line"><h1>${run.use_case || "Run"}</h1><span class="chip">${run.status}</span></div>
    <p class="mono subtitle">${run.run_id} · ${run.dataset}</p>
    <dl class="facts">${fields.map(([k, v]) => html`<div><dt>${k}</dt><dd>${v}</dd></div>`)}</dl>
    ${stopControls(run)}<p class="actions"><strong>Hành động được phép</strong> ${(run.allowed_next_actions || []).join(" · ") || "—"}
    ${run.writable && run.pending_checkpoint ? html`<a href="${href(ctx.id, "actions")}">Việc chờ anh →</a>` : ""}</p>`);
  ctx.show("tabs", html`${Object.entries(tabs).map(([key, label]) => html`<a aria-current="${ctx.tab === key ? "page" : "false"}"
    aria-label="${label}" href="${href(ctx.id, key)}">${label}</a>`)}`);
}

export function overview(ctx, run) {
  const recoveries = run.recoveries ?? [];
  return html`<section><h2>Tiến độ theo phase</h2><div class="phases">
    ${Object.entries(phaseNames).map(([phase, name]) => {
      const { status, artifacts } = run.phases[phase];
      return html`<details class="phase" data-keep="${phase}"><summary>
        <span class="phase-state">${phaseStates[status] || status}</span>
        <strong>${name}</strong><span class="muted">${artifacts.length} artifact</span></summary>
        ${artifacts.length ? html`<ul>${artifacts.map(a => html`<li>${fileLink(ctx.id, a.path)}</li>`)}</ul>`
          : empty("Chưa có artifact.")}</details>`;
    })}</div></section><section class="sheet"><h2>Can thiệp của owner <span class="count">${recoveries.length}</span></h2>
    ${recoveries.length ? table("Các lần can thiệp", ["Mã", "Lý do", "Thời điểm"], recoveries.map(r =>
      [r.code, r.reason, time(r.recovered_at ?? r.created_at)])) : empty("Chưa ghi nhận lần can thiệp nào.")}</section>`;
}

export function manifest(data, runId) {
  if (!data.known) return empty("Không rõ phiên bản (run tạo trước bản kê)");
  return html`${Object.entries(data.phases).map(([phase, m]) => html`<section class="sheet">
    <h2>${phaseNames[phase]} <span class="commit">${m.harness.commit?.slice(0, 10) || "Không rõ commit"}</span></h2>
    <p>${m.harness.error || (m.harness.dirty ? "Checkout có thay đổi" : "Checkout sạch")} · ${time(m.created_at)}</p>
    ${table("Model và effort " + phase, ["Vai", "Model", "Effort"], [
      ["Worker", m.models.model, m.models.effort], ["Reviewer", m.models.reviewer_model, m.models.reviewer_effort]])}
    ${m.prompts_in_code ? empty("Prompt thực thi nằm trong commit Harness.") : table("Prompt " + phase,
      ["Prompt", "Nguồn", "Phiên bản", "SHA-256"], m.prompts.map(p => [p.id, sourceLabel(p.source), p.version, p.sha256?.slice(0, 12)]))}
    </section>`)}<a href="${"#/config?" + new URLSearchParams({ run: runId })}">So cấu hình đã ghim với cấu hình hiện tại</a>`;
}
