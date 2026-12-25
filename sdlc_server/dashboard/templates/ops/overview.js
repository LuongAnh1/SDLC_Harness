import { active, duration, empty, fileLink, href, html, metered, shortage, table, time } from "./format.js";
import { checkpointLabel, commandLabel, doing, done, phaseNames, roleLabel, stageLabel, statusLabel } from "./labels.js";

export const phaseGoals = { requirement: "Viết tiêu chí chấp nhận và hỏi lại những điểm chưa rõ", design: "Chia thay đổi thành các đơn vị thiết kế",
  plan: "Chia việc cho các agent làm song song", execution: "Viết mã, kiểm thử và đánh giá kết quả" };
const phaseStates = { done: "Đã xong", current: "Đang ở đây", not_started: "Chưa tới" };
export const stopped = /paused|blocked|failed|step_review_required/;

// One answer to "what is happening?": an agent works, Harness works, the owner is needed, it stopped, or it rests.
export function now(run, progress) {
  const phase = Object.keys(phaseNames).find(p => progress.phases[p].status === "current");
  const where = phase ? `Giai đoạn ${Object.keys(phaseNames).indexOf(phase) + 1}: ${phaseNames[phase]}` : "";
  const kicker = text => [text, where].filter(Boolean).join(" · ");
  if (progress.active.length || active(run)) {
    const [turn, ...others] = progress.active;
    if (!turn) return { tone: "live", kicker: kicker("Đang chạy"), title: "Harness đang kiểm tra và chuẩn bị bước tiếp theo", turns: [] };
    return { tone: "live", kicker: kicker("Đang chạy"), turns: progress.active,
      title: others.length ? `${progress.active.length} agent đang làm việc song song` : `${roleLabel(turn.role)} ${doing(turn)}` };
  }
  if (run.status === "cancelled") return { tone: "idle", kicker: kicker("Đã đóng"), title: "Lần chạy đã đóng, dữ liệu vẫn giữ nguyên",
    detail: run.writable ? "Muốn làm tiếp thì bấm “Mở lại lần chạy” ở đầu trang." : "" };
  const waiting = { waiting_requirement_clarification: () => {
    const n = progress.phases.requirement.facts.questions;
    return n ? `Chờ chủ dự án trả lời ${n} câu hỏi` : "Chờ chủ dự án trả lời câu hỏi";
  } }[run.status]?.() ?? (run.status?.startsWith("waiting_") ? "Chờ chủ dự án " + checkpointLabel(run.pending_checkpoint?.kind) : null);
  if (waiting) return { tone: "wait", kicker: kicker("Cần quyết định"), title: waiting, since: run.updated_at,
    button: run.writable ? run.status === "waiting_requirement_clarification" ? "Trả lời câu hỏi" : "Xem và duyệt" : "" };
  if (run.status === "hoc_execution_approved") return { tone: "done", kicker: "Hoàn thành", title: "Kết quả đã được duyệt" };
  const can = run.writable && run.allowed_next_actions?.length ? "Xem cách tiếp tục" : "";
  if (stopped.test(run.status)) return { tone: "bad", kicker: kicker("Đã dừng"), title: statusLabel(run.status),
    detail: run.last_error?.message ?? (typeof run.last_error === "string" ? run.last_error : ""), button: can };
  return { tone: "idle", kicker: kicker("Đang nghỉ"), title: "Không có agent nào đang chạy", button: can };
}

