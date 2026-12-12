"""Workflow Phase 1: use case -> formal use case -> requirement checkpoint.

Phase này tạo structured requirement model, kiểm tra grounding/clarification,
render các projection và lưu checkpoint để Niko có thể kiểm soát từng bước.
"""

from __future__ import annotations

from .run_intake import RunIntake

from dataclasses import replace
from typing import Any

from ..artifacts import (
    read_requirement_gap_report,
    read_requirement_model_v2,
    read_requirement_source_texts,
    write_requirement_v2_artifacts,
    write_requirement_gap_report,
    write_requirement_v2_revision_artifacts,
)
from ..core.config import Settings
from ..core.errors import HarnessError
from ..sources.fixtures import UseCaseSource
from ..llm.client import LlmClient
from ..llm.step_review import ReviewableLlmClient
from ..agents.developer.execution import developer_execution_retry_allowed, developer_transport_retry_allowed

from ..agents.requirements.clarification_v2 import (
    RequirementClarificationUpdater,
    find_clarification_submission,
    select_current_requirement_question,
)
from ..agents.requirements.coverage_v1 import (
    RequirementCoverageReviewer,
    needs_fix_interpretations,
    build_requirement_quality_checklist,
)
from ..agents.requirements.interpretation_repair_v1 import RequirementInterpretationRepairer
from ..agents.requirements.model_v2 import RequirementModelV2
from ..agents.requirements.refiner_v2 import RequirementModelV2Refiner
from ..agents.requirements.clarification_policy_v1 import (
    CLARIFICATION_DISPOSITION_FIELD,
    DEFERRED_TO_DESIGN,
    LEGACY_BLOCKING_POLICY_VERSION,
    REASONABLE_DEFAULT_POLICY_VERSION,
    SHADOW_ARTIFACT_KEY,
    SHADOW_ARTIFACT_PREFIX,
    SHADOW_POLICY_VERSION,
    build_clarification_policy_shadow,
    shadow_error_summary,
    shadow_quality_summary,
)
from ..agents.requirements.reasonable_defaults_v1 import (
    AGENT_DEFAULT_ORIGIN,
    ARTIFACT_KEY as REASONABLE_DEFAULT_ARTIFACT_KEY,
    ARTIFACT_PREFIX as REASONABLE_DEFAULT_ARTIFACT_PREFIX,
    build_agent_reasonable_default_report,
    reasonable_default_quality_summary,
)
from ..agents.requirements.assumption_challenge_v1 import (
    ARTIFACT_KEY as ASSUMPTION_CHALLENGE_ARTIFACT_KEY,
    ARTIFACT_PREFIX as ASSUMPTION_CHALLENGE_ARTIFACT_PREFIX,
    challenge_agent_assumption,
    assumption_challenge_quality_summary,
)
from ..agents.requirements.gap_report import (
    build_requirement_gap_report,
    gap_report_summary,
)
from ..agents.requirements.clarification_session_v1 import (
    close_clarification_session,
    record_session_answer,
    session_pending_ids,
    start_clarification_session,
)
from ..agents.requirements.validator_v2 import normalize_and_validate_requirement_model_v2
from ..storage.runtime import utc_now_iso
from ..sync import sync_requirement_checkpoint
from ..agents.requirements.answers import resolve_clarification_answer

ALLOWED_REQUIREMENT_ACTIONS = [
    "approve_checkpoint",
    "clarify_more",
    "revalidate_requirement",
    "request_change",
    "cancel_run",
    "get_status",
]

ALLOWED_REQUIREMENT_CLARIFICATION_ACTIONS = [
    "answer_clarification",
    "revalidate_requirement",
    "get_status",
    "sync_run",
    "cancel_run",
]
INTERPRETATION_REPAIR_LIMIT = 2
ALLOWED_REQUIREMENT_CLARIFICATION_CONTINUE_ACTIONS = [
    "clarify_more",
    "revalidate_requirement",
    "get_status",
    "sync_run",
    "cancel_run",
]


