import { checkpoint, empty, fileLink, href, html, pretty, sourceLabel, table, time } from "./format.js";
import { commandLabel, phaseNames, statusLabel } from "./labels.js";

const mainTabs = { overview: "Tổng quan", actions: "Việc cần làm", requirement: "Yêu cầu", design: "Thiết kế", plan: "Kế hoạch",
  execution: "Thực thi", cost: "Chi phí" };
const technicalTabs = { turns: "Lượt agent", journal: "Nhật ký", artifact: "Tài liệu", files: "Tệp", manifest: "Phiên bản", eval: "Điểm đánh giá" };
export const tabs = { ...mainTabs, ...technicalTabs };

const clock = value => new Date(value).toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" });

export function stopMessage(mode, pid) {
  return mode === "now" ? `Giết tiến trình ${pid} và mọi tiến trình con (Codex, Docker, Playwright). Lượt đang chạy mất phần dở. Sau đó bấm “Chạy tiếp” ở Việc cần làm; nếu đang kiểm thử hoặc xem lại giao diện thì dùng “Chạy lại kiểm thử” hoặc “Chạy lại phần giao diện”.` :
    "Lần chạy dừng trước lượt agent kế tiếp; lượt đang chạy được làm xong. Muốn chạy tiếp thì bấm “Chạy tiếp” ở Việc cần làm.";
}

export function stopControls(run) {
  const process = run.active_process, request = run.stop_request;
  return html`${process ? html`<p class="muted">Đang chạy “${commandLabel(process.command)}” từ ${clock(process.started_at)} (tiến trình ${process.pid}) · ${fileLink(run.run_id, process.log, "Xem log")}</p>` : ""}
    ${request ? html`<p role="status">Đã yêu cầu dừng lúc ${clock(request.requested_at)}: ${request.reason}. Run dừng khi lượt Codex đang chạy xong.</p>` : ""}
    ${run.writable && run.run_locked && !request && process?.command !== "acceptance_lane" ? html`<button data-stop="after_turn">Dừng sau lượt này</button>` : ""}
    ${run.writable && process ? html`<button data-stop="now">Dừng ngay</button>` : ""}`;
}

export function closeControl(run) {
  if (!run.writable || run.run_locked || run.active_process || run.status === "failed") return "";
  return run.status === "cancelled" ? html`<button data-close-run="reopen_run">Mở lại lần chạy</button>` :
    html`<button data-close-run="cancel_run">Đóng lần chạy</button>`;
}

export function header(ctx, run) {
  const fields = [["Giai đoạn / bước", [run.current_phase, run.stage].filter(Boolean).join(" / ")],
    ["Checkpoint đang chờ", checkpoint(run.pending_checkpoint)], ["Khóa run", run.run_locked ? "Harness đang giữ khóa" : "Đang rảnh"],
    ["Lỗi cuối", typeof run.last_error === "object" && run.last_error ? pretty(run.last_error) : run.last_error ?? "—"]];
  ctx.show("heading", html`<a href="#/runs" class="back">← Danh sách lần chạy</a>
    <div class="title-line"><h1>${run.use_case || "Run"}</h1><span class="chip">${statusLabel(run.status)}</span></div>
    <p class="subtitle">Dự án ${run.dataset} · <span class="mono">${run.run_id}</span></p>${stopControls(run)}${closeControl(run)}
    <details class="technical" data-keep="run-technical"><summary>Thông số kỹ thuật</summary>
      <dl class="facts">${fields.map(([k, v]) => html`<div><dt>${k}</dt><dd>${v}</dd></div>`)}</dl>
      <p class="actions"><strong>Lệnh được phép</strong> ${(run.allowed_next_actions || []).join(" · ") || "—"}</p></details>`);
  const technical = Object.hasOwn(technicalTabs, ctx.tab);
  const link = ([key, label]) => html`<a aria-current="${ctx.tab === key ? "page" : "false"}" href="${href(ctx.id, key)}">${label}${
    key === "actions" && run.writable && run.pending_checkpoint ? html` <span class="todo">1 việc chờ</span>` : ""}</a>`;
  ctx.show("tabs", html`${Object.entries(mainTabs).map(link)}<a class="technical-tab" aria-current="${technical ? "true" : "false"}"
    href="${href(ctx.id, "turns")}">Kỹ thuật</a>${technical ? html`<div class="subtabs">${Object.entries(technicalTabs).map(link)}</div>` : ""}`);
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
