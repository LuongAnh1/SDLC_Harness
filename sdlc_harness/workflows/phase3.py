"""Workflow Phase 3: thiết kế đã duyệt -> checkpoint implementation plan.

Phase 3 chỉ bắt đầu sau khi design checkpoint đã được duyệt. Workflow tạo và
khóa Git worktree riêng cho run, đọc requirement/design/trace graph đã duyệt, tạo
implementation plan có cấu trúc và chạy Validator.review_plan hybrid. Phase này chưa
sửa source/test, chưa tạo commit/PR; branch/worktree đã được cấp phát cho run.
"""

from __future__ import annotations

from .acceptance_lane import pin_design_input, start_design_lane

# Smart Developer V1 đọc CodeGraph từ snapshot worktree riêng của run. Phase 3
# đã tạo branch/worktree nhưng chỉ đọc context để lập plan, chưa sửa code/commit/PR.

import hashlib
import json
from pathlib import Path
import re

from ..agents.developer.component_plan import (
    COMPONENT_AWARE_IMPLEMENTATION_PLAN_VERSION,
    IMPLEMENTATION_PLAN_CONTRACT_STATE_KEY,
)
from ..agents.developer.planner import DeveloperPlanAgent
from ..agents.designer.graph import (
    DESIGNER_CONTRACT_STATE_KEY,
    design_bundle_findings,
    validate_vertical_design_graph,
)
from ..agents.validator.plan_review import ImplementationPlanValidator
from ..agents.validator.vertical_trace import (
    VERTICAL_TRACE_GRAPH_VERSION,
    VERTICAL_TRACE_MODE_STATE_KEY,
    VERTICAL_TRACE_STATE_KEY,
    build_vertical_trace_graph,
    validate_vertical_trace_graph,
    validate_vertical_trace_report,
)
from ..agents.validator.traceability import build_requirement_graph_v2
from ..artifacts import CanonicalRequirementInput, read_frozen_requirement_input
from ..artifacts.writers import write_phase3_implementation_plan, write_phase3_plan_review_report
from ..core.config import Settings
from ..core.errors import HarnessError
from ..llm.client import LlmClient
from ..profiles import (
    planning_path_policy_from_snapshot,
    prompt_directive_from_snapshot,
    read_profile_snapshot,
    verification_stage_policy_from_snapshot,
)
from ..profiles.runtime_config import runtime_config_policy
from ..repo_context.landscape import after_mount_middleware
from ..repo_context.runtime_config import collect_repo_runtime_config
from ..repo_context import (
    CodeGraphContextProvider,
    discover_profile_source_files,
    validate_repo_landscape,
)
from ..storage.artifact_index import record_read
from ..storage.runtime import RuntimeStore, utc_now_iso
from ..sync import sync_implementation_plan_checkpoint
from ..llm.step_review import LlmStepReviewRequired, ReviewableLlmClient
from ..workspaces import RunWorkspaceManager
from .plan_graph_flow import PLAN_FLOW_VERSION, run_plan_graph
from ..core.coerce import dict_items as _dict_items
from ..core.coerce import dict_value as _dict_value
from ..agents.designer.ui_context import build_ui_repo_context

ALLOWED_IMPLEMENTATION_PLAN_ACTIONS = [
    "approve_checkpoint",
    "revalidate_implementation_plan",
    "request_change",
    "cancel_run",
    "get_status",
]
DESIGN_ROUTING_ERROR_CODES = frozenset(
    {
        "implementation_target_unclassified",
        "implementation_target_conflict",
        "implementation_target_ambiguous",
        "implementation_target_component_invalid",
        "implementation_plan_component_invalid",
        "implementation_plan_dependency_cycle",
        "implementation_plan_design_composition_blocked",
        "implementation_plan_ui_runtime_blocked",
    }
)


