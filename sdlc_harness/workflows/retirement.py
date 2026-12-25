"""Áp dụng luật lệnh cho run H-API và run dùng profile Java đã ngừng hỗ trợ.

Lớp ứng dụng dùng các luật này để chặn lệnh và hiển thị trạng thái, tóm tắt
cùng các action còn dùng được khi đọc run cũ."""

from __future__ import annotations

from collections.abc import Mapping

from ..core.errors import HarnessError
from ..profiles.snapshot import PROFILE_SNAPSHOT_STATE_KEY, read_profile_snapshot
from ..core.run_state import LANE_PINS


# The one contract set every run is executed with (owner decision 2026-11-18). A run pinned to anything else is
# read-only: the code paths of older contracts were removed. Kept local to avoid importing agent packages from
# config/profile bootstrap.
CURRENT_CONTRACT_PINS = {
    "designer_contract_version": "vertical_design_graph_v2",
    "designer_ui_contract_version": "ui_experience_contract_v2",
    "designer_uiux_mode": "enforce",
    "designer_uiux_contract_version": "uiux_pro_max_search_v1",
    "designer_ui_layout_contract": "layered_layout_v1",
    "vertical_trace_mode": "enforce",
    "implementation_plan_contract_version": "implementation_plan_structured_v5",
}

LEGACY_RETIRED_ALLOWED_COMMANDS = frozenset(
    {
        "get-status",
        "sync-run",
        "cleanup-run-workspace",
    }
)
LEGACY_RETIRED_VISIBLE_ACTIONS = frozenset({"get_status", "sync_run"})


# Older projections can contain actions whose handlers have been removed.
_RETIRED_ACTIONS = frozenset({
    "answer_clarification",
    "challenge_assumption",
    "clarify_more",
    "restart_design",
    "revalidate_design",
    "revalidate_implementation",
    "revalidate_implementation_plan",
    "revalidate_requirement",
    "rewind_run",
    "run_until_checkpoint",
    "set_step_review",
})


def require_project_profile_for_start(*, project_profile_id: str | None) -> None:
    """Không cho tạo run mới nếu chưa chọn execution profile hiện hành."""

    if project_profile_id:
        return
    raise HarnessError(
        "project_profile_required",
        "SDLC_PROJECT_PROFILE must be selected before starting a new run.",
    )


def require_active_run_contracts(
    state: dict[str, object],
    *,
    command_name: str,
    run_id: str,
) -> None:
    """Chặn command sinh artifact trên run legacy tại application boundary."""

    snapshot = read_profile_snapshot(state, run_id=run_id)
    if snapshot is None:
        if command_name in LEGACY_RETIRED_ALLOWED_COMMANDS:
            return
        raise HarnessError(
            "legacy_execution_profile_retired",
            (
                f"Run {run_id} uses the retired legacy_java_v1 execution profile; "
                "only read, existing-artifact sync, and workspace cleanup remain available."
            ),
            run_id=run_id,
        )
    retired_pins = retired_contract_pins(state)
    if retired_pins:
        if command_name in LEGACY_RETIRED_ALLOWED_COMMANDS:
            return
        raise HarnessError(
            "legacy_contract_retired",
            (
                f"Run {run_id} is pinned to retired contracts ({', '.join(retired_pins)}); "
                "only read, existing-artifact sync, and workspace cleanup remain available."
            ),
            run_id=run_id,
        )
    if not _has_retired_developer_executor(state) or command_name in LEGACY_RETIRED_ALLOWED_COMMANDS:
        return
    raise HarnessError(
        "legacy_developer_executor_retired",
        (
            f"Run {run_id} has a Developer session bound to the retired legacy executor; "
            "only read, existing-artifact sync, and workspace cleanup remain available."
        ),
        run_id=run_id,
    )


def _h_api_retirement_message(run_id: str) -> str:
    return (
        f"Run {run_id} belongs to the retired H-API path; "
        "only read, existing-artifact sync, and workspace cleanup remain available."
    )


def _retired_code_review(state: Mapping[str, object]) -> bool:
    checkpoint = state.get("pending_checkpoint")
    return not state.get("requirement_opencode_flow") and (
        str(state.get("status") or "").startswith("code_review")
        or str(state.get("current_phase") or "").startswith("code_review")
        or (isinstance(checkpoint, Mapping) and checkpoint.get("type") == "code_review")
    )