// With a name the card stands outside its run, so it says which run and always leads into it.
export function nowCard(ctx, run, progress, name = "") {
  const state = now(run, progress);
  const [button, tab] = state.button ? [state.button, "actions"] : name ? [state.tone === "live" ? "Theo dõi" : "Mở lần chạy", "overview"] : [];
  return html`<section class="now now-${state.tone}" aria-label="Đang diễn ra"><div>
    <p class="now-kicker">${name ? name + " · " : ""}${state.kicker}</p><h2>${state.title}</h2>
    ${state.turns?.length > 1 ? html`<ul class="now-turns">${state.turns.map(t => html`<li>${roleLabel(t.role)} ${doing(t)} · <span data-since="${t.started_at}"></span></li>`)}</ul>` :
      state.turns?.length ? html`<p>Đã chạy <strong data-since="${state.turns[0].started_at}"></strong> · ${state.turns[0].commands} lệnh đã chạy</p>` : ""}
    ${state.since ? html`<p>Đã chờ <strong data-since="${state.since}"></strong></p>` : ""}
    ${state.detail ? html`<p>${state.detail}</p>` : ""}</div>
    ${button ? html`<a class="button-link" href="${href(ctx.id, tab)}">${button}</a>` : ""}</section>`;
}

function facts(phase, data, run) {
  const f = data.facts;
  if (phase === "requirement") return [f.criteria != null && `${f.criteria} tiêu chí chấp nhận`,
    f.questions != null && `${f.questions} câu hỏi, ${f.answered ? "đã trả lời" : "chưa trả lời"}`, f.reviews && `${f.reviews} lần đánh giá`];
  if (phase === "design") return [f.units != null && `${f.units} đơn vị thiết kế`, f.revisions && `${f.revisions} lần sửa sau đánh giá`];
  if (phase === "plan") return [f.agents != null && `${f.agents} agent làm song song`, f.groups != null && `${f.groups} nhóm việc`];
  return [run.stage && data.status === "current" && stageLabel(run.stage)];
}

function track(ctx, run, progress) {
  return html`<ol class="track">${Object.entries(phaseNames).map(([phase, name], i) => {
    const data = progress.phases[phase], lines = facts(phase, data, run).filter(Boolean);
    return html`<li class="track-${data.status}" ${data.status === "current" ? html`aria-current="step"` : ""}>
      <a href="${href(ctx.id, phase)}"><span class="track-number">${i + 1}</span><span class="track-state">${phaseStates[data.status]}</span>
      <strong>${name}</strong><span>${lines.join(" · ") || phaseGoals[phase]}</span>
      ${data.turns ? html`<span class="track-time">${data.turns} lượt agent${data.minutes ? " · " + duration(data.minutes * 60) : ""}</span>` : ""}</a></li>`;
  })}</ol>`;
}

export function storyRow(event) {
  if (event.type === "turn") {
    const verdict = { ok: "đạt", needs_fix: "cần sửa" }[event.verdict];
    return { tone: event.verdict === "needs_fix" ? "warn" : "ok", who: roleLabel(event.role),
      title: done(event) + (event.number > 1 ? ` lần ${event.number}` : "") + (verdict ? ": " + verdict : "") };
  }
  if (event.type === "workflow_created") return { tone: "ok", who: "Harness", title: "Nhận use case và bắt đầu" };
  if (event.type === "checkpoint_opened") return { tone: "wait", who: "Harness", title: "Dừng lại, chờ chủ dự án " + checkpointLabel(event.checkpoint_type) };
  if (event.type === "checkpoint_approved") return { tone: "owner", who: "Chủ dự án", title: "Đã " + checkpointLabel(event.checkpoint_type) };
  if (event.type === "hoc_execution_stopped") return { tone: "bad", who: "Harness", title: "Phần thực thi dừng lại" };
  if (event.status === "cancelled") return { tone: "owner", who: "Chủ dự án", title: "Đã đóng lần chạy" };
  if (event.previous_status === "cancelled") return { tone: "owner", who: "Chủ dự án", title: "Đã mở lại lần chạy" };
  if (event.previous_status === "waiting_requirement_clarification") return { tone: "owner", who: "Chủ dự án", title: "Đã trả lời câu hỏi" };
  if (stopped.test(event.status)) return { tone: "bad", who: "Harness", title: statusLabel(event.status) };
  return null;
}

