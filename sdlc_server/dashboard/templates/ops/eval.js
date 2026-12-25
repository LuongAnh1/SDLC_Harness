import { duration, empty, href, html, metered, number, table } from "./format.js";
import { commandLabel, phaseNames, statusLabel } from "./labels.js";

const criteria = {
  cost: "Chi phí", ambiguity: "Câu hỏi cho chủ dự án", owner_interventions: "Chạy tiếp, làm lại",
  g15_blocked: "Lệnh bị cấm đã chặn", ac_pass: "Tiêu chí nghiệm thu đạt", existing_tests_broken: "Kiểm thử có sẵn bị hỏng",
};
const statuses = { pending: "Chưa có", not_scored: "Không chấm", no_source: "Chưa đo được" };
const kinds = { harness: "Phiên bản Harness", model: "Mô hình", config: "Cấu hình", prompt: "Nội dung prompt",
  prompt_source: "Nguồn hoặc phiên bản prompt", prompt_only_one: "Prompt chỉ có ở một số lần chạy",
  config_only_one: "Cấu hình chỉ có ở một số lần chạy", phase_missing: "Giai đoạn chỉ có ở một số lần chạy" };
const parts = { integration: "khi tích hợp", reviewer: "từ agent đánh giá", final_review: "đánh giá toàn bộ", ux_review: "xem giao diện",
  turn: "sau lượt", merge: "khi hợp nhất", pipeline: "kiểm tra toàn hệ thống", QaRepairStarted: "sau kiểm thử",
  PipelineRepairStarted: "khi tích hợp", UxRepairStarted: "giao diện", FindingRepairStarted: "theo góp ý đánh giá",
  AccRepairStarted: "sau nghiệm thu", source: "nguồn", version: "bản" };
const phaseText = phase => phaseNames[phase] ?? phase;
const costText = row => (row.unmetered_turns && !row.minutes ? "—" : duration(row.minutes * 60)) + " · " + metered(row, "total_tokens") + " token";

export function criterionText(key, item) {
  // A short label in tables; `unmeasured` and the run's own tab give the full reason.
  if (item.status !== "measured") return html`<span title="${item.detail}">${statuses[item.status]}</span>`;
  const v = item.value;
  switch (key) {
    case "ac_pass": return `${number(v.passed)}/${number(v.total)} (${number(v.rate * 100)}%)`;
    case "ambiguity": return [number(v.questions - v.not_asked) + " câu", v.recommended && "chọn theo đề xuất " + number(v.recommended),
      v.owner_written && "tự trả lời " + number(v.owner_written), v.unanswered && "chưa trả lời " + number(v.unanswered),
      v.not_asked && number(v.not_asked) + " câu khác không cần hỏi"].filter(Boolean).join(" · ");
    case "g15_blocked": return number(v.count) + " lệnh" + (v.execution_only ? " (chỉ đếm ở Thực thi)" : "");
    case "cost": return costText(v);
    case "owner_interventions": return number(v.count) + " lần";
  }
}

const measuredKeys = runs => Object.keys(criteria).filter(k => runs.some(r => r.criteria[k].status === "measured"));

// A criterion that no run has a number for would be an empty column: one line with its reason instead.
function unmeasured(runs) {
  const missing = Object.keys(criteria).filter(k => runs.every(r => r.criteria[k].status !== "measured"));
  return missing.length ? html`<div class="eval-missing"><strong>Chưa có số liệu</strong><ul>${missing.map(k =>
    html`<li>${criteria[k]}: ${[...new Set(runs.map(r => r.criteria[k].detail))].join(" ")}</li>`)}</ul></div>` : "";
}

function modelCosts(runs) {
  const models = runs.map(r => r.criteria.cost.value?.by_model ?? {});
  const names = [...new Set(models.flatMap(m => Object.keys(m)))].sort();
  return table("Chi phí theo mô hình", ["Mô hình", ...runs.map(r => r.run_id)], names.map(name => [name, ...models.map(m =>
    Object.hasOwn(m, name) ? costText(m[name]) : "—")]));
}

function valueText(value) {
  if (value == null) return "—";
  if (typeof value === "number") return number(value);
  if (typeof value === "boolean") return value ? "Có" : "Không";
  if (typeof value === "object") return Object.entries(value).map(([k, v]) => (parts[k] ?? phaseText(k)) + ": " + valueText(v)).join(" · ") || "0";
  return value;
}

