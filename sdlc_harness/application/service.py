"""Thực thi lệnh của CLI và HTTP bằng cùng một workflow và cùng quy tắc lấy khóa.

Khi mở run, dịch vụ khóa theo nguồn để hai yêu cầu cùng use case dùng lại run đang mở.
Lệnh thay đổi run dùng khóa của run khi cần. Với run đã ghim profile, cấu hình đích
lấy theo bản ghim trong trạng thái.

    `ApplicationService.execute` → `settings_for` → `_execute_with_locks`
    `_execute_with_locks` → `_execute_unlocked` → workflow của lệnh"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path

from .commands import ApplicationCommand
from ..core.config import Settings, load_settings, repo_root as default_repo_root
from ..workers.phase import require_phase_worker_pin
from ..core.errors import HarnessError
from ..events import current_event_context, event_scope
from ..workflows.retirement import (
    public_allowed_actions,
    public_run_summary,
    require_project_profile_for_start,
    require_run_command_allowed,
)
from ..profiles import read_profile_snapshot
from ..workflows.retirement import require_active_run_contracts
from ..sources.fixtures import source_ref_for
from ..sources.jira import jira_source_ref_for
from ..storage.runtime import RuntimeStore, utc_now_iso
from ..workspaces.manager import RunWorkspaceManager
from ..workflows.acceptance.lane import lane_visibility, pending_checkpoint_view, run_lane
from ..workflows.graph import (
    APPROVAL_REFUSALS, HOC_DESIGN, HOC_PLAN, HOC_REQUIREMENT, PHASE_HOC,
    node_for_run,
)
from ..workflows.design.workflow import HocDesignWorkflow
from ..workflows.plan.workflow import HocPlanWorkflow
from ..workflows.requirement.workflow import HocRequirementWorkflow
from ..workflows.execution.workflow import HocExecutionWorkflow
from ..workflows.run_closing import cancel_run, reopen_run
from ..workflows.workspace_cleanup import WorkspaceCleanupWorkflow


class ApplicationService:
    """Dựng settings và dispatch command tới workflow sở hữu nghiệp vụ."""

    def __init__(self, *, root: Path | None = None, commands: Mapping[str, Callable] | None = None):
        self.root = (root or default_repo_root()).resolve()
        self.commands = dict(commands or {})

    def settings_for(self, command: ApplicationCommand) -> Settings:
        """Dựng Settings theo precedence hiện hành với override của transport."""

        return load_settings(
            root=self.root,
            runtime_root=command.runtime_root,
            overrides=dict(command.settings_overrides),
        )

    def execute(self, command: ApplicationCommand) -> dict[str, object]:
        """Chạy một command và trả nguyên workflow payload.

        Transport chịu trách nhiệm chuyển HarnessError/exception thành CLI hoặc
        HTTP response. Service không in stdout và không format câu trả lời Niko.
        """

        settings = self.settings_for(command)
        if current_event_context() is None:
            run_id = str(command.arguments.get("run_id") or "").strip() or None
            with event_scope(
                runtime_root=settings.runtime_root,
                command=command.name,
                run_id=run_id,
            ):
                return self._execute_with_locks(command, settings=settings)
        return self._execute_with_locks(command, settings=settings)

    def _execute_with_locks(
        self,
        command: ApplicationCommand,
        *,
        settings: Settings,
    ) -> dict[str, object]:
        name = command.name
        store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)
        if name in {"start-or-get-run", "start-from-jira"}:
            require_project_profile_for_start(project_profile_id=settings.project_profile_id)
            source_ref = self._source_ref(command)
            with store.source_lock(source_ref):
                active_state = store.find_active_run(source_ref)
                if active_state is not None:
                    active_run_id = str(active_state.get("run_id") or "")
                    require_active_run_contracts(
                        active_state,
                        command_name=name,
                        run_id=active_run_id,
                    )
                    self._required_text(command, "requested_by")
                    response = HocRequirementWorkflow(settings).get_status(run_id=active_run_id)
                    return self._project_run_response(state=active_state, response=response)
                return self._execute_unlocked(command, settings=settings)
        if name in self.commands or name in {
            "continue-run",
            "restart-plan",
            "restart-execution",
            "resume-execution",
            "rerun-qa",
            "rerun-ux",
            "rerun-qa-review",
            "approve-checkpoint",
            "answer-markdown-questions",
            "cleanup-run-workspace",
            "adjust-budget",
            "cancel-run",
            "reopen-run",
        }:
            run_id = self._required_text(command, "run_id")
            with store.run_lock(run_id):
                state = store.read_state(run_id)
                require_run_command_allowed(state, command_name=name, run_id=run_id)
                run_settings = self._settings_for_run(
                    settings=settings,
                    state=state,
                    run_id=run_id,
                    command_name=name,
                )
                response = self._execute_unlocked(command, settings=run_settings, state=state)
                return self._project_run_response(state=state, response=response)
        if name == "acceptance-lane":
            # The lane owns its own lock and must be able to run alongside the main workflow.
            run_id = self._required_text(command, "run_id")
            require_run_command_allowed(store.read_state(run_id), command_name=name, run_id=run_id)
        if name == "get-status":
            run_id = self._required_text(command, "run_id")
            state = store.read_state(run_id)
            response = self._execute_unlocked(command, settings=settings)
            response.update(lane_visibility(store, state))
            if "pending_checkpoint" in response:
                response["pending_checkpoint"] = pending_checkpoint_view(store, state, response["pending_checkpoint"])
            if (state.get("status") in {"hoc_executing", "blocked", "waiting_hoc_execution_review", "hoc_execution_approved"}
                    and HocExecutionWorkflow(settings).can_rerun_ux(state)):
                actions = response.get("allowed_next_actions", [])
                if "rerun_ux" not in actions:
                    response["allowed_next_actions"] = [*actions, "rerun_ux"]
            return self._project_run_response(state=state, response=response)
        return self._execute_unlocked(command, settings=settings)

    @staticmethod
    def _project_run_response(
        *,
        state: dict[str, object],
        response: dict[str, object],
    ) -> dict[str, object]:
        """Áp retirement policy lên payload public mà không sửa state đã lưu."""

        projected = dict(response)
        if "allowed_next_actions" in projected:
            projected["allowed_next_actions"] = public_allowed_actions(
                state,
                projected["allowed_next_actions"],
            )
        if "summary_for_user" in projected:
            projected["summary_for_user"] = public_run_summary(
                state,
                projected["summary_for_user"],
            )
        return projected

    @staticmethod
    def _settings_for_run(
        *,
        settings: Settings,
        state: dict[str, object],
        run_id: str,
        command_name: str,
    ) -> Settings:
        """Gắn execution identity theo snapshot đã lưu, không theo config hiện tại."""

        snapshot = read_profile_snapshot(state, run_id=run_id)
        if snapshot is None:
            if command_name == "cleanup-run-workspace":
                return ApplicationService._settings_for_legacy_workspace(
                    settings=settings,
                    run_id=run_id,
                )
            return settings
        return replace(
            settings,
            project_profile_id=snapshot.project_profile_id,
            target_repo_remote=snapshot.target_remote,
            target_base_branch=snapshot.target_base_branch,
        )

    @staticmethod
    def _settings_for_legacy_workspace(*, settings: Settings, run_id: str) -> Settings:
        """Dùng identity đã persist để sync/cleanup workspace legacy an toàn."""

        record = RunWorkspaceManager(settings).read(run_id)
        canonical_repo = Path(record.canonical_repo).resolve()
        worktree_path = Path(record.worktree_path).resolve()
        base_prefix = "origin/"
        if canonical_repo == settings.repo_root.resolve():
            raise HarnessError(
                "target_repo_is_harness",
                "Legacy workspace canonical repository points to SDLC_Harness itself.",
                run_id=run_id,
            )
        if worktree_path.name != run_id or worktree_path.parent == worktree_path:
            raise HarnessError(
                "workspace_path_invalid",
                "Legacy workspace path does not match its owning run_id.",
                run_id=run_id,
            )
        if not record.base_ref.startswith(base_prefix) or not record.base_ref[len(base_prefix) :]:
            raise HarnessError(
                "workspace_branch_mismatch",
                "Legacy workspace base_ref must be an origin branch.",
                run_id=run_id,
            )
        return replace(
            settings,
            project_profile_id=None,
            target_repo_path=canonical_repo,
            target_worktree_root=worktree_path.parent,
            target_repo_remote=record.remote,
            target_base_branch=record.base_ref[len(base_prefix) :],
        )

    @staticmethod
    def _run_workflows():
        return {
            HOC_REQUIREMENT: HocRequirementWorkflow, HOC_DESIGN: HocDesignWorkflow,
            HOC_PLAN: HocPlanWorkflow, PHASE_HOC: HocExecutionWorkflow,
        }

    def _execute_unlocked(
        self,
        command: ApplicationCommand,
        *,
        settings: Settings,
        state: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Dispatch after the shared mutation lock, when one is required."""

        name = command.name

        if name == "start-or-get-run":
            return HocRequirementWorkflow(settings).start_or_get_run(
                dataset=self._required_text(command, "dataset"),
                use_case=self._required_text(command, "use_case"),
                requested_by=self._required_text(command, "requested_by"),
            )
        if name == "start-from-jira":
            return HocRequirementWorkflow(settings).start_from_jira(
                issue_key=self._required_text(command, "issue_key"),
                requested_by=self._required_text(command, "requested_by"),
            )
        if name == "get-status":
            return HocRequirementWorkflow(settings).get_status(
                run_id=self._required_text(command, "run_id")
            )
        if name == "acceptance-lane":
            return run_lane(settings, run_id=self._required_text(command, "run_id"),
                            resume=command.arguments.get("resume", False),
                            reason=self._optional_text(command, "reason"),
                            restart_step=command.arguments.get("restart_step"),
                            restart_baseline=command.arguments.get("restart_baseline", False))
        if name in self.commands:
            run_id = self._required_text(command, "run_id")
            if state is None:
                state = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root).read_state(run_id)
            return self.commands[name](settings, run_id=run_id, state=state)
        if name == "continue-run":
            run_id = self._required_text(command, "run_id")
            store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)
            if state is None:
                state = store.read_state(run_id)
            node = node_for_run(state)
            review: dict[str, object] = {}
            for argument_name, review_key in (
                ("step_review_call_id", "call_id"),
                ("step_review_decision", "decision"),
                ("step_review_note", "note"),
            ):
                value = self._optional_text(command, argument_name)
                if value is not None:
                    review[review_key] = value
            workflows = self._run_workflows()
            if node is not None and node.step_review is not None:
                pause = node.step_review
                enabled = {"enabled": True, **review} if pause.always_enabled or review else None
                step_reviews: dict[str, object] = {pause.argument: enabled}
                return getattr(workflows[pause.workflow](settings, **step_reviews), pause.method)(run_id=run_id)
            if node is not None and node.continue_routes:
                if node.kind == "running" and (node.workflow != PHASE_HOC or state.get("hoc_call_active")):
                    if node.workflow in {HOC_REQUIREMENT, HOC_DESIGN, HOC_PLAN}:
                        require_phase_worker_pin(state.get("phase_worker_config"), run_id=run_id)
                    # We hold the run lock, so the command that set this in-progress status is gone.
                    state.setdefault("recoveries", []).append(
                        {
                            "code": "interrupted_resume",
                            "from_status": node.status,
                            "handler": node.continue_routes[0].handler,
                            "recovered_at": utc_now_iso(),
                        }
                    )
                    store.write_state(state)
                workflow = workflows[node.workflow](settings)
                return getattr(workflow, node.continue_routes[0].handler)(run_id=run_id)
            raise HarnessError("run_not_continuable", f"Run is not ready for the next Phase 4 step: {run_id}", run_id=run_id)
        if name == "restart-plan":
            return HocPlanWorkflow(settings).restart_plan(
                run_id=self._required_text(command, "run_id"),
                reason=self._required_text(command, "reason"),
            )
        if name == "resume-execution":
            return HocExecutionWorkflow(settings).resume_execution(
                run_id=self._required_text(command, "run_id"),
                reason=self._required_text(command, "reason"),
            )
        if name == "rerun-qa-review":
            return HocExecutionWorkflow(settings).rerun_qa_review(
                run_id=self._required_text(command, "run_id"),
                reason=self._required_text(command, "reason"),
            )
        if name == "rerun-ux":
            return HocExecutionWorkflow(settings).rerun_ux(
                run_id=self._required_text(command, "run_id"), reason=self._required_text(command, "reason"),
                from_commit=self._optional_text(command, "from_commit"),
            )
        if name == "rerun-qa":
            return HocExecutionWorkflow(settings).rerun_qa(
                run_id=self._required_text(command, "run_id"),
                reason=self._required_text(command, "reason"),
                from_commit=self._optional_text(command, "from_commit"),
            )
        if name == "restart-execution":
            return HocExecutionWorkflow(settings).restart_execution(
                run_id=self._required_text(command, "run_id"),
                reason=self._required_text(command, "reason"),
            )
        if name == "adjust-budget":
            raw_limit = self._required_text(command, "limit")
            if not raw_limit.strip().isdigit():
                raise HarnessError("budget_limit_invalid", "limit must be a whole number of repair rounds.")
            budget_id = self._required_text(command, "budget_id")
            return HocExecutionWorkflow(settings).adjust_budget(
                run_id=self._required_text(command, "run_id"),
                budget_id=budget_id,
                limit=int(raw_limit),
                reason=self._required_text(command, "reason"),
            )
        if name == "approve-checkpoint":
            run_id = self._required_text(command, "run_id")
            if state is None:
                state = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root).read_state(run_id)
            status = str(state.get("status") or "")
            if status in APPROVAL_REFUSALS:
                code, message = APPROVAL_REFUSALS[status]
                raise HarnessError(code, message, run_id=run_id)
            node = node_for_run(state)
            if node is None or node.approve is None:
                raise HarnessError("checkpoint_not_current", f"Run does not have an approvable checkpoint: {run_id}", run_id=run_id)
            workflow = self._run_workflows()[node.approve.workflow](settings)
            return getattr(workflow, node.approve.method)(run_id=run_id, checkpoint_id=self._optional_text(command, "checkpoint_id"))
        if name == "answer-markdown-questions":
            answers = command.arguments.get("answers")
            if not isinstance(answers, dict) or not all(
                isinstance(question, str) and question and isinstance(answer, str) for question, answer in answers.items()
            ):
                raise HarnessError("requirement_answers_invalid", "Expected a mapping from question IDs to answers.")
            return HocRequirementWorkflow(settings).answer_markdown_questions(
                run_id=self._required_text(command, "run_id"),
                answers=answers,
                answered_by=self._required_text(command, "answered_by"),
            )
        if name in {"cancel-run", "reopen-run"}:
            store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)
            if state is None:
                state = store.read_state(self._required_text(command, "run_id"))
            return (cancel_run if name == "cancel-run" else reopen_run)(store, state)
        if name == "cleanup-run-workspace":
            return WorkspaceCleanupWorkflow(settings).cleanup(
                run_id=self._required_text(command, "run_id")
            )
        raise HarnessError("unknown_command", f"Unknown command: {name}")

    def _source_ref(self, command: ApplicationCommand) -> str:
        if command.name == "start-from-jira":
            return jira_source_ref_for(self._required_text(command, "issue_key"))
        return source_ref_for(
            self._required_text(command, "dataset"),
            self._required_text(command, "use_case"),
        )

    @staticmethod
    def _required_text(command: ApplicationCommand, key: str) -> str:
        value = command.arguments.get(key)
        if value is None or not str(value).strip():
            raise HarnessError(
                "invalid_command_argument",
                f"Command {command.name} requires argument: {key}",
            )
        return str(value)

    @staticmethod
    def _optional_text(command: ApplicationCommand, key: str) -> str | None:
        value = command.arguments.get(key)
        if value is None:
            return None
        return str(value)
