"""Nhận quyết định duyệt Design và lập checkpoint cho Plan.

`HocPlanWorkflow` dùng Design đã ghim để bắt đầu chia task. Owner có thể xem
lại lượt Planner hoặc yêu cầu làm lại Plan qua các lệnh của workflow.

    `approve_design_checkpoint` → `_start_hoc_plan` → `_run_hoc_plan`
        → nếu cần xem lại → `_pause_for_plan_step_review`
        → `_finish_hoc_plan` → `waiting_implementation_plan_review`

Plan được lưu cùng báo cáo để owner duyệt trước khi bắt đầu thực thi."""

from __future__ import annotations

import json

from ...core.config import Settings
from ...workers.phase import require_phase_worker_pin
from ...core.errors import HarnessError
from ...storage.runtime import RuntimeStore, utc_now_iso
from ...core.run_state import (
    IMPLEMENTATION_PLAN_CONTRACT_STATE_KEY,
)
from ...core.coerce import dict_value as _dict_value
from ...workers.step_review import LlmStepReviewRequired
from ...workspaces import RunWorkspaceManager
from ..acceptance.lane import pin_design_input, start_design_lane
from .flow import PLAN_FLOW_VERSION, run_plan_graph


# In-progress plan statuses; finding one under the run lock means the plan run was killed (graph `running` nodes).
_INTERRUPTED_PLAN_STATUSES = {
    "implementation_planning",
    "implementation_plan_validating",
    "implementation_plan_repairing",
    "implementation_plan_revalidating",
}

class PlanWorkflowState:
    def __init__(
        self,
        settings: Settings,
        *,
        plan_step_review: dict[str, object] | None = None,
    ):
        self.settings = settings
        self.store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)
        self.plan_step_review = {
            "enabled": settings.implementation_plan_step_review_enabled,
            "review_input": settings.implementation_plan_step_review_input_enabled,
            "review_output": settings.implementation_plan_step_review_output_enabled,
            **dict(plan_step_review or {}),
        }
        self.workspace_manager = RunWorkspaceManager(settings)

    def _status_response(self, state: dict[str, object], *, created_new_run: bool) -> dict[str, object]:
        return {
            "ok": True,
            "created_new_run": created_new_run,
            "source_ref": state.get("source_ref"),
            "run_id": state.get("run_id"),
            "current_phase": state.get("current_phase"),
            "status": state.get("status"),
            "latest_artifacts": state.get("latest_artifacts", {}),
            "pending_checkpoint": state.get("pending_checkpoint"),
            "pending_step_review": state.get("pending_step_review"),
            "allowed_next_actions": state.get("allowed_next_actions", []),
            "last_sync": state.get("last_sync"),
            "last_error": state.get("last_error"),
            "quality_reports": state.get("quality_reports", {}),
            "workspace": state.get("workspace"),
            "summary_for_user": state.get("summary_for_user"),
            "llm": state.get("llm"),
            "requirement_contract_version": state.get("requirement_contract_version", "v2"),
            "implementation_plan_contract_version": state.get(IMPLEMENTATION_PLAN_CONTRACT_STATE_KEY),
        }

    def _pause_for_plan_step_review(
        self,
        *,
        run_id: str,
        progress: dict[str, object],
    ) -> dict[str, object]:
        state = self.store.read_state(run_id)
        actions = ["continue_run", "get_status", "cancel_run"]
        if not state.get("plan_opencode_flow"):
            actions.insert(1, "revalidate_design")
        state.update(
            {
                "updated_at": utc_now_iso(),
                "current_phase": "implementation_planning",
                "status": "implementation_plan_step_review_required",
                "pending_checkpoint": None,
                "pending_step_review": progress,
                "implementation_plan_step_review": {
                    "enabled": True,
                    "review_input": bool(self.plan_step_review.get("review_input", True)),
                    "review_output": bool(self.plan_step_review.get("review_output", True)),
                },
                "allowed_next_actions": actions,
                "last_error": None,
                "summary_for_user": (
                    f"Phase 3 paused for LLM exchange review: {progress.get('call_id')}."
                ),
            }
        )
        self.store.write_state(state)
        return self._status_response(state, created_new_run=False)


    def _resume_plan_review(self, state: dict[str, object], run_id: str) -> None:
        pinned_review = state.get("implementation_plan_step_review")
        status = str(state.get("status") or "")
        # A plan run killed mid-way leaves an in-flight status: plan again from the frozen inputs; with review on,
        # approved exchanges replay identically.
        interrupted = status in _INTERRUPTED_PLAN_STATUSES
        if status != "implementation_plan_step_review_required" and not interrupted:
            raise HarnessError(
                "implementation_plan_step_review_not_pending",
                f"Run has no pending Phase 3 step review: {run_id}",
                run_id=run_id,
            )
        if isinstance(pinned_review, dict):
            decision = {
                key: self.plan_step_review[key]
                for key in ("call_id", "decision", "note")
                if self.plan_step_review.get(key) is not None
            }
            self.plan_step_review = {**pinned_review, **decision, "enabled": True}