const day = at => new Date(at).toLocaleDateString("vi-VN", { day: "2-digit", month: "2-digit" });
const clock = at => new Date(at).toLocaleTimeString("vi-VN", { hour: "2-digit", minute: "2-digit" });

function story(ctx, progress) {
  const rows = progress.story.map(event => ({ event, row: storyRow(event) })).filter(({ row }) => row)
    // Answering questions leaves two records, a status change and a closed checkpoint.
    .filter(({ event, row }, i, all) => event.type === "turn" || row.title !== all[i - 1]?.row.title).reverse();
  return html`<section class="sheet story"><h2>Diễn biến</h2>${rows.length ? html`<ol>${rows.map(({ event, row }, i) => html`${
    i === 0 || day(event.at) !== day(rows[i - 1].event.at) ? html`<li class="story-day">Ngày ${day(event.at)}</li>` : ""}
    <li class="story-${row.tone}"><time datetime="${event.at}">${clock(event.at)}</time><div><strong>${row.title}</strong>
      <span>${row.who}${event.seconds ? " · " + duration(event.seconds) : ""}${event.turn_id ? html` · <a href="${href(ctx.id, "overview", { turn: event.turn_id })}">Xem lượt này</a>` : ""}</span></div></li>`)}</ol>` : empty("Chưa có diễn biến.")}
    ${progress.earlier ? html`<p class="muted">Còn ${progress.earlier} mục cũ hơn, xem ở tab Nhật ký.</p>` : ""}</section>`;
}

export function overview(ctx, run, progress) {
  const recoveries = run.recoveries ?? [];
  const total = Object.fromEntries(["turns", "minutes", "prompt_tokens", "cached_input_tokens", "completion_tokens", "total_tokens", "unmetered_turns"]
    .map(key => [key, Object.values(progress.phases).reduce((sum, p) => sum + (p[key] ?? 0), 0)]));
  const cached = total.prompt_tokens ? ` (${Math.round(100 * total.cached_input_tokens / total.prompt_tokens)}%)` : "";
  return html`${nowCard(ctx, run, progress)}${track(ctx, run, progress)}
    <div class="overview-grid">${story(ctx, progress)}<section class="sheet totals"><h2>Tổng cộng</h2><dl>
      <div><dt>Bắt đầu</dt><dd>${time(run.created_at)}</dd></div><div><dt>Lượt agent</dt><dd>${metered(total, "turns")}</dd></div>
      <div><dt>Thời gian agent làm việc</dt><dd>${total.minutes ? duration(total.minutes * 60) : "—"}</dd></div>
      <div><dt>Token đầu vào</dt><dd>${metered(total, "prompt_tokens")}</dd></div>
      <div class="part"><dt>Trong đó lấy từ cache</dt><dd>${metered(total, "cached_input_tokens")}${cached}</dd></div>
      <div><dt>Token đầu ra</dt><dd>${metered(total, "completion_tokens")}</dd></div>
      <div><dt>Tổng token (vào + ra)</dt><dd>${metered(total, "total_tokens")}</dd></div></dl><p class="warn">${shortage(total)}</p></section></div>
    <details class="sheet" data-keep="overview-technical"><summary>Tệp theo giai đoạn và lịch sử can thiệp</summary>
      ${Object.entries(phaseNames).map(([phase, name]) => html`<h3>${name} · ${run.phases[phase].artifacts.length} tệp</h3>
        ${run.phases[phase].artifacts.length ? html`<ul>${run.phases[phase].artifacts.map(a => html`<li>${fileLink(ctx.id, a.path)}</li>`)}</ul>` : ""}`)}
      <h3>Can thiệp của chủ dự án</h3>${recoveries.length ? table("Các lần can thiệp", ["Mã", "Lý do", "Thời điểm"], recoveries.map(r =>
        [commandLabel(r.code), r.reason, time(r.recovered_at ?? r.created_at)])) : empty("Chưa có lần can thiệp nào.")}</details>`;
}
