"""Run intake, frozen inputs, checkpoint sync and public status shared by the two requirement workflows."""
from __future__ import annotations

from typing import Any

from ..agents.requirements.source_tools import RequirementSourceCatalog
from ..core.config import Settings
from ..core.errors import HarnessError
from ..core.run_state import (
    DESIGNER_CONTRACT_STATE_KEY, IMPLEMENTATION_PLAN_CONTRACT_STATE_KEY, REPO_DISCOVERY_CONTRACT_STATE_KEY,
    UIUX_CONTRACT_STATE_KEY, UIUX_MODE_STATE_KEY, VERTICAL_TRACE_STATE_KEY,
)
from ..llm.phase_worker import pin_phase_worker
from ..llm.step_review import LlmStepReviewRequired
from ..profiles import CURRENT_CONTRACT_PINS, build_profile_snapshot, profile_status_metadata, retired_contract_pins
from ..sources.fixtures import UseCaseSource, load_use_case, source_provenance_entry
from ..sources.jira import load_jira_issue_source
from ..sources.snapshot import load_source_snapshot_v2, read_source_snapshot_v2, write_source_snapshot_v2, write_use_case_packet
from ..storage.requirement_gaps import finish_gap_report, gap_report_summary, read_requirement_gap_report, write_requirement_gap_report
from ..storage.requirement_session import SESSION_FILENAME, read_requirement_session, requirement_session_summary
from ..storage.runtime import RuntimeStore, utc_now_iso
from .requirement_markdown_flow import FLOW_RECORD, MARKDOWN_FLOW_VERSION

ALLOWED_REQUIREMENT_DRAFTING_ACTIONS = ["continue_run", "get_status", "cancel_run"]
ALLOWED_CODE_REVIEW_READY_ACTIONS = ["approve_checkpoint", "get_status", "sync_run", "cancel_run"]


