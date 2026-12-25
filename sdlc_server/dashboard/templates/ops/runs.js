import { watch } from "./actions.js";
import { checkpointLabel, phaseNames, stageLabel, statusLabel } from "./labels.js";
import { nowCard, phaseGoals, stopped } from "./overview.js";
import { active, empty, href, html, metered, number, shortage, sourceLabel, table, time } from "./format.js";

const creation = { draft: new Map(), notice: "", operation: null, sending: false, retry: null };

export function phaseName(phase) {
  const name = phase?.replace(/^waiting_/, "") ?? "";
  const key = /^(hoc_|execution)/.test(name) ? "execution" : name.startsWith("implementation_plan") ? "plan" :
    Object.keys(phaseNames).find(p => name.startsWith(p));
  return phaseNames[key] ?? phase;
}

const dataset = "conduit";
let cases = [];

const picked = draft => cases.find(c => c.use_case === (draft.get("use_case") ?? "UC4")) ?? cases[0];

// Harness keeps one open run per use case: starting it again only returns that run.
function startButton(draft, busy) {
  const open = picked(draft)?.open_run;
  return open ? html`<a class="button-link" href="${href(open)}">Mở lần chạy hiện có</a>` :
    html`<button type="submit" class="primary" ${busy ? "disabled" : ""}>Bắt đầu</button>`;
}

function preview(draft) {
  const lines = picked(draft)?.text.split("\n") ?? [];
  return lines.length ? html`${picked(draft).open_run ? html`<p>${picked(draft).use_case} đang có lần chạy chưa kết thúc. Muốn tạo lần mới thì mở lần đó rồi bấm “Đóng lần chạy”.</p>` : ""}<details data-keep="use-case-text"><summary>Xem nội dung ${picked(draft).use_case}</summary><div class="use-case-text">${lines.map(line => {
    const [, label, rest] = /^([A-Z][A-Za-z ]+:)(.*)$/.exec(line) ?? [null, "", line];
    return html`<p>${label ? html`<strong>${label}</strong>` : ""}${rest}</p>`;
  })}</div></details>` : "";
}

export function createForm({ draft, notice, operation, sending }, list = cases) {
  cases = list;
  const busy = Boolean(operation || sending || !cases.length);
  return html`<form id="create-run" class="sheet"><h2>Tạo lần chạy mới</h2><div class="filters">
    <label>Use case của dự án ${dataset}<select id="create-use-case" name="use_case" required>${cases.map(c =>
      html`<option value="${c.use_case}" ${c === picked(draft) ? "selected" : ""}>${c.use_case}${c.name ? " · " + c.name : ""}</option>`)}</select></label>
    <div id="use-case-action">${startButton(draft, busy)}</div></div>
    <div id="use-case-preview">${preview(draft)}</div>
    <p role="status">${!cases.length ? "Không có use case nào trong thư mục fixtures/" + dataset + "." : busy ? "Đang làm rõ yêu cầu. Lần chạy hiện ở danh sách bên dưới sau vài giây, bấm vào để theo dõi. Đừng tắt server lúc này." : notice}</p></form>`;
}

function bindCreate(request, refresh) {
  const form = document.getElementById("create-run");
  const refreshRuns = () => {
    if (["", "#/runs"].includes(location.hash.split("?")[0])) refresh();
  };
  form.oninput = ({ target }) => {
    creation.draft.set(target.name, target.value);
    const box = document.getElementById("use-case-preview"), open = box.querySelector("details")?.open;
    box.innerHTML = String(preview(creation.draft)); // Escaped by the html template.
    if (open) box.querySelector("details").open = true;
    document.getElementById("use-case-action").innerHTML = String(startButton(creation.draft, creation.operation || creation.sending));
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (creation.operation || creation.sending) return;
    const { use_case } = Object.fromEntries(new FormData(form));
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

const approvals = { requirement: "requirement_approval", design: "design_approval", plan: "implementation_plan_review", execution: "hoc_execution_review" };

const intro = html`<h1>SDLC Harness</h1><p class="lead">Điều phối các agent đi từ use case tới mã đã kiểm thử. Chủ dự án duyệt ở cuối mỗi giai đoạn.</p>
  <ol class="track">${Object.entries(phaseNames).map(([phase, name], i) => html`<li><div><span class="track-number">${i + 1}</span><strong>${name}</strong>
    <span>${phaseGoals[phase]}</span><span class="track-owner">Chủ dự án ${checkpointLabel(approvals[phase])}</span></div></li>`)}</ol>`;

// A run of another root waits for an owner who cannot act here, so only a running one is worth showing.
export const needsAttention = run => Boolean(active(run) || (run.writable && (run.status?.startsWith("waiting_") || stopped.test(run.status))));

const shown = 3;

async function attention(ctx, rows) {
  const all = rows.filter(needsAttention).sort((a, b) => Boolean(active(b)) - Boolean(active(a)));
  const cards = await Promise.all(all.slice(0, shown).map(async run => {
    try {
      return nowCard({ id: run.run_id }, run, await ctx.json("/runs/" + encodeURIComponent(run.run_id) + "/hoc/progress"), run.use_case);
    } catch {
      ctx.check(); // One unreadable run must not hide the list.
      return "";
    }
  }));
  return html`<section class="attention"><h2>Đang cần chú ý</h2>${cards.length ? cards : html`<p class="muted">Không có lần chạy nào đang chạy hoặc chờ quyết định.</p>`}
    ${all.length > shown ? html`<p class="muted">Còn ${all.length - shown} lần chạy khác ở danh sách bên dưới.</p>` : ""}</section>`;
}

// Returns the polling state: the list refreshes quickly while a run is being created.
export async function runs(ctx, request, refresh) {
  const root = ctx.params.get("root") || "";
  const [{ use_cases }, { roots }, { runs: rows }] = await Promise.all([
    ctx.json("/ops/use-cases?dataset=" + dataset),
    ctx.json("/ops/roots"), ctx.json("/ops/runs?" + new URLSearchParams(root ? { root, limit: 200 } : { limit: 200 })),
  ]);
  ctx.show("heading", html`${intro}${rows.length ? await attention(ctx, rows) : ""}`);
  ctx.show("controls", html`${createForm(creation, use_cases)}${roots.length > 1 ? html`<label class="filter">Nơi lưu dữ liệu
    <select id="root-filter"><option value="">Tất cả</option>${roots.map(r =>
    html`<option value="${r.root}" ${r.root === root ? "selected" : ""} ${r.exists ? "" : "disabled"}>
      ${r.root} · ${r.exists ? number(r.run_count) + " run" : "không tồn tại"}</option>`)}</select></label>` : ""}`);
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
  return { hoc_call_active: Boolean(creation.operation || creation.sending || rows.some(active)) };
}
