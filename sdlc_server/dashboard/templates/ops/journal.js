import { empty, fileLink, html, journalSummary, pretty, table, time } from "./format.js";

const pageSize = 50;
export function journalState() {
  return { rows: [], cursor: 0, selected: null, full: null, more: false };
}

export async function journal(ctx, state, selectionOnly) {
  const type = ctx.params.get("type") || "";
  const stage = ctx.params.get("stage") || "";
  ctx.show("controls", html`<form id="journal-filter" class="filters">
    <label>Loại sự kiện<input name="type" value="${type}" placeholder="StageStarted" pattern="[A-Za-z0-9_\\-]+"></label>
    <label>Stage<input name="stage" value="${stage}" placeholder="S0" pattern="[A-Za-z0-9_\\-]+"></label>
    <button type="submit">Áp dụng</button></form>`);
  if (!selectionOnly) {
    const query = new URLSearchParams({ cursor: state.cursor, limit: pageSize });
    if (type) query.set("type", type);
    if (stage) query.set("stage", stage);
    const page = await ctx.json(ctx.base + "/hoc/journal?" + query);
    ctx.check();
    state.rows.push(...page.rows.map(row => ({ row, truncated: !!page.truncated })));
    state.cursor = page.next_cursor;
    state.more = page.rows.length === pageSize;
  }
  const entry = state.rows[state.selected];
  let detail;
  if (entry) {
    let row = entry.row;
    if (entry.truncated && state.full?.index !== state.selected) {
      try {
        const response = await ctx.response(ctx.base + "/files/hoc_execution/agent_events.jsonl");
        const all = (await response.text()).split(/\r?\n/).filter(Boolean).map(line => JSON.parse(line));
        ctx.check();
        const full = all.filter(r => (!type || type === r.type) && (!stage || stage === r.stage))[state.selected];
        if (!full || full.version !== row.version || full.type !== row.type) throw new Error("Journal đã thay đổi.");
        state.full = { index: state.selected, row: full };
      } catch (error) {
        ctx.check();
        state.full = { index: state.selected, row, warning: "Chỉ hiện bản xem trước. " + error.message };
      }
    }
    if (entry.truncated) row = state.full.row;
    detail = html`<section class="sheet" tabindex="-1" id="journal-detail"><h2>JSON sự kiện</h2>
      ${entry.truncated && state.full.warning ? html`<p class="warn">${state.full.warning}</p>` : ""}
      <pre>${pretty(row)}</pre></section>`;
  }
  if (!state.rows.length) return empty(type || stage ? "Không có sự kiện khớp bộ lọc." : "Chưa có journal Phase 4.");
  const rows = state.rows.map(({ row }, i) => [
    time(row.received_at ?? row.ended_at ?? row.started_at ?? row.created_at ?? row.timestamp),
    html`<button type="button" class="inline" data-event="${i}" aria-expanded="${state.selected === i}">${row.type}</button>`,
    row.agent_id, row.stage, journalSummary(row),
  ]);
  return html`<section class="sheet"><h2>Nhật ký Phase 4 <span class="count">${rows.length}</span></h2>
    ${table("Sự kiện Phase 4", ["Thời điểm", "Loại", "Agent", "Stage", "Tóm tắt"], rows)}
    <div class="foot"><button type="button" id="load-more" ${state.more ? "" : "disabled"}>Tải thêm</button>
    ${fileLink(ctx.id, "hoc_execution/agent_events.jsonl", "Mở file journal")}</div></section>${detail || ""}`;
}
