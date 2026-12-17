import { empty, href, html, metered, number, table } from "./format.js";

const criteria = {
  ac_pass: "AC", existing_tests_broken: "Test có sẵn hỏng", ambiguity: "Điểm mơ hồ",
  g15_blocked: "G15", cost: "Chi phí", owner_interventions: "Can thiệp",
};
const statuses = { measured: "Đã đo", pending: "Chưa có kết quả", not_scored: "Không chấm", no_source: "Chưa có nguồn đo" };
const kinds = { harness: "Harness", model: "Model", config: "Cấu hình", prompt: "Prompt",
  prompt_source: "Nguồn hoặc phiên bản prompt", prompt_only_one: "Prompt thiếu ở một số bản kê",
  config_only_one: "Trường cấu hình thiếu ở một số bản kê", phase_missing: "Phase thiếu bản kê" };

export function criterionText(key, item) {
  // A short label in tables; the run's Eval tab shows the full reason.
  if (item.status !== "measured") return html`<span title="${item.detail}">${statuses[item.status]}</span>`;
  const v = item.value;
  switch (key) {
    case "ac_pass": return `${number(v.passed)}/${number(v.total)} AC (${number(v.rate * 100)}%)`;
    case "ambiguity": return `${number(v.questions)} câu · owner viết ${number(v.owner_written)} · chọn đề xuất ${number(v.recommended)} · chưa trả lời ${number(v.unanswered)}`;
    case "g15_blocked": return number(v.count) + " lệnh";
    case "cost": return metered(v, "minutes") + " phút · " + metered(v, "total_tokens") + " token";
    case "owner_interventions": return number(v.count) + " lần";
  }
}

function modelCosts(runs) {
  const models = runs.map(r => r.criteria.cost.value?.by_model ?? {});
  const names = [...new Set(models.flatMap(m => Object.keys(m)))].sort();
  return table("Chi phí theo model", ["Model", ...runs.map(r => r.run_id)], names.map(name => [name, ...models.map(m =>
    Object.hasOwn(m, name) ? metered(m[name], "minutes") + " phút · " + metered(m[name], "total_tokens") + " token" : "—")]));
}

function valueText(value) {
  if (value == null) return "—";
  if (typeof value === "number") return number(value);
  if (typeof value === "boolean") return value ? "Có" : "Không";
  if (typeof value === "object") return Object.entries(value).map(([k, v]) => k + ": " + valueText(v)).join(" · ") || "0";
  return value;
}

export function comparisonPanel(result) {
  const { factors, notes, runs } = result;
  const ids = runs.map(r => r.run_id);
  function differences(title, items) {
    return html`<section class="sheet"><h3>${title}</h3>${items.length ? table(title, ["Loại", "Tên", "Phase", ...ids],
      items.map(f => [kinds[f.kind], f.name, f.phases.join(", "), ...ids.map(id => valueText(f.values[id]))])) : empty("Không có.")}</section>`;
  }
  const banner = !result.single_factor ? "Khác " + number(factors.length) + " yếu tố: không phải so một yếu tố." :
    factors.length ? "So một yếu tố: " + factors[0].kind + " " + factors[0].name : "Các run cùng phiên bản";
  return html`<p class="config-banner ${result.single_factor ? "" : "warn"}">${banner}</p>
    <p>Phase có thể so: ${result.phases.join(", ") || "Không có phase chung"}.</p>
    ${differences("Yếu tố khác nhau", factors)}${differences("Khác biệt không tính", notes)}
    <section class="sheet"><h3>Bảng điểm cạnh nhau</h3>${table("Bảng điểm cạnh nhau", ["Tiêu chí", ...ids],
      Object.entries(criteria).map(([key, label]) => [label, ...runs.map(r => criterionText(key, r.criteria[key]))]))}</section>
    <section class="sheet"><h3>Chi phí theo model</h3>${modelCosts(runs)}</section>`;
}

export function evalList(runs, selected) {
  return html`<form id="eval-list" class="sheet"><h2>Run theo use case</h2>
    ${runs.length ? table("Bảng điểm các run", ["Run", "Trạng thái", "Phiên bản", ...Object.values(criteria), "So sánh"], runs.map(r =>
      [html`<a href="${href(r.run_id, "eval")}">${r.run_id}</a>`, r.status, r.versioned ? "Có bản kê" : "Không rõ phiên bản",
        ...Object.keys(criteria).map(k => criterionText(k, r.criteria[k])),
        html`<input type="checkbox" name="run" value="${r.run_id}" aria-label="So sánh ${r.run_id}"
          ${r.versioned ? "" : "disabled"} ${r.versioned && selected.includes(r.run_id) ? "checked" : ""}>`])) : empty("Chưa có run cho use case này.")}
    <button type="submit" class="primary" disabled>So sánh (0)</button></form>`;
}

