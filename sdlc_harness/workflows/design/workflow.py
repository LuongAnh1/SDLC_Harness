"""Nhận quyết định duyệt Requirement và quản lý checkpoint Design.

`HocDesignWorkflow` kiểm đúng run và checkpoint trước khi chuyển bước. Nếu run
bật nghiệm thu, việc duyệt Requirement cũng khởi động luồng song song đó.

    `approve_checkpoint` → `_start_hoc_design` → `_run_hoc_design`
        → `_finish_hoc_design` → `waiting_design_approval`

`continue_design` tiếp tục lượt đang dở. Workflow lưu các phát hiện còn mở cùng
artifact Design cho owner xem trước khi duyệt."""

from __future__ import annotations

import json

from ...core.config import Settings
from ...workers.phase import require_phase_worker_pin
from ...core.errors import HarnessError
from ...storage.runtime import RuntimeStore, utc_now_iso
from ...core.run_state import (
    REPO_DISCOVERY_CONTRACT_STATE_KEY,
    DESIGNER_CONTRACT_STATE_KEY,
    UIUX_MODE_STATE_KEY,
    UIUX_CONTRACT_STATE_KEY,
    DESIGN_BUNDLE_STATE_KEY,
    VERTICAL_TRACE_STATE_KEY,
    VERTICAL_TRACE_MODE_STATE_KEY,
)
from ...core.coerce import dict_value as _dict_value
from ...workers.step_review import LlmStepReviewRequired
from ..acceptance.lane import lane_state, lane_visibility, pending_checkpoint_view, pin_lane, spawn_lane
from .flow import DESIGN_FLOW_VERSION, TRACE_ARTIFACT as HOC_DESIGN_TRACE, run_markdown_design

# H-OC runs: these statuses mean the Markdown design flow may resume from its record.
_HOC_DESIGN_RESUMABLE = frozenset({"design_paused", "design_investigating"})
# Transport and environment failures pause (continue_run retries the same turn); everything else blocks fail-closed.
_HOC_DESIGN_PAUSE_CODES = frozenset({"llm_transport_failed", "run_stop_requested", "run_workspace_locked"})

ALLOWED_DESIGN_PAUSED_ACTIONS = [
    "continue_run",
    "get_status",
    "cancel_run",
]


class DesignWorkflowState:
    def __init__(
        self,
        settings: Settings,
        *,
        designer_step_review: dict[str, object] | None = None,
    ):
        self.settings = settings
        self.store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)
        self.designer_step_review = {
            "enabled": settings.design_step_review_enabled,
            "review_input": settings.design_step_review_input_enabled,
            "review_output": settings.design_step_review_output_enabled,
            **dict(designer_step_review or {}),
        }

    def _status_response(self, state: dict[str, object], *, created_new_run: bool) -> dict[str, object]:
        return {
            "ok": True,
            "created_new_run": created_new_run,
            "source_ref": state.get("source_ref"),
            "run_id": state.get("run_id"),
            "current_phase": state.get("current_phase"),
            "status": state.get("status"),
            "latest_artifacts": state.get("latest_artifacts", {}),
            "pending_checkpoint": pending_checkpoint_view(self.store, state, state.get("pending_checkpoint")),
            "allowed_next_actions": state.get("allowed_next_actions", []),
            "last_sync": state.get("last_sync"),
            "last_error": state.get("last_error"),
            "quality_reports": state.get("quality_reports", {}),
            "traceability_diagnostics": state.get("traceability_diagnostics", []),
            "workspace": state.get("workspace"),
            "summary_for_user": state.get("summary_for_user"),
            "llm": state.get("llm"),
            "requirement_contract_version": state.get("requirement_contract_version", "v2"),
            REPO_DISCOVERY_CONTRACT_STATE_KEY: state.get(REPO_DISCOVERY_CONTRACT_STATE_KEY),
            DESIGNER_CONTRACT_STATE_KEY: state.get(DESIGNER_CONTRACT_STATE_KEY),
            UIUX_MODE_STATE_KEY: state.get(UIUX_MODE_STATE_KEY, "off"),
            UIUX_CONTRACT_STATE_KEY: state.get(UIUX_CONTRACT_STATE_KEY, ""),
            DESIGN_BUNDLE_STATE_KEY: state.get(DESIGN_BUNDLE_STATE_KEY),
            VERTICAL_TRACE_STATE_KEY: state.get(VERTICAL_TRACE_STATE_KEY),
            VERTICAL_TRACE_MODE_STATE_KEY: state.get(VERTICAL_TRACE_MODE_STATE_KEY),
            "designer_execution": state.get("designer_execution"),
            **lane_visibility(self.store, state),
        }


    def _require_requirement_checkpoint(
        self,
        state: dict[str, object],
        *,
        run_id: str,
        checkpoint_id: str | None,
    ) -> None:
        if str(state.get("status")) != "waiting_requirement_approval":
            raise HarnessError("checkpoint_not_current", f"Run is not waiting for requirement approval: {run_id}", run_id=run_id)
        checkpoint = _dict_value(state.get("pending_checkpoint"))
        if not checkpoint:
            raise HarnessError("no_pending_checkpoint", f"Run does not have a pending checkpoint: {run_id}", run_id=run_id)
        if checkpoint.get("type") != "requirement_approval":
            raise HarnessError("checkpoint_not_current", f"Pending checkpoint is not a requirement checkpoint: {run_id}", run_id=run_id)
        current_checkpoint_id = str(checkpoint.get("checkpoint_id") or "")
        if checkpoint_id and checkpoint_id != current_checkpoint_id:
            raise HarnessError("checkpoint_not_current", f"Checkpoint is not current: {checkpoint_id}", run_id=run_id)

