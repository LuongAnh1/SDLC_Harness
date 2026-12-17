import { empty, fileLink, href, html, pretty, table, time } from "./format.js";

export async function turns(ctx) {
  const selected = ctx.params.get("turn");
  const [list, turn] = await Promise.all([
    ctx.json(ctx.base + "/hoc/turns"),
    selected ? ctx.json(ctx.base + "/hoc/turns/" + encodeURIComponent(selected)) : null,
  ]);
  if (!list.turns.length) return empty("Chưa có lượt Codex.");
  const rows = list.turns.map(t => [html`<a aria-current="${selected === t.id ? "page" : "false"}"
    href="${href(ctx.id, "turns", { turn: t.id })}">${t.role}</a><small class="mono">${t.id.slice(t.role.length + 1)}</small>`,
    time(t.mtime), Object.keys(t.files).join(", ")]);
  const summary = html`<section class="sheet turn-list"><h2>Lượt Codex <span class="count">${rows.length}</span></h2>
    ${table("Danh sách lượt Codex", ["Vai / ID", "Thời điểm", "File"], rows)}</section>`;
  if (!turn) return summary;
  const commands = turn.commands ?? [];
  return html`<div class="turn-layout">${summary}<section class="sheet turn-detail"><h2>${turn.role}</h2>
    <p class="mono">${turn.id}</p><p>Lệnh bị G15 chặn · ${turn.g15_blocked ?? "Không thấy dấu chặn"}</p>
    <details data-keep="turn-prompt"><summary>Prompt đã gửi</summary><pre>${turn.prompt ??
      "Lượt này không lưu prompt (chạy trước khi Harness lưu prompt đã gửi)."}</pre></details>
    <h3>Câu trả lời</h3><pre>${turn.answer ?? "Chưa có câu trả lời."}</pre>
    <h3>Lệnh shell</h3>${commands.length ? table("Lệnh shell", ["Sự kiện", "Lệnh", "Mã thoát"],
      commands.map(c => [c.event, c.command, c.exit_code])) : empty("Chưa có lệnh shell.")}
    <h3>Lệnh MCP</h3><pre>${turn.mcp?.length ? pretty(turn.mcp) : "Chưa có lệnh MCP."}</pre>
    <h3>Stderr</h3><pre>${turn.stderr || "Trống"}</pre>
    ${turn.measurement ? html`<h3>Số đo lượt</h3><pre>${pretty(turn.measurement)}</pre>` : ""}
    <h3>File đầy đủ</h3>${turn.truncated ? html`<p class="warn">Bản xem trước đã rút gọn.</p>` : ""}
    <ul>${Object.entries(turn.files).map(([name, path]) => html`<li>${fileLink(ctx.id, path, name)}</li>`)}</ul>
    </section></div>`;
}