class RunIntake:
    def __init__(
        self,
        settings: Settings,
        *,
        requirement_step_review: dict[str, object] | None = None,
    ):
        self.settings = settings
        self.store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)
        self.requirement_step_review = dict(requirement_step_review or {})

    def _normalized_artifacts(self, state: dict[str, object]) -> dict[str, str]:
        value = state.get("latest_artifacts")
        if not isinstance(value, dict):
            raise HarnessError("sync_not_ready", "Run artifacts are not ready.", run_id=str(state.get("run_id") or ""))
        return {str(key): str(item) for key, item in value.items()}

    def _opencode_model(self, state: dict[str, Any], *, run_id: str) -> str | None:
        """The run's OpenCode model; a run pinned to a retired OpenCode Phase 1 flow cannot continue."""

        model = state.get("requirement_opencode_model")
        if not model:
            return None
        if state.get("requirement_opencode_flow") != MARKDOWN_FLOW_VERSION:
            raise HarnessError(
                "requirement_session_not_resumable",
                "This run uses a retired OpenCode Phase 1 flow; start a new run.",
                run_id=run_id,
            )
        return str(model)

    def start_or_get_run(self, *, dataset: str, use_case: str, requested_by: str) -> dict[str, object]:
        """Tạo run mới hoặc trả active run hiện tại cho cùng source_ref."""

        source = load_use_case(dataset=dataset, use_case=use_case, repo_root=self.settings.repo_root)
        return self._start_from_source(source=source, requested_by=requested_by)

    def start_from_jira(self, *, issue_key: str, requested_by: str) -> dict[str, object]:
        """Tạo run từ Jira issue hoặc trả active run hiện tại cho cùng issue."""

        source = load_jira_issue_source(settings=self.settings, issue_key=issue_key)
        return self._start_from_source(source=source, requested_by=requested_by)

    def _start_from_source(self, *, source: UseCaseSource, requested_by: str) -> dict[str, object]:
        """Chạy Phase 1 từ source đã được load, bất kể source là fixture hay Jira."""

        active_state = self.store.find_active_run(source.source_ref)
        if active_state and not retired_contract_pins(active_state):
            return self._status_response(active_state, created_new_run=False)

        run_id = self.store.new_run_id()
        now = utc_now_iso()
        state: dict[str, object] = {
            "ok": True,
            "run_id": run_id,
            "source_ref": source.source_ref,
            "dataset": source.dataset,
            "use_case": source.use_case,
            "requested_by": requested_by,
            "requirement_contract_version": self.settings.requirement_contract_version,
            "requirement_clarification_policy_version": "clarification_disposition_v3",
            REPO_DISCOVERY_CONTRACT_STATE_KEY: "repo_landscape_v1",
            "created_at": now,
            "updated_at": now,
            "current_phase": "requirement_drafting",
            "status": "requirement_drafting",
            "latest_artifacts": {},
            "pending_checkpoint": None,
            "allowed_next_actions": list(ALLOWED_REQUIREMENT_DRAFTING_ACTIONS),
            "last_sync": None,
            "last_error": None,
            "phase_worker_config": pin_phase_worker(self.settings),
            "llm": {
                "mode": self.settings.llm_mode,
                "model": self.settings.llm_model,
            },
            "summary_for_user": "Đang chuẩn hóa use case thành Requirement Model V2.",
        }
        self._pin_requirement_flow(state)
        state.update(CURRENT_CONTRACT_PINS)
        state[VERTICAL_TRACE_STATE_KEY] = "vertical_trace_graph_v1"
        if self.settings.project_profile_id:
            state["profile_snapshot"] = build_profile_snapshot(
                project_profile_id=self.settings.project_profile_id,
                target_remote=self.settings.target_repo_remote,
                target_base_branch=self.settings.target_base_branch,
            ).to_dict()
        self.store.write_state(state)
        self.store.register_active_run(source.source_ref, run_id)

        return self._process_requirement(source=source, state=state, resume=False)

    def continue_requirement_run(self, *, run_id: str) -> dict[str, object]:
        """Tiếp tục Requirement loop từ immutable snapshot của chính run."""

        state = self.store.read_state(run_id)
        if str(state.get("status") or "") not in {"requirement_drafting", "requirement_paused"}:
            raise HarnessError(
                "requirement_session_not_resumable",
                f"Requirement run cannot continue from status {state.get('status')!r}.",
                run_id=run_id,
            )
        artifacts = self._normalized_artifacts(state)
        source_snapshot_ref = artifacts.get("requirement_source_snapshot")
        if not source_snapshot_ref:
            raise HarnessError(
                "requirement_session_not_resumable",
                "Requirement run has no frozen source snapshot.",
                run_id=run_id,
            )
        source = load_source_snapshot_v2(
            store=self.store,
            run_id=run_id,
            artifact_ref=source_snapshot_ref,
        )
        return self._process_requirement(source=source, state=state, resume=True)

    def _requirement_sync_context(self, state: dict[str, object]) -> dict[str, object]:
        checkpoint = state.get("pending_checkpoint")
        context: dict[str, object] = {
            "requirement_contract_version": str(state.get("requirement_contract_version") or "v2"),
            "status": str(state.get("status") or ""),
        }
        if isinstance(checkpoint, dict):
            context["checkpoint_type"] = str(checkpoint.get("type") or "")
            context["current_question"] = checkpoint.get("current_question")
            context["remaining_blocking_count"] = checkpoint.get("remaining_blocking_count", 0)
            context["deferred_to_design_count"] = checkpoint.get("deferred_to_design_count", 0)
            context["deferred_to_design_question_ids"] = checkpoint.get(
                "deferred_to_design_question_ids",
                [],
            )
            context["challengeable_assumption_count"] = checkpoint.get(
                "challengeable_assumption_count",
                0,
            )
            context["challengeable_assumption_ids"] = checkpoint.get(
                "challengeable_assumption_ids",
                [],
            )
        decision = state.get("latest_requirement_decision")
        if isinstance(decision, dict):
            context["decision_summary"] = {
                "id": decision.get("id"),
                "question_id": decision.get("question_id"),
                "status": decision.get("status"),
                "answered_by": decision.get("answered_by"),
            }
        quality_reports = state.get("quality_reports")
        requirement_quality = (
            quality_reports.get("requirement_model_v2")
            if isinstance(quality_reports, dict)
            else None
        )
        checklist = (
            requirement_quality.get("quality_checklist")
            if isinstance(requirement_quality, dict)
            else None
        )
        if isinstance(checklist, dict):
            context["quality_checklist"] = {
                "status": checklist.get("status"),
                "blocking_failure_count": checklist.get("blocking_failure_count", 0),
                "blocking_question_ids": checklist.get("blocking_question_ids", []),
            }
        assumption_challenge = (
            quality_reports.get("requirement_assumption_challenge")
            if isinstance(quality_reports, dict)
            else None
        )
        if isinstance(assumption_challenge, dict):
            context["assumption_challenge"] = {
                "status": assumption_challenge.get("status"),
                "assumption_id": assumption_challenge.get("assumption_id"),
                "origin": assumption_challenge.get("origin"),
                "question_id": assumption_challenge.get("question_id"),
                "challenged_by": assumption_challenge.get("challenged_by"),
            }
        return context

    def get_status(self, *, run_id: str) -> dict[str, object]:
        """Đọc state hiện tại của run để Niko phản hồi người dùng."""

        state = self.store.read_state(run_id)
        return self._status_response(state, created_new_run=False)

    def sync_run(self, *, run_id: str) -> dict[str, object]:
        """Sync lại checkpoint hiện tại của run lên tool theo config hiện tại."""

        from ..sync import sync_design_checkpoint, sync_implementation_plan_checkpoint, sync_requirement_checkpoint

        state = self.store.read_state(run_id)
        artifact_paths = state.get("latest_artifacts")
        if not isinstance(artifact_paths, dict):
            from ..core.errors import HarnessError

            raise HarnessError("sync_not_ready", f"Run is not ready for sync: {run_id}", run_id=run_id)
        source_ref = str(state.get("source_ref", ""))
        normalized_artifacts = {str(key): str(value) for key, value in artifact_paths.items()}
        checkpoint = state.get("pending_checkpoint")
        checkpoint_type = checkpoint.get("type") if isinstance(checkpoint, dict) else ""
        if checkpoint_type == "implementation_plan_review" and "implementation_plan" in normalized_artifacts:
            last_sync = sync_implementation_plan_checkpoint(
                store=self.store,
                settings=self.settings,
                run_id=run_id,
                source_ref=source_ref,
                artifact_paths=normalized_artifacts,
            )
            waiting_text = "Run vẫn đang chờ anh review implementation plan trước khi sang Phase 4."
        elif checkpoint_type == "design_approval" and "design_artifact" in normalized_artifacts:
            last_sync = sync_design_checkpoint(
                store=self.store,
                settings=self.settings,
                run_id=run_id,
                source_ref=source_ref,
                artifact_paths=normalized_artifacts,
            )
            waiting_text = "Run vẫn đang chờ anh review design trước khi sang Phase 3."
        elif checkpoint_type in {
            "requirement_approval",
            "requirement_clarification",
            "requirement_clarification_continue",
        } and "requirement_packet" in normalized_artifacts:
            last_sync = sync_requirement_checkpoint(
                store=self.store,
                settings=self.settings,
                run_id=run_id,
                source_ref=source_ref,
                artifact_paths=normalized_artifacts,
                checkpoint_context=self._requirement_sync_context(state),
            )
            if checkpoint_type == "requirement_clarification":
                waiting_text = "Run vẫn đang chờ anh trả lời câu hỏi làm rõ requirement hiện tại."
            elif checkpoint_type == "requirement_clarification_continue":
                waiting_text = "Phiên làm rõ đã đạt giới hạn; dùng continue_run để mở tối đa 5 câu tiếp theo."
            else:
                waiting_text = "Run vẫn đang chờ anh duyệt requirement trước khi chuyển sang design."
        else:
            from ..core.errors import HarnessError

            raise HarnessError("sync_not_ready", f"Run is not ready for sync: {run_id}", run_id=run_id)
        state.update(
            {
                "updated_at": utc_now_iso(),
                "last_sync": last_sync,
                "summary_for_user": (
                    f"Đã chạy sync cho run {run_id}; sync status={last_sync.get('status')}. "
                    f"{waiting_text}"
                ),
            }
        )
        self.store.write_state(state)
        return self._status_response(state, created_new_run=False)

    def _developer_retry_allowed(self, state: dict[str, object]) -> bool:
        return False

    def _status_response(self, state: dict[str, object], *, created_new_run: bool) -> dict[str, object]:
        """Chuẩn hóa JSON response cho cả start và get-status."""

        allowed_next_actions = [str(action) for action in state.get("allowed_next_actions", []) if action]
        last_error = state.get("last_error")
        latest_artifacts = state.get("latest_artifacts")
        public_artifacts = dict(latest_artifacts) if isinstance(latest_artifacts, dict) else {}
        public_artifacts.pop("requirement_loop_session", None)
        legacy_verification_repair = (
            str(state.get("status") or "") == "blocked"
            and isinstance(last_error, dict)
            and last_error.get("error_code") == "test_failed"
            and isinstance(latest_artifacts, dict)
            and bool(latest_artifacts.get("developer_work_packet"))
            and bool(latest_artifacts.get("code_change_report"))
            and bool(latest_artifacts.get("test_report"))
            and not bool(latest_artifacts.get("implementation_repair_feedback"))
            and not (
                isinstance(state.get("quality_reports"), dict)
                and bool(state["quality_reports"].get("verification"))
            )
        )
        if legacy_verification_repair and "continue_run" not in allowed_next_actions:
            allowed_next_actions.insert(0, "continue_run")
        if self._developer_retry_allowed(state) and "continue_run" not in allowed_next_actions:
            allowed_next_actions.insert(0, "continue_run")
        profiled_qa_path_retry = (
            str(state.get("status") or "") == "blocked"
            and str(state.get("current_phase") or "") == "qa_testing"
            and isinstance(last_error, dict)
            and last_error.get("error_code") == "developer_act_unsafe_path"
            and str(last_error.get("message") or "").startswith(
                "Unsafe or unsupported Developer.act path:"
            )
            and isinstance(state.get("profile_snapshot"), dict)
            and bool(state.get("profile_snapshot"))
        )
        if profiled_qa_path_retry and "continue_run" not in allowed_next_actions:
            allowed_next_actions.insert(0, "continue_run")
        if (
            str(state.get("status") or "") in {"implementation_repair_needed", "implementation_traced"}
            and "revalidate_implementation" not in allowed_next_actions
        ):
            allowed_next_actions.insert(1 if allowed_next_actions else 0, "revalidate_implementation")
        response = {
            "ok": True,
            "created_new_run": created_new_run,
            "source_ref": state.get("source_ref"),
            "run_id": state.get("run_id"),
            "requirement_contract_version": state.get("requirement_contract_version", "v2"),
            "requirement_clarification_policy_version": state.get(
                "requirement_clarification_policy_version",
                "legacy_blocking_v1",
            ),
            REPO_DISCOVERY_CONTRACT_STATE_KEY: state.get(REPO_DISCOVERY_CONTRACT_STATE_KEY),
            DESIGNER_CONTRACT_STATE_KEY: state.get(DESIGNER_CONTRACT_STATE_KEY),
            UIUX_MODE_STATE_KEY: state.get(UIUX_MODE_STATE_KEY, "off"),
            UIUX_CONTRACT_STATE_KEY: state.get(UIUX_CONTRACT_STATE_KEY, ""),
            VERTICAL_TRACE_STATE_KEY: state.get(VERTICAL_TRACE_STATE_KEY),
            IMPLEMENTATION_PLAN_CONTRACT_STATE_KEY: state.get(IMPLEMENTATION_PLAN_CONTRACT_STATE_KEY),
            "vertical_trace_mode": state.get("vertical_trace_mode"),
            "execution_profile": profile_status_metadata(state),
            "current_phase": state.get("current_phase"),
            "status": state.get("status"),
            "latest_artifacts": public_artifacts,
            "pending_checkpoint": state.get("pending_checkpoint"),
            "pending_step_review": state.get("pending_step_review"),
            "allowed_next_actions": allowed_next_actions,
            "last_sync": state.get("last_sync"),
            "last_error": state.get("last_error"),
            "quality_reports": state.get("quality_reports", {}),
            "workspace": state.get("workspace"),
            "summary_for_user": state.get("summary_for_user"),
            "llm": state.get("llm"),
            "developer_execution": state.get("developer_execution", {}),
            "designer_execution": state.get("designer_execution", {}),
            "traceability_diagnostics": state.get("traceability_diagnostics", []),
        }
        requirement_execution = self._requirement_execution_summary(str(state.get("run_id") or ""))
        persisted_execution = state.get("requirement_execution")
        step_review = persisted_execution.get("step_review") if isinstance(persisted_execution, dict) else None
        if requirement_execution is None and isinstance(step_review, dict):
            requirement_execution = {}  # The OpenCode flow has no source-loop session, only its step review.
        if requirement_execution is not None:
            if isinstance(step_review, dict):
                requirement_execution["step_review"] = dict(step_review)
            response["requirement_execution"] = requirement_execution
        checkpoint = response.get("pending_checkpoint")
        last_sync = response.get("last_sync")
        last_error = response.get("last_error")
        if (
            response.get("status") == "failed"
            and str(response.get("current_phase") or "").startswith("design_")
            and isinstance(last_error, dict)
            and last_error.get("error_code") == "validator_traceability_failed"
        ):
            allowed_actions = [str(action) for action in response["allowed_next_actions"]]
            if "revalidate_design" not in allowed_actions:
                allowed_actions.insert(0, "revalidate_design")
            response["allowed_next_actions"] = allowed_actions
        if response.get("current_phase") == "implementation_planning" and response.get("status") in {
            "waiting_implementation_plan_review",
            "blocked",
            "design_blocked",
        }:
            allowed_actions = [str(action) for action in response["allowed_next_actions"]]
            if "revalidate_implementation_plan" not in allowed_actions:
                allowed_actions.insert(0, "revalidate_implementation_plan")
            response["allowed_next_actions"] = allowed_actions
        if response.get("current_phase") == "design_review" and response.get("status") in {
            "waiting_design_approval",
            "blocked",
        }:
            allowed_actions = [str(action) for action in response["allowed_next_actions"]]
            if "revalidate_design" not in allowed_actions:
                allowed_actions.insert(0, "revalidate_design")
            response["allowed_next_actions"] = allowed_actions
        if (
            isinstance(checkpoint, dict)
            and isinstance(last_sync, dict)
            and str(last_sync.get("status") or "") in {"failed", "partial_failed"}
        ):
            allowed_actions = [str(action) for action in response["allowed_next_actions"]]
            if "sync_run" not in allowed_actions:
                insert_at = allowed_actions.index("cancel_run") if "cancel_run" in allowed_actions else len(allowed_actions)
                allowed_actions.insert(insert_at, "sync_run")
            response["allowed_next_actions"] = allowed_actions
        if (
            response.get("status") == "code_review_ready"
            and isinstance(checkpoint, dict)
            and checkpoint.get("type") == "code_review"
        ):
            run_id = str(response.get("run_id") or "")
            pull_request_url = str(checkpoint.get("pull_request_url") or "").strip()
            if pull_request_url:
                draft_pr_summary = f"Draft PR: {pull_request_url}. "
            else:
                draft_pr_summary = "Draft PR đã được tạo. "
            response["allowed_next_actions"] = list(ALLOWED_CODE_REVIEW_READY_ACTIONS)
            response["summary_for_user"] = (
                f"Checkpoint Code Review đã sẵn sàng cho run {run_id}. "
                f"{draft_pr_summary}"
                "Anh có thể approve checkpoint để chuyển Draft PR thành Ready for review."
            )
        return response

    def _requirement_execution_summary(self, run_id: str) -> dict[str, object] | None:
        if not run_id or not self.store.artifact_path(run_id, SESSION_FILENAME).exists():
            return None
        try:
            session = read_requirement_session(store=self.store, run_id=run_id)
            return requirement_session_summary(session)
        except HarnessError:
            return {"schema_version": "requirement_loop_session_v1", "status": "invalid"}

    def _pin_requirement_flow(self, state: dict[str, object]) -> None:
        """The legacy path has no markdown flow pins."""

    def _process_requirement(self, *, source: UseCaseSource, state: dict[str, object], resume: bool) -> dict[str, object]:
        raise NotImplementedError

    def _prepare_requirement_inputs(
        self, source: UseCaseSource, state: dict[str, object], *, resume: bool,
    ) -> tuple[dict[str, str], RequirementSourceCatalog]:
        run_id = str(state["run_id"])
        existing_artifacts = self._normalized_artifacts(state)
        if resume:
            use_case_packet_path = existing_artifacts.get("use_case_packet", "")
            source_snapshot_path = existing_artifacts.get("requirement_source_snapshot", "")
            if not use_case_packet_path or not source_snapshot_path:
                raise HarnessError(
                    "requirement_session_not_resumable",
                    "Requirement run is missing its frozen input artifacts.",
                    run_id=run_id,
                )
        else:
            use_case_packet_path = write_use_case_packet(store=self.store, run_id=run_id, source=source)
            source_snapshot_path = write_source_snapshot_v2(store=self.store, run_id=run_id, source=source)
            existing_artifacts.update(
                {
                    "use_case_packet": use_case_packet_path,
                    "requirement_source_snapshot": source_snapshot_path,
                }
            )
            state.update(
                {
                    "updated_at": utc_now_iso(),
                    "latest_artifacts": existing_artifacts,
                    "status": "requirement_drafting",
                    "current_phase": "requirement_drafting",
                    "allowed_next_actions": list(ALLOWED_REQUIREMENT_DRAFTING_ACTIONS),
                }
            )
            self.store.write_state(state)
        source_entry = source_provenance_entry(source=source, artifact_ref=source_snapshot_path)
        verified_source_text = read_source_snapshot_v2(
            store=self.store,
            run_id=run_id,
            expected_source=source_entry,
        )
        source_catalog = RequirementSourceCatalog(
            run_id=run_id,
            sources=[source_entry],
            source_text_by_id={source.source_id: verified_source_text},
        )
        return existing_artifacts, source_catalog

    def _requirement_failure(self, state: dict[str, object], exc: HarnessError, *, resume: bool) -> dict[str, object]:
        run_id = str(state["run_id"])
        if exc.error_code == "requirement_session_not_resumable" and resume:
            raise exc
        latest_artifacts = self._normalized_artifacts(state)
        for key, filename in (
            ("requirement_loop_session", SESSION_FILENAME),
            ("requirement_markdown_flow", FLOW_RECORD),
            ("requirement_source_manifest", "requirement_source_manifest_v1.json"),
            ("requirement_source_journal", "requirement_source_journal_v1.json"),
            ("requirement_gap_report", "requirement_gap_report_v1.json"),
            ("requirement_delta", "requirement_delta_v1_a1.json"),
        ):
            path = self.store.artifact_path(run_id, filename)
            if path.exists():
                latest_artifacts[key] = self.store.relative(path)
        if isinstance(exc, LlmStepReviewRequired):
            # The OpenCode flow keeps no source-loop session, so the summary may be empty.
            requirement_execution = self._requirement_execution_summary(run_id) or {}
            requirement_execution["step_review"] = exc.progress
            state.update(
                {
                    "updated_at": utc_now_iso(),
                    "current_phase": "requirement_drafting",
                    "status": "requirement_paused",
                    "last_error": exc.to_response(),
                    "latest_artifacts": latest_artifacts,
                    "pending_checkpoint": None,
                    "allowed_next_actions": list(ALLOWED_REQUIREMENT_DRAFTING_ACTIONS),
                    "requirement_execution": requirement_execution,
                    "summary_for_user": (
                        f"Phase 1 LLM {exc.progress['review_stage']} "
                        f"{exc.progress['call_id']} requires operator review."
                    ),
                }
            )
            self.store.write_state(state)
            return self._status_response(state, created_new_run=not resume)
        if exc.error_code in {
            "llm_transport_failed",
            "workspace_fetch_failed",
            "workspace_creation_failed",
            "target_repo_codegraph_failed",
        }:
            state.update(
                {
                    "updated_at": utc_now_iso(),
                    "current_phase": "requirement_drafting",
                    "status": "requirement_paused",
                    "last_error": HarnessError(exc.error_code, exc.message, run_id=run_id).to_response(),
                    "latest_artifacts": latest_artifacts,
                    "pending_checkpoint": None,
                    "allowed_next_actions": list(ALLOWED_REQUIREMENT_DRAFTING_ACTIONS),
                    "summary_for_user": (
                        f"Requirement tạm dừng: {exc.message} "
                        "Có thể dùng continue_run để tiếp tục trên cùng run."
                    ),
                }
            )
            state["requirement_execution"] = self._requirement_execution_summary(run_id)
            self.store.write_state(state)
            return self._status_response(state, created_new_run=not resume)
        gap_path = latest_artifacts.get("requirement_gap_report")
        if gap_path:
            gap_report = read_requirement_gap_report(
                store=self.store,
                run_id=run_id,
                artifact_ref=gap_path,
            )
        else:
            gap_report = finish_gap_report(run_id=run_id, candidates=[], error=exc)
            gap_path = write_requirement_gap_report(
                store=self.store,
                run_id=run_id,
                report=gap_report,
            )
            latest_artifacts["requirement_gap_report"] = gap_path
        quality_reports = state.get("quality_reports")
        if not isinstance(quality_reports, dict):
            quality_reports = {}
        quality_reports["requirement_gaps"] = gap_report_summary(gap_report)
        state.update(
            {
                "updated_at": utc_now_iso(),
                "status": "failed",
                "last_error": exc.to_response(),
                "latest_artifacts": latest_artifacts,
                "quality_reports": quality_reports,
                "summary_for_user": f"Phase 1 V2 lỗi khi chuẩn hóa requirement: {exc.message}",
            }
        )
        self.store.write_state(state)
        raise HarnessError(exc.error_code, exc.message, run_id=run_id) from exc
