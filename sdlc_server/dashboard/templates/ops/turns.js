import { duration, empty, fileLink, href, html, number, panelBodies, panelTabs, pretty, table, time } from "./format.js";
import { doing, done, roleLabel } from "./labels.js";
import { markdown } from "./markdown.js";

export async function turns(ctx) {
  const list = await ctx.json(ctx.base + "/hoc/turns");
  if (!list.turns.length) return empty("Chưa có lượt agent.");
  const rows = list.turns.map(t => [html`<a href="${href(ctx.id, "turns", { turn: t.id })}">${roleLabel(t.role)}</a><small class="mono">${t.id}</small>`,
    time(t.mtime), Object.keys(t.files).join(", ")]);
  return html`<section class="sheet"><h2>Lượt agent <span class="count">${rows.length}</span></h2>
    ${table("Danh sách lượt agent", ["Vai / ID", "Thời điểm", "File"], rows)}</section>`;
}

async function result(ctx, turn) {
  if (turn.verdict === "ok") return html`<p>Đạt, không có góp ý.</p>`;
  if (turn.output?.endsWith(".md")) {
    const url = ctx.base + "/files/" + turn.output.split("/").map(encodeURIComponent).join("/");
    return html`${markdown(await ctx.cached("turn:" + url, async () => (await ctx.response(url)).text()))}
      <p>${fileLink(ctx.id, turn.output, "Mở tệp gốc")}</p>`;
  }
  if (turn.output) return html`<p>${fileLink(ctx.id, turn.output, "Mở tệp kết quả")}</p>`;
  return turn.active ? html`<p>Agent chưa làm xong, kết quả hiện khi lượt này kết thúc.</p>` : html`<pre>${turn.answer || "Không có câu trả lời."}</pre>`;
}

// The body of the turn window. app.js shows one panel at a time.
export async function turnDetail(ctx, id) {
  const turn = await ctx.json(ctx.base + "/hoc/turns/" + encodeURIComponent(id));
  const m = turn.measurement, verdict = { ok: "Đạt", needs_fix: "Cần sửa" }[turn.verdict];
  const commands = (turn.commands ?? []).filter(c => c.event !== "item.started");
  const facts = [["Bắt đầu", turn.started_at && time(turn.started_at)],
    [turn.active ? "Đã chạy" : "Thời gian", turn.active ? html`<span data-since="${turn.started_at}"></span>` : m && duration(m.duration_seconds)],
    ["Token đầu vào", m?.prompt_tokens != null && number(m.prompt_tokens)], ["Lấy từ cache", m?.cached_input_tokens != null && number(m.cached_input_tokens)],
    ["Token đầu ra", m?.completion_tokens != null && number(m.completion_tokens)], ["Mô hình", m?.model && [m.model, m.effort].filter(Boolean).join(" · ")]];
  const panels = [
    ["result", "Kết quả", html`<dl class="turn-facts">${facts.filter(([, v]) => v).map(([k, v]) => html`<div><dt>${k}</dt><dd>${v}</dd></div>`)}</dl>
      ${await result(ctx, turn)}`],
    ["commands", `Lệnh đã chạy (${commands.length})`, commands.length ?
      table("Lệnh agent đã chạy", ["Lệnh", "Mã thoát"], commands.map(c => [c.command, c.exit_code])) : empty("Chưa có lệnh nào.")],
    ["prompt", "Prompt", html`<pre>${turn.prompt ?? "Lượt này không lưu prompt (chạy trước khi Harness lưu prompt đã gửi)."}</pre>`],
    ["technical", "Kỹ thuật", html`<p class="mono">${turn.id}</p>
      <p>Lệnh bị cấm đã chặn: ${turn.g15_blocked || (turn.prompt ? "không có" : "không có dữ liệu")}</p>
      <h3>Câu trả lời nguyên văn</h3><pre>${turn.answer || "Chưa có câu trả lời."}</pre>
      <h3>Lệnh MCP</h3><pre>${turn.mcp?.length ? pretty(turn.mcp) : "Chưa có lệnh MCP."}</pre>
      <h3>Stderr</h3><pre>${turn.stderr || "Trống"}</pre>
      ${m ? html`<h3>Số đo lượt</h3><pre>${pretty(m)}</pre>` : ""}
      <h3>Tệp đầy đủ</h3>${turn.truncated ? html`<p class="warn">Bản xem trước đã rút gọn.</p>` : ""}
      <ul>${Object.entries(turn.files).map(([name, path]) => html`<li>${fileLink(ctx.id, path, name)}</li>`)}</ul>`],
  ];
  return html`<header class="turn-head"><div><p class="muted">${roleLabel(turn.role)}</p>
      <h2 id="turn-title">${turn.active ? roleLabel(turn.role) + " " + doing(turn) : done(turn)}${verdict ? ": " + verdict.toLowerCase() : ""}</h2></div>
      <button type="button" data-close>Đóng</button>
      ${panelTabs(panels, "turn-tab")}</header>${panelBodies(panels)}`;
}
