"""Đọc và ghi các giá trị cấu hình riêng của runtime cho trang quản trị.

Khi đọc, kho bỏ qua các khóa đã khai tử trong `_RETIRED_KEYS` và báo lỗi với khóa lạ
hoặc trường chỉ đọc. Lần cập nhật hoặc đặt lại kế tiếp loại các khóa đã khai tử khỏi file.

    `RuntimeConfigStore.read` → `_read` → `normalize_config_value`
    `update` hoặc `reset` → `_read` → `_write` thay file bằng bản tạm"""

from __future__ import annotations

import json
from pathlib import Path
from threading import RLock
import time
from uuid import uuid4

from .config_schema import config_field_index, normalize_config_value
from .errors import HarnessError


# Read compatibility for settings saved by retired workers and the former UI/UX skill.
_RETIRED_KEYS = frozenset({
    "SDLC_BROWSER_JOURNEY_PATCH_LIMIT",
    "SDLC_BROWSER_MAX_IMAGES_PER_CALL",
    "SDLC_BROWSER_POLISH_REPAIR_LIMIT",
    "SDLC_BROWSER_QA_REPAIR_LIMIT",
    "SDLC_BROWSER_READINESS_REPAIR_LIMIT",
    "SDLC_DESIGNER_FINALIZATION_ACTION_BUDGET",
    "SDLC_DESIGNER_GLOBAL_ACTION_HARD_CAP",
    "SDLC_DESIGNER_PARTITION_ACTION_BUDGET",
    "SDLC_DESIGNER_SCENARIO_REPAIR_ACTION_BUDGET",
    "SDLC_DESIGN_LLM_CALL_BUDGET",
    "SDLC_DESIGN_REPAIR_LIMIT",
    "SDLC_DEVELOPER_MAX_ACTIONS_PER_ITEM",
    "SDLC_DEVELOPER_MAX_ACTION_RETRIES",
    "SDLC_DEVELOPER_PACKAGE_TOOL_TIMEOUT_SECONDS",
    "SDLC_DEVELOPER_VERIFICATION_REPAIR_ACTION_RESERVE",
    "SDLC_DEVELOPER_WORKING_MEMORY_EVIDENCE_CHARS",
    "SDLC_IMPLEMENTATION_PLAN_REPAIR_LIMIT",
    "SDLC_IMPLEMENTATION_REPAIR_LIMIT",
    "SDLC_IMPLEMENTATION_VALIDATION_CALL_BUDGET",
    "SDLC_IMPLEMENTATION_VALIDATION_STEP_REVIEW_ENABLED",
    "SDLC_IMPLEMENTATION_VALIDATION_STEP_REVIEW_INPUT_ENABLED",
    "SDLC_IMPLEMENTATION_VALIDATION_STEP_REVIEW_OUTPUT_ENABLED",
    "SDLC_LLM_API_KEY",
    "SDLC_LLM_BASE_URL",
    "SDLC_LLM_CONTEXT_WINDOW_TOKENS",
    "SDLC_LLM_MODE",
    "SDLC_LLM_MODEL",
    "SDLC_LLM_STRUCTURED_MAX_TOKENS",
    "SDLC_LLM_THINKING_MODE",
    "SDLC_LLM_TIMEOUT_SECONDS",
    "SDLC_PHASE1_CLARIFICATION_MAX_TOKENS",
    "SDLC_PHASE1_CLARIFICATION_MODEL",
    "SDLC_PHASE1_CLARIFICATION_REPAIR_MAX_TOKENS",
    "SDLC_PHASE1_CLARIFICATION_REPAIR_MODEL",
    "SDLC_PHASE1_CLARIFICATION_REPAIR_THINKING_EFFORT",
    "SDLC_PHASE1_CLARIFICATION_REPAIR_TIMEOUT_SECONDS",
    "SDLC_PHASE1_CLARIFICATION_THINKING_EFFORT",
    "SDLC_PHASE1_CLARIFICATION_TIMEOUT_SECONDS",
    "SDLC_PHASE1_COVERAGE_MAX_TOKENS",
    "SDLC_PHASE1_COVERAGE_MODEL",
    "SDLC_PHASE1_COVERAGE_THINKING_EFFORT",
    "SDLC_PHASE1_INTERPRETATION_REPAIR_MAX_TOKENS",
    "SDLC_PHASE1_INTERPRETATION_REPAIR_MODEL",
    "SDLC_PHASE1_INTERPRETATION_REPAIR_THINKING_EFFORT",
    "SDLC_PHASE1_INTERPRETATION_REPAIR_TIMEOUT_SECONDS",
    "SDLC_PHASE1_OPENCODE_MODEL",
    "SDLC_PHASE1_OPENCODE_REVIEWER_MODEL",
    "SDLC_PHASE1_REFINER_FINAL_REPAIR_MAX_TOKENS",
    "SDLC_PHASE1_REFINER_FINAL_REPAIR_MODEL",
    "SDLC_PHASE1_REFINER_FINAL_REPAIR_THINKING_EFFORT",
    "SDLC_PHASE1_REFINER_FINAL_REPAIR_TIMEOUT_SECONDS",
    "SDLC_PHASE1_REFINER_LIST_MAX_TOKENS",
    "SDLC_PHASE1_REFINER_LIST_MODEL",
    "SDLC_PHASE1_REFINER_LIST_THINKING_EFFORT",
    "SDLC_PHASE1_REFINER_LIST_TIMEOUT_SECONDS",
    "SDLC_PHASE1_REFINER_NAVIGATION_MAX_TOKENS",
    "SDLC_PHASE1_REFINER_NAVIGATION_MODEL",
    "SDLC_PHASE1_REFINER_NAVIGATION_THINKING_EFFORT",
    "SDLC_PHASE1_REFINER_NAVIGATION_TIMEOUT_SECONDS",
    "SDLC_PHASE1_REFINER_REPAIR_MAX_TOKENS",
    "SDLC_PHASE1_REFINER_REPAIR_MODEL",
    "SDLC_PHASE1_REFINER_REPAIR_THINKING_EFFORT",
    "SDLC_PHASE1_REFINER_REPAIR_TIMEOUT_SECONDS",
    "SDLC_PHASE1_REFINER_SYNTHESIS_MAX_TOKENS",
    "SDLC_PHASE1_REFINER_SYNTHESIS_MODEL",
    "SDLC_PHASE1_REFINER_SYNTHESIS_THINKING_EFFORT",
    "SDLC_PHASE2_DESIGNER_DELTA_MAX_TOKENS",
    "SDLC_PHASE2_DESIGNER_DELTA_MODEL",
    "SDLC_PHASE2_DESIGNER_DELTA_THINKING_EFFORT",
    "SDLC_PHASE2_DESIGNER_DELTA_TIMEOUT_SECONDS",
    "SDLC_PHASE2_DESIGNER_INVESTIGATION_MAX_TOKENS",
    "SDLC_PHASE2_DESIGNER_INVESTIGATION_MODEL",
    "SDLC_PHASE2_DESIGNER_INVESTIGATION_THINKING_EFFORT",
    "SDLC_PHASE2_DESIGNER_INVESTIGATION_TIMEOUT_SECONDS",
    "SDLC_PHASE2_DESIGNER_REPAIR_MAX_TOKENS",
    "SDLC_PHASE2_DESIGNER_REPAIR_MODEL",
    "SDLC_PHASE2_DESIGNER_REPAIR_THINKING_EFFORT",
    "SDLC_PHASE2_DESIGNER_REPAIR_TIMEOUT_SECONDS",
    "SDLC_PHASE2_DESIGN_VALIDATOR_MAX_TOKENS",
    "SDLC_PHASE2_DESIGN_VALIDATOR_MODEL",
    "SDLC_PHASE2_DESIGN_VALIDATOR_THINKING_EFFORT",
    "SDLC_PHASE2_DESIGN_VALIDATOR_TIMEOUT_SECONDS",
    "SDLC_PHASE3_DEVELOPER_PLAN_MAX_TOKENS",
    "SDLC_PHASE3_DEVELOPER_PLAN_MODEL",
    "SDLC_PHASE3_DEVELOPER_PLAN_THINKING_EFFORT",
    "SDLC_PHASE3_DEVELOPER_PLAN_TIMEOUT_SECONDS",
    "SDLC_PHASE3_DEVELOPER_REPAIR_MAX_TOKENS",
    "SDLC_PHASE3_DEVELOPER_REPAIR_MODEL",
    "SDLC_PHASE3_DEVELOPER_REPAIR_THINKING_EFFORT",
    "SDLC_PHASE3_DEVELOPER_REPAIR_TIMEOUT_SECONDS",
    "SDLC_PHASE3_PLAN_VALIDATOR_MAX_TOKENS",
    "SDLC_PHASE3_PLAN_VALIDATOR_MODEL",
    "SDLC_PHASE3_PLAN_VALIDATOR_THINKING_EFFORT",
    "SDLC_PHASE3_PLAN_VALIDATOR_TIMEOUT_SECONDS",
    "SDLC_PHASE4_BROWSER_QA_VALIDATOR_MAX_TOKENS",
    "SDLC_PHASE4_BROWSER_QA_VALIDATOR_MODEL",
    "SDLC_PHASE4_BROWSER_QA_VALIDATOR_THINKING_EFFORT",
    "SDLC_PHASE4_BROWSER_QA_VALIDATOR_TIMEOUT_SECONDS",
    "SDLC_PHASE4_CLOSURE_PLANNER_MAX_TOKENS",
    "SDLC_PHASE4_CLOSURE_PLANNER_MODEL",
    "SDLC_PHASE4_CLOSURE_PLANNER_THINKING_EFFORT",
    "SDLC_PHASE4_CLOSURE_PLANNER_TIMEOUT_SECONDS",
    "SDLC_PHASE4_CLOSURE_VALIDATOR_MAX_TOKENS",
    "SDLC_PHASE4_CLOSURE_VALIDATOR_MODEL",
    "SDLC_PHASE4_CLOSURE_VALIDATOR_THINKING_EFFORT",
    "SDLC_PHASE4_CLOSURE_VALIDATOR_TIMEOUT_SECONDS",
    "SDLC_PHASE4_CODE_VALIDATOR_MAX_TOKENS",
    "SDLC_PHASE4_CODE_VALIDATOR_MODEL",
    "SDLC_PHASE4_CODE_VALIDATOR_THINKING_EFFORT",
    "SDLC_PHASE4_CODE_VALIDATOR_TIMEOUT_SECONDS",
    "SDLC_PHASE4_DEVELOPER_ACTION_MAX_TOKENS",
    "SDLC_PHASE4_DEVELOPER_ACTION_MODEL",
    "SDLC_PHASE4_DEVELOPER_ACTION_THINKING_EFFORT",
    "SDLC_PHASE4_DEVELOPER_ACTION_TIMEOUT_SECONDS",
    "SDLC_PHASE4_DEVELOPER_REPAIR_MAX_TOKENS",
    "SDLC_PHASE4_DEVELOPER_REPAIR_MODEL",
    "SDLC_PHASE4_DEVELOPER_REPAIR_THINKING_EFFORT",
    "SDLC_PHASE4_DEVELOPER_REPAIR_TIMEOUT_SECONDS",
    "SDLC_PHASE4_JOURNEY_PLANNER_MAX_TOKENS",
    "SDLC_PHASE4_JOURNEY_PLANNER_MODEL",
    "SDLC_PHASE4_JOURNEY_PLANNER_THINKING_EFFORT",
    "SDLC_PHASE4_JOURNEY_PLANNER_TIMEOUT_SECONDS",
    "SDLC_PHASE4_POLISH_PLANNER_MAX_TOKENS",
    "SDLC_PHASE4_POLISH_PLANNER_MODEL",
    "SDLC_PHASE4_POLISH_PLANNER_THINKING_EFFORT",
    "SDLC_PHASE4_POLISH_PLANNER_TIMEOUT_SECONDS",
    "SDLC_PHASE4_POLISH_VALIDATOR_MAX_TOKENS",
    "SDLC_PHASE4_POLISH_VALIDATOR_MODEL",
    "SDLC_PHASE4_POLISH_VALIDATOR_THINKING_EFFORT",
    "SDLC_PHASE4_POLISH_VALIDATOR_TIMEOUT_SECONDS",
    "SDLC_REQUIREMENT_MAX_ACTION_RETRIES",
    "SDLC_REQUIREMENT_MAX_TOOL_ACTIONS",
    "SDLC_UIUX_SKILL_MODE",
    "SDLC_UIUX_SKILL_ROOT",
    "SDLC_UIUX_SKILL_TIMEOUT_SECONDS",
})