export function comparisonPanel(result) {
  const { factors, notes, runs } = result;
  const ids = runs.map(r => r.run_id);
  const differences = (title, items) => table(title, ["Loại", "Tên", "Giai đoạn", ...ids], items.map(f =>
    [kinds[f.kind], f.kind === "phase_missing" ? phaseText(f.name) : f.name, f.phases.map(phaseText).join(", "), ...ids.map(id => valueText(f.values[id]))]));
  const where = " (xét ở giai đoạn " + result.phases.map(phaseText).join(", ") + ")";
  const banner = !result.phases.length ? "Các lần chạy này không có giai đoạn chung để so." :
    !result.single_factor ? `Các lần chạy khác nhau ${number(factors.length)} yếu tố${where}, nên chưa biết chênh lệch do yếu tố nào.` :
    factors.length ? `Chỉ khác một yếu tố${where}: ${kinds[factors[0].kind]} · ${factors[0].name}` :
      `Các lần chạy giống nhau về phiên bản Harness, mô hình, cấu hình và prompt${where}.`;
  return html`<section class="sheet" id="eval-compare"><h2>So sánh ${number(runs.length)} lần chạy</h2>
    <p class="config-banner ${result.single_factor && result.phases.length ? "" : "warn"}">${banner}</p>
    ${table("Bảng điểm cạnh nhau", ["Tiêu chí", ...ids], measuredKeys(runs).map(key => [criteria[key], ...runs.map(r => criterionText(key, r.criteria[key]))]))}
    ${unmeasured(runs)}
    <h3>Chi phí theo mô hình</h3>${modelCosts(runs)}
    <h3>Yếu tố khác nhau</h3>${factors.length ? differences("Yếu tố khác nhau", factors) : html`<p>Không có.</p>`}
    ${notes.length ? html`<details data-keep="eval-notes"><summary>Khác biệt không tính là yếu tố (${number(notes.length)})</summary>
      ${differences("Khác biệt không tính là yếu tố", notes)}</details>` : ""}</section>`;
}

export function evalList(runs, selected) {
  return html`<form id="eval-list" class="sheet"><h2>Các lần chạy</h2>
    ${runs.length ? table("Bảng điểm các lần chạy", ["Lần chạy", ...measuredKeys(runs).map(k => criteria[k]), "So sánh"], runs.map(r =>
      [html`<a href="${href(r.run_id, "eval")}">${r.run_id}</a><small>${statusLabel(r.status)}</small>`,
        ...measuredKeys(runs).map(k => criterionText(k, r.criteria[k])),
        r.versioned ? html`<label class="eval-pick"><input type="checkbox" name="run" value="${r.run_id}" aria-label="So sánh ${r.run_id}"
          ${selected.includes(r.run_id) ? "checked" : ""}></label>` : html`<small>Không so được</small>`])) : empty("Chưa có lần chạy nào.")}
    <div class="eval-actions"><button type="submit" class="primary" disabled>So sánh (0)</button><small>Chọn từ 2 đến 6 lần chạy.${
      runs.every(r => r.versioned) ? "" : " Lần chạy trước 16-12 không lưu phiên bản Harness, cấu hình và prompt nên không so được."}</small></div>
    ${runs.length ? unmeasured(runs) : ""}</form>`;
}

