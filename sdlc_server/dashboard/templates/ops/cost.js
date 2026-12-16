import { empty, html, metered, number, shortage, table } from "./format.js";

export function costSections(data) {
  const sections = [
    ["Tổng chi phí", [["Toàn run", data.total]]],
    ["Theo model", Object.entries(data.by_model)],
    ["Theo model và effort", data.by_model_effort.map(r => [[r.model, r.effort].join(" / "), r])],
    ["Theo vai", Object.entries(data.by_role)],
    ["Theo phase", Object.entries(data.by_phase)],
  ];
  if (data.mismatch) sections.splice(1, 0, ["Số đo Phase 4 không khớp", [
    ["Sự kiện Codex", data.mismatch.events], ["Báo cáo S6", data.mismatch.metrics]]]);
  return sections;
}

export function cost(data) {
  const columns = ["Nhóm", "Lượt", "Phút", "Input", "Cached input", "Output", "Reasoning", "Tổng token"];
  return html`${costSections(data).map(([name, group]) => html`<section class="sheet">
    <h2 class="${name.includes("không khớp") ? "warn" : ""}">${name}</h2>
    ${group.length ? table(name, columns, group.map(([label, row]) => [
      html`${label}<small class="warn">${shortage(row)}</small>`,
      number(row.turns),
      ...["minutes", "prompt_tokens", "cached_input_tokens", "completion_tokens", "reasoning_output_tokens", "total_tokens"]
        .map(k => metered(row, k)),
    ])) : empty("Chưa có số đo.")}</section>`)}`;
}
