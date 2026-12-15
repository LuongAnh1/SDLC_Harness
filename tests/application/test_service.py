"""Khóa application service chung trước khi thêm HTTP transport."""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from sdlc_harness.workflows.retirement import CURRENT_CONTRACT_PINS
from sdlc_harness.application import ApplicationCommand, ApplicationService
from sdlc_harness.core.config import load_settings
from sdlc_harness.workers.phase import pin_phase_worker
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.cli import _settings_from_args, build_parser, command_from_args
from sdlc_harness.profiles import build_profile_snapshot
from sdlc_harness.storage.runtime import RuntimeStore
from sdlc_harness.workflows.requirement.flow import ANSWERS_RECORD

from tests._support import REPO_ROOT


class ApplicationCommandTests(unittest.TestCase):
    def test_command_copies_input_mappings(self) -> None:
        arguments = {"run_id": "run_1"}
        overrides = {"SDLC_SYNC_MODE": "mock"}
        command = ApplicationCommand(
            name="get-status",
            arguments=arguments,
            settings_overrides=overrides,
        )

        arguments["run_id"] = "changed"
        overrides["SDLC_SYNC_MODE"] = "real"

        self.assertEqual(command.arguments["run_id"], "run_1")
        self.assertEqual(command.settings_overrides["SDLC_SYNC_MODE"], "mock")

    def test_cli_namespace_maps_arguments_and_overrides(self) -> None:
        args = build_parser().parse_args(
            [
                "continue-run",
                "--run-id",
                "run_1",
                "--step-review",
                "--step-review-call-id",
                "plan-1-input",
                "--step-review-decision",
                "approve",
                "--step-review-note",
                "looks good",
                "--sync-mode",
                "real",
                "--runtime-root",
                ".runtime-test",
            ]
        )

        command = command_from_args(args)

        self.assertEqual(command.name, "continue-run")
        self.assertEqual(
            command.arguments,
            {
                "run_id": "run_1",
                "step_review": True,
                "step_review_input": False,
                "step_review_output": False,
                "step_review_call_id": "plan-1-input",
                "step_review_decision": "approve",
                "step_review_note": "looks good",
            },
        )
        self.assertEqual(command.runtime_root, Path(".runtime-test"))
        self.assertEqual(
            dict(command.settings_overrides),
            {
                "SDLC_SYNC_MODE": "real",
            },
        )


    def test_cli_sync_default_remains_mock_when_environment_is_real(self) -> None:
        args = build_parser().parse_args(
            ["start-from-jira", "--issue-key", "SDLC-1", "--requested-by", "test"]
        )
        with patch.dict(os.environ, {"SDLC_SYNC_MODE": "real"}):
            settings = _settings_from_args(args)
        self.assertEqual(settings.sync_mode, "mock")

    def test_cli_side_effect_commands_default_to_mock_even_when_env_is_real(self) -> None:
        parser = build_parser()
        with patch.dict(os.environ, {"SDLC_SYNC_MODE": "real"}):
            default_args = parser.parse_args(
                ["start-from-jira", "--issue-key", "SDLC-1", "--requested-by", "test"]
            )
            explicit_args = parser.parse_args(
                [
                    "start-from-jira",
                    "--issue-key",
                    "SDLC-1",
                    "--requested-by",
                    "test",
                    "--sync-mode",
                    "real",
                ]
            )
            self.assertEqual(_settings_from_args(default_args).sync_mode, "mock")
            self.assertEqual(_settings_from_args(explicit_args).sync_mode, "real")

    def test_cli_markdown_answers_reject_duplicate_or_malformed_question_arguments(self) -> None:
        argv = ["answer-markdown-questions", "--run-id", "run_1", "--answered-by", "owner"]
        for answers in (["--answer", "Q-1"], ["--answer", "Q-1=first", "--answer", "Q-1=second"]):
            with self.subTest(answers=answers):
                args = build_parser().parse_args(argv + answers)
                with self.assertRaises(HarnessError) as error:
                    command_from_args(args)
                self.assertEqual(error.exception.error_code, "requirement_answers_invalid")


class ApplicationServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = REPO_ROOT
        self.temp_dir = TemporaryDirectory()
        self.runtime_root = Path(self.temp_dir.name) / ".runtime"
        self.service = ApplicationService(root=self.root)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def command(
        self,
        name: str,
        arguments: dict[str, object],
        overrides: dict[str, str] | None = None,
    ) -> ApplicationCommand:
        return ApplicationCommand(
            name=name,
            arguments=arguments,
            settings_overrides=overrides
            or {
                "SDLC_SYNC_MODE": "mock",
                "SDLC_PROJECT_PROFILE": "typescript_fullstack_v1",
            },
            runtime_root=self.runtime_root,
        )

    def write_state(
        self,
        run_id: str = "run_1",
        *,
        profiled: bool = True,
        hoc: bool = True,
        **changes: object,
    ) -> None:
        state: dict[str, object] = {
            "run_id": run_id,
            "status": "waiting_design_approval",
            "latest_artifacts": {},
            **CURRENT_CONTRACT_PINS,
        }
        if hoc:
            state["phase_worker_config"] = pin_phase_worker(load_settings(root=self.root))
            state["requirement_opencode_flow"] = "markdown_first_v3"
        if profiled:
            state["profile_snapshot"] = build_profile_snapshot(
                project_profile_id="typescript_fullstack_v1",
                target_remote="https://github.com/example/target.git",
                target_base_branch="main",
            ).to_dict()
        state.update(changes)
        RuntimeStore(repo_root=self.root, runtime_root=self.runtime_root).write_state(state)

    def test_get_status_dispatches_to_phase_one(self) -> None:
        self.write_state()
        response = {"ok": True, "run_id": "run_1", "status": "waiting_design_approval"}
        with patch("sdlc_harness.application.service.HocRequirementWorkflow") as workflow_type:
            workflow_type.return_value.get_status.return_value = response

            result = self.service.execute(self.command("get-status", {"run_id": "run_1"}))

        self.assertEqual(result, response)
        workflow_type.return_value.get_status.assert_called_once_with(run_id="run_1")
        settings = workflow_type.call_args.args[0]
        self.assertEqual(settings.runtime_root, self.runtime_root.resolve())

    def test_cli_answers_markdown_questions_in_one_batch(self) -> None:
        self.write_state(status="waiting_requirement_clarification", pending_checkpoint={
            "checkpoint": "requirement_markdown_questions",
            "questions": [{"id": "Q-1"}, {"id": "Q-2", "suggested_answer": "Use the default"}],
        })
        args = build_parser().parse_args([
            "answer-markdown-questions", "--run-id", "run_1", "--answered-by", "owner",
            "--answer", "Q-1=Keep x=y", "--runtime-root", str(self.runtime_root),
        ])
        with patch("sdlc_harness.application.service.HocRequirementWorkflow.continue_requirement_run",
                   return_value={"status": "waiting_requirement_approval"}) as continued:
            result = self.service.execute(command_from_args(args))
        self.assertEqual(result["status"], "waiting_requirement_approval")
        continued.assert_called_once_with(run_id="run_1")
        store = RuntimeStore(repo_root=self.root, runtime_root=self.runtime_root)
        records = json.loads(store.artifact_path("run_1", ANSWERS_RECORD).read_bytes())["answers"]
        self.assertEqual([(row["question_id"], row["answer"], row["source"]) for row in records], [
            ("Q-1", "Keep x=y", "owner"), ("Q-2", "Use the default", "suggested_answer"),
        ])

    def test_get_status_rejects_run_id_path_traversal_before_reading_state(self) -> None:
        escaped = self.runtime_root / "escaped" / "state.json"
        escaped.parent.mkdir(parents=True)
        escaped.write_text('{"run_id":"escaped","status":"waiting_design_approval"}', encoding="utf-8")

        with patch("sdlc_harness.application.service.HocRequirementWorkflow") as workflow_type:
            with self.assertRaises(HarnessError) as context:
                self.service.execute(self.command("get-status", {"run_id": "../escaped"}))

        self.assertEqual(context.exception.error_code, "invalid_path_parameter")
        workflow_type.assert_not_called()

    def test_get_status_projects_legacy_retirement_without_mutating_state(self) -> None:
        self.write_state(
            profiled=False,
            allowed_next_actions=["approve_checkpoint", "sync_run", "cancel_run", "get_status"],
            summary_for_user="Approve this checkpoint.",
        )
        before = RuntimeStore(repo_root=self.root, runtime_root=self.runtime_root).state_path("run_1").read_text(
            encoding="utf-8"
        )
        response = {
            "ok": True,
            "run_id": "run_1",
            "allowed_next_actions": ["approve_checkpoint", "sync_run", "cancel_run", "get_status"],
            "summary_for_user": "Approve this checkpoint.",
        }
        with patch("sdlc_harness.application.service.HocRequirementWorkflow") as workflow_type:
            workflow_type.return_value.get_status.return_value = response
            result = self.service.execute(self.command("get-status", {"run_id": "run_1"}))

        self.assertEqual(result["allowed_next_actions"], ["sync_run", "get_status"])
        self.assertIn("legacy_java_v1 đã retire", result["summary_for_user"])
        after = RuntimeStore(repo_root=self.root, runtime_root=self.runtime_root).state_path("run_1").read_text(
            encoding="utf-8"
        )
        self.assertEqual(after, before)

    def test_code_review_sync_is_retired_before_workspace_access(self) -> None:
        self.service = ApplicationService(root=self.root, commands={"sync-run": Mock()})
        cases = [(True, "code_review_ready", "code_review"), (False, "code_review_ready", "code_review"),
                 (True, "publication_previewed", "code_review_publishing"), (True, "blocked", "code_review_syncing")]
        for profiled, status_name, phase in cases:
            with self.subTest(profiled=profiled, status=status_name):
                self.write_state(hoc=False, profiled=profiled, status=status_name, current_phase=phase)
                with patch("sdlc_harness.application.service.RunWorkspaceManager") as manager:
                    self.assert_h_api_refusal("sync-run")
                manager.assert_not_called()
                status = self.service.execute(self.command("get-status", {"run_id": "run_1"}))
                self.assertNotIn("sync_run", status["allowed_next_actions"])

    def test_get_status_reads_requirement_loop_session_only_for_old_runs(self) -> None:
        store = RuntimeStore(repo_root=self.root, runtime_root=self.runtime_root)
        step_review = {"call_id": "draft"}
        for hoc in (False, True):
            with self.subTest(hoc=hoc):
                self.write_state(hoc=hoc, requirement_execution={"step_review": step_review},
                                 latest_artifacts={"requirement_loop_session": "old"})
                path = store.artifact_path("run_1", "requirement_loop_session_v1.json")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}", encoding="utf-8")
                status = self.service.execute(self.command("get-status", {"run_id": "run_1"}))
                expected = {"step_review": step_review}
                if not hoc:
                    expected.update(schema_version="requirement_loop_session_v1", status="invalid")
                self.assertEqual(status["requirement_execution"], expected)
                self.assertNotIn("requirement_loop_session", status["latest_artifacts"])

    def test_registered_sync_receives_pinned_settings_and_locked_state(self) -> None:
        self.write_state(hoc=False)
        store = RuntimeStore(repo_root=self.root, runtime_root=self.runtime_root)
        expected_state = store.read_state("run_1")

        def handle(settings, *, run_id, state):
            with self.assertRaises(HarnessError) as error:
                with store.run_lock(run_id):
                    self.fail("Expected the registered command to hold the run lock")
            self.assertEqual(error.exception.error_code, "run_action_locked")
            return {"ok": True}

        handler = Mock(side_effect=handle)
        service = ApplicationService(root=self.root, commands={"sync-run": handler})
        result = service.execute(self.command("sync-run", {"run_id": "run_1"}))
        self.assertTrue(result["ok"])
        settings = handler.call_args.args[0]
        handler.assert_called_once_with(settings, run_id="run_1", state=expected_state)
        self.assertEqual(settings.target_repo_remote, expected_state["profile_snapshot"]["target_remote"])

    def test_unregistered_sync_is_unknown_to_engine(self) -> None:
        with self.assertRaises(HarnessError) as error:
            self.service.execute(self.command("sync-run", {"run_id": "run_1"}))
        self.assertEqual(error.exception.error_code, "unknown_command")

    def test_start_blank_profile_uses_typescript_default_before_dispatch(self) -> None:
        command = self.command(
            "start-or-get-run",
            {"dataset": "eTour", "use_case": "UC1", "requested_by": "owner"},
            overrides={"SDLC_PROJECT_PROFILE": "", "SDLC_PHASE_WORKER": "codex"},
        )

        with patch("sdlc_harness.application.service.HocRequirementWorkflow") as workflow_type:
            workflow_type.return_value.start_or_get_run.return_value = {"ok": True}
            response = self.service.execute(command)

        self.assertTrue(response["ok"])
        settings = workflow_type.call_args.args[0]
        self.assertEqual(settings.project_profile_id, "typescript_fullstack_v1")

    def test_start_rejects_active_legacy_run_for_same_source(self) -> None:
        source_ref = "dataset_use_case:eTour:UC1"
        self.write_state(profiled=False, source_ref=source_ref)
        store = RuntimeStore(repo_root=self.root, runtime_root=self.runtime_root)
        store.register_active_run(source_ref, "run_1")

        with patch("sdlc_harness.application.service.HocRequirementWorkflow") as workflow_type:
            with self.assertRaises(HarnessError) as context:
                self.service.execute(
                    self.command(
                        "start-or-get-run",
                        {"dataset": "eTour", "use_case": "UC1", "requested_by": "owner"},
                    )
                )

        self.assertEqual(context.exception.error_code, "legacy_execution_profile_retired")
        workflow_type.assert_not_called()

    def test_legacy_run_blocks_artifact_producing_commands_before_dispatch(self) -> None:
        self.write_state(profiled=False)
        cases = [
            ("approve-checkpoint", {"run_id": "run_1"}),
            ("continue-run", {"run_id": "run_1"}),
        ]

        with (
            patch("sdlc_harness.application.service.HocRequirementWorkflow") as phase_one,
            patch("sdlc_harness.application.service.HocDesignWorkflow") as phase_two,
            patch("sdlc_harness.application.service.HocPlanWorkflow") as phase_three,
            patch("sdlc_harness.application.service.HocExecutionWorkflow") as phase_four,
        ):
            for name, arguments in cases:
                with self.subTest(command=name):
                    with self.assertRaises(HarnessError) as context:
                        self.service.execute(self.command(name, arguments))
                    self.assertEqual(context.exception.error_code, "legacy_execution_profile_retired")

        for workflow_type in (phase_one, phase_two, phase_three, phase_four):
            workflow_type.assert_not_called()


    def test_legacy_non_code_review_sync_remains_available(self) -> None:
        self.write_state(profiled=False)
        handler = Mock(return_value={"ok": True})
        service = ApplicationService(root=self.root, commands={"sync-run": handler})
        command = self.command("sync-run", {"run_id": "run_1"})
        state = RuntimeStore(repo_root=self.root, runtime_root=self.runtime_root).read_state("run_1")

        self.assertTrue(service.execute(command)["ok"])
        handler.assert_called_once_with(service.settings_for(command), run_id="run_1", state=state)

    def test_legacy_cleanup_uses_persisted_workspace_identity(self) -> None:
        self.write_state(profiled=False, status="cancelled")
        record = Mock(
            canonical_repo=str(self.root.parent / "SDLC_Target_eTour"),
            worktree_path=str(self.root.parent / "SDLC_Target_eTour-worktrees" / "run_1"),
            remote="https://github.com/example/legacy.git",
            base_ref="origin/legacy-main",
        )

        with (
            patch("sdlc_harness.application.service.RunWorkspaceManager") as manager_type,
            patch("sdlc_harness.application.service.WorkspaceCleanupWorkflow") as workflow_type,
        ):
            manager_type.return_value.read.return_value = record
            workflow_type.return_value.cleanup.return_value = {"ok": True}
            result = self.service.execute(
                self.command("cleanup-run-workspace", {"run_id": "run_1"})
            )

        self.assertTrue(result["ok"])
        settings = workflow_type.call_args.args[0]
        self.assertIsNone(settings.project_profile_id)
        self.assertEqual(settings.target_repo_path, Path(record.canonical_repo).resolve())
        self.assertEqual(settings.target_worktree_root, Path(record.worktree_path).resolve().parent)
        self.assertEqual(settings.target_repo_remote, record.remote)
        self.assertEqual(settings.target_base_branch, "legacy-main")

    def test_legacy_workspace_identity_fails_closed_before_cleanup_dispatch(self) -> None:
        self.write_state(profiled=False, status="cancelled")
        record = Mock(
            canonical_repo=str(self.root.parent / "SDLC_Target_eTour"),
            worktree_path=str(self.root.parent / "SDLC_Target_eTour-worktrees" / "another-run"),
            remote="https://github.com/example/legacy.git",
            base_ref="origin/main",
        )

        with (
            patch("sdlc_harness.application.service.RunWorkspaceManager") as manager_type,
            patch("sdlc_harness.application.service.WorkspaceCleanupWorkflow") as workflow_type,
        ):
            manager_type.return_value.read.return_value = record
            with self.assertRaises(HarnessError) as context:
                self.service.execute(
                    self.command("cleanup-run-workspace", {"run_id": "run_1"})
                )

        self.assertEqual(context.exception.error_code, "workspace_path_invalid")
        workflow_type.assert_not_called()

    def assert_h_api_refusal(self, name: str, **arguments: object) -> None:
        with patch.object(self.service, "_execute_unlocked") as dispatch:
            with self.assertRaises(HarnessError) as ctx:
                self.service.execute(self.command(name, {"run_id": "run_1", **arguments}))
        self.assertEqual(ctx.exception.error_code, "h_api_run_retired")
        self.assertEqual(ctx.exception.run_id, "run_1")
        dispatch.assert_not_called()

    def test_new_starts_reject_retired_worker(self) -> None:
        for name, source in (("start-or-get-run", {"dataset": "eTour", "use_case": "UC1"}),
                             ("start-from-jira", {"issue_key": "SDLC-1"})):
            with self.subTest(command=name), patch.object(self.service, "_execute_unlocked") as dispatch:
                with self.assertRaises(HarnessError) as ctx:
                    self.service.execute(self.command(name, {**source, "requested_by": "owner"}, {
                        "SDLC_PHASE_WORKER": "opencode",
                    }))
                self.assertEqual(ctx.exception.error_code, "config_invalid")
                self.assertIn("SDLC_PHASE_WORKER", str(ctx.exception))
                self.assertIn("codex", str(ctx.exception))
                dispatch.assert_not_called()

    def test_phase_worker_does_not_recover_or_write_a_run_with_a_retired_or_missing_pin(self) -> None:
        store = RuntimeStore(repo_root=self.root, runtime_root=self.runtime_root)
        for pin in (None, {"worker": "opencode"}):
            with self.subTest(pin=pin):
                self.write_state(status="design_investigating")
                state = store.read_state("run_1")
                if pin is None:
                    del state["phase_worker_config"]
                else:
                    state["phase_worker_config"] = pin
                store.write_state(state)
                before = store.state_path("run_1").read_bytes()
                with self.assertRaises(HarnessError) as error:
                    self.service.execute(self.command("continue-run", {"run_id": "run_1"}))
                self.assertEqual(error.exception.error_code, "phase_worker_pin_invalid")
                self.assertEqual(store.state_path("run_1").read_bytes(), before)

    def test_existing_h_api_run_is_returned_for_same_source(self) -> None:
        source_ref = "dataset_use_case:eTour:UC1"
        self.write_state(hoc=False, source_ref=source_ref, allowed_next_actions=["continue_run", "get_status", "sync_run"])
        store = RuntimeStore(repo_root=self.root, runtime_root=self.runtime_root)
        store.register_active_run(source_ref, "run_1")
        result = self.service.execute(self.command("start-or-get-run", {
            "dataset": "eTour", "use_case": "UC1", "requested_by": "owner",
        }))
        self.assertFalse(result["created_new_run"])
        self.assertEqual(result["run_id"], "run_1")
        self.assertEqual(result["allowed_next_actions"], ["get_status", "sync_run"])


    def test_hoc_status_hides_api_revalidation_on_old_checkpoints(self) -> None:
        for status, phase in (("waiting_design_approval", "design_review"),
                              ("waiting_implementation_plan_review", "implementation_planning")):
            with self.subTest(status=status):
                self.write_state(status=status, current_phase=phase, allowed_next_actions=[
                    "approve_checkpoint", "revalidate_design", "revalidate_implementation_plan",
                    "request_change", "cancel_run", "get_status",
                ])
                result = self.service.execute(self.command("get-status", {"run_id": "run_1"}))
                self.assertEqual(result["allowed_next_actions"],
                                 ["approve_checkpoint", "request_change", "cancel_run", "get_status"])


    def test_h_api_design_plan_and_execution_commands_are_refused(self) -> None:
        self.write_state(hoc=False)
        self.assert_h_api_refusal("acceptance-lane")

    def test_continue_run_refuses_h_api_developer_review(self) -> None:
        self.write_state(hoc=False, status="implementation_ready")
        self.assert_h_api_refusal("continue-run", step_review=True)

    def test_continue_run_routes_requirement_pause_to_phase_one(self) -> None:
        self.write_state(
            status="requirement_paused",
            current_phase="requirement_drafting",
            allowed_next_actions=["continue_run", "get_status", "cancel_run"],
        )
        response = {"ok": True, "run_id": "run_1", "status": "waiting_requirement_approval"}
        with (
            patch(
                "sdlc_harness.application.service.HocRequirementWorkflow.continue_requirement_run",
                return_value=response,
            ) as phase_one_continue,
            patch("sdlc_harness.application.service.HocExecutionWorkflow") as phase_four,
        ):
            result = self.service.execute(self.command("continue-run", {"run_id": "run_1"}))

        self.assertEqual(result, response)
        phase_one_continue.assert_called_once_with(run_id="run_1")
        phase_four.return_value.continue_execution.assert_not_called()

    def test_continue_run_refuses_h_api_repo_discovery(self) -> None:
        self.write_state(hoc=False, status="repo_discovery_paused")
        self.assert_h_api_refusal("continue-run")

    def test_continue_run_routes_design_step_review_decision_to_phase_two(self) -> None:
        self.write_state(
            design_opencode_flow="design_markdown_v1",
            status="design_paused",
            current_phase="design_investigating",
            allowed_next_actions=["continue_run", "get_status"],
        )
        response = {"ok": True, "run_id": "run_1", "status": "design_paused"}
        arguments = {
            "run_id": "run_1",
            "step_review_call_id": "designer-0001-input",
            "step_review_decision": "approve",
            "step_review_note": "looks good",
        }
        with (
            patch("sdlc_harness.application.service.HocDesignWorkflow") as phase_two_type,
            patch("sdlc_harness.application.service.HocExecutionWorkflow") as phase_four_type,
        ):
            phase_two_type.return_value.continue_design.return_value = response

            result = self.service.execute(self.command("continue-run", arguments))

        self.assertEqual(result, response)
        self.assertEqual(
            phase_two_type.call_args.kwargs["designer_step_review"],
            {
                "enabled": True,
                "call_id": "designer-0001-input",
                "decision": "approve",
                "note": "looks good",
            },
        )
        phase_two_type.return_value.continue_design.assert_called_once_with(run_id="run_1")
        phase_four_type.return_value.continue_execution.assert_not_called()

    def test_continue_run_routes_implementation_plan_step_review_to_phase_three(self) -> None:
        self.write_state(
            plan_opencode_flow="plan_graph_v1",
            status="implementation_plan_step_review_required",
            current_phase="implementation_planning",
            allowed_next_actions=["continue_run", "get_status", "cancel_run"],
        )
        response = {"ok": True, "run_id": "run_1", "status": "implementation_plan_step_review_required"}
        arguments = {
            "run_id": "run_1",
            "step_review_call_id": "plan-1-input",
            "step_review_decision": "approve",
            "step_review_note": "looks good",
        }
        with (
            patch("sdlc_harness.application.service.HocPlanWorkflow") as phase_three_type,
            patch("sdlc_harness.application.service.HocExecutionWorkflow") as phase_four_type,
        ):
            phase_three_type.return_value.continue_implementation_plan_step_review.return_value = response

            result = self.service.execute(self.command("continue-run", arguments))

        self.assertEqual(result, response)
        phase_three_type.assert_called_once()
        self.assertEqual(
            phase_three_type.call_args.kwargs["plan_step_review"],
            {
                "enabled": True,
                "call_id": "plan-1-input",
                "decision": "approve",
                "note": "looks good",
            },
        )
        phase_three_type.return_value.continue_implementation_plan_step_review.assert_called_once_with(
            run_id="run_1"
        )
        phase_four_type.return_value.continue_execution.assert_not_called()


    def test_continue_run_refuses_h_api_runtime_closure(self) -> None:
        self.write_state(hoc=False, status="runtime_closure_step_review_required")
        self.assert_h_api_refusal("continue-run", step_review_decision="approve")

    def test_continue_run_refuses_h_api_code_validation(self) -> None:
        self.write_state(hoc=False, status="implementation_validation_step_review_required")
        self.assert_h_api_refusal("continue-run", step_review=True)

    def test_h_api_allows_cleanup_and_refuses_approval(self) -> None:
        self.write_state(hoc=False)
        self.assert_h_api_refusal("approve-checkpoint", checkpoint_id="checkpoint_1")
        with patch("sdlc_harness.application.service.WorkspaceCleanupWorkflow") as cleanup:
            cleanup.return_value.cleanup.return_value = {"ok": True}
            self.service.execute(self.command("cleanup-run-workspace", {"run_id": "run_1"}))
        cleanup.return_value.cleanup.assert_called_once_with(run_id="run_1")

    def test_run_actions_use_persisted_profile_identity_after_config_changes(self) -> None:
        snapshot = build_profile_snapshot(
            project_profile_id="typescript_fullstack_v1",
            target_remote="https://github.com/example/snapshotted.git",
            target_base_branch="snapshot-main",
        )
        self.write_state(hoc=False, profile_snapshot=snapshot.to_dict())

        with patch("sdlc_harness.application.service.WorkspaceCleanupWorkflow") as workflow_type:
            workflow_type.return_value.cleanup.return_value = {"ok": True}
            self.service.execute(
                self.command(
                    "cleanup-run-workspace",
                    {"run_id": "run_1"},
                    overrides={
                        "SDLC_SYNC_MODE": "mock",
                        "SDLC_PROJECT_PROFILE": "",
                        "SDLC_TARGET_REPO_REMOTE": "https://github.com/example/current.git",
                        "SDLC_TARGET_BASE_BRANCH": "current-main",
                    },
                )
            )

        settings = workflow_type.call_args.args[0]
        self.assertEqual(settings.project_profile_id, "typescript_fullstack_v1")
        self.assertEqual(settings.target_repo_remote, "https://github.com/example/snapshotted.git")
        self.assertEqual(settings.target_base_branch, "snapshot-main")

    def test_invalid_profile_snapshot_blocks_mutation_before_workflow_dispatch(self) -> None:
        self.write_state(profile_snapshot={"version": "profile_snapshot_v2"})

        with patch("sdlc_harness.application.service.HocExecutionWorkflow") as workflow_type:
            with self.assertRaises(HarnessError) as context:
                self.service.execute(self.command("continue-run", {"run_id": "run_1"}))

        self.assertEqual(context.exception.error_code, "profile_snapshot_invalid")
        workflow_type.assert_not_called()

    def test_registry_mismatched_snapshot_blocks_mutation_before_workflow_dispatch(self) -> None:
        snapshot = build_profile_snapshot(
            project_profile_id="typescript_fullstack_v1",
            target_remote="https://github.com/example/target.git",
            target_base_branch="main",
        ).to_dict()
        snapshot["language_profile_schema"] = "language_profile_v2"
        self.write_state(profile_snapshot=snapshot)

        with patch("sdlc_harness.application.service.HocExecutionWorkflow") as workflow_type:
            with self.assertRaises(HarnessError) as context:
                self.service.execute(self.command("continue-run", {"run_id": "run_1"}))

        self.assertEqual(context.exception.error_code, "profile_snapshot_mismatch")
        workflow_type.assert_not_called()

    def test_unknown_command_raises_stable_error(self) -> None:
        with self.assertRaises(HarnessError) as context:
            self.service.execute(self.command("unknown", {}))
        self.assertEqual(context.exception.error_code, "unknown_command")

    def test_business_error_is_not_rewritten_by_service(self) -> None:
        self.write_state()
        failure = HarnessError("run_not_found", "Run not found", run_id="run_1")
        with patch("sdlc_harness.application.service.HocRequirementWorkflow") as workflow_type:
            workflow_type.return_value.get_status.side_effect = failure
            with self.assertRaises(HarnessError) as context:
                self.service.execute(self.command("get-status", {"run_id": "run_1"}))
        self.assertIs(context.exception, failure)

    def test_run_mutations_share_runtime_lock(self) -> None:
        self.service = ApplicationService(root=self.root, commands={"sync-run": Mock()})
        command = self.command("sync-run", {"run_id": "run_1"})
        settings = self.service.settings_for(command)
        store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)

        with store.run_lock("run_1"):
            with self.assertRaises(HarnessError) as context:
                self.service.execute(command)

        self.assertEqual(context.exception.error_code, "run_action_locked")

    def test_start_commands_share_source_lock(self) -> None:
        command = self.command(
            "start-or-get-run",
            {"dataset": "eTour", "use_case": "UC1", "requested_by": "owner"},
        )
        settings = self.service.settings_for(command)
        store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)

        with store.source_lock("dataset_use_case:eTour:UC1"):
            with self.assertRaises(HarnessError) as context:
                self.service.execute(command)

        self.assertEqual(context.exception.error_code, "source_action_locked")


if __name__ == "__main__":
    unittest.main()
