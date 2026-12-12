"""H-OC Requirement workflow."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..core.config import Settings
from ..core.errors import HarnessError
from ..storage.runtime import RuntimeStore, utc_now_iso
from ..agents.requirements.answers import resolve_clarification_answer
from ..agents.requirements.source_tools import RequirementSourceCatalog
from ..repo_context import CodeGraphContextProvider
from ..sources.fixtures import UseCaseSource
from ..workspaces.manager import RunWorkspaceManager
from .requirement_markdown_flow import (
    ANSWERS_RECORD,
    MARKDOWN_FLOW_VERSION,
    MarkdownQuestionsPending,
    MarkdownRequirementResult,
    run_markdown_requirement,
)

TRACE_ARTIFACT = "requirement_trace_v1_r1.json"

ALLOWED_REQUIREMENT_DRAFTING_ACTIONS = ["continue_run", "get_status", "cancel_run"]

ALLOWED_MARKDOWN_QUESTION_ACTIONS = ["answer_markdown_questions", "get_status", "cancel_run"]

_MARKDOWN_REVIEW_LIMIT_SUMMARY = " Đã dùng hết lượt sửa và qua kiểm tra bằng máy. Xem phản hồi reviewer kèm checkpoint."


def starts_hoc_requirement(settings: Settings) -> bool:
    return settings.llm_mode == "deepseek" or settings.phase_worker == "codex"


class HocRequirementWorkflow:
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

    def _run_markdown_requirement(
        self, *, state: dict[str, object], source: UseCaseSource, source_catalog: RequirementSourceCatalog,
        opencode_model: str,
    ) -> dict[str, object]:
        run_id = str(state["run_id"])
        workspace = RunWorkspaceManager(self.settings).create_for_run(run_id)
        worktree = Path(workspace.worktree_path)
        if not (worktree / ".codegraph").exists():
            phase_pin = state.get("phase_worker_config") or {}
            fake_index = self.settings.llm_mode == "fake" and phase_pin.get("worker") != "codex"
            CodeGraphContextProvider(fake_mode=fake_index).prepare_index(worktree)
        # The shell handles workspace and transport errors using this same state object.
        current_state = self.store.read_state(run_id)
        state.clear()
        state.update(current_state)
        existing_artifacts = self._normalized_artifacts(state)
        markdown = run_markdown_requirement(
            settings=self.settings,
            store=self.store,
            run_id=run_id,
            model=opencode_model,
            reviewer_model=str(
                state.get("requirement_opencode_reviewer_model") or self.settings.phase1_opencode_reviewer_model
            ),
            source=source,
            catalog=source_catalog,
            step_review=self.requirement_step_review,
            phase_worker_config=state.get("phase_worker_config"),
        )
        return self._finish_markdown_requirement(
            state=state, source=source, markdown=markdown, artifacts=existing_artifacts,
        )

    def _pause_for_markdown_questions(self, run_id: str, pending: MarkdownQuestionsPending) -> dict[str, object]:
        state = self.store.read_state(run_id)
        latest_artifacts = {**self._normalized_artifacts(state), **pending.artifacts}
        state.update(
            {
                "updated_at": utc_now_iso(),
                "current_phase": "requirement_clarification",
                "status": "waiting_requirement_clarification",
                "last_error": None,
                "latest_artifacts": latest_artifacts,
                "pending_checkpoint": {
                    "checkpoint": "requirement_markdown_questions",
                    "questions": pending.questions,
                    **({"review_limit_reached": pending.review_limit_reached} if pending.review_limit_reached else {}),
                },
                "allowed_next_actions": list(ALLOWED_MARKDOWN_QUESTION_ACTIONS),
                "summary_for_user": (
                    f"Requirement có {len(pending.questions)} câu hỏi cần anh trả lời một lượt "
                    "(answer_markdown_questions); câu bỏ trống lấy phương án đề xuất."
                    + (_MARKDOWN_REVIEW_LIMIT_SUMMARY if pending.review_limit_reached else "")
                ),
            }
        )
        self.store.write_state(state)
        return state

    def _finish_markdown_requirement(
        self,
        *,
        state: dict[str, object],
        source: UseCaseSource,
        markdown: MarkdownRequirementResult,
        artifacts: dict[str, str],
    ) -> dict[str, object]:
        """Store the requirement trace of an OpenCode run and open its Requirement checkpoint (Markdown + trace)."""

        run_id = str(state["run_id"])
        trace = {
            **markdown.trace,
            "run_id": run_id,
            "source": {
                "source_id": source.source_id,
                "source_ref": source.source_ref,
                "artifact_ref": artifacts.get("requirement_source_snapshot"),
            },
            "markdown_artifact": markdown.markdown_artifact,
        }
        path = self.store.artifact_path(run_id, TRACE_ARTIFACT)
        if path.exists():
            if json.loads(path.read_text(encoding="utf-8")) != trace:
                raise HarnessError(
                    "requirement_revision_conflict", f"{TRACE_ARTIFACT} already exists with different content.", run_id=run_id,
                )
        else:
            self.store.write_json_artifact(run_id, TRACE_ARTIFACT, trace)
        latest = {**artifacts, **markdown.artifacts, "requirement_trace": self.store.relative(path)}
        open_questions = [str(item["id"]) for item in trace["questions"] if item.get("status") == "open"]
        state = self.store.read_state(run_id)
        state.update(
            {
                "updated_at": utc_now_iso(),
                "current_phase": "waiting_requirement_approval",
                "status": "waiting_requirement_approval",
                "last_error": None,
                "latest_artifacts": latest,
                "pending_checkpoint": {
                    "checkpoint_id": f"checkpoint_requirement_{run_id}",
                    "type": "requirement_approval",
                    "artifact_ref": TRACE_ARTIFACT.removesuffix(".json"),
                    "artifact_path": self.store.relative(path),
                    "review_projection_ref": markdown.markdown_artifact,
                    "counts": {
                        key: len(trace[key])
                        for key in ("uc_clauses", "acceptance_criteria", "implied_obligations", "questions", "decisions")
                    },
                    "open_questions": open_questions,
                    **({"review_limit_reached": markdown.review_limit_reached} if markdown.review_limit_reached else {}),
                },
                "allowed_next_actions": ["approve_checkpoint", "get_status", "cancel_run"],
                "summary_for_user": (
                    "Requirement (Markdown + trace) đã sẵn sàng để anh xem; duyệt thì Design Markdown (H-OC) bắt đầu."
                    + (_MARKDOWN_REVIEW_LIMIT_SUMMARY if markdown.review_limit_reached else "")
                ),
            }
        )
        self.store.write_state(state)
        return state

    def answer_markdown_questions(
        self,
        *,
        run_id: str,
        answers: dict[str, str],
        answered_by: str,
        continue_run: Callable[..., dict[str, object]],
    ) -> dict[str, object]:
        """Store one batch of owner answers for an OpenCode run, then let the Refiner write them into the draft.

        A question left blank takes its recommended option (or the suggested answer); one without either must be
        answered. An answer that names an option key is stored as that option's text.
        """

        state = self.store.read_state(run_id)
        checkpoint = state.get("pending_checkpoint")
        if (
            state.get("status") != "waiting_requirement_clarification"
            or not isinstance(checkpoint, dict)
            or checkpoint.get("checkpoint") != "requirement_markdown_questions"
        ):
            raise HarnessError(
                "requirement_clarification_not_ready",
                f"Run is not waiting for the owner's answers to the Markdown questions: {run_id}",
                run_id=run_id,
            )
        questions = [item for item in checkpoint.get("questions", []) if isinstance(item, dict)]
        unknown = sorted(set(answers) - {str(item.get("id")) for item in questions})
        if unknown:
            raise HarnessError(
                "requirement_answers_invalid", f"Unknown question IDs: {', '.join(unknown)}.", run_id=run_id,
            )
        answered_at = utc_now_iso()
        records = []
        for question in questions:
            ident = str(question["id"])
            submitted = str(answers.get(ident) or "").strip()
            if submitted:
                source, text = "owner", resolve_clarification_answer(question, submitted)
            elif question.get("recommended_option"):
                source = "recommended_option"
                text = resolve_clarification_answer(question, str(question["recommended_option"]))
            elif str(question.get("suggested_answer") or "").strip():
                source, text = "suggested_answer", str(question["suggested_answer"]).strip()
            else:
                raise HarnessError(
                    "requirement_answers_invalid", f"{ident} has no recommended answer, so it needs one.", run_id=run_id,
                )
            records.append(
                {
                    "question_id": ident,
                    "answer": text,
                    "submitted": submitted or None,
                    "source": source,
                    "answered_by": answered_by,
                    "answered_at": answered_at,
                }
            )
        if self.store.artifact_path(run_id, ANSWERS_RECORD).exists():
            raise HarnessError("requirement_answers_invalid", "Answers were already stored for this run.", run_id=run_id)
        self.store.write_json_artifact(
            run_id, ANSWERS_RECORD, {"version": "requirement_markdown_answers_v1", "answers": records},
        )
        state.update(
            {
                "updated_at": utc_now_iso(),
                "current_phase": "requirement_drafting",
                "status": "requirement_drafting",
                "pending_checkpoint": None,
                "allowed_next_actions": list(ALLOWED_REQUIREMENT_DRAFTING_ACTIONS),
                "summary_for_user": "Đã nhận câu trả lời; Refiner đang đưa chúng vào bản Markdown.",
            }
        )
        self.store.write_state(state)
        return continue_run(run_id=run_id)