class PhaseOneWorkflow(RunIntake):
    """Điều phối Phase 1 từ fixture/Jira tới checkpoint requirement.

    Workflow này sở hữu source loading, refiner, validator, artifact runtime và
    sync Jira/Confluence. Niko gọi HTTP API và đọc response đã tóm tắt.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        requirement_step_review: dict[str, object] | None = None,
    ):
        super().__init__(settings, requirement_step_review=requirement_step_review)
        self.llm_client = LlmClient(settings)
        self.refiner_v2 = RequirementModelV2Refiner(
            self.llm_client,
            store=self.store,
            step_review=self.requirement_step_review,
        )
        self.clarification_updater = RequirementClarificationUpdater(self.llm_client)
        self.coverage_reviewer = RequirementCoverageReviewer(self.llm_client)
        self.interpretation_repairer = RequirementInterpretationRepairer(self.llm_client)

    def _developer_retry_allowed(self, state: dict[str, object]) -> bool:
        return developer_execution_retry_allowed(state) or developer_transport_retry_allowed(state)

    def _interpretation_repairer_for(self, *, run_id: str, revision: int) -> RequirementInterpretationRepairer:
        if not bool(self.requirement_step_review.get("enabled")):
            return self.interpretation_repairer
        return RequirementInterpretationRepairer(
            ReviewableLlmClient(
                self.llm_client,
                store=self.store,
                run_id=run_id,
                review=self.requirement_step_review,
                call_prefix=f"requirement-interpretation-r{revision}",
                execution_dir=f"requirement_execution/interpretation_r{revision}_step_review",
                error_prefix="requirement_interpretation",
                label="Requirement Interpretation Repair",
            )
        )

    def _repair_interpretations(
        self,
        *,
        run_id: str,
        state: dict[str, Any],
        refinement: Any,
        coverage: Any,
        source_text_by_id: dict[str, str],
    ) -> tuple[Any, Any, list[str]]:
        """Coverage judges the model's silent interpretations; wrong ones go back for a bounded fix, never to the user."""

        audit_paths: list[str] = []
        for _ in range(INTERPRETATION_REPAIR_LIMIT):
            findings = needs_fix_interpretations(coverage.analysis)
            if not findings:
                return refinement, coverage, audit_paths
            base_revision = refinement.model.revision
            repair = self._interpretation_repairer_for(run_id=run_id, revision=base_revision).apply(
                model=refinement.model,
                source_text_by_id=source_text_by_id,
                findings=findings,
                clarification_policy_version=self._clarification_policy_version(state),
            )
            audit_paths.append(
                self.store.relative(
                    self.store.write_json_artifact(
                        run_id,
                        f"requirement_interpretation_repair_v1_r{base_revision}.json",
                        {
                            "artifact_version": "requirement_interpretation_repair_v1",
                            "base_revision": base_revision,
                            "result_revision": repair.model.revision,
                            "findings": findings,
                            "updates": repair.updates,
                            "attempts": [attempt.to_dict() for attempt in repair.attempts],
                        },
                    )
                )
            )
            coverage = self._coverage_reviewer_for(run_id=run_id, revision=repair.model.revision).review(
                model=repair.model,
                source_text_by_id=source_text_by_id,
                validation_report=repair.report,
                semantic=True,
                question_limit=5,
            )
            policy_validation = normalize_and_validate_requirement_model_v2(
                coverage.model,
                source_text_by_id,
                clarification_policy_version=self._clarification_policy_version(state),
            )
            refinement = replace(refinement, model=policy_validation.model, final_report=policy_validation.report)
        if needs_fix_interpretations(coverage.analysis):
            raise HarnessError(
                "requirement_interpretation_unresolved",
                f"The coverage reviewer still finds wrong interpretations after {INTERPRETATION_REPAIR_LIMIT} repairs.",
                run_id=run_id,
            )
        return refinement, coverage, audit_paths

    def _coverage_reviewer_for(
        self,
        *,
        run_id: str,
        revision: int,
    ) -> RequirementCoverageReviewer:
        if not bool(self.requirement_step_review.get("enabled")):
            return self.coverage_reviewer
        return RequirementCoverageReviewer(
            ReviewableLlmClient(
                self.llm_client,
                store=self.store,
                run_id=run_id,
                review=self.requirement_step_review,
                call_prefix=f"requirement-coverage-r{revision}",
                execution_dir=f"requirement_execution/coverage_r{revision}_step_review",
                error_prefix="requirement_coverage",
                label="Requirement Coverage Reviewer",
            )
        )

    def _clarification_updater_for(
        self,
        *,
        run_id: str,
        question_id: str,
        revision: int,
    ) -> RequirementClarificationUpdater:
        if not bool(self.requirement_step_review.get("enabled")):
            return self.clarification_updater
        # One exchange directory per question and model revision: a re-asked question gets fresh exchanges.
        label = f"{question_id.lower()}-r{revision}"
        return RequirementClarificationUpdater(
            ReviewableLlmClient(
                self.llm_client,
                store=self.store,
                run_id=run_id,
                review=self.requirement_step_review,
                call_prefix=f"requirement-clarification-{label}",
                execution_dir=f"requirement_execution/clarification_{label}_step_review",
                error_prefix="requirement_clarification",
                label=f"Requirement Clarification {question_id}",
            )
        )


    def _process_requirement(
        self,
        *,
        source: UseCaseSource,
        state: dict[str, object],
        resume: bool,
    ) -> dict[str, object]:
        run_id = str(state["run_id"])
        try:
            existing_artifacts, source_catalog = self._prepare_requirement_inputs(source, state, resume=resume)
            use_case_packet_path = existing_artifacts["use_case_packet"]
            source_snapshot_path = existing_artifacts["requirement_source_snapshot"]
            refinement_kwargs: dict[str, object] = {
                "run_id": run_id,
                "source_artifact_ref": source_snapshot_path,
                "source_catalog": source_catalog,
            }
            if resume:
                refinement_kwargs["resume"] = True
            refinement = self.refiner_v2.refine(source, **refinement_kwargs)
            policy_validation = normalize_and_validate_requirement_model_v2(
                refinement.model,
                source_catalog.source_text_by_id,
                clarification_policy_version=self._clarification_policy_version(state),
            )
            refinement = replace(
                refinement,
                model=policy_validation.model,
                final_report=policy_validation.report,
            )
            coverage = self._coverage_reviewer_for(
                run_id=run_id,
                revision=refinement.model.revision,
            ).review(
                model=refinement.model,
                source_text_by_id=source_catalog.source_text_by_id,
                validation_report=refinement.final_report,
                semantic=True,
                question_limit=5,
            )
            refinement = replace(
                refinement,
                model=coverage.model,
                final_report=coverage.validation_report,
            )
            policy_validation = normalize_and_validate_requirement_model_v2(
                refinement.model,
                source_catalog.source_text_by_id,
                clarification_policy_version=self._clarification_policy_version(state),
            )
            refinement = replace(
                refinement,
                model=policy_validation.model,
                final_report=policy_validation.report,
            )
            refinement, coverage, interpretation_repairs = self._repair_interpretations(
                run_id=run_id,
                state=state,
                refinement=refinement,
                coverage=coverage,
                source_text_by_id=source_catalog.source_text_by_id,
            )
            coverage_analysis = coverage.analysis
            quality_checklist = build_requirement_quality_checklist(
                model=refinement.model,
                validation_report=refinement.final_report,
                analysis=coverage_analysis,
            )
            gap_report = refinement.gap_report or build_requirement_gap_report(
                run_id=run_id,
                model=refinement.model,
            )
            gap_report_path = refinement.gap_report_path or write_requirement_gap_report(
                store=self.store,
                run_id=run_id,
                report=gap_report,
            )
            artifact_paths = {
                **existing_artifacts,
                "use_case_packet": use_case_packet_path,
                "requirement_source_snapshot": source_snapshot_path,
                **(
                    {"requirement_source_manifest": refinement.source_manifest_path}
                    if refinement.source_manifest_path
                    else {}
                ),
                **(
                    {"requirement_source_journal": refinement.source_journal_path}
                    if refinement.source_journal_path
                    else {}
                ),
                "requirement_gap_report": gap_report_path,
                **(
                    {"requirement_delta": refinement.delta_artifact_paths[-1]}
                    if refinement.delta_artifact_paths
                    else {}
                ),
                **({"requirement_loop_session": refinement.session_path} if refinement.session_path else {}),
                **(
                    {"requirement_interpretation_repair": interpretation_repairs[-1]}
                    if interpretation_repairs
                    else {}
                ),
                "requirement_clarification_analysis": self.store.relative(
                    self.store.write_json_artifact(
                        run_id,
                        f"requirement_clarification_analysis_v1_r{refinement.model.revision}.json",
                        coverage_analysis,
                    )
                ),
                "requirement_quality_checklist": self.store.relative(
                    self.store.write_json_artifact(
                        run_id,
                        f"requirement_quality_checklist_v1_r{refinement.model.revision}.json",
                        quality_checklist,
                    )
                ),
                **write_requirement_v2_artifacts(
                    store=self.store,
                    run_id=run_id,
                    refinement_result=refinement,
                ),
            }
            clarification_session = start_clarification_session(refinement.model)
            selection = select_current_requirement_question(
                refinement.model,
                allowed_question_ids=(
                    session_pending_ids(clarification_session)
                    if clarification_session is not None
                    else None
                ),
            )
            self._apply_v2_checkpoint_state(
                state=state,
                model=refinement.model,
                artifact_paths=artifact_paths,
                current_question=selection.current_question.to_dict() if selection.current_question else None,
                remaining_blocking_count=selection.remaining_blocking_count,
                quality_report={**refinement.to_report_dict(), "quality_checklist": quality_checklist},
                gap_report=gap_report,
                latest_decision=None,
                clarification_session=clarification_session,
            )
            self.store.write_state(state)
            last_sync = self._sync_requirement_state(state)
            state["last_sync"] = last_sync
            state["updated_at"] = utc_now_iso()
            state["summary_for_user"] = self._v2_summary(state, last_sync)
            self.store.write_state(state)
            return self._status_response(state, created_new_run=not resume)
        except HarnessError as exc:
            return self._requirement_failure(state, exc, resume=resume)

    def _refuse_for_opencode(self, state: dict[str, object], *, run_id: str, action: str) -> None:
        if self._opencode_model(state, run_id=run_id):
            raise HarnessError(
                "requirement_action_not_supported",
                f"{action} works on Requirement V2; OpenCode runs keep a Markdown requirement with a trace.",
                run_id=run_id,
            )

    def revalidate_requirement(self, *, run_id: str) -> dict[str, object]:
        """Chạy lại validator tất định; không gọi LLM hoặc sinh clarification mới."""

        state = self.store.read_state(run_id)
        self._refuse_for_opencode(state, run_id=run_id, action="revalidate_requirement")
        if str(state.get("requirement_contract_version") or "v2") != "v2":
            raise HarnessError(
                "requirement_revalidation_not_supported",
                "Requirement revalidation requires Requirement Contract V2.",
                run_id=run_id,
            )
        if str(state.get("status") or "") not in {
            "waiting_requirement_approval",
            "waiting_requirement_clarification",
            "waiting_requirement_clarification_continue",
        }:
            raise HarnessError(
                "requirement_revalidation_not_ready",
                f"Run cannot revalidate requirement from status {state.get('status')!r}.",
                run_id=run_id,
            )
        artifacts = self._normalized_artifacts(state)
        model_ref = artifacts.get("requirement_model")
        if not model_ref:
            raise HarnessError("requirement_model_v2_missing", "Canonical Requirement V2 artifact is missing.", run_id=run_id)
        model = read_requirement_model_v2(store=self.store, run_id=run_id, artifact_ref=model_ref)
        source_text_by_id = read_requirement_source_texts(store=self.store, run_id=run_id, model=model)
        validation = normalize_and_validate_requirement_model_v2(
            model,
            source_text_by_id,
            clarification_policy_version=self._clarification_policy_version(state),
        )
        if validation.model.to_dict() != model.to_dict():
            raise HarnessError(
                "requirement_model_v2_invalid",
                "Canonical Requirement is stale for its pinned clarification policy.",
                run_id=run_id,
            )
        quality_checklist = build_requirement_quality_checklist(
            model=validation.model,
            validation_report=validation.report,
        )
        artifacts["requirement_revalidation"] = self.store.relative(
            self.store.write_json_artifact(
                run_id,
                f"requirement_revalidation_v1_r{model.revision}.json",
                {
                    "artifact_version": "requirement_revalidation_v1",
                    "run_id": run_id,
                    "requirement_revision": model.revision,
                    "mode": "deterministic_only",
                    "validation_report": validation.report.to_dict(),
                    "quality_checklist": quality_checklist,
                },
            )
        )
        artifacts["requirement_quality_checklist"] = self.store.relative(
            self.store.write_json_artifact(
                run_id,
                f"requirement_quality_checklist_v1_r{model.revision}.json",
                quality_checklist,
            )
        )
        shadow_quality = self._write_clarification_policy_shadow(
            model=validation.model,
            artifact_paths=artifacts,
        )
        quality_reports = state.get("quality_reports")
        reports = dict(quality_reports) if isinstance(quality_reports, dict) else {}
        reports["requirement_model_v2"] = {
            "action": "revalidate_requirement",
            "mode": "deterministic_only",
            "quality_checklist": quality_checklist,
            "final_report": validation.report.to_dict(),
        }
        reports["requirement_clarification_policy_shadow"] = shadow_quality
        state.update(
            {
                "updated_at": utc_now_iso(),
                "latest_artifacts": artifacts,
                "quality_reports": reports,
                "last_error": None,
                "summary_for_user": (
                    "Đã kiểm tra lại Requirement V2 bằng validator tất định; "
                    "không gọi LLM, không sinh câu hỏi mới và không đổi revision."
                ),
            }
        )
        self.store.write_state(state)
        last_sync = self._sync_requirement_state(state)
        state["last_sync"] = last_sync
        state["updated_at"] = utc_now_iso()
        self.store.write_state(state)
        return self._status_response(state, created_new_run=False)

    def clarify_more(self, *, run_id: str) -> dict[str, object]:
        """Mở đúng một lượt semantic clarification mới theo yêu cầu người dùng."""

        state = self.store.read_state(run_id)
        if str(state.get("requirement_contract_version") or "v2") != "v2":
            raise HarnessError(
                "requirement_revalidation_not_supported",
                "Requirement revalidation requires Requirement Contract V2.",
                run_id=run_id,
            )
        status = str(state.get("status") or "")
        if status == "waiting_requirement_clarification_continue":
            return self._continue_clarification_session(state)
        if status != "waiting_requirement_approval":
            raise HarnessError(
                "requirement_clarification_not_ready",
                f"Run cannot clarify requirement further from status {state.get('status')!r}.",
                run_id=run_id,
            )
        artifacts = self._normalized_artifacts(state)
        model_ref = artifacts.get("requirement_model")
        if not model_ref:
            raise HarnessError("requirement_model_v2_missing", "Canonical Requirement V2 artifact is missing.", run_id=run_id)
        model = read_requirement_model_v2(store=self.store, run_id=run_id, artifact_ref=model_ref)
        source_text_by_id = read_requirement_source_texts(store=self.store, run_id=run_id, model=model)
        current_validation = normalize_and_validate_requirement_model_v2(
            model,
            source_text_by_id,
            clarification_policy_version=self._clarification_policy_version(state),
        )
        if self._opencode_model(state, run_id=run_id):
            # shortcut: the OpenCode flow has no extra clarification round yet; add one through the Reviewer if needed.
            raise HarnessError(
                "requirement_clarify_more_not_supported",
                "The OpenCode Phase 1 flow does not open extra clarification rounds.",
                run_id=run_id,
            )
        coverage = self.coverage_reviewer.review(
            model=current_validation.model,
            source_text_by_id=source_text_by_id,
            validation_report=current_validation.report,
            semantic=True,
            question_limit=5,
        )
        revised_model = coverage.model
        revised_report = coverage.validation_report
        if revised_model.to_dict() != model.to_dict():
            revised_payload = revised_model.to_dict()
            revised_payload["revision"] = model.revision + 1
            revised_validation = normalize_and_validate_requirement_model_v2(
                RequirementModelV2.from_dict(revised_payload),
                source_text_by_id,
                clarification_policy_version=self._clarification_policy_version(state),
            )
            revised_model = revised_validation.model
            revised_report = revised_validation.report
            artifacts.update(
                write_requirement_v2_revision_artifacts(
                    store=self.store,
                    run_id=run_id,
                    model=revised_model,
                    validation_report=revised_report,
                    audit={
                        "action": "clarify_more",
                        "coverage_analysis": coverage.analysis,
                        "final_report": revised_report.to_dict(),
                    },
                )
            )
        analysis = dict(coverage.analysis)
        analysis["output_requirement_revision"] = revised_model.revision
        artifacts["requirement_clarification_analysis"] = self.store.relative(
            self.store.write_json_artifact(
                run_id,
                f"requirement_clarification_analysis_v1_r{revised_model.revision}.json",
                analysis,
            )
        )
        quality_checklist = build_requirement_quality_checklist(
            model=revised_model,
            validation_report=revised_report,
            analysis=analysis,
        )
        artifacts["requirement_quality_checklist"] = self.store.relative(
            self.store.write_json_artifact(
                run_id,
                f"requirement_quality_checklist_v1_r{revised_model.revision}.json",
                quality_checklist,
            )
        )
        previous_gap_report = None
        gap_ref = artifacts.get("requirement_gap_report")
        if gap_ref:
            previous_gap_report = read_requirement_gap_report(store=self.store, run_id=run_id, artifact_ref=gap_ref)
        gap_report = build_requirement_gap_report(
            run_id=run_id,
            model=revised_model,
            source_manifest_input_hash=(
                str(previous_gap_report.get("source_manifest_input_hash") or "") or None
                if isinstance(previous_gap_report, dict)
                else None
            ),
            previous_report=previous_gap_report,
        )
        artifacts["requirement_gap_report"] = write_requirement_gap_report(
            store=self.store,
            run_id=run_id,
            report=gap_report,
        )
        clarification_session = start_clarification_session(
            revised_model,
            previous=(
                state.get("requirement_clarification_session")
                if isinstance(state.get("requirement_clarification_session"), dict)
                else None
            ),
        )
        selection = select_current_requirement_question(
            revised_model,
            allowed_question_ids=(session_pending_ids(clarification_session) if clarification_session else None),
        )
        self._apply_v2_checkpoint_state(
            state=state,
            model=revised_model,
            artifact_paths=artifacts,
            current_question=selection.current_question.to_dict() if selection.current_question else None,
            remaining_blocking_count=selection.remaining_blocking_count,
            quality_report={
                "action": "clarify_more",
                "coverage_analysis": analysis,
                "quality_checklist": quality_checklist,
                "final_report": revised_report.to_dict(),
            },
            gap_report=gap_report,
            latest_decision=(
                state.get("latest_requirement_decision")
                if isinstance(state.get("latest_requirement_decision"), dict)
                else None
            ),
            clarification_session=clarification_session,
        )
        self.store.write_state(state)
        last_sync = self._sync_requirement_state(state)
        state["last_sync"] = last_sync
        state["updated_at"] = utc_now_iso()
        state["summary_for_user"] = self._v2_summary(state, last_sync)
        self.store.write_state(state)
        return self._status_response(state, created_new_run=False)

    def _continue_clarification_session(self, state: dict[str, object]) -> dict[str, object]:
        run_id = str(state["run_id"])
        artifacts = self._normalized_artifacts(state)
        model_ref = artifacts.get("requirement_model")
        if not model_ref:
            raise HarnessError("requirement_model_v2_missing", "Canonical Requirement V2 artifact is missing.", run_id=run_id)
        model = read_requirement_model_v2(store=self.store, run_id=run_id, artifact_ref=model_ref)
        previous = state.get("requirement_clarification_session")
        session = start_clarification_session(
            model,
            previous=previous if isinstance(previous, dict) else None,
        )
        selection = select_current_requirement_question(
            model,
            allowed_question_ids=(session_pending_ids(session) if session else None),
        )
        gap_ref = artifacts.get("requirement_gap_report")
        gap_report = (
            read_requirement_gap_report(store=self.store, run_id=run_id, artifact_ref=gap_ref)
            if gap_ref
            else build_requirement_gap_report(run_id=run_id, model=model)
        )
        quality_reports = state.get("quality_reports")
        quality_report = (
            quality_reports.get("requirement_model_v2", {})
            if isinstance(quality_reports, dict)
            else {}
        )
        self._apply_v2_checkpoint_state(
            state=state,
            model=model,
            artifact_paths=artifacts,
            current_question=selection.current_question.to_dict() if selection.current_question else None,
            remaining_blocking_count=selection.remaining_blocking_count,
            quality_report=quality_report if isinstance(quality_report, dict) else {},
            gap_report=gap_report,
            latest_decision=(
                state.get("latest_requirement_decision")
                if isinstance(state.get("latest_requirement_decision"), dict)
                else None
            ),
            clarification_session=session,
        )
        self.store.write_state(state)
        last_sync = self._sync_requirement_state(state)
        state["last_sync"] = last_sync
        state["updated_at"] = utc_now_iso()
        state["summary_for_user"] = self._v2_summary(state, last_sync)
        self.store.write_state(state)
        return self._status_response(state, created_new_run=False)


    def answer_clarification(
        self,
        *,
        run_id: str,
        question_id: str,
        answer: str,
        answered_by: str,
    ) -> dict[str, object]:
        """Apply one answer to the current blocking Requirement V2 question."""

        state = self.store.read_state(run_id)
        if self._opencode_model(state, run_id=run_id):
            raise HarnessError(
                "requirement_clarification_not_supported",
                "OpenCode Phase 1 runs take all answers at once through answer_markdown_questions.",
                run_id=run_id,
            )
        if str(state.get("requirement_contract_version") or "v2") != "v2":
            raise HarnessError(
                "requirement_clarification_not_supported",
                "Clarification answers require Requirement Contract V2.",
                run_id=run_id,
            )
        artifacts = self._normalized_artifacts(state)
        model_ref = artifacts.get("requirement_model")
        if not model_ref:
            raise HarnessError("requirement_model_v2_missing", "Canonical Requirement V2 artifact is missing.", run_id=run_id)
        model = read_requirement_model_v2(store=self.store, run_id=run_id, artifact_ref=model_ref)
        question_record = next(
            (
                item
                for item in model.open_questions
                if isinstance(item, dict) and str(item.get("id") or "") == question_id
            ),
            {},
        )
        normalized_submission = resolve_clarification_answer(question_record, answer)
        duplicate = find_clarification_submission(model, question_id, normalized_submission)
        if duplicate is not None:
            return self._status_response(state, created_new_run=False)
        if state.get("status") != "waiting_requirement_clarification":
            raise HarnessError(
                "requirement_clarification_not_ready",
                f"Run is not waiting for requirement clarification: {run_id}",
                run_id=run_id,
            )
        checkpoint = state.get("pending_checkpoint")
        current_question = checkpoint.get("current_question") if isinstance(checkpoint, dict) else None
        if (
            not isinstance(current_question, dict)
            or current_question.get("id") != question_id
        ):
            raise HarnessError(
                "requirement_question_not_current",
                f"Question is not current: {question_id}",
                run_id=run_id,
            )
        resolved_answer = resolve_clarification_answer(current_question, answer)
        source_text_by_id = read_requirement_source_texts(store=self.store, run_id=run_id, model=model)
        updater = self._clarification_updater_for(run_id=run_id, question_id=question_id, revision=model.revision)
        result = updater.apply(
            source_text_by_id=source_text_by_id,
            model=model,
            question_id=question_id,
            answer=resolved_answer,
            answered_by=answered_by,
        )
        policy_validation = normalize_and_validate_requirement_model_v2(
            result.model,
            source_text_by_id,
            clarification_policy_version=self._clarification_policy_version(state),
        )
        result = replace(
            result,
            model=policy_validation.model,
            final_report=policy_validation.report,
        )
        revised_artifacts = write_requirement_v2_revision_artifacts(
            store=self.store,
            run_id=run_id,
            model=result.model,
            validation_report=result.final_report,
            audit=result.to_report_dict(),
        )
        artifacts.update(revised_artifacts)
        quality_checklist = build_requirement_quality_checklist(
            model=result.model,
            validation_report=result.final_report,
        )
        artifacts["requirement_quality_checklist"] = self.store.relative(
            self.store.write_json_artifact(
                run_id,
                f"requirement_quality_checklist_v1_r{result.model.revision}.json",
                quality_checklist,
            )
        )
        previous_gap_report = None
        gap_ref = artifacts.get("requirement_gap_report")
        if gap_ref:
            previous_gap_report = read_requirement_gap_report(
                store=self.store,
                run_id=run_id,
                artifact_ref=gap_ref,
            )
        gap_report = build_requirement_gap_report(
            run_id=run_id,
            model=result.model,
            source_manifest_input_hash=(
                str(previous_gap_report.get("source_manifest_input_hash") or "") or None
                if isinstance(previous_gap_report, dict)
                else None
            ),
            previous_report=previous_gap_report,
        )
        artifacts["requirement_gap_report"] = write_requirement_gap_report(
            store=self.store,
            run_id=run_id,
            report=gap_report,
        )
        session_value = state.get("requirement_clarification_session")
        clarification_session = (
            record_session_answer(session_value, question_id)
            if isinstance(session_value, dict)
            else start_clarification_session(result.model)
        )
        selection = select_current_requirement_question(
            result.model,
            allowed_question_ids=(
                session_pending_ids(clarification_session)
                if clarification_session is not None
                else None
            ),
        )
        if clarification_session is not None and selection.current_question is None:
            clarification_session = close_clarification_session(
                clarification_session,
                exhausted=selection.remaining_blocking_count > 0,
            )
        self._apply_v2_checkpoint_state(
            state=state,
            model=result.model,
            artifact_paths=artifacts,
            current_question=selection.current_question.to_dict() if selection.current_question else None,
            remaining_blocking_count=selection.remaining_blocking_count,
            quality_report={**result.to_report_dict(), "quality_checklist": quality_checklist},
            gap_report=gap_report,
            latest_decision=result.decision,
            clarification_session=clarification_session,
        )
        self.store.write_state(state)
        last_sync = self._sync_requirement_state(state)
        state["last_sync"] = last_sync
        state["updated_at"] = utc_now_iso()
        state["summary_for_user"] = self._v2_summary(state, last_sync)
        self.store.write_state(state)
        return self._status_response(state, created_new_run=False)

    def challenge_assumption(
        self,
        *,
        run_id: str,
        assumption_id: str,
        instruction: str,
        challenged_by: str,
    ) -> dict[str, object]:
        """Thu hồi một assumption tự động rồi mở lại source question cho con người."""

        state = self.store.read_state(run_id)
        self._refuse_for_opencode(state, run_id=run_id, action="challenge_assumption")
        policy_version = self._clarification_policy_version(state)
        if (
            str(state.get("requirement_contract_version") or "v2") != "v2"
            or policy_version != REASONABLE_DEFAULT_POLICY_VERSION
        ):
            raise HarnessError(
                "requirement_assumption_challenge_not_ready",
                "Assumption challenge requires a compatible Requirement V2 run.",
                run_id=run_id,
            )
        checkpoint = state.get("pending_checkpoint")
        active_ids = (
            checkpoint.get("challengeable_assumption_ids")
            if isinstance(checkpoint, dict)
            else None
        )
        if not isinstance(active_ids, list) or assumption_id not in active_ids:
            raise HarnessError(
                "requirement_assumption_stale",
                f"Challengeable assumption is no longer active: {assumption_id}",
                run_id=run_id,
            )
        if (
            state.get("status") != "waiting_requirement_approval"
            or not isinstance(checkpoint, dict)
            or checkpoint.get("type") != "requirement_approval"
        ):
            raise HarnessError(
                "requirement_assumption_challenge_not_ready",
                "Assumptions can only be challenged at the Requirement Approval checkpoint.",
                run_id=run_id,
            )

        artifacts = self._normalized_artifacts(state)
        model_ref = artifacts.get("requirement_model")
        if not model_ref:
            raise HarnessError(
                "requirement_model_v2_missing",
                "Canonical Requirement V2 artifact is missing.",
                run_id=run_id,
            )
        model = read_requirement_model_v2(store=self.store, run_id=run_id, artifact_ref=model_ref)
        source_text_by_id = read_requirement_source_texts(store=self.store, run_id=run_id, model=model)
        challenge = challenge_agent_assumption(
            model,
            assumption_id=assumption_id,
            instruction=instruction,
            challenged_by=challenged_by,
        )
        validation = normalize_and_validate_requirement_model_v2(
            challenge.model,
            source_text_by_id,
            clarification_policy_version=policy_version,
        )
        clarification_session = start_clarification_session(validation.model)
        selection = select_current_requirement_question(
            validation.model,
            allowed_question_ids=(
                session_pending_ids(clarification_session)
                if clarification_session is not None
                else None
            ),
        )
        challenged_question_id = str(challenge.decision.get("question_id") or "")
        if selection.current_question is None or selection.current_question.id != challenged_question_id:
            raise HarnessError(
                "requirement_assumption_integrity_failed",
                "Challenged assumption did not reopen its source question.",
                run_id=run_id,
            )
        report = challenge.build_report(validation.model)
        revised_artifacts = write_requirement_v2_revision_artifacts(
            store=self.store,
            run_id=run_id,
            model=validation.model,
            validation_report=validation.report,
            audit={
                "action": "challenge_assumption",
                "mode": "deterministic_only",
                "assumption_challenge": report,
            },
        )
        artifacts.update(revised_artifacts)
        artifacts[ASSUMPTION_CHALLENGE_ARTIFACT_KEY] = self.store.relative(
            self.store.write_json_artifact(
                run_id,
                f"{ASSUMPTION_CHALLENGE_ARTIFACT_PREFIX}_r{validation.model.revision}.json",
                report,
            )
        )

        quality_checklist = build_requirement_quality_checklist(
            model=validation.model,
            validation_report=validation.report,
        )
        artifacts["requirement_quality_checklist"] = self.store.relative(
            self.store.write_json_artifact(
                run_id,
                f"requirement_quality_checklist_v1_r{validation.model.revision}.json",
                quality_checklist,
            )
        )
        previous_gap_report = None
        gap_ref = artifacts.get("requirement_gap_report")
        if gap_ref:
            previous_gap_report = read_requirement_gap_report(
                store=self.store,
                run_id=run_id,
                artifact_ref=gap_ref,
            )
        gap_report = build_requirement_gap_report(
            run_id=run_id,
            model=validation.model,
            source_manifest_input_hash=(
                str(previous_gap_report.get("source_manifest_input_hash") or "") or None
                if isinstance(previous_gap_report, dict)
                else None
            ),
            previous_report=previous_gap_report,
        )
        artifacts["requirement_gap_report"] = write_requirement_gap_report(
            store=self.store,
            run_id=run_id,
            report=gap_report,
        )
        quality_report = {
            "action": "challenge_assumption",
            "mode": "deterministic_only",
            "assumption_challenge": report,
            "final_report": validation.report.to_dict(),
            "quality_checklist": quality_checklist,
        }
        self._apply_v2_checkpoint_state(
            state=state,
            model=validation.model,
            artifact_paths=artifacts,
            current_question=selection.current_question.to_dict(),
            remaining_blocking_count=selection.remaining_blocking_count,
            quality_report=quality_report,
            gap_report=gap_report,
            latest_decision=challenge.decision,
            clarification_session=clarification_session,
        )
        reports = state.get("quality_reports")
        if isinstance(reports, dict):
            reports[ASSUMPTION_CHALLENGE_ARTIFACT_KEY] = assumption_challenge_quality_summary(report)
        self.store.write_state(state)
        last_sync = self._sync_requirement_state(state)
        state["last_sync"] = last_sync
        state["updated_at"] = utc_now_iso()
        state["summary_for_user"] = (
            f"Đã thu hồi assumption {assumption_id}; Requirement V2 cần người dùng "
            f"trả lời lại câu {challenged_question_id}. Sync status={last_sync.get('status')}."
        )
        self.store.write_state(state)
        return self._status_response(state, created_new_run=False)

    def _apply_v2_checkpoint_state(
        self,
        *,
        state: dict[str, object],
        model,
        artifact_paths: dict[str, str],
        current_question: dict[str, object] | None,
        remaining_blocking_count: int,
        quality_report: dict[str, object],
        gap_report: dict[str, object],
        latest_decision: dict[str, object] | None,
        clarification_session: dict[str, object] | None,
    ) -> None:
        run_id = str(state["run_id"])
        deferred_question_ids = self._deferred_question_ids(model)
        agent_default_assumption_ids = self._agent_default_metadata(model)
        policy_version = self._clarification_policy_version(state)
        challengeable_assumption_ids = agent_default_assumption_ids
        shadow_quality = self._write_clarification_policy_shadow(
            model=model,
            artifact_paths=artifact_paths,
        )
        reasonable_default_quality = None
        if policy_version == REASONABLE_DEFAULT_POLICY_VERSION:
            reasonable_default_quality = self._write_agent_reasonable_default_report(
                model=model,
                artifact_paths=artifact_paths,
            )
        assumption_fields = {
            "challengeable_assumption_count": len(challengeable_assumption_ids),
            "challengeable_assumption_ids": challengeable_assumption_ids,
        }
        if current_question is not None:
            status = "waiting_requirement_clarification"
            current_phase = "requirement_clarification"
            checkpoint = {
                "checkpoint_id": f"checkpoint_requirement_clarification_{run_id}",
                "type": "requirement_clarification",
                "artifact_ref": f"requirement_model_v2_r{model.revision}",
                "artifact_path": artifact_paths["requirement_model"],
                "current_question": current_question,
                "remaining_blocking_count": remaining_blocking_count,
                "deferred_to_design_count": len(deferred_question_ids),
                "deferred_to_design_question_ids": deferred_question_ids,
                **assumption_fields,
            }
            allowed = ALLOWED_REQUIREMENT_CLARIFICATION_ACTIONS
        elif remaining_blocking_count > 0:
            status = "waiting_requirement_clarification_continue"
            current_phase = "requirement_clarification"
            checkpoint = {
                "checkpoint_id": f"checkpoint_requirement_clarification_continue_{run_id}",
                "type": "requirement_clarification_continue",
                "artifact_ref": f"requirement_model_v2_r{model.revision}",
                "artifact_path": artifact_paths["requirement_model"],
                "remaining_blocking_count": remaining_blocking_count,
                "session_limit_reached": True,
                "deferred_to_design_count": len(deferred_question_ids),
                "deferred_to_design_question_ids": deferred_question_ids,
                **assumption_fields,
            }
            allowed = ALLOWED_REQUIREMENT_CLARIFICATION_CONTINUE_ACTIONS
        else:
            status = "waiting_requirement_approval"
            current_phase = status
            checkpoint = {
                "checkpoint_id": f"checkpoint_requirement_{run_id}",
                "type": "requirement_approval",
                "artifact_ref": f"requirement_model_v2_r{model.revision}",
                "artifact_path": artifact_paths["requirement_model"],
                "review_projection_ref": artifact_paths["requirement_packet"],
                "deferred_to_design_count": len(deferred_question_ids),
                "deferred_to_design_question_ids": deferred_question_ids,
                **assumption_fields,
            }
            allowed = list(ALLOWED_REQUIREMENT_ACTIONS)
            if challengeable_assumption_ids:
                allowed.insert(1, "challenge_assumption")
        state.update(
            {
                "updated_at": utc_now_iso(),
                "current_phase": current_phase,
                "status": status,
                "latest_artifacts": artifact_paths,
                "pending_checkpoint": checkpoint,
                "allowed_next_actions": list(allowed),
                "last_error": None,
                "quality_reports": {
                    "requirement_model_v2": quality_report,
                    "requirement_gaps": gap_report_summary(gap_report),
                    "requirement_clarification_policy_shadow": shadow_quality,
                    **(
                        {"requirement_reasonable_defaults": reasonable_default_quality}
                        if reasonable_default_quality is not None
                        else {}
                    ),
                    "requirement_clarification_disposition": {
                        "policy_version": self._clarification_policy_version(state),
                        "deferred_to_design_count": len(deferred_question_ids),
                        "deferred_to_design_question_ids": deferred_question_ids,
                        **assumption_fields,
                    },
                },
                "latest_requirement_decision": latest_decision,
                "requirement_clarification_session": clarification_session,
            }
        )

    @staticmethod
    def _deferred_question_ids(model: RequirementModelV2) -> list[str]:
        ids: list[str] = []
        for question in model.open_questions:
            if not isinstance(question, dict) or question.get("status") != "open":
                continue
            disposition = question.get(CLARIFICATION_DISPOSITION_FIELD)
            if isinstance(disposition, dict) and disposition.get("value") == DEFERRED_TO_DESIGN:
                question_id = str(question.get("id") or "")
                if question_id:
                    ids.append(question_id)
        return ids

    @staticmethod
    def _agent_default_metadata(model: RequirementModelV2) -> list[str]:
        return [
            str(assumption.get("id") or "")
            for assumption in model.assumptions
            if isinstance(assumption, dict)
            and assumption.get("origin") == AGENT_DEFAULT_ORIGIN
            and str(assumption.get("id") or "")
        ]

    @staticmethod
    def _clarification_policy_version(state: dict[str, object]) -> str:
        value = str(state.get("requirement_clarification_policy_version") or "")
        if not value:
            return LEGACY_BLOCKING_POLICY_VERSION
        if value not in {
            LEGACY_BLOCKING_POLICY_VERSION,
            SHADOW_POLICY_VERSION,
            REASONABLE_DEFAULT_POLICY_VERSION,
        }:
            raise HarnessError(
                "requirement_clarification_policy_invalid",
                f"Unsupported Requirement clarification policy: {value!r}.",
                run_id=str(state.get("run_id") or "") or None,
            )
        return value

    def _write_clarification_policy_shadow(
        self,
        *,
        model: RequirementModelV2,
        artifact_paths: dict[str, str],
    ) -> dict[str, object]:
        """Ghi shadow report theo kiểu fail-open; không có decision authority."""

        try:
            report = build_clarification_policy_shadow(model)
            artifact_paths[SHADOW_ARTIFACT_KEY] = self.store.relative(
                self.store.write_json_artifact(
                    model.run_id,
                    f"{SHADOW_ARTIFACT_PREFIX}_r{model.revision}.json",
                    report,
                )
            )
            return shadow_quality_summary(report)
        except Exception as exc:  # Shadow observability không được chặn workflow chính.
            artifact_paths.pop(SHADOW_ARTIFACT_KEY, None)
            return shadow_error_summary(exc)

    def _write_agent_reasonable_default_report(
        self,
        *,
        model: RequirementModelV2,
        artifact_paths: dict[str, str],
    ) -> dict[str, object]:
        report = build_agent_reasonable_default_report(model)
        artifact_paths[REASONABLE_DEFAULT_ARTIFACT_KEY] = self.store.relative(
            self.store.write_json_artifact(
                model.run_id,
                f"{REASONABLE_DEFAULT_ARTIFACT_PREFIX}_r{model.revision}.json",
                report,
            )
        )
        return reasonable_default_quality_summary(report)


    def _sync_requirement_state(self, state: dict[str, object]) -> dict[str, object]:
        return sync_requirement_checkpoint(
            store=self.store,
            settings=self.settings,
            run_id=str(state["run_id"]),
            source_ref=str(state.get("source_ref") or ""),
            artifact_paths=self._normalized_artifacts(state),
            checkpoint_context=self._requirement_sync_context(state),
        )

    @staticmethod
    def _v2_summary(state: dict[str, object], last_sync: dict[str, object]) -> str:
        checkpoint = state.get("pending_checkpoint")
        if state.get("status") == "waiting_requirement_clarification" and isinstance(checkpoint, dict):
            question = checkpoint.get("current_question")
            question_text = question.get("text") if isinstance(question, dict) else ""
            return (
                f"Requirement V2 cần anh làm rõ: {question_text} "
                f"Sync status={last_sync.get('status')}."
            )
        if state.get("status") == "waiting_requirement_clarification_continue":
            return (
                "Phiên làm rõ Requirement V2 đã đủ 5 câu; vẫn còn câu hỏi blocking. "
                f"Chỉ dùng clarify_more khi người dùng muốn mở thêm một lượt. "
                f"Sync status={last_sync.get('status')}."
            )
        challengeable_count = checkpoint.get("challengeable_assumption_count", 0) if isinstance(checkpoint, dict) else 0
        return (
            "Requirement V2 đã hết câu hỏi blocking và đang chờ duyệt. "
            f"Assumptions có thể phản đối={challengeable_count}. "
            f"Sync status={last_sync.get('status')}."
        )