export async function evalPage(ctx) {
  const { runs } = await ctx.json("/eval/runs");
  const cases = [...new Set(runs.map(r => r.use_case))];
  const uc = ctx.params.get("use_case") ?? cases[0];
  if (uc && !cases.includes(uc)) cases.push(uc);
  const comparison = ctx.params.get("compare");
  const ids = comparison?.split(",") ?? [];
  ctx.show("heading", html`<h1>Eval</h1><p>Điểm AC chỉ cho run bật luồng nghiệm thu. Chi phí là token và phút theo model. Chỉ so run có bản kê.</p>`);
  ctx.show("controls", html`<label class="filter">Use case<select id="eval-uc">${cases.map(c =>
    html`<option value="${c}" ${c === uc ? "selected" : ""}>${c}</option>`)}</select></label>`);
  const list = evalList(runs.filter(r => r.use_case === uc), ids);
  let panel = "", message = "";
  if (comparison != null) {
    try {
      const result = await ctx.json("/eval/compare?" + new URLSearchParams({ runs: comparison }));
      if (result.use_case !== uc) throw new Error("Các run đã chọn thuộc use case khác.");
      panel = comparisonPanel(result);
    } catch (err) {
      ctx.check();
      message = err.message;
    }
  }
  ctx.show("content", html`${list}${panel}`);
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
  requirement: ["Requirement", { reviews: "Lượt review", needs_fix: "Review yêu cầu sửa", revisions: "Lần sửa" }],
  design: ["Design", { drafts: "Bản nháp", revisions: "Lần sửa", findings: "Finding cần sửa" }],
  plan: ["Plan", { planner_attempts: "Lượt Planner" }],
  execution: ["Thực thi", { fix_requests: "Yêu cầu sửa theo loại", repairs: "Lượt sửa theo loại", findings: "Finding theo review",
    gate_failures: "Gate trượt", flaky_reruns: "Lượt chạy lại vì flaky", long_turns: "Cảnh báo lượt dài", stops: "Lần dừng",
    memory_wait_seconds: "Giây chờ RAM", browser_wait_seconds: "Giây chờ trình duyệt" }],
};

export function evalTab(card) {
  const scores = card.criteria;
  const ac = scores.ac_pass.value, owner = scores.owner_interventions.value;
  return html`<section class="sheet"><h2>Eval · ${card.versioned ? "Có bản kê" : "Không rõ phiên bản"}</h2>
    ${table("Sáu tiêu chí", ["Tiêu chí", "Trạng thái", "Giá trị", "Nguồn/lý do"], Object.entries(criteria).map(([k, label]) => {
      const item = scores[k];
      return [label, statuses[item.status], item.status === "measured" ? criterionText(k, item) : "—", item.detail];
    }))}
    ${ac ? html`<p>Check qua: ${number(ac.checks_passed)}/${number(ac.checks_total)} · AC trượt: ${ac.failed.join(", ") || "Không có"}</p>` : ""}
    ${owner ? html`<h3>Can thiệp theo mã</h3>${table("Can thiệp theo mã", ["Mã", "Số lần"],
      Object.entries(owner.codes).sort(([a], [b]) => a.localeCompare(b)).map(([code, count]) => [code, number(count)]))}` : ""}
    ${scores.cost.value ? html`<h3>Chi phí theo model</h3>${modelCosts([card])}` : ""}</section>
    <h2>Số đo chẩn đoán</h2>${Object.entries(diagnostics).map(([phase, [title, labels]]) => {
      const data = card.diagnostics[phase];
      return html`<section class="sheet"><h3>${title}</h3>${phase === "execution" ? html`<p>Journal đã cất vào audit khi restart không tính.</p>` : ""}
        ${data == null ? empty("Không có dữ liệu") : table(title, ["Số đo", "Giá trị"],
          Object.entries(labels).map(([k, label]) => [label, valueText(data[k])]))}</section>`;
    })}`;
}