export async function evalPage(ctx) {
  const { runs } = await ctx.json("/eval/runs");
  const cases = [...new Set(runs.map(r => r.use_case))];
  const uc = ctx.params.get("use_case") ?? cases[0];
  if (uc && !cases.includes(uc)) cases.push(uc);
  const comparison = ctx.params.get("compare");
  const ids = comparison?.split(",") ?? [];
  ctx.show("heading", html`<h1>Đánh giá các lần chạy</h1><p>So chi phí và chất lượng giữa các lần chạy của cùng một use case. Chi phí là thời gian agent làm việc, không gồm lúc chờ chủ dự án.</p>`);
  ctx.show("controls", html`<label class="filter">Use case<select id="eval-uc">${cases.map(c =>
    html`<option value="${c}" ${c === uc ? "selected" : ""}>${c}</option>`)}</select></label>`);
  const list = evalList(runs.filter(r => r.use_case === uc), ids);
  let panel = "", message = "";
  if (comparison != null) {
    try {
      const result = await ctx.json("/eval/compare?" + new URLSearchParams({ runs: comparison }));
      if (result.use_case !== uc) throw new Error("Các lần chạy đã chọn thuộc use case khác.");
      panel = comparisonPanel(result);
    } catch (err) {
      ctx.check();
      message = err.message;
    }
  }
  ctx.show("content", html`${panel}${list}`);
  const form = document.getElementById("eval-list");
  const button = form.querySelector("button");
  const selected = () => [...form.querySelectorAll("input:checked:enabled")].map(el => el.value);
  function update() {
    const n = selected().length;
    button.textContent = "So sánh (" + number(n) + ")";
    button.disabled = n < 2 || n > 6;
  }
  update();
  form.onchange = update;
  form.onsubmit = e => {
    e.preventDefault();
    if (!button.disabled) location.hash = "#/eval?" + new URLSearchParams({ use_case: uc, compare: selected().join(",") });
  };
  document.getElementById("eval-uc").onchange = e => { location.hash = "#/eval?" + new URLSearchParams({ use_case: e.target.value }); };
  return message;
}

const diagnostics = {
  requirement: { reviews: "Lượt đánh giá", needs_fix: "Lần đánh giá yêu cầu sửa", revisions: "Lần sửa" },
  design: { drafts: "Bản nháp", revisions: "Lần sửa", findings: "Góp ý phải sửa" },
  plan: { planner_attempts: "Lượt của agent lập kế hoạch" },
  execution: { fix_requests: "Yêu cầu sửa", repairs: "Lượt sửa", findings: "Góp ý khi đánh giá",
    gate_failures: "Lần không qua kiểm tra", flaky_reruns: "Lượt chạy lại vì kết quả chập chờn", long_turns: "Cảnh báo lượt quá dài",
    stops: "Lần agent dừng", memory_wait_seconds: "Giây chờ bộ nhớ", browser_wait_seconds: "Giây chờ trình duyệt" },
};

export function evalTab(card) {
  const scores = card.criteria;
  const ac = scores.ac_pass.value, owner = scores.owner_interventions.value;
  const codes = Object.entries(owner?.codes ?? {}).sort(([, a], [, b]) => b - a);
  const present = Object.keys(diagnostics).filter(phase => card.diagnostics[phase] != null);
  return html`<section class="sheet" id="eval-card"><h2>Điểm đánh giá</h2>
    ${card.versioned ? "" : html`<p>Lần chạy này có trước 16-12, không lưu phiên bản Harness, cấu hình và prompt nên không so được với lần khác.</p>`}
    ${table("Điểm đánh giá", ["Tiêu chí", "Kết quả", "Cách tính"], measuredKeys([card]).map(k =>
      [criteria[k], html`<strong>${criterionText(k, scores[k])}</strong>`, scores[k].detail]))}
    ${ac ? html`<p>Phép kiểm đạt: ${number(ac.checks_passed)}/${number(ac.checks_total)} · Tiêu chí chưa đạt: ${ac.failed.join(", ") || "không có"}</p>` : ""}
    ${unmeasured([card])}
    ${scores.cost.value ? html`<h3>Chi phí theo mô hình</h3>${modelCosts([card])}` : ""}
    ${codes.length ? html`<details data-keep="eval-codes"><summary>Các lần chạy tiếp, làm lại (${number(owner.count)})</summary>
      ${table("Các lần chạy tiếp, làm lại", ["Loại", "Số lần"], codes.map(([code, count]) => [commandLabel(code), number(count)]))}</details>` : ""}</section>
    ${present.length ? html`<section class="sheet" id="eval-diagnostics"><h2>Số đo theo giai đoạn</h2>${present.map(phase => html`<h3>${phaseNames[phase]}</h3>
      ${phase === "execution" ? html`<p>Không tính phần nhật ký đã cất đi mỗi khi làm lại giai đoạn này.</p>` : ""}
      ${table(phaseNames[phase], ["Số đo", "Giá trị"], Object.entries(diagnostics[phase]).map(([k, label]) => [label, valueText(card.diagnostics[phase][k])]))}`)}</section>` : ""}`;
}
