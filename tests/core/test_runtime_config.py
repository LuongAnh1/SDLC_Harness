"""Kiểm thử thứ tự ưu tiên, lưu trữ, che dữ liệu và xác thực cấu hình runtime."""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from sdlc_harness.application.config_service import ConfigurationService
from sdlc_harness.core.config import load_settings
from sdlc_harness.core.config_schema import CONFIG_SECTIONS, config_field_index
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.core.runtime_config import RuntimeConfigStore


def test_config_section_order_and_unique_fields():
    assert [s["id"] for s in CONFIG_SECTIONS] == ["api", "phases", "execution", "qa_ux", "acceptance", "target", "sync"]
    names = [f["name"] for s in CONFIG_SECTIONS for f in s["fields"]]
    assert len(names) == len(set(names))


def field_by_name(snapshot: dict[str, object], name: str) -> dict[str, object]:
    for section in snapshot["sections"]:
        for field in section["fields"]:
            if field["name"] == name:
                return field
    raise AssertionError(f"Missing config field: {name}")


class RuntimeConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = TemporaryDirectory()
        self.root = Path(self.temp_dir.name) / "repo"
        self.root.mkdir()
        self.runtime_root = self.root / ".runtime"
        self.config_path = self.runtime_root / "config.json"
        self.service = ConfigurationService(root=self.root, runtime_root=self.runtime_root)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def test_precedence_is_default_dotenv_runtime_os_then_override(self) -> None:
        (self.root / ".env").write_text(
            "SDLC_PHASE_CODEX_MODEL=dotenv-model\nSDLC_HOC_QA_PARALLEL=1\n",
            encoding="utf-8",
        )
        RuntimeConfigStore(self.config_path).update(
            {"SDLC_PHASE_CODEX_MODEL": "runtime-model", "SDLC_HOC_QA_PARALLEL": 3}
        )
        with patch.dict(os.environ, {"SDLC_PHASE_CODEX_MODEL": "os-model"}):
            settings = load_settings(root=self.root, runtime_root=self.runtime_root)
            overridden = load_settings(
                root=self.root,
                runtime_root=self.runtime_root,
                overrides={"SDLC_PHASE_CODEX_MODEL": "invocation-model"},
            )
        self.assertEqual(settings.phase_codex_model, "os-model")
        self.assertEqual(settings.hoc_qa_parallel, 3)
        self.assertEqual(overridden.phase_codex_model, "invocation-model")
        self.assertEqual(settings.runtime_config_path, self.config_path.resolve())

    def test_hoc_codex_role_defaults_and_environment_overrides(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            settings = load_settings(root=self.root, runtime_root=self.runtime_root)
        self.assertEqual((settings.hoc_codex_model, settings.hoc_codex_effort), ("gpt-6-luna", "max"))
        self.assertEqual((settings.hoc_codex_reviewer_model, settings.hoc_codex_reviewer_effort), ("gpt-6-sol", "high"))
        with patch.dict(os.environ, {
            "SDLC_HOC_CODEX_MODEL": "work-model",
            "SDLC_HOC_CODEX_EFFORT": "medium",
            "SDLC_HOC_CODEX_REVIEWER_MODEL": "review-model",
            "SDLC_HOC_CODEX_REVIEWER_EFFORT": "low",
        }, clear=True):
            settings = load_settings(root=self.root, runtime_root=self.runtime_root)
        self.assertEqual((settings.hoc_codex_model, settings.hoc_codex_effort), ("work-model", "medium"))
        self.assertEqual((settings.hoc_codex_reviewer_model, settings.hoc_codex_reviewer_effort), ("review-model", "low"))

    def test_phase_worker_defaults_overrides_and_invalid_selection(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            default = load_settings(root=self.root, runtime_root=self.runtime_root)
            custom = load_settings(root=self.root, runtime_root=self.runtime_root, overrides={
                "SDLC_PHASE_WORKER": "codex", "SDLC_PHASE_CODEX_MODEL": "doing", "SDLC_PHASE_CODEX_EFFORT": "medium",
                "SDLC_PHASE_CODEX_REVIEWER_MODEL": "reviewing", "SDLC_PHASE_CODEX_REVIEWER_EFFORT": "max",
            })
            with self.assertRaisesRegex(HarnessError, "SDLC_PHASE_WORKER"):
                load_settings(root=self.root, runtime_root=self.runtime_root, overrides={"SDLC_PHASE_WORKER": "other"})
            for key in ("SDLC_PHASE_WORKER", "SDLC_HOC_WORKER"):
                with self.subTest(key=key), self.assertRaisesRegex(HarnessError, key):
                    load_settings(root=self.root, runtime_root=self.runtime_root, overrides={key: "opencode"})
        self.assertEqual(default.hoc_worker, "codex")
        self.assertEqual((default.phase_worker, default.phase_codex_model, default.phase_codex_effort),
                         ("codex", "gpt-6-luna", "max"))
        self.assertEqual((default.phase_codex_reviewer_model, default.phase_codex_reviewer_effort), ("gpt-6-sol", "high"))
        self.assertEqual((custom.phase_worker, custom.phase_codex_model, custom.phase_codex_effort),
                         ("codex", "doing", "medium"))
        self.assertEqual((custom.phase_codex_reviewer_model, custom.phase_codex_reviewer_effort), ("reviewing", "max"))

    def test_project_profile_defaults_to_typescript_and_uses_normal_config_precedence(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            default = load_settings(root=self.root, runtime_root=self.runtime_root)
            self.assertEqual(default.project_profile_id, "typescript_fullstack_v1")

            (self.root / ".env").write_text(
                "SDLC_PROJECT_PROFILE=\n",
                encoding="utf-8",
            )
            from_dotenv = load_settings(root=self.root, runtime_root=self.runtime_root)
            self.assertEqual(from_dotenv.project_profile_id, "typescript_fullstack_v1")

            RuntimeConfigStore(self.config_path).update(
                {"SDLC_PROJECT_PROFILE": "typescript_fullstack_v1"}
            )
            from_runtime = load_settings(root=self.root, runtime_root=self.runtime_root)
            self.assertEqual(from_runtime.project_profile_id, "typescript_fullstack_v1")

            with patch.dict(os.environ, {"SDLC_PROJECT_PROFILE": ""}):
                from_os = load_settings(root=self.root, runtime_root=self.runtime_root)
                overridden = load_settings(
                    root=self.root,
                    runtime_root=self.runtime_root,
                    overrides={"SDLC_PROJECT_PROFILE": "typescript_fullstack_v1"},
                )
            self.assertEqual(from_os.project_profile_id, "typescript_fullstack_v1")
            self.assertEqual(overridden.project_profile_id, "typescript_fullstack_v1")

    def test_cutover_defaults_select_typescript_target_and_tool_loop(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            settings = load_settings(root=self.root, runtime_root=self.runtime_root)

        target = (self.root.parent / "SDLC_Target_TypeScript").resolve()
        self.assertEqual(settings.project_profile_id, "typescript_fullstack_v1")
        self.assertNotIn("SDLC_DEVELOPER_EXECUTION_MODE", config_field_index())
        self.assertEqual(settings.target_repo_path, target)
        self.assertEqual(
            settings.target_worktree_root,
            target.parent / "SDLC_Target_TypeScript-worktrees",
        )
        self.assertEqual(
            settings.target_repo_remote,
            "https://github.com/LuongAnh1/SDLC_Target_TypeScript.git",
        )
        self.assertEqual(settings.sync_mode, "mock")
        self.assertNotIn("SDLC_DESIGNER_LOOP_ENABLED", config_field_index())
        self.assertNotIn("SDLC_DESIGNER_CONTRACT_VERSION", config_field_index())
        self.assertNotIn("SDLC_VERTICAL_TRACE_MODE", config_field_index())


    def test_implementation_plan_step_review_defaults_and_overrides(self) -> None:
        default = load_settings(root=self.root, runtime_root=self.runtime_root)
        overridden = load_settings(
            root=self.root,
            runtime_root=self.runtime_root,
            overrides={
                "SDLC_IMPLEMENTATION_PLAN_STEP_REVIEW_ENABLED": "1",
                "SDLC_IMPLEMENTATION_PLAN_STEP_REVIEW_INPUT_ENABLED": "0",
                "SDLC_IMPLEMENTATION_PLAN_STEP_REVIEW_OUTPUT_ENABLED": "1",
            },
        )

        self.assertFalse(default.implementation_plan_step_review_enabled)
        self.assertTrue(default.implementation_plan_step_review_input_enabled)
        self.assertTrue(default.implementation_plan_step_review_output_enabled)
        self.assertTrue(overridden.implementation_plan_step_review_enabled)
        self.assertFalse(overridden.implementation_plan_step_review_input_enabled)
        self.assertTrue(overridden.implementation_plan_step_review_output_enabled)

    def test_design_step_review_defaults_and_overrides(self) -> None:
        default = load_settings(root=self.root, runtime_root=self.runtime_root)
        overridden = load_settings(
            root=self.root,
            runtime_root=self.runtime_root,
            overrides={
                "SDLC_DESIGN_STEP_REVIEW_ENABLED": "1",
                "SDLC_DESIGN_STEP_REVIEW_INPUT_ENABLED": "0",
                "SDLC_DESIGN_STEP_REVIEW_OUTPUT_ENABLED": "1",
            },
        )

        self.assertFalse(default.design_step_review_enabled)
        self.assertTrue(default.design_step_review_input_enabled)
        self.assertTrue(default.design_step_review_output_enabled)
        self.assertTrue(overridden.design_step_review_enabled)
        self.assertFalse(overridden.design_step_review_input_enabled)
        self.assertTrue(overridden.design_step_review_output_enabled)

    def test_phase1_timeouts_and_retired_dotenv_keys(self) -> None:
        defaults = load_settings(root=self.root, runtime_root=self.runtime_root)
        self.assertEqual((defaults.refiner_synthesis_timeout_seconds, defaults.coverage_timeout_seconds), (300, 300))
        (self.root / ".env").write_text(
            "SDLC_PHASE1_REFINER_SYNTHESIS_TIMEOUT_SECONDS=1820\nSDLC_PHASE1_COVERAGE_TIMEOUT_SECONDS=42\n"
            "SDLC_PHASE1_COVERAGE_MAX_TOKENS=obsolete\nSDLC_LLM_MODE=retired\n", encoding="utf-8",
        )
        settings = load_settings(root=self.root, runtime_root=self.runtime_root)
        self.assertEqual((settings.refiner_synthesis_timeout_seconds, settings.coverage_timeout_seconds), (1800, 42))
        self.assertNotIn("SDLC_PHASE1_COVERAGE_MAX_TOKENS", config_field_index())
        self.assertNotIn("SDLC_LLM_MODE", config_field_index())

    def test_unknown_project_profile_from_non_api_sources_fails_closed(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            env_path = self.root / ".env"
            env_path.write_text("SDLC_PROJECT_PROFILE=unknown_profile\n", encoding="utf-8")
            with self.assertRaises(HarnessError) as dotenv_error:
                load_settings(root=self.root, runtime_root=self.runtime_root)
            self.assertEqual(dotenv_error.exception.error_code, "project_profile_not_supported")

            env_path.write_text("", encoding="utf-8")
            RuntimeConfigStore(self.config_path).update({"SDLC_PROJECT_PROFILE": "unknown_profile"})
            with self.assertRaises(HarnessError) as runtime_error:
                load_settings(root=self.root, runtime_root=self.runtime_root)
            self.assertEqual(runtime_error.exception.error_code, "config_corrupted")
            self.config_path.unlink()

            with patch.dict(os.environ, {"SDLC_PROJECT_PROFILE": "unknown_profile"}):
                with self.assertRaises(HarnessError) as os_error:
                    load_settings(root=self.root, runtime_root=self.runtime_root)
            self.assertEqual(os_error.exception.error_code, "project_profile_not_supported")

            with self.assertRaises(HarnessError) as override_error:
                load_settings(
                    root=self.root,
                    runtime_root=self.runtime_root,
                    overrides={"SDLC_PROJECT_PROFILE": "unknown_profile"},
                )
            self.assertEqual(override_error.exception.error_code, "project_profile_not_supported")

    def test_update_is_atomic_and_secret_blank_or_mask_keeps_current_value(self) -> None:
        first = self.service.update(
            {
                "ATLASSIAN_API_TOKEN": "local-secret",
                "SDLC_HOC_QA_PARALLEL": 4,
            }
        )
        self.assertEqual(
            first["mutation"]["changed_keys"],
            ["ATLASSIAN_API_TOKEN", "SDLC_HOC_QA_PARALLEL"],
        )
        self.assertNotIn("local-secret", json.dumps(first))
        for placeholder in ("", "********"):
            kept = self.service.update({"ATLASSIAN_API_TOKEN": placeholder})
            self.assertEqual(kept["mutation"]["changed_keys"], [])
            self.assertEqual(RuntimeConfigStore(self.config_path).read()["ATLASSIAN_API_TOKEN"], "local-secret")
        self.assertEqual(list(self.runtime_root.glob(".*.tmp")), [])

    def test_snapshot_masks_secrets_and_reports_sources_and_restart_flags(self) -> None:
        (self.root / ".env").write_text(
            "SDLC_API_TOKEN=bootstrap-secret\nSDLC_PHASE_CODEX_MODEL=dotenv-model\n",
            encoding="utf-8",
        )
        self.service.update({"SDLC_API_QUEUE_LIMIT": 12, "ATLASSIAN_API_TOKEN": "sync-secret"})
        snapshot = self.service.snapshot()
        encoded = json.dumps(snapshot)
        self.assertNotIn("bootstrap-secret", encoded)
        self.assertNotIn("sync-secret", encoded)
        self.assertEqual(field_by_name(snapshot, "SDLC_API_TOKEN")["value"], "********")
        self.assertFalse(field_by_name(snapshot, "SDLC_API_TOKEN")["editable"])
        self.assertEqual(field_by_name(snapshot, "SDLC_PHASE_CODEX_MODEL")["source"], ".env")
        queue = field_by_name(snapshot, "SDLC_API_QUEUE_LIMIT")
        self.assertEqual(queue["source"], "runtime")
        self.assertTrue(queue["restart_required"])

    def test_project_profile_schema_update_and_reset_are_registry_bounded(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            profile = field_by_name(self.service.snapshot(), "SDLC_PROJECT_PROFILE")
            self.assertEqual(profile["value"], "typescript_fullstack_v1")
            self.assertEqual(profile["options"], ["typescript_fullstack_v1"])
            self.assertFalse(profile["restart_required"])

            updated = self.service.update({"SDLC_PROJECT_PROFILE": "typescript_fullstack_v1"})
            self.assertEqual(updated["mutation"]["changed_keys"], ["SDLC_PROJECT_PROFILE"])
            self.assertEqual(
                load_settings(root=self.root, runtime_root=self.runtime_root).project_profile_id,
                "typescript_fullstack_v1",
            )

            with self.assertRaises(HarnessError) as invalid:
                self.service.update({"SDLC_PROJECT_PROFILE": "unknown_profile"})
            self.assertEqual(invalid.exception.error_code, "config_invalid")
            self.assertEqual(
                RuntimeConfigStore(self.config_path).read()["SDLC_PROJECT_PROFILE"],
                "typescript_fullstack_v1",
            )

            reset = self.service.reset(keys=["SDLC_PROJECT_PROFILE"])
            self.assertEqual(reset["mutation"]["changed_keys"], ["SDLC_PROJECT_PROFILE"])
            self.assertEqual(
                load_settings(root=self.root, runtime_root=self.runtime_root).project_profile_id,
                "typescript_fullstack_v1",
            )

    def test_os_values_are_locked_and_bootstrap_values_are_read_only(self) -> None:
        with patch.dict(os.environ, {"SDLC_HOC_QA_PARALLEL": "7"}):
            with self.assertRaises(HarnessError) as locked:
                self.service.update({"SDLC_HOC_QA_PARALLEL": 2})
        self.assertEqual(locked.exception.error_code, "config_locked")
        with self.assertRaises(HarnessError) as read_only:
            self.service.update({"SDLC_API_HOST": "0.0.0.0"})
        self.assertEqual(read_only.exception.error_code, "config_read_only")

    def test_reset_accepts_keys_section_or_both(self) -> None:
        self.service.update(
            {
                "SDLC_PHASE_CODEX_MODEL": "model-x",
                "SDLC_PHASE_CODEX_EFFORT": "high",
                "SDLC_HOC_QA_PARALLEL": 5,
            }
        )
        by_key = self.service.reset(keys=["SDLC_HOC_QA_PARALLEL"])
        self.assertEqual(by_key["mutation"]["changed_keys"], ["SDLC_HOC_QA_PARALLEL"])
        by_section = self.service.reset(section="phases")
        self.assertEqual(
            by_section["mutation"]["changed_keys"],
            ["SDLC_PHASE_CODEX_EFFORT", "SDLC_PHASE_CODEX_MODEL"],
        )
        self.assertEqual(RuntimeConfigStore(self.config_path).read(), {})

    def test_snapshot_does_not_publish_absolute_local_paths(self) -> None:
        private_target = (self.root / "private-target").resolve()
        (self.root / ".env").write_text(
            f"SDLC_TARGET_REPO_PATH={private_target}\n",
            encoding="utf-8",
        )
        snapshot = self.service.snapshot()
        self.assertEqual(field_by_name(snapshot, "SDLC_TARGET_REPO_PATH")["value"], "<local-path>")
        self.assertNotIn(str(private_target), json.dumps(snapshot))

    def test_retired_runtime_keys_are_read_only_until_the_operator_saves_or_resets(self) -> None:
        old = {"SDLC_LLM_MODE": {"invalid": "ignored"}, "SDLC_PHASE1_OPENCODE_MODEL": "old",
               "SDLC_PHASE1_OPENCODE_REVIEWER_MODEL": "review", "SDLC_UIUX_SKILL_MODE": "old"}
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        for action in ("save", "reset"):
            with self.subTest(action=action):
                self.config_path.write_text(json.dumps(old), encoding="utf-8")
                before = self.config_path.read_bytes()
                settings = load_settings(root=self.root, runtime_root=self.runtime_root)
                self.assertEqual(settings.phase_worker, "codex")
                self.assertEqual(RuntimeConfigStore(self.config_path).read(), {})
                self.assertEqual(self.config_path.read_bytes(), before)
                if action == "save":
                    self.service.update({"SDLC_PHASE_CODEX_MODEL": "new"})
                    expected = {"SDLC_PHASE_CODEX_MODEL": "new"}
                else:
                    self.service.reset(section="phases")
                    expected = {}
                self.assertEqual(json.loads(self.config_path.read_bytes()), expected)
        self.config_path.write_text(json.dumps({**old, "SDLC_UNKNOWN_WORKER_KEY": "x"}), encoding="utf-8")
        with self.assertRaises(HarnessError) as caught:
            load_settings(root=self.root, runtime_root=self.runtime_root)
        self.assertEqual(caught.exception.error_code, "config_corrupted")

    def test_corrupted_runtime_config_fails_closed(self) -> None:
        self.runtime_root.mkdir(parents=True)
        self.config_path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(HarnessError) as context:
            self.service.snapshot()
        self.assertEqual(context.exception.error_code, "config_corrupted")


if __name__ == "__main__":
    unittest.main()
