"""Mô tả các trạng thái công khai của run và lệnh hợp lệ tại mỗi trạng thái.

CLI, dịch vụ và dashboard dùng chung các nút trong `NODES`. Mỗi nút cho biết
phase, loại công việc, lệnh tiếp tục và checkpoint mà owner có thể duyệt.

    State → `node_for_run` → `node_for` → nút hiện tại
    `dashboard_workflow` → ánh xạ phase và trạng thái sang công đoạn hiển thị

Run thiếu dấu nhận diện luồng hoặc trạng thái không có trong bảng có thể trả về
`None`. Run bị chặn trong Phase 4 có đường tiếp tục riêng."""

from __future__ import annotations

from dataclasses import dataclass

HOC_REQUIREMENT = "HocRequirementWorkflow"
HOC_DESIGN = "HocDesignWorkflow"
HOC_PLAN = "HocPlanWorkflow"

PHASE_HOC = "HocExecutionWorkflow"

KINDS = ("generate", "human", "step_review", "running", "blocked", "terminal")


@dataclass(frozen=True)
class Route:
    handler: str
    when: tuple[str, ...] = ()


@dataclass(frozen=True)
class StepReview:
    workflow: str
    argument: str
    method: str
    # Phase 2 only enables designer review when the caller sends review arguments.
    always_enabled: bool = True


@dataclass(frozen=True)
class Approval:
    workflow: str
    method: str


@dataclass(frozen=True)
class Node:
    status: str
    phase: str
    stage: str
    kind: str
    workflow: str = ""
    continue_routes: tuple[Route, ...] = ()
    approve: Approval | None = None
    step_review: StepReview | None = None
    rerun_qa: bool = False


def _running(status: str, stage: str, phase: str = "", resume: tuple[str, str] = ("", "")) -> Node:
    workflow, handler = resume
    return Node(
        status=status,
        phase=phase or stage,
        stage=stage,
        kind="running",
        workflow=workflow,
        continue_routes=(Route(handler),) if handler else (),
    )


def _step_review(status: str, stage: str, review: StepReview) -> Node:
    return Node(status=status, phase=stage, stage=stage, kind="step_review", workflow=review.workflow, step_review=review)


APPROVAL_REFUSALS = {
    "waiting_requirement_clarification": (
        "requirement_approval_blocked",
        "Requirement approval is blocked until all blocking clarification questions are resolved.",
    ),
}

# Dashboard stages in pipeline order; the dashboard falls back to `PHASE_STAGES` for a blocked run.
STAGES = (
    ("requirement", "Requirement"),
    ("design", "Design"),
    ("plan", "Implementation Plan"),
    ("execution", "H-OC Execution"),
)


NODES = (
    Node("requirement_drafting", "requirement_drafting", "requirement", "generate", HOC_REQUIREMENT,
         (Route("continue_requirement_run"),)),
    Node("requirement_paused", "requirement_drafting", "requirement", "generate", HOC_REQUIREMENT,
         (Route("continue_requirement_run"),)),
    Node("waiting_requirement_clarification", "requirement_clarification", "requirement", "human", HOC_REQUIREMENT),
    Node("waiting_requirement_approval", "waiting_requirement_approval", "requirement", "human", HOC_DESIGN,
         approve=Approval(HOC_DESIGN, "approve_checkpoint")),
    Node("failed", "requirement_drafting", "requirement", "terminal", HOC_REQUIREMENT),
    _running("design_investigating", "design", phase="design_investigating", resume=(HOC_DESIGN, "continue_design")),
    Node("design_paused", "design_investigating", "design", "step_review", HOC_DESIGN,
         step_review=StepReview(HOC_DESIGN, "designer_step_review", "continue_design", always_enabled=False)),
    Node("design_blocked", "design_investigating", "design", "blocked", HOC_DESIGN),
    Node("waiting_design_approval", "design_review", "design", "human", HOC_PLAN,
         approve=Approval(HOC_PLAN, "approve_design_checkpoint")),
    _running("implementation_planning", "plan", phase="implementation_planning",
             resume=(HOC_PLAN, "continue_implementation_plan_step_review")),
    _step_review("implementation_plan_step_review_required", "plan",
                 StepReview(HOC_PLAN, "plan_step_review", "continue_implementation_plan_step_review")),
    Node("waiting_implementation_plan_review", "implementation_planning", "plan", "human", PHASE_HOC,
         approve=Approval(PHASE_HOC, "approve_plan_checkpoint")),
    _running("hoc_executing", "execution", phase="hoc_execution", resume=(PHASE_HOC, "continue_execution")),
    Node("waiting_hoc_base_review", "hoc_execution", "execution", "human", PHASE_HOC,
         (Route("continue_execution"),), approve=Approval(PHASE_HOC, "approve_base_checkpoint")),
    Node("waiting_hoc_execution_review", "hoc_execution", "execution", "human", PHASE_HOC,
         (Route("continue_execution"),), approve=Approval(PHASE_HOC, "approve_final_checkpoint"), rerun_qa=True),
    Node("hoc_execution_approved", "hoc_execution", "execution", "terminal", PHASE_HOC, (Route("continue_execution"),),
         rerun_qa=True),
    Node("blocked", "", "", "blocked", HOC_PLAN),
)
NODES_BY_STATUS = {node.status: node for node in NODES}
PHASE_STAGES = {node.phase: node.stage for node in NODES if node.phase}


def node_for_run(state: dict[str, object]) -> Node | None:
    status = str(state.get("status") or "")
    if not state.get("requirement_opencode_flow"):
        return None
    if status == "blocked" and state.get("current_phase") == "hoc_execution":
        return Node(status, "hoc_execution", "execution", "blocked", PHASE_HOC, (Route("continue_execution"),))
    return node_for(status)


def node_for(status: str) -> Node | None:
    return NODES_BY_STATUS.get(status)


def dashboard_workflow() -> dict[str, object]:
    """Dashboard nodes and lookups, derived from the graph so new stages never go missing."""

    return {
        "nodes": [{"id": stage_id, "label": label} for stage_id, label in STAGES],
        "phase_nodes": dict(PHASE_STAGES),
        "status_nodes": {node.status: node.stage for node in NODES if node.stage},
    }
