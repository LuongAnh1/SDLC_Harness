// Vietnamese names for the codes Harness stores. An unknown code is shown as it is, never hidden.
export const phaseNames = { requirement: "Làm rõ yêu cầu", design: "Thiết kế", plan: "Lập kế hoạch", execution: "Thực thi" };

const statuses = {
  requirement_drafting: "Giai đoạn làm rõ yêu cầu", requirement_paused: "Tạm dừng ở bước yêu cầu",
  waiting_requirement_clarification: "Chờ trả lời câu hỏi", waiting_requirement_approval: "Chờ duyệt bản yêu cầu",
  design_investigating: "Giai đoạn thiết kế", design_paused: "Tạm dừng ở bước thiết kế", design_blocked: "Thiết kế bị dừng",
  waiting_design_approval: "Chờ duyệt thiết kế", implementation_planning: "Giai đoạn lập kế hoạch",
  implementation_plan_step_review_required: "Tạm dừng ở bước kế hoạch",
  waiting_implementation_plan_review: "Chờ duyệt kế hoạch", hoc_executing: "Giai đoạn thực thi",
  waiting_hoc_base_review: "Chờ duyệt phần nền", waiting_hoc_execution_review: "Chờ duyệt kết quả cuối",
  hoc_execution_approved: "Đã hoàn thành", blocked: "Bị dừng vì lỗi", failed: "Thất bại", cancelled: "Đã đóng",
};
export const statusLabel = status => statuses[status] ?? status ?? "—";

const stages = { S0: "Chuẩn bị", S1: "Viết phần nền", S2: "Kiểm phần nền", S3: "Các agent viết mã song song", S4: "Tích hợp",
  S5: "Đánh giá toàn bộ thay đổi", SQ: "Kiểm thử theo tiêu chí", SA: "Nghiệm thu độc lập", SU: "Xem lại giao diện", S6: "Báo cáo" };
export const stageLabel = stage => stages[stage] ?? stage;

const checkpoints = { requirement_clarification: "trả lời câu hỏi", requirement_approval: "duyệt bản yêu cầu",
  design_approval: "duyệt thiết kế", implementation_plan_review: "duyệt kế hoạch", hoc_base_review: "duyệt phần nền",
  hoc_execution_review: "duyệt kết quả cuối" };
export const checkpointLabel = type => checkpoints[type] ?? "duyệt " + (type ?? "bước này");

const commands = { start_or_get_run: "Tạo lần chạy", answer_markdown_questions: "Gửi câu trả lời", approve_checkpoint: "Duyệt",
  continue_run: "Chạy tiếp", resume_execution: "Mở lại thực thi", restart_execution: "Làm lại phần thực thi",
  restart_plan: "Lập lại kế hoạch", rerun_qa: "Chạy lại kiểm thử", rerun_qa_review: "Chấm lại kiểm thử",
  rerun_ux: "Chạy lại phần giao diện", adjust_budget: "Đổi giới hạn sửa", acceptance_lane: "Nghiệm thu độc lập",
  cancel_run: "Đóng lần chạy", reopen_run: "Mở lại lần chạy", interrupted_resume: "Chạy tiếp sau khi bị ngắt" };
export const commandLabel = command => commands[command?.replaceAll("-", "_")] ?? command;

const budgets = { hoc_qa_repairs: "Sửa sau kiểm thử", hoc_integration_repairs: "Sửa khi tích hợp", hoc_ux_repairs: "Sửa giao diện" };
export const budgetLabel = id => budgets[id] ?? id;

// In the order Harness uses them.
const prompts = { "requirement_markdown_draft.md": "Viết bản yêu cầu", "requirement_markdown_review.md": "Đánh giá bản yêu cầu",
  "requirement_markdown_revise.md": "Sửa bản yêu cầu theo góp ý", "requirement_markdown_questions.md": "Soạn câu hỏi cho chủ dự án",
  "requirement_markdown_answers.md": "Đưa câu trả lời vào bản yêu cầu", "requirement_markdown_answer_review.md": "Đánh giá bản đã cập nhật",
  "requirement_markdown_answer_revise.md": "Sửa bản đã cập nhật", "requirement_json_conversion.md": "Chuyển yêu cầu thành dữ liệu truy vết",
  "design_markdown_draft.md": "Viết bản thiết kế", "design_review_common.md": "Đánh giá bản thiết kế",
  "design_json_conversion.md": "Chuyển thiết kế thành dữ liệu truy vết", "hoc_planner.md": "Lập kế hoạch" };