class HocDesignWorkflow(DesignWorkflowState):

    def approve_checkpoint(self, *, run_id: str, checkpoint_id: str | None = None) -> dict[str, object]:
        state = self.store.read_state(run_id)
        self._require_requirement_checkpoint(state, run_id=run_id, checkpoint_id=checkpoint_id)
        return self._start_hoc_design(state=state, run_id=run_id)

    def continue_design(self, *, run_id: str) -> dict[str, object]:
        state = self.store.read_state(run_id)
        if str(state.get("status") or "") not in _HOC_DESIGN_RESUMABLE:
            raise HarnessError(
                "designer_session_not_resumable",
                f"Markdown design cannot continue from status {state.get('status')!r}.",
                run_id=run_id,
            )
        return self._run_hoc_design(run_id=run_id)

    def _start_hoc_design(self, *, state: dict[str, object], run_id: str) -> dict[str, object]:
        """The owner approved the Markdown requirement of a Markdown run: freeze it and start the Markdown design."""

        artifacts = _dict_value(state.get("latest_artifacts"))
        for key in ("requirement_trace", "requirement_markdown_draft"):
            if not artifacts.get(key):
                raise HarnessError("requirement_input_missing", f"The approved requirement has no {key}.", run_id=run_id)
        require_phase_worker_pin(state.get("phase_worker_config"), run_id=run_id)
        now = utc_now_iso()
        state.update(
            {
                "updated_at": now,
                "approved_artifacts": {
                    "requirement_trace": artifacts["requirement_trace"],
                    "requirement_markdown": artifacts["requirement_markdown_draft"],
                    "approved_at": now,
                },
                "pending_checkpoint": None,
                "design_opencode_flow": DESIGN_FLOW_VERSION,
                "status": "design_investigating",
                "current_phase": "design_investigating",
                "allowed_next_actions": list(ALLOWED_DESIGN_PAUSED_ACTIONS),
                "summary_for_user": "Requirement đã duyệt; Design Markdown (H-OC) bắt đầu.",
            }
        )
        if self.settings.acceptance_lane:
            try:
                base_sha = _dict_value(state.get("profile_snapshot")).get("base_sha")
                state["acceptance_lane_config"] = pin_lane(self.settings, self.store, run_id, state["approved_artifacts"],
                                                           base_sha=base_sha)
                state["acceptance_lane"] = lane_state("queued")
                self.store.write_state(state)  # The child can start as soon as Popen returns.
                state["acceptance_lane"] = lane_state("queued", pid=spawn_lane(self.store, run_id))
            except (OSError, ValueError, HarnessError) as exc:
                state["acceptance_lane"] = lane_state("blocked", last_error={
                    "error_code": "acceptance_start_failed", "message": str(exc),
                })
        self.store.write_state(state)
        return self._run_hoc_design(run_id=run_id)

    def _run_hoc_design(self, *, run_id: str) -> dict[str, object]:
        """Run or resume the Markdown design flow; pause on step review or transport failure, block on anything else."""

        state = self.store.read_state(run_id)
        require_phase_worker_pin(state.get("phase_worker_config"), run_id=run_id)
        approved = _dict_value(state.get("approved_artifacts"))
        harness_root = self.store.repo_root
        trace = json.loads((harness_root / str(approved["requirement_trace"])).read_text(encoding="utf-8"))
        markdown = (harness_root / str(approved["requirement_markdown"])).read_bytes().decode("utf-8")
        roots = _dict_value(_dict_value(state.get("profile_snapshot")).get("resolved_component_roots"))
        if state.get("status") != "design_investigating":
            state.update({"updated_at": utc_now_iso(), "status": "design_investigating", "current_phase": "design_investigating"})
            self.store.write_state(state)
        try:
            result = run_markdown_design(
                settings=self.settings,
                store=self.store,
                run_id=run_id,
                requirement_markdown=markdown,
                requirement_trace=trace,
                component_roots={str(key): list(value) for key, value in roots.items()},
                step_review=self.designer_step_review,
                phase_worker_config=state.get("phase_worker_config"),
                **({"acceptance_enabled": True} if state.get("acceptance_lane_config") else {}),
            )
        except HarnessError as exc:
            state = self.store.read_state(run_id)
            paused = isinstance(exc, LlmStepReviewRequired) or exc.error_code in _HOC_DESIGN_PAUSE_CODES
            state.update(
                {
                    "updated_at": utc_now_iso(),
                    "status": "design_paused" if paused else "design_blocked",
                    "current_phase": "design_investigating",
                    "last_error": exc.to_response(),
                    "design_execution": {"step_review": exc.progress} if isinstance(exc, LlmStepReviewRequired) else {},
                    "allowed_next_actions": list(ALLOWED_DESIGN_PAUSED_ACTIONS) if paused else ["get_status", "cancel_run"],
                    "summary_for_user": (
                        f"Design LLM {exc.progress['review_stage']} {exc.progress['call_id']} chờ anh duyệt."
                        if isinstance(exc, LlmStepReviewRequired)
                        else "Đã dừng theo yêu cầu của owner. Chạy tiếp bằng continue_run." if exc.error_code == "run_stop_requested"
                        else f"Design tạm dừng: {exc.message}" if paused else f"Design bị chặn: {exc.message}"
                    ),
                }
            )
            self.store.write_state(state)
            return self._status_response(state, created_new_run=False)
        return self._finish_hoc_design(run_id=run_id, result=result)

    def _finish_hoc_design(self, *, run_id: str, result: object) -> dict[str, object]:
        """Store the design trace and open the Design checkpoint (Markdown + trace + Harness-drawn flow diagram)."""

        state = self.store.read_state(run_id)
        trace = {**result.trace, "run_id": run_id, "markdown_artifact": result.markdown_artifact,
                 "flow_diagram_artifact": result.diagram_artifact}
        path = self.store.artifact_path(run_id, HOC_DESIGN_TRACE)
        if path.exists() and json.loads(path.read_text(encoding="utf-8")) != trace:
            raise HarnessError("design_revision_conflict", f"{HOC_DESIGN_TRACE} already exists with different content.", run_id=run_id)
        if not path.exists():
            self.store.write_json_artifact(run_id, HOC_DESIGN_TRACE, trace)
        latest = {**_dict_value(state.get("latest_artifacts")), **result.artifacts, "design_trace": self.store.relative(path)}
        unreviewed = result.unreviewed_revision
        summary = "Design (Markdown + trace + sơ đồ) đã sẵn sàng để anh xem; duyệt sẽ bắt đầu Plan H-OC (đồ thị task)."
        if result.consolidation_skipped:
            summary += " Không reviewer nào báo blocking; đã bỏ qua lượt hợp nhất."
        if result.minor_findings:
            summary += f" Có {len(result.minor_findings)} nhận xét minor ghi tại checkpoint."
        if unreviewed:
            summary += (
                f" Lần sửa {unreviewed['revision']} ({', '.join(unreviewed['findings'])}) là lần cuối và không được "
                "review lại: xem diff và phản hồi của Designer."
            )
        state.update(
            {
                "updated_at": utc_now_iso(),
                "status": "waiting_design_approval",
                "current_phase": "design_review",
                "last_error": None,
                "design_execution": {},
                "latest_artifacts": latest,
                "pending_checkpoint": {
                    "checkpoint_id": f"checkpoint_design_{run_id}",
                    "type": "design_approval",
                    "artifact_ref": HOC_DESIGN_TRACE.removesuffix(".json"),
                    "artifact_path": self.store.relative(path),
                    "review_projection_ref": result.markdown_artifact,
                    "flow_diagram_ref": result.diagram_artifact,
                    "counts": {
                        "units": len(trace["units"]),
                        "design_decisions": len(trace["design_decisions"]),
                        "scenario_paths": len(trace["scenario_paths"]),
                        "agent_decisions": len(trace.get("design_decisions_from_questions") or []),
                    },
                    "open_findings": result.open_findings,
                    "minor_findings": result.minor_findings,
                    "consolidation_skipped": result.consolidation_skipped,
                    "unreviewed_revision": unreviewed,
                },
                "allowed_next_actions": ["approve_checkpoint", "get_status", "cancel_run"],
                "summary_for_user": summary,
            }
        )
        self.store.write_state(state)
        return self._status_response(state, created_new_run=False)
