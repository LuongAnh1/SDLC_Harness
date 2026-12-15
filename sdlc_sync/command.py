"""Đồng bộ checkpoint đã lưu và trả trạng thái mới của run cho CLI hoặc HTTP.

Dịch vụ ứng dụng lấy khóa của run trước khi gọi lệnh đã đăng ký trong `COMMANDS`.
Khi tắt đồng bộ, lệnh trả `sync_disabled` trước khi tạo báo cáo hay ghi trạng thái.
"""

from sdlc_harness.core.config import Settings
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.storage.runtime import RuntimeStore, utc_now_iso
from sdlc_harness.workflows.run_intake import RunIntake

from .runner import sync_design_checkpoint, sync_implementation_plan_checkpoint, sync_requirement_checkpoint


def _requirement_sync_context(state: dict[str, object]) -> dict[str, object]:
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


def sync_run(settings: Settings, *, run_id: str, state: dict[str, object]) -> dict[str, object]:
    """Sync lại checkpoint hiện tại của run lên tool theo config hiện tại."""

    if not settings.sync_enabled:
        raise HarnessError("sync_disabled", "Checkpoint synchronization is disabled.", run_id=run_id)
    store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)
    artifact_paths = state.get("latest_artifacts")
    if not isinstance(artifact_paths, dict):
        raise HarnessError("sync_not_ready", f"Run is not ready for sync: {run_id}", run_id=run_id)
    source_ref = str(state.get("source_ref", ""))
    normalized_artifacts = {str(key): str(value) for key, value in artifact_paths.items()}
    checkpoint = state.get("pending_checkpoint")
    checkpoint_type = checkpoint.get("type") if isinstance(checkpoint, dict) else ""
    if checkpoint_type == "implementation_plan_review" and "implementation_plan" in normalized_artifacts:
        last_sync = sync_implementation_plan_checkpoint(
            store=store,
            settings=settings,
            run_id=run_id,
            source_ref=source_ref,
            artifact_paths=normalized_artifacts,
        )
        waiting_text = "Run vẫn đang chờ anh review implementation plan trước khi sang Phase 4."
    elif checkpoint_type == "design_approval" and "design_artifact" in normalized_artifacts:
        last_sync = sync_design_checkpoint(
            store=store,
            settings=settings,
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
            store=store,
            settings=settings,
            run_id=run_id,
            source_ref=source_ref,
            artifact_paths=normalized_artifacts,
            checkpoint_context=_requirement_sync_context(state),
        )
        if checkpoint_type == "requirement_clarification":
            waiting_text = "Run vẫn đang chờ anh trả lời câu hỏi làm rõ requirement hiện tại."
        elif checkpoint_type == "requirement_clarification_continue":
            waiting_text = "Phiên làm rõ đã đạt giới hạn; dùng continue_run để mở tối đa 5 câu tiếp theo."
        else:
            waiting_text = "Run vẫn đang chờ anh duyệt requirement trước khi chuyển sang design."
    else:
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
    store.write_state(state)
    return RunIntake(settings).get_status(run_id=run_id)


COMMANDS = {"sync-run": sync_run}