class RuntimeConfigStore:
    """Read and atomically replace one allowlisted local config JSON file."""

    def __init__(self, path: Path):
        self.path = path.resolve()
        self._lock = RLock()

    def read(self) -> dict[str, object]:
        with self._lock:
            values, _ = self._read()
            return values

    def _read(self) -> tuple[dict[str, object], bool]:
        """Return active overrides and whether an operator write needs to drop retired entries."""
        if not self.path.exists():
            return {}, False
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HarnessError("config_corrupted", "Runtime config is not valid UTF-8 JSON.") from exc
        if not isinstance(payload, dict):
            raise HarnessError("config_corrupted", "Runtime config must be a JSON object.")
        fields = config_field_index()
        result: dict[str, object] = {}
        for raw_name, value in payload.items():
            name = str(raw_name)
            if name in _RETIRED_KEYS:
                continue
            field = fields.get(name)
            if field is None:
                raise HarnessError("config_corrupted", f"Runtime config contains unsupported key: {name}")
            if not field.get("editable") or field.get("bootstrap"):
                raise HarnessError("config_corrupted", f"Runtime config contains read-only key: {name}")
            try:
                result[name] = normalize_config_value(field, value)
            except HarnessError as exc:
                raise HarnessError("config_corrupted", f"Runtime config value is invalid for {name}.") from exc
        return result, bool(payload.keys() & _RETIRED_KEYS)

    def update(self, updates: dict[str, object]) -> dict[str, object]:
        with self._lock:
            values, has_retired_keys = self._read()
            values.update(updates)
            if updates or has_retired_keys:
                self._write(values)
            return dict(values)

    def reset(self, keys: set[str]) -> dict[str, object]:
        with self._lock:
            values, has_retired_keys = self._read()
            for key in keys:
                values.pop(key, None)
            if keys or has_retired_keys:
                self._write(values)
            return dict(values)

    def _write(self, values: dict[str, object]) -> None:
        temp_path = self.path.with_name(f".{self.path.name}.{uuid4().hex}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp_path.write_text(
                json.dumps(values, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            for attempt in range(20):
                try:
                    temp_path.replace(self.path)
                    break
                except PermissionError:
                    if attempt == 19:
                        raise
                    time.sleep(0.01)
        except OSError as exc:
            raise HarnessError("config_write_failed", "Runtime config could not be written.") from exc
        finally:
            if temp_path.exists():
                try:
                    temp_path.unlink()
                except OSError:
                    pass