export const promptLabel = id => prompts[id] ?? id;
export function promptOrder(a, b) {
  const place = id => (Object.keys(prompts).indexOf(id) + 1) || Infinity;
  return place(a.id) === place(b.id) ? 0 : place(a.id) - place(b.id);
}

const counts = { uc_clauses: "Mệnh đề của use case", acceptance_criteria: "Tiêu chí chấp nhận", implied_obligations: "Yêu cầu suy ra thêm",
  questions: "Câu hỏi", decisions: "Quyết định", units: "Đơn vị thiết kế", design_decisions: "Quyết định thiết kế",
  scenario_paths: "Luồng tình huống", agent_decisions: "Quyết định agent tự chọn", base_units: "Đơn vị ở phần nền", groups: "Nhóm việc",
  integration_units: "Đơn vị tích hợp", reliance_kept: "Phụ thuộc giữ lại", reliance_dropped: "Phụ thuộc bỏ đi" };
export const countLabel = key => counts[key] ?? key;

const operations = { queued: "Đang xếp hàng", running: "Đang chạy", succeeded: "Xong", failed: "Lỗi", interrupted: "Bị ngắt" };
export const operationLabel = status => operations[status] ?? status;

export function roleLabel(role = "") {
  const name = (role ?? "").replace(/^phase-/, "");
  if (name.startsWith("reviewer-scope")) return "Agent xét phạm vi";
  if (name.startsWith("reviewer") || name === "acceptance-reviewer") return "Agent đánh giá";
  if (name.startsWith("agent-")) return "Agent " + name.slice(6);
  if (name.startsWith("acceptance")) return "Agent nghiệm thu";
  if (name.startsWith("qa")) return "Agent kiểm thử";
  return { refiner: "Agent soạn yêu cầu", designer: "Agent thiết kế", planner: "Agent lập kế hoạch", base: "Agent phần nền",
    integration: "Agent tích hợp", ux: "Agent giao diện" }[name] ?? "Agent " + name;
}

// step: [what the agent is doing, what it has done]
const steps = {
  requirement_draft: ["đang đọc mã nguồn và viết bản yêu cầu đầu tiên", "Viết xong bản yêu cầu đầu tiên"],
  requirement_review: ["đang kiểm tra bản yêu cầu", "Đánh giá bản yêu cầu"],
  requirement_revise: ["đang sửa bản yêu cầu theo góp ý", "Sửa xong bản yêu cầu theo góp ý"],
  requirement_questions: ["đang soạn câu hỏi cho chủ dự án", "Soạn xong câu hỏi cho chủ dự án"],
  requirement_answers: ["đang đưa câu trả lời vào bản yêu cầu", "Đưa xong câu trả lời vào bản yêu cầu"],
  requirement_answer_review: ["đang kiểm tra bản yêu cầu đã cập nhật", "Đánh giá bản yêu cầu đã cập nhật"],
  requirement_answer_revise: ["đang sửa bản yêu cầu đã cập nhật", "Sửa xong bản yêu cầu đã cập nhật"],
  requirement_json: ["đang chuyển bản yêu cầu thành dữ liệu truy vết", "Chuyển xong bản yêu cầu thành dữ liệu truy vết"],
  design_draft: ["đang đọc mã nguồn và viết bản thiết kế", "Viết xong bản thiết kế"],
  design_json: ["đang chuyển thiết kế thành dữ liệu truy vết", "Chuyển xong thiết kế thành dữ liệu truy vết"],
};
export const doing = turn => steps[turn.step]?.[0] ?? "đang làm việc";
export const done = turn => steps[turn.step]?.[1] ?? "Xong một lượt";
