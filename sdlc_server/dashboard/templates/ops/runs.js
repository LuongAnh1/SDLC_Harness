import { watch } from "./actions.js";
import { phaseNames, stageLabel, statusLabel } from "./labels.js";
import { empty, href, html, metered, number, shortage, sourceLabel, table, time } from "./format.js";

const creation = { draft: new Map(), notice: "", operation: null, sending: false, retry: null };

function phaseName(phase = "") {
  const key = /^(hoc_|execution)/.test(phase) ? "execution" : phase?.startsWith("implementation_plan") ? "plan" :
    Object.keys(phaseNames).find(p => phase?.startsWith(p));
  return phaseNames[key] ?? phase;
}

export function createForm({ draft, notice, operation, sending }) {
  const busy = Boolean(operation || sending);
  return html`<form id="create-run" class="sheet"><h2>Tạo lần chạy mới</h2><div class="filters">
    <label>Dự án<input id="create-dataset" name="dataset" required autocomplete="off" value="${draft.get("dataset") ?? "conduit"}"></label>
    <label>Use case<input id="create-use-case" name="use_case" required autocomplete="off" value="${draft.get("use_case") ?? "UC4"}"></label>
    <button type="submit" class="primary" ${busy ? "disabled" : ""}>Bắt đầu</button></div>
    <p role="status">${busy ? "Đang làm rõ yêu cầu. Lần chạy hiện ở danh sách bên dưới sau vài giây, bấm vào để theo dõi. Đừng tắt server lúc này." : notice}</p></form>`;
}

function bindCreate(request, refresh) {
  const form = document.getElementById("create-run");
  const refreshRuns = () => {
    if (["", "#/runs"].includes(location.hash.split("?")[0])) refresh();
  };
  form.oninput = ({ target }) => creation.draft.set(target.name, target.value);
  form.onsubmit = async event => {
    event.preventDefault();
    if (creation.operation || creation.sending) return;
    const { dataset, use_case } = Object.fromEntries(new FormData(form));
    if (!window.confirm(`Bắt đầu ${use_case} của dự án ${dataset}?\nHarness gọi agent thật ngay. Nếu use case này đang có lần chạy chưa xong thì mở lại lần đó, không tạo mới.`)) return;
    const body = { source: { type: "dataset", dataset, use_case }, requested_by: "owner", sync_mode: "mock" };
    const signature = JSON.stringify(body);
    if (creation.retry?.signature !== signature) creation.retry = { signature, key: crypto.randomUUID() };
    creation.sending = true;
    creation.notice = "";
    form.querySelector("button").disabled = true;
    try {
      const receipt = await request("POST", "/runs", body, { "Idempotency-Key": creation.retry.key });
      creation.retry = null;
      void watch(creation, receipt, request, refreshRuns);
    } catch (err) {
      if (err.status >= 400 && err.status < 500) creation.retry = null;
      creation.notice = err.message;
    } finally {
      creation.sending = false;
      refreshRuns();
    }
  };
}

// Returns the polling state: the list refreshes quickly while a run is being created.
export async function runs(ctx, request, refresh) {
  const root = ctx.params.get("root") || "";
  const [{ roots }, { runs: rows }] = await Promise.all([
    ctx.json("/ops/roots"), ctx.json("/ops/runs?" + new URLSearchParams(root ? { root, limit: 200 } : { limit: 200 })),
  ]);
  ctx.show("heading", html`<h1>Các lần chạy</h1>`);
  ctx.show("controls", html`${createForm(creation)}<label class="filter">Nơi lưu dữ liệu
    <select id="root-filter"><option value="">Tất cả</option>${roots.map(r =>
    html`<option value="${r.root}" ${r.root === root ? "selected" : ""} ${r.exists ? "" : "disabled"}>
      ${r.root} · ${r.exists ? number(r.run_count) + " run" : "không tồn tại"}</option>`)}</select></label>`);
  bindCreate(request, refresh);
  const body = rows.map(r => [
    html`<a class="mono" href="${href(r.run_id)}">${r.run_id}</a><small>${r.root}</small>`,
    html`<strong>${r.use_case}</strong><small>${r.dataset}</small>`,
    html`<span class="chip">${statusLabel(r.status)}</span>`,
    html`${phaseName(r.current_phase)}<small>${r.stage ? stageLabel(r.stage) : ""}</small>`, time(r.updated_at),
    metered(r, "minutes"), html`${metered(r, "total_tokens")}<small class="warn">${shortage(r)}</small>`,
    number(r.owner_interventions), r.acceptance_enabled ? "Bật" : "Tắt", sourceLabel(r.prompt_source),
  ]);
  ctx.show("content", html`<section class="sheet"><h2>Danh sách <span class="count">${rows.length}</span></h2>${rows.length
    ? table("Danh sách run", ["Lần chạy", "Use case", "Trạng thái", "Giai đoạn", "Cập nhật",
      "Phút agent", "Token", "Can thiệp", "Nghiệm thu", "Prompt"], body)
    : empty("Chưa có lần chạy nào.")}</section>`);
  return { hoc_call_active: Boolean(creation.operation || creation.sending) };
}
