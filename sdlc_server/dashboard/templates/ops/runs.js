import { checkpoint, empty, href, html, metered, number, shortage, sourceLabel, table, time } from "./format.js";

export async function runs(ctx) {
  const root = ctx.params.get("root") || "";
  const [{ roots }, { runs: rows }] = await Promise.all([
    ctx.json("/ops/roots"), ctx.json("/ops/runs?" + new URLSearchParams(root ? { root, limit: 200 } : { limit: 200 })),
  ]);
  ctx.show("heading", html`<h1>Danh sách run</h1>`);
  ctx.show("controls", html`<label class="filter">Runtime root
    <select id="root-filter"><option value="">Tất cả runtime root</option>${roots.map(r =>
    html`<option value="${r.root}" ${r.root === root ? "selected" : ""} ${r.exists ? "" : "disabled"}>
      ${r.root} · ${r.exists ? number(r.run_count) + " run" : "không tồn tại"}</option>`)}</select></label>`);
  const body = rows.map(r => [
    html`<a class="mono" href="${href(r.run_id)}">${r.run_id}</a><small>${r.root}</small>`,
    html`<strong>${r.use_case}</strong><small>${r.dataset}</small>`,
    html`<span class="chip">${r.status}</span>`,
    html`${r.current_phase}<small>${r.stage}</small>`, checkpoint(r.pending_checkpoint), time(r.updated_at),
    metered(r, "minutes"), html`${metered(r, "total_tokens")}<small class="warn">${shortage(r)}</small>`,
    number(r.owner_interventions), r.acceptance_enabled ? "Bật" : "Tắt", sourceLabel(r.prompt_source),
  ]);
  ctx.show("content", html`<section class="sheet"><h2>Runs <span class="count">${rows.length}</span></h2>${rows.length
    ? table("Danh sách run", ["Run / Root", "Use case", "Trạng thái", "Phase / Stage", "Checkpoint", "Cập nhật",
      "Phút Codex", "Token Codex", "Can thiệp", "Nghiệm thu", "Prompt"], body)
    : empty("Chưa có run trong phạm vi đã chọn.")}</section>`);
}