class HocPlanWorkflow(PlanWorkflowState):

    def approve_design_checkpoint(self, *, run_id: str, checkpoint_id: str | None = None) -> dict[str, object]:
        return self._start_hoc_plan(state=self.store.read_state(run_id), run_id=run_id, checkpoint_id=checkpoint_id)

    def continue_implementation_plan_step_review(self, *, run_id: str) -> dict[str, object]:
        self._resume_plan_review(self.store.read_state(run_id), run_id)
        return self._run_hoc_plan(run_id=run_id)

    def _start_hoc_plan(
        self, *, state: dict[str, object], run_id: str, checkpoint_id: str | None
    ) -> dict[str, object]:
        """The owner approved the Markdown design of a Markdown run: freeze it and start the plan graph."""

        checkpoint = _dict_value(state.get("pending_checkpoint"))
        if str(state.get("status")) != "waiting_design_approval" or checkpoint.get("type") != "design_approval":
            raise HarnessError("checkpoint_not_current", f"Run is not waiting for design approval: {run_id}", run_id=run_id)
        if checkpoint_id and checkpoint_id != str(checkpoint.get("checkpoint_id") or ""):
            raise HarnessError("checkpoint_not_current", f"Checkpoint is not current: {checkpoint_id}", run_id=run_id)
        require_phase_worker_pin(state.get("phase_worker_config"), run_id=run_id)
        artifacts = _dict_value(state.get("latest_artifacts"))
        for key in ("design_trace", "design_markdown"):
            if not artifacts.get(key):
                raise HarnessError("approved_design_not_found", f"The design checkpoint has no {key}.", run_id=run_id)
        workspace = self.workspace_manager.create_for_run(run_id)  # validates the Phase 1 worktree
        now = utc_now_iso()
        state = self.store.read_state(run_id)
        state.update(
            {
                "updated_at": now,
                "approved_artifacts": {
                    **_dict_value(state.get("approved_artifacts")),
                    "design_trace": artifacts["design_trace"],
                    "design_markdown": artifacts["design_markdown"],
                    "design_approved_at": now,
                },
                "pending_checkpoint": None,
                "plan_opencode_flow": PLAN_FLOW_VERSION,
                "plan_parallel_agents": self.settings.hoc_parallel_agents,
                "status": "implementation_planning",
                "current_phase": "implementation_planning",
                "allowed_next_actions": ["get_status", "cancel_run"],
                "last_error": None,
                "summary_for_user": "Design đã duyệt; Plan H-OC (đồ thị task) bắt đầu.",
            }
        )
        if (state.get("acceptance_lane_config") or {}).get("target", 0) >= 2:
            pin_design_input(self.store, state, workspace.head_sha)
        self.store.write_state(state)
        try:
            start_design_lane(self.store, state)
        except OSError:
            pass  # S0 retries a missing lane under its own journal.
        return self._run_hoc_plan(run_id=run_id)

    def _run_hoc_plan(self, *, run_id: str) -> dict[str, object]:
        """Run or resume the plan graph flow; pause on step review, stay resumable on transport failure, else block."""

        state = self.store.read_state(run_id)
        require_phase_worker_pin(state.get("phase_worker_config"), run_id=run_id)
        approved = _dict_value(state.get("approved_artifacts"))
        root = self.store.repo_root
        trace = json.loads((root / str(approved["design_trace"])).read_text(encoding="utf-8"))
        markdown = (root / str(approved["design_markdown"])).read_bytes().decode("utf-8")
        requirement = json.loads((root / str(approved["requirement_trace"])).read_text(encoding="utf-8"))
        profile_id = str(_dict_value(state.get("profile_snapshot")).get("project_profile_id") or "")
        if state.get("status") != "implementation_planning":
            state.update({"updated_at": utc_now_iso(), "status": "implementation_planning",
                          "current_phase": "implementation_planning"})
            self.store.write_state(state)
        try:
            result = run_plan_graph(
                settings=self.settings,
                store=self.store,
                run_id=run_id,
                design_trace=trace,
                design_markdown=markdown,
                requirement_trace=requirement,
                project_profile_id=profile_id,
                k=int(state["plan_parallel_agents"]),
                step_review=self.plan_step_review,
                phase_worker_config=state.get("phase_worker_config"),
            )
        except LlmStepReviewRequired as exc:
            return self._pause_for_plan_step_review(run_id=run_id, progress=exc.progress)
        except HarnessError as exc:
            transient = exc.error_code in {"llm_transport_failed", "run_stop_requested"}
            state = self.store.read_state(run_id)
            state.update(
                {
                    "updated_at": utc_now_iso(),
                    # An in-flight status resumes through continue_run (`_PLAN_RESUME`); anything else is blocked.
                    "status": "implementation_planning" if transient else "blocked",
                    "current_phase": "implementation_planning",
                    "last_error": exc.to_response(),
                    "allowed_next_actions": ["continue_run", "get_status", "cancel_run"] if transient
                    else ["get_status", "cancel_run"],
                    "summary_for_user": (
                        "Đã dừng theo yêu cầu của owner. Chạy tiếp bằng continue_run." if exc.error_code == "run_stop_requested" else
                        f"Plan H-OC tạm dừng (lỗi truyền tải): {exc.message}" if transient
                        else f"Plan H-OC bị chặn: {exc.message}"
                    ),
                }
            )
            self.store.write_state(state)
            return self._status_response(state, created_new_run=False)
        return self._finish_hoc_plan(run_id=run_id, result=result)

    def _finish_hoc_plan(self, *, run_id: str, result: object) -> dict[str, object]:
        """Open the Plan checkpoint: plan graph JSON, report, task diagram and the Planner's notes."""

        state = self.store.read_state(run_id)
        plan = result.plan
        artifacts = result.artifacts
        latest = {**_dict_value(state.get("latest_artifacts")), **artifacts}
        planner = _dict_value(plan.get("planner"))
        state.update(
            {
                "updated_at": utc_now_iso(),
                "status": "waiting_implementation_plan_review",
                "current_phase": "implementation_planning",
                "latest_artifacts": latest,
                "pending_step_review": None,
                "pending_checkpoint": {
                    "checkpoint_id": f"checkpoint_plan_{run_id}",
                    "type": "implementation_plan_review",
                    "artifact_ref": "plan_graph_v1",
                    "artifact_path": artifacts["plan_graph"],
                    "review_projection_ref": artifacts["plan_graph_report"],
                    "flow_diagram_ref": artifacts["plan_task_graph"],
                    "k": plan["k"],
                    "counts": {
                        "base_units": len(plan["base"]["units"]),
                        "groups": len(plan["groups"]),
                        "integration_units": len(plan["integration"]["units"]),
                        "reliance_kept": planner.get("kept"),
                        "reliance_dropped": planner.get("dropped"),
                    },
                    "estimated_t": plan["schedule"]["mode_b"]["T"],
                    "planner_notes": planner.get("notes"),
                },
                "allowed_next_actions": ["approve_checkpoint", "get_status", "cancel_run"],
                "last_error": None,
                "summary_for_user": (
                    "Plan H-OC (đồ thị task, báo cáo, sơ đồ) đã sẵn sàng để anh xem. "
                    "Duyệt checkpoint Plan để bắt đầu thực thi H-OC."
                ),
            }
        )
        self.store.write_state(state)
        return self._status_response(state, created_new_run=False)



    def restart_plan(self, *, run_id: str, reason: str) -> dict[str, object]:
        """Owner action: rebuild a Markdown run's plan graph from the frozen Design (plan section 11.4).

        The previous plan artifacts, the Planner session and the step-review exchanges move into
        `audit/plan_restart_<time>/` so nothing is replayed; the run plans again with a new Planner turn.
        """

        if not str(reason or "").strip():
            raise HarnessError("plan_restart_reason_required", "A plan restart needs the owner's reason.", run_id=run_id)
        state = self.store.read_state(run_id)
        status = str(state.get("status") or "")
        allowed = {"waiting_implementation_plan_review", "implementation_plan_step_review_required",
                   "implementation_planning", "blocked"}
        if not state.get("plan_opencode_flow") or status not in allowed or (
            status == "blocked" and state.get("current_phase") != "implementation_planning"
        ):
            raise HarnessError(
                "plan_restart_not_allowed",
                f"Only a Markdown run's plan can restart (plan checkpoint, plan step review or blocked plan), "
                f"not status {status!r}.",
                run_id=run_id,
            )
        require_phase_worker_pin(state.get("phase_worker_config"), run_id=run_id)
        run_dir = self.store.run_dir(run_id)
        stamp = utc_now_iso().replace(":", "").replace("-", "")
        audit = run_dir / "audit" / f"plan_restart_{stamp}"
        audit.mkdir(parents=True, exist_ok=False)
        (audit / "state.json").write_bytes(self.store.state_path(run_id).read_bytes())
        moved: list[str] = []
        artifacts = run_dir / "artifacts"
        extras = ("codex_phase_planner_session_v1.json", "opencode_planner_session_v1.json", "harness_manifest_plan_v1.json")
        paths = sorted(artifacts.glob("plan_*"))
        paths.extend(artifacts / name for name in extras if (artifacts / name).is_file())
        for path in paths:
            path.rename(audit / path.name)
            moved.append(path.name)
        pins = run_dir / "prompts/plan"
        if pins.is_dir():
            archived_pins = audit / "prompts/plan"
            archived_pins.parent.mkdir()
            pins.rename(archived_pins)
            moved.append("prompts/plan/")
        if (run_dir / "plan_execution").is_dir():
            (run_dir / "plan_execution").rename(audit / "plan_execution")
            moved.append("plan_execution/")
        state = self.store.read_state(run_id)
        latest = {key: value for key, value in _dict_value(state.get("latest_artifacts")).items()
                  if not key.startswith("plan_")}
        state.setdefault("recoveries", []).append(
            {
                "code": "restart_plan",
                "from_status": status,
                "reason": reason,
                "moved": moved,
                "audit_dir": self.store.relative(audit),
                "recovered_at": utc_now_iso(),
            }
        )
        state.update(
            {
                "updated_at": utc_now_iso(),
                "status": "implementation_planning",
                "current_phase": "implementation_planning",
                "latest_artifacts": latest,
                "pending_checkpoint": None,
                "pending_step_review": None,
                "implementation_plan_step_review": None,
                "plan_parallel_agents": self.settings.hoc_parallel_agents,
                "last_error": None,
                "allowed_next_actions": ["get_status", "cancel_run"],
                "summary_for_user": "Plan H-OC đang được dựng lại theo yêu cầu của anh.",
            }
        )
        self.store.write_state(state)
        return self._run_hoc_plan(run_id=run_id)