def require_run_command_allowed(state: dict[str, object], *, command_name: str, run_id: str) -> None:
    require_active_run_contracts(state, command_name=command_name, run_id=run_id)
    if command_name == "sync-run" and _retired_code_review(state):
        raise HarnessError("h_api_run_retired", "Code Review sync belongs to the retired H-API path.", run_id=run_id)

    if not state.get("requirement_opencode_flow") and command_name not in LEGACY_RETIRED_ALLOWED_COMMANDS:
        raise HarnessError(
            "h_api_run_retired",
            _h_api_retirement_message(run_id),
            run_id=run_id,
        )
    if state.get("status") == "cancelled" and command_name not in LEGACY_RETIRED_ALLOWED_COMMANDS | {"reopen-run"}:
        raise HarnessError("run_closed", f"Run is closed, reopen it first: {run_id}", run_id=run_id)
    execution = state.get("hoc_execution")
    config = execution.get("config") if isinstance(execution, Mapping) else None
    if isinstance(config, Mapping) and config.get("worker") == "opencode" and command_name in {
        "approve-checkpoint", "continue-run", "resume-execution", "restart-execution",
        "rerun-qa", "rerun-qa-review", "rerun-ux", "adjust-budget",
    }:
        raise HarnessError("hoc_worker_unavailable", "The pinned H-OC execution worker opencode is unavailable.", run_id=run_id)


def public_allowed_actions(
    state: Mapping[str, object],
    actions: object,
    *,
    persisted: bool = True,
) -> list[str]:
    """Ẩn action đã retire khỏi projection nhưng không sửa persisted state."""

    items = actions if isinstance(actions, (list, tuple)) else []
    normalized = [str(action) for action in items if action]
    if (
        not _is_legacy_projection(state)
        and not retired_contract_pins(state)
        and not _has_retired_developer_executor(state)
        and (not persisted or state.get("requirement_opencode_flow"))
    ):
        normalized = [action for action in normalized if action not in _RETIRED_ACTIONS]
        checkpoint = state.get("pending_checkpoint")
        if (state.get("status") == "waiting_design_approval" and isinstance(checkpoint, Mapping)
                and checkpoint.get("type") == "design_approval" and "approve_checkpoint" not in normalized):
            normalized.insert(0, "approve_checkpoint")
        return normalized
    if persisted and _retired_code_review(state):
        return [action for action in normalized if action == "get_status"]
    return [action for action in normalized if action in LEGACY_RETIRED_VISIBLE_ACTIONS]


def public_run_summary(
    state: Mapping[str, object],
    summary: object | None = None,
    *,
    persisted: bool = True,
) -> object:
    """Không để status legacy tiếp tục mời gọi action đã bị retire."""

    if (
        not _is_legacy_projection(state)
        and not retired_contract_pins(state)
        and not _has_retired_developer_executor(state)
    ):
        if persisted and not state.get("requirement_opencode_flow"):
            return _h_api_retirement_message(str(state.get("run_id") or ""))
        return state.get("summary_for_user") if summary is None else summary
    run_id = str(state.get("run_id") or "run này")
    if not _is_legacy_projection(state) and retired_contract_pins(state):
        return (
            f"Run {run_id} ghim contract đã retire ({', '.join(retired_contract_pins(state))}); chỉ còn "
            "read/audit, sync artifact đã tồn tại và workspace cleanup."
        )
    if _has_retired_developer_executor(state):
        return (
            f"Run {run_id} có Developer session dùng legacy executor đã retire; chỉ còn "
            "read/audit, sync artifact đã tồn tại và workspace cleanup."
        )
    return (
        f"Run {run_id} dùng legacy_java_v1 đã retire; chỉ còn read/audit, "
        "sync artifact đã tồn tại và workspace cleanup."
    )


def _is_legacy_projection(state: Mapping[str, object]) -> bool:
    """Nhận diện legacy từ persisted state hoặc public operation payload."""

    metadata = state.get("execution_profile")
    if isinstance(metadata, Mapping):
        classification = metadata.get("classification")
        if classification == "legacy_java_v1":
            return True
        if classification in {"profiled", "invalid"}:
            return False
    return state.get(PROFILE_SNAPSHOT_STATE_KEY) is None


def _has_retired_developer_executor(state: Mapping[str, object]) -> bool:
    execution = state.get("developer_execution")
    return isinstance(execution, Mapping) and execution.get("executor") == "legacy"


def retired_contract_pins(state: Mapping[str, object]) -> list[str]:
    """The run's contract pins that differ from the current set (a missing pin is a pre-pin legacy run)."""

    retired = [key for key, current in CURRENT_CONTRACT_PINS.items() if state.get(key) != current]
    for lane in LANE_PINS:
        pin = state.get(lane)
        if isinstance(pin, Mapping) and pin.get("mode") not in (None, "enforce"):
            retired.append(f"{lane}.mode")
    # profile_snapshot_v1 pins the typecheck/unit-only verification suite (retired 2026-11-18).
    snapshot = state.get("profile_snapshot")
    if isinstance(snapshot, Mapping) and snapshot.get("version") != "profile_snapshot_v2":
        retired.append("profile_snapshot.version")
    return retired