class PhaseThreeWorkflow:
    """Điều phối Phase 3 từ checkpoint design sang implementation plan."""

    def __init__(
        self,
        settings: Settings,
        *,
        plan_step_review: dict[str, object] | None = None,
    ):
        self.settings = settings
        self.store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)
        self.llm_client = LlmClient(settings)
        self.plan_step_review = {
            "enabled": settings.implementation_plan_step_review_enabled,
            "review_input": settings.implementation_plan_step_review_input_enabled,
            "review_output": settings.implementation_plan_step_review_output_enabled,
            **dict(plan_step_review or {}),
        }
        self.developer = DeveloperPlanAgent(self.llm_client)
        self.validator = ImplementationPlanValidator(self.llm_client)
        self.repo_context_provider = CodeGraphContextProvider(fake_mode=settings.llm_mode == "fake")
        self.workspace_manager = RunWorkspaceManager(settings)

    def approve_design_checkpoint(self, *, run_id: str, checkpoint_id: str | None = None) -> dict[str, object]:
        """Tạo workspace rồi duyệt design để sinh implementation plan checkpoint."""

        state = self.store.read_state(run_id)
        if state.get("design_opencode_flow"):
            return self._start_hoc_plan(state=state, run_id=run_id, checkpoint_id=checkpoint_id)
        self._require_design_checkpoint(state, run_id=run_id, checkpoint_id=checkpoint_id)
        self._read_phase3_inputs(state=state, run_id=run_id)
        try:
            self.workspace_manager.create_for_run(run_id)
        except HarnessError as exc:
            state = self.store.read_state(run_id)
            state.update(
                {
                    "updated_at": utc_now_iso(),
                    "current_phase": "implementation_planning",
                    "status": "blocked",
                    "pending_checkpoint": None,
                    "allowed_next_actions": ["get_status", "request_change", "cancel_run"],
                    "last_error": exc.to_response(),
                    "summary_for_user": f"Phase 3 bị chặn khi chuẩn bị run workspace: {exc.message}",
                }
            )
            self.store.write_state(state)
            return self._status_response(state, created_new_run=False)
        with self.workspace_manager.locked_workspace(run_id):
            try:
                return self._approve_design_checkpoint_locked(run_id=run_id, checkpoint_id=checkpoint_id)
            except LlmStepReviewRequired as exc:
                return self._pause_for_plan_step_review(run_id=run_id, progress=exc.progress)

    def continue_implementation_plan_step_review(self, *, run_id: str) -> dict[str, object]:
        """Replay approved Phase 3 exchanges and pause at the next provider output."""

        state = self.store.read_state(run_id)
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
        if state.get("plan_opencode_flow"):
            # OpenCode turns take the workspace lock themselves, so the H-OC plan runs without holding it.
            return self._run_hoc_plan(run_id=run_id)
        with self.workspace_manager.locked_workspace(run_id):
            try:
                return self._approve_design_checkpoint_locked(run_id=run_id, resume_step_review=True)
            except LlmStepReviewRequired as exc:
                return self._pause_for_plan_step_review(run_id=run_id, progress=exc.progress)

    # H-OC Phase 3 (plan graph) -------------------------------------------------------------------------------------

    def _start_hoc_plan(
        self, *, state: dict[str, object], run_id: str, checkpoint_id: str | None
    ) -> dict[str, object]:
        """The owner approved the Markdown design of an OpenCode run: freeze it and start the plan graph."""

        checkpoint = _dict_value(state.get("pending_checkpoint"))
        if str(state.get("status")) != "waiting_design_approval" or checkpoint.get("type") != "design_approval":
            raise HarnessError("checkpoint_not_current", f"Run is not waiting for design approval: {run_id}", run_id=run_id)
        if checkpoint_id and checkpoint_id != str(checkpoint.get("checkpoint_id") or ""):
            raise HarnessError("checkpoint_not_current", f"Checkpoint is not current: {checkpoint_id}", run_id=run_id)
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
                "plan_opencode_model": state.get("design_opencode_model") or self.settings.phase1_opencode_model,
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
                model=str(state["plan_opencode_model"]),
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
            transient = exc.error_code == "llm_transport_failed"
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
                        f"Plan H-OC tạm dừng (lỗi truyền tải): {exc.message}" if transient
                        else f"Plan H-OC bị chặn: {exc.message}"
                    ),
                }
            )
            self.store.write_state(state)
            return self._status_response(state, created_new_run=False)
        return self._finish_hoc_plan(run_id=run_id, result=result)

    def restart_plan(self, *, run_id: str, reason: str) -> dict[str, object]:
        """Owner action: rebuild an OpenCode run's plan graph from the frozen Design (plan section 11.4).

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
                f"Only an OpenCode run's plan can restart (plan checkpoint, plan step review or blocked plan), "
                f"not status {status!r}.",
                run_id=run_id,
            )
        run_dir = self.store.run_dir(run_id)
        stamp = utc_now_iso().replace(":", "").replace("-", "")
        audit = run_dir / "audit" / f"plan_restart_{stamp}"
        audit.mkdir(parents=True, exist_ok=False)
        (audit / "state.json").write_bytes(self.store.state_path(run_id).read_bytes())
        moved: list[str] = []
        artifacts = run_dir / "artifacts"
        for path in sorted(artifacts.glob("plan_*")) + sorted(artifacts.glob("opencode_planner_session_v1.json")):
            path.rename(audit / path.name)
            moved.append(path.name)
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

    def revalidate_implementation_plan(self, *, run_id: str) -> dict[str, object]:
        """Create a new plan version from frozen Phase 1/2 inputs and review it again."""

        state = self.store.read_state(run_id)
        status = str(state.get("status") or "")
        if (
            str(state.get("current_phase") or "") != "implementation_planning"
            or status not in {"waiting_implementation_plan_review", "blocked"}
        ):
            raise HarnessError(
                "implementation_plan_revalidation_not_allowed",
                f"Run is not waiting on an implementation plan: {run_id}",
                run_id=run_id,
            )
        with self.workspace_manager.locked_workspace(run_id):
            self._configure_plan_llm(run_id=run_id, supersede_existing=True)
            try:
                return self._revalidate_implementation_plan_locked(run_id=run_id)
            except LlmStepReviewRequired as exc:
                return self._pause_for_plan_step_review(run_id=run_id, progress=exc.progress)
            except HarnessError as exc:
                if exc.error_code not in DESIGN_ROUTING_ERROR_CODES:
                    raise
                state = self.store.read_state(run_id)
                self._mark_phase3_failed(state, run_id=run_id, error=exc)
                return self._status_response(self.store.read_state(run_id), created_new_run=False)

    def _revalidate_implementation_plan_locked(self, *, run_id: str) -> dict[str, object]:
        state = self.store.read_state(run_id)
        frozen_requirement, requirement_graph = self._read_phase3_inputs(state=state, run_id=run_id)
        artifact_paths = _string_dict(state.get("latest_artifacts"))
        design_path = _required_artifact(artifact_paths, "design_artifact", run_id=run_id)
        trace_path = _required_artifact(artifact_paths, "requirement_design_trace", run_id=run_id)
        class_graph_path = _required_artifact(artifact_paths, "class_diagram_graph", run_id=run_id)
        sequence_graph_path = _required_artifact(artifact_paths, "sequence_diagram_graph", run_id=run_id)
        design_artifact = self._existing_artifact_path(design_path, run_id=run_id).read_text(encoding="utf-8")
        requirement_design_trace = _read_json_artifact(
            self._existing_artifact_path(trace_path, run_id=run_id), run_id=run_id
        )
        class_graph = _read_json_artifact(
            self._existing_artifact_path(class_graph_path, run_id=run_id), run_id=run_id
        )
        sequence_graph = _read_json_artifact(
            self._existing_artifact_path(sequence_graph_path, run_id=run_id), run_id=run_id
        )
        (
            plan_contract_version,
            vertical_design_graph,
            vertical_trace_graph,
            repo_landscape,
            component_plan_inputs,
        ) = self._component_plan_context(
            state=state,
            run_id=run_id,
            artifact_paths=artifact_paths,
            requirement_revision=frozen_requirement.canonical_model.revision,
            requirement_contract_version=frozen_requirement.contract_version,
        )
        workspace = self.workspace_manager.resolve(run_id)
        target_path = Path(workspace.worktree_path)
        target_files = _target_source_files(target_path, state=state, run_id=run_id)
        planning_policy, prompt_directive, verification_policy = _phase3_profile_context(
            state=state,
            run_id=run_id,
        )
        component_plan_inputs = _with_runtime_config(
            component_plan_inputs,
            planning_policy=planning_policy,
            target_path=target_path,
            target_files=target_files,
        )
        issue_key = _issue_key_from_state(state)
        self.repo_context_provider.prepare_index(target_path)
        component_plan_inputs = _with_repo_target_facts(
            component_plan_inputs,
            provider=self.repo_context_provider,
            target_path=target_path,
            vertical_design_graph=vertical_design_graph,
            target_files=target_files,
        )
        component_plan_inputs = _with_unit_test_environment(
            component_plan_inputs,
            state=state,
            target_path=target_path,
            repo_landscape=repo_landscape,
        )
        repo_context = self.repo_context_provider.collect(
            target_path=target_path,
            target_files=target_files,
            class_graph=class_graph,
            sequence_graph=sequence_graph,
            issue_key=issue_key,
            vertical_design_graph=vertical_design_graph,
        ).to_dict()
        requirement_packet = frozen_requirement.requirement_packet
        plan_draft = self.developer.plan(
            run_id=run_id,
            source_ref=str(state.get("source_ref") or ""),
            issue_key=issue_key,
            requirement_packet=requirement_packet,
            design_artifact=design_artifact,
            requirement_design_trace=requirement_design_trace,
            class_graph=class_graph,
            sequence_graph=sequence_graph,
            target_repo_path=str(target_path),
            target_repo_remote=workspace.remote,
            target_base_branch=self.settings.target_base_branch,
            planned_branch=workspace.branch,
            target_files=target_files,
            test_command="",
            repo_context=repo_context,
            workspace_mode=workspace.workspace_mode,
            workspace_ref=artifact_paths["run_workspace"],
            base_sha=workspace.base_sha,
            canonical_requirement=frozen_requirement.canonical_model,
            requirement_graph=requirement_graph,
            requirement_artifact_refs=frozen_requirement.approved_artifacts,
            planning_policy=planning_policy,
            prompt_directive=prompt_directive,
            verification_policy=verification_policy,
            vertical_design_graph=vertical_design_graph,
            vertical_trace_graph=vertical_trace_graph,
            repo_landscape=repo_landscape,
            component_plan_inputs=component_plan_inputs,
        )
        start_version = _next_implementation_plan_version(self.store.run_dir(run_id) / "artifacts")
        versions = list(
            _dict_value(_dict_value(state.get("quality_reports")).get("implementation_plan_review")).get(
                "versions", []
            )
        )
        merged_artifacts = dict(artifact_paths)
        quality_reports = _dict_value(state.get("quality_reports"))
        review = None
        review_report_path = ""
        plan_paths: dict[str, str] = {}
        previous_fingerprint = ""
        stalled = False
        repair_limit = self.settings.implementation_plan_repair_limit
        prior_plan: dict[str, object] = {}
        prior_review = None
        for repair_iteration in range(repair_limit + 1):
            version = start_version + repair_iteration
            state.update(
                {
                    "updated_at": utc_now_iso(),
                    "current_phase": "implementation_plan_revalidating",
                    "status": "implementation_plan_revalidating",
                    "pending_checkpoint": None,
                    "allowed_next_actions": ["get_status", "cancel_run"],
                    "summary_for_user": f"Đang revalidate implementation plan V{version}.",
                }
            )
            self.store.write_state(state)
            previous_round = (
                _previous_review_round(prior_plan, plan_draft.structured, prior_review)
                if prior_review is not None
                else None
            )
            review = self.validator.review(
                structured_plan=plan_draft.structured,
                requirement_packet=requirement_packet,
                design_artifact=design_artifact,
                requirement_design_trace=requirement_design_trace,
                class_graph=class_graph,
                sequence_graph=sequence_graph,
                repair_iterations=repair_iteration,
                requirement_graph=requirement_graph,
                requirement_contract_version=frozen_requirement.contract_version,
                canonical_requirement=frozen_requirement.canonical_model.to_dict(),
                planning_policy=planning_policy,
                prompt_directive=prompt_directive,
                verification_policy=verification_policy,
                vertical_design_graph=vertical_design_graph,
                vertical_trace_graph=vertical_trace_graph,
                repo_landscape=repo_landscape,
                component_plan_inputs=component_plan_inputs,
                previous_round=previous_round,
            )
            plan_paths = write_phase3_implementation_plan(
                store=self.store,
                run_id=run_id,
                markdown=plan_draft.markdown,
                structured_plan=plan_draft.structured,
                version=version,
            )
            review_payload = _bind_plan_review_to_structured_plan(
                store=self.store,
                structured_plan_path=plan_paths["implementation_plan_structured"],
                structured_plan=plan_draft.structured,
                review_report=review.to_dict(),
            )
            review_report_path = write_phase3_plan_review_report(
                store=self.store, run_id=run_id, review_report=review_payload, version=version
            )
            version_label = f"v{version}"
            if version_label not in versions:
                versions.append(version_label)
            merged_artifacts = {
                **artifact_paths,
                **plan_paths,
                "implementation_plan_review": review_report_path,
            }
            quality_reports = {
                **quality_reports,
                "implementation_plan_review": {
                    **review_payload,
                    "versions": versions,
                    "report": review_report_path,
                },
            }
            state.update({"latest_artifacts": merged_artifacts, "quality_reports": quality_reports})
            self.store.write_state(state)
            if review.ok or review.inconclusive or repair_iteration >= repair_limit:
                break
            fingerprint = _plan_review_fingerprint(plan_draft.structured, review.issues)
            if fingerprint == previous_fingerprint:
                stalled = True
                break
            previous_fingerprint = fingerprint
            prior_plan, prior_review = plan_draft.structured, review
            feedback = review.developer_feedback or "\n".join(review.issues)
            plan_draft = self.developer.repair_plan(
                previous_draft=plan_draft,
                review_report=review.to_dict(),
                developer_feedback=feedback,
                iteration=repair_iteration + 1,
                run_id=run_id,
                source_ref=str(state.get("source_ref") or ""),
                issue_key=issue_key,
                requirement_packet=requirement_packet,
                design_artifact=design_artifact,
                requirement_design_trace=requirement_design_trace,
                class_graph=class_graph,
                sequence_graph=sequence_graph,
                target_repo_path=str(target_path),
                target_repo_remote=workspace.remote,
                target_base_branch=self.settings.target_base_branch,
                planned_branch=workspace.branch,
                target_files=target_files,
                test_command="",
                repo_context=repo_context,
                workspace_mode=workspace.workspace_mode,
                workspace_ref=artifact_paths["run_workspace"],
                base_sha=workspace.base_sha,
                canonical_requirement=frozen_requirement.canonical_model,
                requirement_graph=requirement_graph,
                requirement_artifact_refs=frozen_requirement.approved_artifacts,
                planning_policy=planning_policy,
                prompt_directive=prompt_directive,
                verification_policy=verification_policy,
                vertical_design_graph=vertical_design_graph,
                vertical_trace_graph=vertical_trace_graph,
                repo_landscape=repo_landscape,
                component_plan_inputs=component_plan_inputs,
            )
        if review is None or not review.ok:
            error_code = _plan_review_error_code(review, stalled=stalled)
            error = HarnessError(
                error_code,
                (
                    review.summary
                    if review is not None and review.inconclusive
                    else f"Implementation plan revalidation stopped with {len(review.issues) if review else 0} issue(s)."
                ),
                run_id=run_id,
            )
            state.update(
                {
                    "updated_at": utc_now_iso(),
                    "current_phase": "implementation_planning",
                    "status": "blocked",
                    "latest_artifacts": merged_artifacts,
                    "pending_checkpoint": None,
                    "allowed_next_actions": ["revalidate_implementation_plan", "get_status", "request_change", "cancel_run"],
                    "last_error": error.to_response(),
                    "quality_reports": quality_reports,
                    "summary_for_user": f"Revalidation chưa pass. Report: `{review_report_path}`.",
                }
            )
            self.store.write_state(state)
            return self._status_response(state, created_new_run=False)

        last_sync = sync_implementation_plan_checkpoint(
            store=self.store,
            settings=self.settings,
            run_id=run_id,
            source_ref=str(state.get("source_ref") or ""),
            artifact_paths=merged_artifacts,
        )
        checkpoint_id = f"checkpoint_implementation_plan_{run_id}"
        state.update(
            {
                "updated_at": utc_now_iso(),
                "current_phase": "implementation_planning",
                "status": "waiting_implementation_plan_review",
                "latest_artifacts": merged_artifacts,
                "pending_checkpoint": {
                    "checkpoint_id": checkpoint_id,
                    "type": "implementation_plan_review",
                    "artifact_ref": _artifact_ref(plan_paths["implementation_plan"]),
                    "artifact_path": plan_paths["implementation_plan"],
                },
                "allowed_next_actions": ALLOWED_IMPLEMENTATION_PLAN_ACTIONS,
                "last_error": None,
                "last_sync": last_sync,
                "quality_reports": quality_reports,
                "summary_for_user": (
                    f"Implementation plan V{start_version + review.repair_iterations} đã pass revalidation "
                    f"và sync status={last_sync.get('status')}. Run đang chờ review implementation plan."
                ),
            }
        )
        self.store.write_state(state)
        return self._status_response(state, created_new_run=False)

    def _approve_design_checkpoint_locked(
        self,
        *,
        run_id: str,
        checkpoint_id: str | None = None,
        resume_step_review: bool = False,
    ) -> dict[str, object]:
        """Thực thi Phase 3 trong khi caller giữ per-run workspace lock."""

        state = self.store.read_state(run_id)
        if not resume_step_review:
            self._require_design_checkpoint(state, run_id=run_id, checkpoint_id=checkpoint_id)
        self._configure_plan_llm(run_id=run_id, supersede_existing=not resume_step_review)
        frozen_requirement, requirement_graph = self._read_phase3_inputs(state=state, run_id=run_id)
        artifact_paths = _string_dict(state.get("latest_artifacts"))
        requirement_path = frozen_requirement.approved_artifacts["requirement_packet"]
        design_path = _required_artifact(artifact_paths, "design_artifact", run_id=run_id)
        trace_path = _required_artifact(artifact_paths, "requirement_design_trace", run_id=run_id)
        class_graph_path = _required_artifact(artifact_paths, "class_diagram_graph", run_id=run_id)
        sequence_graph_path = _required_artifact(artifact_paths, "sequence_diagram_graph", run_id=run_id)
        design_abs_path = self._existing_artifact_path(design_path, run_id=run_id)
        trace_abs_path = self._existing_artifact_path(trace_path, run_id=run_id)
        class_graph_abs_path = self._existing_artifact_path(class_graph_path, run_id=run_id)
        sequence_graph_abs_path = self._existing_artifact_path(sequence_graph_path, run_id=run_id)

        workspace = self.workspace_manager.resolve(run_id)
        target_path = Path(workspace.worktree_path)
        target_files = _target_source_files(target_path, state=state, run_id=run_id)
        planning_policy, prompt_directive, verification_policy = _phase3_profile_context(
            state=state,
            run_id=run_id,
        )
        self.repo_context_provider.prepare_index(target_path)

        state.update(
            {
                "updated_at": utc_now_iso(),
                "current_phase": "implementation_planning",
                "status": "implementation_planning",
                "pending_checkpoint": None,
                "pending_step_review": None,
                "last_error": None,
                "approved_artifacts": {
                    **_dict_value(state.get("approved_artifacts")),
                    "requirement_packet": requirement_path,
                    "design_artifact": design_path,
                    "requirement_design_trace": trace_path,
                    "class_diagram_graph": class_graph_path,
                    "sequence_diagram_graph": sequence_graph_path,
                    **_optional_artifacts(artifact_paths, "requirement_graph"),
                    **_optional_artifacts(artifact_paths, "vertical_design_graph"),
                    **_optional_artifacts(artifact_paths, "vertical_trace_graph"),
                    **_optional_artifacts(artifact_paths, "vertical_trace_validation"),
                    **_optional_artifacts(artifact_paths, "repo_landscape"),
                },
                "allowed_next_actions": ["get_status", "cancel_run"],
                "summary_for_user": "Đã duyệt design checkpoint, đang tạo implementation plan Phase 3.",
            }
        )
        self.store.write_state(state)

        requirement_packet = frozen_requirement.requirement_packet
        issue_key = _issue_key_from_state(state)
        try:
            # State already left the Design checkpoint, so admission failures must still mark the run.
            design_artifact = design_abs_path.read_text(encoding="utf-8")
            requirement_design_trace = _read_json_artifact(trace_abs_path, run_id=run_id)
            class_graph = _read_json_artifact(class_graph_abs_path, run_id=run_id)
            sequence_graph = _read_json_artifact(sequence_graph_abs_path, run_id=run_id)
            (
                plan_contract_version,
                vertical_design_graph,
                vertical_trace_graph,
                repo_landscape,
                component_plan_inputs,
            ) = self._component_plan_context(
                state=state,
                run_id=run_id,
                artifact_paths=artifact_paths,
                requirement_revision=frozen_requirement.canonical_model.revision,
                requirement_contract_version=frozen_requirement.contract_version,
            )
            component_plan_inputs = _with_runtime_config(
                component_plan_inputs,
                planning_policy=planning_policy,
                target_path=target_path,
                target_files=target_files,
            )
            component_plan_inputs = _with_repo_target_facts(
                component_plan_inputs,
                provider=self.repo_context_provider,
                target_path=target_path,
                vertical_design_graph=vertical_design_graph,
                target_files=target_files,
            )
            component_plan_inputs = _with_unit_test_environment(
                component_plan_inputs,
                state=state,
                target_path=target_path,
                repo_landscape=repo_landscape,
            )
            repo_context = self.repo_context_provider.collect(
                target_path=target_path,
                target_files=target_files,
                class_graph=class_graph,
                sequence_graph=sequence_graph,
                issue_key=issue_key,
                vertical_design_graph=vertical_design_graph,
            ).to_dict()
            plan_draft = self.developer.plan(
                run_id=run_id,
                source_ref=str(state.get("source_ref") or ""),
                issue_key=issue_key,
                requirement_packet=requirement_packet,
                design_artifact=design_artifact,
                requirement_design_trace=requirement_design_trace,
                class_graph=class_graph,
                sequence_graph=sequence_graph,
                target_repo_path=str(target_path),
                target_repo_remote=workspace.remote,
                target_base_branch=self.settings.target_base_branch,
                planned_branch=workspace.branch,
                target_files=target_files,
                test_command="",
                repo_context=repo_context,
                workspace_mode=workspace.workspace_mode,
                workspace_ref=artifact_paths["run_workspace"],
                base_sha=workspace.base_sha,
                canonical_requirement=frozen_requirement.canonical_model,
                requirement_graph=requirement_graph,
                requirement_artifact_refs=frozen_requirement.approved_artifacts,
                planning_policy=planning_policy,
                prompt_directive=prompt_directive,
                verification_policy=verification_policy,
                vertical_design_graph=vertical_design_graph,
                vertical_trace_graph=vertical_trace_graph,
                repo_landscape=repo_landscape,
                component_plan_inputs=component_plan_inputs,
            )
        except LlmStepReviewRequired:
            raise
        except HarnessError as exc:
            self._mark_phase3_failed(state, run_id=run_id, error=exc)
            raise HarnessError(exc.error_code, exc.message, run_id=run_id) from exc
        review = None
        plan_paths: dict[str, str] = {}
        review_report_path = ""
        merged_artifacts = dict(artifact_paths)
        quality_reports = _dict_value(state.get("quality_reports"))
        versions: list[str] = []
        previous_fingerprint = ""
        stalled = False
        repair_limit = self.settings.implementation_plan_repair_limit
        prior_plan: dict[str, object] = {}
        prior_review = None
        for repair_iteration in range(repair_limit + 1):
            version = repair_iteration + 1
            if repair_iteration == 0:
                state.update(
                    {
                        "updated_at": utc_now_iso(),
                        "current_phase": "implementation_plan_validating",
                        "status": "implementation_plan_validating",
                        "summary_for_user": (
                            "Developer đã sinh implementation plan, Validator đang kiểm rule + LLM "
                            "trước khi mở checkpoint."
                        ),
                    }
                )
            else:
                state.update(
                    {
                        "updated_at": utc_now_iso(),
                        "current_phase": "implementation_plan_repairing",
                        "status": "implementation_plan_repairing",
                        "summary_for_user": (
                            f"Validator còn issue, Developer đang repair implementation plan "
                            f"lần {repair_iteration}/{repair_limit}."
                        ),
                    }
                )
            self.store.write_state(state)

            previous_round = (
                _previous_review_round(prior_plan, plan_draft.structured, prior_review)
                if prior_review is not None
                else None
            )
            review = self.validator.review(
                structured_plan=plan_draft.structured,
                requirement_packet=requirement_packet,
                design_artifact=design_artifact,
                requirement_design_trace=requirement_design_trace,
                class_graph=class_graph,
                sequence_graph=sequence_graph,
                repair_iterations=repair_iteration,
                requirement_graph=requirement_graph,
                requirement_contract_version=frozen_requirement.contract_version,
                canonical_requirement=frozen_requirement.canonical_model.to_dict(),
                planning_policy=planning_policy,
                prompt_directive=prompt_directive,
                verification_policy=verification_policy,
                vertical_design_graph=vertical_design_graph,
                vertical_trace_graph=vertical_trace_graph,
                repo_landscape=repo_landscape,
                component_plan_inputs=component_plan_inputs,
                previous_round=previous_round,
            )
            plan_paths = write_phase3_implementation_plan(
                store=self.store,
                run_id=run_id,
                markdown=plan_draft.markdown,
                structured_plan=plan_draft.structured,
                version=version,
            )
            review_payload = _bind_plan_review_to_structured_plan(
                store=self.store,
                structured_plan_path=plan_paths["implementation_plan_structured"],
                structured_plan=plan_draft.structured,
                review_report=review.to_dict(),
            )
            review_report_path = write_phase3_plan_review_report(
                store=self.store,
                run_id=run_id,
                review_report=review_payload,
                version=version,
            )
            versions.append(f"v{version}")
            merged_artifacts = {
                **artifact_paths,
                **plan_paths,
                "implementation_plan_review": review_report_path,
            }
            quality_reports = {
                **_dict_value(state.get("quality_reports")),
                "implementation_plan_review": {
                    **review_payload,
                    "versions": versions,
                    "report": review_report_path,
                },
            }
            state.update(
                {
                    "updated_at": utc_now_iso(),
                    "latest_artifacts": merged_artifacts,
                    "quality_reports": quality_reports,
                }
            )
            self.store.write_state(state)
            if review.ok or review.inconclusive or repair_iteration >= repair_limit:
                break

            fingerprint = _plan_review_fingerprint(plan_draft.structured, review.issues)
            if fingerprint == previous_fingerprint:
                stalled = True
                break
            previous_fingerprint = fingerprint
            prior_plan, prior_review = plan_draft.structured, review
            feedback = review.developer_feedback or "\n".join(review.issues)
            try:
                plan_draft = self.developer.repair_plan(
                    previous_draft=plan_draft,
                    review_report=review.to_dict(),
                    developer_feedback=feedback,
                    iteration=repair_iteration + 1,
                    run_id=run_id,
                    source_ref=str(state.get("source_ref") or ""),
                    issue_key=issue_key,
                    requirement_packet=requirement_packet,
                    design_artifact=design_artifact,
                    requirement_design_trace=requirement_design_trace,
                    class_graph=class_graph,
                    sequence_graph=sequence_graph,
                    target_repo_path=str(target_path),
                    target_repo_remote=workspace.remote,
                    target_base_branch=self.settings.target_base_branch,
                    planned_branch=workspace.branch,
                    target_files=target_files,
                    test_command="",
                    repo_context=repo_context,
                    workspace_mode=workspace.workspace_mode,
                    workspace_ref=artifact_paths["run_workspace"],
                    base_sha=workspace.base_sha,
                    canonical_requirement=frozen_requirement.canonical_model,
                    requirement_graph=requirement_graph,
                    requirement_artifact_refs=frozen_requirement.approved_artifacts,
                    planning_policy=planning_policy,
                    prompt_directive=prompt_directive,
                    verification_policy=verification_policy,
                    vertical_design_graph=vertical_design_graph,
                    vertical_trace_graph=vertical_trace_graph,
                    repo_landscape=repo_landscape,
                    component_plan_inputs=component_plan_inputs,
                )
            except LlmStepReviewRequired:
                raise
            except HarnessError as exc:
                self._mark_phase3_failed(state, run_id=run_id, error=exc)
                raise HarnessError(exc.error_code, exc.message, run_id=run_id) from exc
        if review is None:
            raise HarnessError(
                "implementation_plan_review_failed",
                "Phase 3 did not produce an implementation plan review.",
                run_id=run_id,
            )
        if not review.ok:
            error_code = _plan_review_error_code(review, stalled=stalled)
            error = HarnessError(
                error_code,
                (
                    review.summary
                    if review.inconclusive
                    else f"Validator.review_plan found {len(review.issues)} issue(s) "
                    f"after {review.repair_iterations} repair iteration(s)."
                ),
                run_id=run_id,
            )
            state.update(
                {
                    "updated_at": utc_now_iso(),
                    "current_phase": "implementation_planning",
                    "status": "blocked",
                    "latest_artifacts": merged_artifacts,
                    "pending_checkpoint": None,
                    "allowed_next_actions": ["revalidate_implementation_plan", "get_status", "request_change", "cancel_run"],
                    "last_error": error.to_response(),
                    "quality_reports": quality_reports,
                    "summary_for_user": (
                        "Phase 3 bị chặn vì implementation plan chưa qua Validator.review_plan hybrid. "
                        f"Report: `{review_report_path}`."
                    ),
                }
            )
            self.store.write_state(state)
            return self._status_response(state, created_new_run=False)

        last_sync = sync_implementation_plan_checkpoint(
            store=self.store,
            settings=self.settings,
            run_id=run_id,
            source_ref=str(state.get("source_ref") or ""),
            artifact_paths=merged_artifacts,
        )
        checkpoint_id = f"checkpoint_implementation_plan_{run_id}"
        state.update(
            {
                "updated_at": utc_now_iso(),
                "current_phase": "implementation_planning",
                "status": "waiting_implementation_plan_review",
                "latest_artifacts": merged_artifacts,
                "pending_checkpoint": {
                    "checkpoint_id": checkpoint_id,
                    "type": "implementation_plan_review",
                    "artifact_ref": _artifact_ref(plan_paths["implementation_plan"]),
                    "artifact_path": plan_paths["implementation_plan"],
                },
                "allowed_next_actions": ALLOWED_IMPLEMENTATION_PLAN_ACTIONS,
                "last_error": None,
                "last_sync": last_sync,
                "quality_reports": quality_reports,
                "summary_for_user": (
                    f"Đã duyệt design và tạo implementation plan cho run {run_id}. "
                    f"Validator.review_plan hybrid đã pass sau {review.repair_iterations} vòng repair, "
                    f"run workspace đã sẵn sàng trên branch `{workspace.branch}`, "
                    f"base `{workspace.base_sha[:12]}`, sync status={last_sync.get('status')}. "
                    "Run đang chờ review implementation plan trước khi slice tiếp theo tạo code/PR."
                ),
            }
        )
        self.store.write_state(state)
        return self._status_response(state, created_new_run=False)

    def _configure_plan_llm(self, *, run_id: str, supersede_existing: bool = False) -> None:
        if not bool(self.plan_step_review.get("enabled")):
            return
        client = ReviewableLlmClient(
            self.llm_client,
            store=self.store,
            run_id=run_id,
            review=self.plan_step_review,
        )
        if supersede_existing:
            client.supersede_existing_exchanges(reason="upstream_design_checkpoint_changed")
        self.developer.llm_client = client
        self.validator.llm_client = client

    def _pause_for_plan_step_review(
        self,
        *,
        run_id: str,
        progress: dict[str, object],
    ) -> dict[str, object]:
        state = self.store.read_state(run_id)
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
                "allowed_next_actions": ["continue_run", "revalidate_design", "get_status", "cancel_run"],
                "last_error": None,
                "summary_for_user": (
                    f"Phase 3 paused for LLM exchange review: {progress.get('call_id')}."
                ),
            }
        )
        self.store.write_state(state)
        return self._status_response(state, created_new_run=False)

    def _component_plan_context(
        self,
        *,
        state: dict[str, object],
        run_id: str,
        artifact_paths: dict[str, str],
        requirement_revision: int,
        requirement_contract_version: str,
    ) -> tuple[
        str,
        dict[str, object],
        dict[str, object],
        dict[str, object],
        dict[str, object],
    ]:
        """Load the immutable Vertical Design inputs only for V5 runs."""

        contract_version = COMPONENT_AWARE_IMPLEMENTATION_PLAN_VERSION
        if (
            str(state.get(VERTICAL_TRACE_STATE_KEY) or "") != VERTICAL_TRACE_GRAPH_VERSION
            or str(state.get(VERTICAL_TRACE_MODE_STATE_KEY) or "") != "enforce"
        ):
            raise HarnessError(
                "implementation_plan_contract_invalid",
                "Component-aware Plan V5 requires enforced Vertical Design traceability.",
                run_id=run_id,
            )
        design_ref = _required_artifact(artifact_paths, "vertical_design_graph", run_id=run_id)
        trace_ref = _required_artifact(artifact_paths, "vertical_trace_graph", run_id=run_id)
        landscape_ref = _required_artifact(artifact_paths, "repo_landscape", run_id=run_id)
        design_graph = validate_vertical_design_graph(
            _read_json_artifact(self._existing_artifact_path(design_ref, run_id=run_id), run_id=run_id),
            expected_run_id=run_id,
        )
        if str(design_graph.get("schema_version") or "") != str(state.get(DESIGNER_CONTRACT_STATE_KEY) or ""):
            raise HarnessError(
                "implementation_plan_contract_invalid",
                "Vertical Design graph does not match the run-pinned Designer contract.",
                run_id=run_id,
            )
        trace_graph = _read_json_artifact(
            self._existing_artifact_path(trace_ref, run_id=run_id), run_id=run_id
        )
        landscape = validate_repo_landscape(
            _read_json_artifact(
                self._existing_artifact_path(landscape_ref, run_id=run_id), run_id=run_id
            ),
            expected_run_id=run_id,
        )
        composition_findings = design_bundle_findings(design_graph, landscape=landscape)
        if composition_findings:
            raise HarnessError(
                "implementation_plan_design_composition_blocked",
                f"Vertical Design graph has {len(composition_findings)} unresolved runtime composition blocker(s).",
                run_id=run_id,
            )
        profile = _dict_value(state.get("profile_snapshot"))
        inputs = {
            "requirement_contract_version": requirement_contract_version,
            "requirement_revision": requirement_revision,
            "vertical_design_schema_version": str(design_graph.get("schema_version") or ""),
            "vertical_design_digest": str(design_graph.get("artifact_digest") or ""),
            "vertical_trace_schema_version": str(trace_graph.get("schema_version") or ""),
            "vertical_trace_digest": str(trace_graph.get("artifact_digest") or ""),
            "repo_landscape_schema_version": str(landscape.get("schema_version") or ""),
            "repo_landscape_digest": str(landscape.get("artifact_digest") or ""),
            "profile_snapshot_version": str(profile.get("version") or ""),
            "target_manifest_digest": str(profile.get("target_manifest_digest") or ""),
            "base_sha": str(profile.get("base_sha") or ""),
        }
        return contract_version, design_graph, trace_graph, landscape, inputs

    def _read_phase3_inputs(
        self,
        *,
        state: dict[str, object],
        run_id: str,
    ) -> tuple[CanonicalRequirementInput, dict[str, object]]:
        """Read frozen Phase 1 input and validate the V2 Phase 2 handoff before mutation."""

        try:
            frozen = read_frozen_requirement_input(store=self.store, state=state, run_id=run_id)
            artifact_paths = _string_dict(state.get("latest_artifacts"))
            graph_path = _required_artifact(artifact_paths, "requirement_graph", run_id=run_id)
            trace_path = _required_artifact(artifact_paths, "requirement_design_trace", run_id=run_id)
            saved_graph = _read_json_artifact(self._existing_artifact_path(graph_path, run_id=run_id), run_id=run_id)
            trace = _read_json_artifact(self._existing_artifact_path(trace_path, run_id=run_id), run_id=run_id)
            _require_v2_phase3_contract(
                canonical=frozen,
                canonical_graph=build_requirement_graph_v2(frozen.canonical_model),
                saved_graph=saved_graph,
                trace=trace,
                run_id=run_id,
            )
            if (
                str(state.get(VERTICAL_TRACE_STATE_KEY) or "") == VERTICAL_TRACE_GRAPH_VERSION
                and str(state.get(VERTICAL_TRACE_MODE_STATE_KEY) or "") == "enforce"
            ):
                design_graph_ref = _required_artifact(artifact_paths, "vertical_design_graph", run_id=run_id)
                vertical_trace_ref = _required_artifact(artifact_paths, "vertical_trace_graph", run_id=run_id)
                vertical_report_ref = _required_artifact(artifact_paths, "vertical_trace_validation", run_id=run_id)
                design_graph = _read_json_artifact(
                    self._existing_artifact_path(design_graph_ref, run_id=run_id),
                    run_id=run_id,
                )
                vertical_trace = _read_json_artifact(
                    self._existing_artifact_path(vertical_trace_ref, run_id=run_id),
                    run_id=run_id,
                )
                expected_trace = build_vertical_trace_graph(
                    requirement_model=frozen.canonical_model,
                    design_graph=design_graph,
                )
                validate_vertical_trace_graph(
                    vertical_trace,
                    expected_run_id=run_id,
                    expected_requirement_digest=str(expected_trace["binding"]["requirement_digest"]),
                    expected_design_digest=str(expected_trace["binding"]["design_graph_digest"]),
                )
                if vertical_trace.get("artifact_digest") != expected_trace.get("artifact_digest"):
                    raise HarnessError(
                        "vertical_trace_binding_stale",
                        "Vertical trace graph does not match the frozen Requirement and latest Design graph.",
                        run_id=run_id,
                    )
                vertical_report = _read_json_artifact(
                    self._existing_artifact_path(vertical_report_ref, run_id=run_id),
                    run_id=run_id,
                )
                validate_vertical_trace_report(
                    vertical_report,
                    graph=vertical_trace,
                    expected_mode="enforce",
                )
            return frozen, saved_graph
        except HarnessError as exc:
            raise HarnessError(
                "requirement_v2_phase3_input_invalid",
                f"Requirement V2 Phase 3 input is invalid: {exc.message}",
                run_id=run_id,
            ) from exc

    def _require_design_checkpoint(
        self,
        state: dict[str, object],
        *,
        run_id: str,
        checkpoint_id: str | None,
    ) -> None:
        if str(state.get("status")) != "waiting_design_approval":
            raise HarnessError(
                "checkpoint_not_current",
                f"Run is not waiting for design approval: {run_id}",
                run_id=run_id,
            )
        quality_reports = _dict_value(state.get("quality_reports"))
        design_validation = _dict_value(quality_reports.get("design_validation"))
        latest_artifacts = _dict_value(state.get("latest_artifacts"))
        accepted_validation_modes = {
            "design_validation_hybrid_v2",
            "design_validation_progressive_v1",
            "vertical_design_graph_v1",
            "vertical_design_graph_v2",
        }
        if (
            not bool(design_validation.get("ok"))
            or str(design_validation.get("mode") or "") not in accepted_validation_modes
            or not str(latest_artifacts.get("design_validation_report") or "").strip()
        ):
            raise HarnessError(
                "design_validation_required",
                "Design must pass the configured Design Validator before Phase 3 approval. Run revalidate-design first.",
                run_id=run_id,
            )
        checkpoint = _dict_value(state.get("pending_checkpoint"))
        if not checkpoint:
            raise HarnessError(
                "no_pending_checkpoint",
                f"Run does not have a pending checkpoint: {run_id}",
                run_id=run_id,
            )
        if checkpoint.get("type") != "design_approval":
            raise HarnessError(
                "checkpoint_not_current",
                f"Pending checkpoint is not a design checkpoint: {run_id}",
                run_id=run_id,
            )
        current_checkpoint_id = str(checkpoint.get("checkpoint_id") or "")
        if checkpoint_id and checkpoint_id != current_checkpoint_id:
            raise HarnessError(
                "checkpoint_not_current",
                f"Checkpoint is not current: {checkpoint_id}",
                run_id=run_id,
            )

    def _existing_artifact_path(self, relative_path: str, *, run_id: str) -> Path:
        path = (self.store.repo_root / relative_path).resolve()
        if not path.exists():
            raise HarnessError(
                "approved_design_not_found",
                f"Approved artifact does not exist: {relative_path}",
                run_id=run_id,
            )
        return path

    def _mark_phase3_failed(self, state: dict[str, object], *, run_id: str, error: HarnessError) -> None:
        """Ghi rõ lỗi Phase 3 để run không kẹt với checkpoint design cũ."""

        if error.error_code in DESIGN_ROUTING_ERROR_CODES:
            state.update(
                {
                    "updated_at": utc_now_iso(),
                    "current_phase": "design_review",
                    "status": "blocked",
                    "pending_checkpoint": None,
                    "allowed_next_actions": ["revalidate_design", "get_status", "request_change", "cancel_run"],
                    "last_error": HarnessError(error.error_code, error.message, run_id=run_id).to_response(),
                    "summary_for_user": (
                        "Design chưa đủ thông tin định tuyến component để lập implementation plan; "
                        "cần revalidate design trước khi thử lại Phase 3."
                    ),
                }
            )
            self.store.write_state(state)
            return

        state.update(
            {
                "updated_at": utc_now_iso(),
                "current_phase": "implementation_planning",
                "status": "failed",
                "pending_checkpoint": None,
                "allowed_next_actions": ["get_status", "cancel_run"],
                "last_error": HarnessError(error.error_code, error.message, run_id=run_id).to_response(),
                "summary_for_user": f"Phase 3 lỗi khi tạo implementation plan: {error.message}",
            }
        )
        self.store.write_state(state)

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


def _with_runtime_config(
    inputs: dict[str, object],
    *,
    planning_policy,
    target_path: Path,
    target_files: list[str],
) -> dict[str, object]:
    """Bind a V5 plan to the runtime config facts the Planner and Validator both see."""

    if not runtime_config_policy(
        planning_policy.project_profile_id
    ):
        return inputs
    return {
        **inputs,
        "repo_runtime_config": collect_repo_runtime_config(target_path=target_path, source_files=target_files),
    }


def _with_repo_target_facts(
    inputs: dict[str, object],
    *,
    provider,
    target_path: Path,
    vertical_design_graph: dict[str, object],
    target_files: list[str] | None = None,
) -> dict[str, object]:
    """Record repository facts about runtime targets that the Planner cannot see in the Design.

    `repo_symbol_kinds`: whether a target named like its file is a class or a function.
    `repo_target_callers`: the other files that call or register an existing target.
    `repo_target_tests`: the existing tests that import a target or attachment-owner file.
    `repo_after_mount_middleware`: middleware (error handlers) registered after a target's file or
    its registering file is mounted.
    """

    targets: list[tuple[str, str]] = []
    files: set[str] = set()
    for node in _dict_items(vertical_design_graph.get("nodes")):
        binding = node.get("runtime_binding")
        if not isinstance(binding, dict):
            continue
        target = binding.get("target") if isinstance(binding.get("target"), dict) else {}
        path = str(target.get("path") or "").strip().replace("\\", "/")
        symbol = str(target.get("symbol") or "").strip()
        if path and symbol and (target_path / path).is_file():
            targets.append((path, symbol))
        attachment = binding.get("attachment") if isinstance(binding.get("attachment"), dict) else {}
        for candidate in (path, str(attachment.get("owner_path") or "").strip().replace("\\", "/")):
            if candidate and (target_path / candidate).is_file():
                files.add(candidate)
    # Only these targets are ambiguous: the Planner binds legacy methods to them by kind.
    same_name = [
        (path, symbol)
        for path, symbol in targets
        if path.endswith(".ts") and Path(path).stem.lower() == symbol.lower()
    ]
    facts: dict[str, object] = {}
    if same_name:
        facts["repo_symbol_kinds"] = provider.symbol_kinds(target_path, same_name)
    if targets:
        facts["repo_target_callers"] = provider.target_callers(target_path, targets)
        mounted = sorted(
            {path for path, _ in targets}
            | {
                str(caller.get("path") or "")
                for item in _dict_items(facts["repo_target_callers"])
                for caller in _dict_items(item.get("callers"))
            }
            - {""}
        )
        middleware = after_mount_middleware(target_path, files=mounted, source_files=list(target_files or []))
        if middleware:
            facts["repo_after_mount_middleware"] = [
                {"path": path, "middleware": items} for path, items in middleware.items()
            ]
    if files:
        facts["repo_target_tests"] = provider.target_tests(target_path, sorted(files))
    return {**inputs, **facts} if facts else inputs


def _with_unit_test_environment(
    inputs: dict[str, object],
    *,
    state: dict[str, object],
    target_path: Path,
    repo_landscape: dict[str, object],
) -> dict[str, object]:
    """Record how the repository's unit tests run, from the same scan the Designer's UI context uses."""

    profile = _dict_value(state.get("profile_snapshot"))
    context = build_ui_repo_context(
        target_path=target_path,
        landscape=repo_landscape,
        project_profile_id=str(profile.get("project_profile_id") or "typescript_fullstack_v1"),
        verification_policy_version=str(profile.get("verification_policy_version") or ""),
    )
    verification = _dict_value(_dict_value(context).get("verification"))
    environment = {
        key: verification[key]
        for key in ("unit_environment", "dom_capable", "dom_test_directive")
        if key in verification
    }
    return {**inputs, "repo_unit_test_environment": environment} if environment else inputs


def _target_source_files(
    target_path: Path,
    *,
    state: dict[str, object] | None = None,
    run_id: str = "",
) -> list[str]:
    snapshot = read_profile_snapshot(state or {}, run_id=run_id or None)
    if snapshot is None:
        raise HarnessError(
            "legacy_execution_profile_retired",
            "Phase 3 artifact generation requires an immutable project profile snapshot.",
            run_id=run_id or None,
        )
    return discover_profile_source_files(
        target_path=target_path,
        snapshot=snapshot,
        run_id=run_id,
    )


def _phase3_profile_context(*, state: dict[str, object], run_id: str):
    snapshot = read_profile_snapshot(state, run_id=run_id)
    if snapshot is None:
        raise HarnessError(
            "legacy_execution_profile_retired",
            "Phase 3 artifact generation requires an immutable project profile snapshot.",
            run_id=run_id,
        )
    return (
        planning_path_policy_from_snapshot(snapshot, run_id=run_id),
        prompt_directive_from_snapshot(snapshot, run_id=run_id),
        verification_stage_policy_from_snapshot(snapshot, run_id=run_id),
    )


def _next_implementation_plan_version(artifact_dir: Path) -> int:
    versions = []
    for path in artifact_dir.glob("implementation_plan_structured_v*.json"):
        match = re.search(r"_v(\d+)\.json$", path.name)
        if match:
            versions.append(int(match.group(1)))
    return max(versions, default=0) + 1


# In-progress plan statuses; finding one under the run lock means the plan run was killed (graph `running` nodes).
_INTERRUPTED_PLAN_STATUSES = {
    "implementation_planning",
    "implementation_plan_validating",
    "implementation_plan_repairing",
    "implementation_plan_revalidating",
}


def _previous_review_round(
    previous_plan: dict[str, object],
    plan: dict[str, object],
    review: object,
) -> dict[str, object]:
    """What the next Validator round re-checks: the last blocking issues and what the repair changed."""

    before = {str(unit.get("unit_id") or ""): unit for unit in _dict_list(previous_plan.get("work_units"))}
    return {
        "blocking_issues": list(getattr(review, "issues", [])),
        "changed_unit_ids": sorted(
            str(unit.get("unit_id") or "")
            for unit in _dict_list(plan.get("work_units"))
            if unit != before.get(str(unit.get("unit_id") or ""))
        ),
        "changed_plan_fields": [
            key
            for key in ("runtime_config_impact", "implementation_signature_contract")
            if previous_plan.get(key) != plan.get(key)
        ],
    }


def _plan_review_error_code(review: object, *, stalled: bool) -> str:
    if getattr(review, "inconclusive", False):
        return "implementation_plan_review_inconclusive"
    return "implementation_plan_repair_stalled" if stalled else "implementation_plan_review_failed"


def _plan_review_fingerprint(structured_plan: dict[str, object], issues: list[str]) -> str:
    payload = {
        "work_units": structured_plan.get("work_units", []),
        "implementation_steps": structured_plan.get("implementation_steps", []),
        "proposed_files": structured_plan.get("proposed_files", []),
        "design_mappings": structured_plan.get("design_mappings", []),
        "implementation_signature_contract": structured_plan.get(
            "implementation_signature_contract", {}
        ),
        "verification_stage_ids": structured_plan.get("verification_stage_ids", []),
        "test_intents": structured_plan.get("test_intents", []),
        "issues": issues,
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)


def _bind_plan_review_to_structured_plan(
    *,
    store: RuntimeStore,
    structured_plan_path: str,
    structured_plan: dict[str, object],
    review_report: dict[str, object],
) -> dict[str, object]:
    """Bind review với đúng bytes/version của structured plan đã được ghi."""

    path = Path(structured_plan_path)
    if not path.is_absolute():
        path = store.repo_root / path
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return {
        **review_report,
        "implementation_plan_contract_version": str(structured_plan.get("version") or ""),
        "implementation_plan_sha256": f"sha256:{digest}",
    }


def _required_artifact(artifact_paths: dict[str, str], key: str, *, run_id: str) -> str:
    value = artifact_paths.get(key, "")
    if not value:
        raise HarnessError(
            "approved_design_not_found",
            f"Run does not have an approved artifact `{key}`: {run_id}",
            run_id=run_id,
        )
    return value


def _optional_artifacts(artifact_paths: dict[str, str], *keys: str) -> dict[str, str]:
    return {key: artifact_paths[key] for key in keys if artifact_paths.get(key)}


def _read_json_artifact(path: Path, *, run_id: str) -> dict[str, object]:
    record_read(path)
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise HarnessError(
            "approved_design_not_found",
            f"Approved JSON artifact is not valid JSON: {path.name}",
            run_id=run_id,
        ) from exc
    if not isinstance(parsed, dict):
        raise HarnessError(
            "approved_design_not_found",
            f"Approved JSON artifact must be an object: {path.name}",
            run_id=run_id,
        )
    return parsed


def _string_dict(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(key): str(item) for key, item in value.items()}


def _issue_key_from_state(state: dict[str, object]) -> str:
    source_ref = str(state.get("source_ref") or "")
    if source_ref.startswith("jira_issue:"):
        return source_ref.split(":", 1)[1]
    dataset = str(state.get("dataset") or "")
    use_case = str(state.get("use_case") or "")
    if dataset and use_case:
        return f"{dataset}-{use_case}"
    return use_case or "SDLC"


def _artifact_ref(path: str) -> str:
    name = path.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
    return name.rsplit(".", 1)[0]


def _require_v2_phase3_contract(
    *,
    canonical: CanonicalRequirementInput,
    canonical_graph: dict[str, object],
    saved_graph: dict[str, object],
    trace: dict[str, object],
    run_id: str,
) -> None:
    revision = canonical.canonical_model.revision
    model_ref = canonical.approved_artifacts.get("requirement_model", "")
    if (
        saved_graph.get("source_graph_version") != "requirement_graph_v2"
        or saved_graph.get("requirement_contract_version") != "v2"
        or saved_graph.get("revision") != revision
        or saved_graph.get("requirements") != canonical_graph.get("requirements")
    ):
        raise HarnessError(
            "requirement_v2_phase3_input_invalid",
            "Saved requirement graph does not match the frozen canonical Requirement V2 model.",
            run_id=run_id,
        )
    trace_inputs = _dict_value(trace.get("inputs"))
    if (
        trace.get("mode") != "traceability_v2"
        or trace.get("requirement_contract_version") != "v2"
        or trace.get("requirement_revision") != revision
        or str(trace_inputs.get("requirement_model") or "") != model_ref
    ):
        raise HarnessError(
            "requirement_v2_phase3_input_invalid",
            "Requirement-design trace metadata does not match the frozen canonical revision.",
            run_id=run_id,
        )
    expected_ids = [
        str(item.get("id") or "")
        for item in _dict_list(canonical_graph.get("requirements"))
        if str(item.get("id") or "")
    ]
    for trace_key in ("class_trace", "sequence_trace"):
        actual_ids = [
            str(item.get("requirement") or "")
            for item in _dict_list(trace.get(trace_key))
            if str(item.get("requirement") or "")
        ]
        if len(actual_ids) != len(set(actual_ids)) or set(actual_ids) != set(expected_ids):
            raise HarnessError(
                "requirement_v2_phase3_input_invalid",
                f"{trace_key} does not contain each canonical stable requirement ID exactly once.",
                run_id=run_id,
            )


def _dict_list(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]
