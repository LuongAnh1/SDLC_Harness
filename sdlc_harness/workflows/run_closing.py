"""Đóng một run mà giữ nguyên dữ liệu, và mở lại đúng chỗ đã dừng.

`cancel_run` cất trạng thái đang có vào `state["closed"]` rồi đặt `cancelled`, nên use case đó tạo được run mới.
`reopen_run` trả lại trạng thái đã cất, với điều kiện cùng nguồn không có run nào khác đang mở.
Nơi gọi giữ khóa của run. Cả hai lấy thêm khóa của nguồn, vì Phase 1 của run vừa tạo chỉ giữ khóa này."""

from __future__ import annotations

from ..core.errors import HarnessError
from ..storage.locks import RuntimeActionLock
from ..storage.runtime import TERMINAL_STATUSES, RuntimeStore, utc_now_iso

_SAVED = ("status", "allowed_next_actions", "summary_for_user")


def cancel_run(store: RuntimeStore, state: dict[str, object]) -> dict[str, object]:
    run_id = str(state["run_id"])
    lane = RuntimeActionLock(store.runtime_root / "locks" / f"acceptance-{run_id}.lock", run_id=run_id,
                             error_code="acceptance_lane_locked")
    with store.source_lock(str(state["source_ref"])), lane:
        if state.get("status") in TERMINAL_STATUSES:
            raise HarnessError("run_already_ended", f"Run has already ended: {run_id}", run_id=run_id)
        now = utc_now_iso()
        # The checkpoint stays in place: clearing it would be recorded as an approval.
        state.update({
            "closed": {**{key: state.get(key) for key in _SAVED}, "closed_at": now},
            "status": "cancelled", "allowed_next_actions": ["reopen_run", "get_status"], "updated_at": now,
            "summary_for_user": "Lần chạy đã đóng, dữ liệu giữ nguyên. Anh có thể mở lại.",
        })
        store.write_state(state)
    return _response(state)


def reopen_run(store: RuntimeStore, state: dict[str, object]) -> dict[str, object]:
    run_id, source_ref = str(state["run_id"]), str(state["source_ref"])
    with store.source_lock(source_ref):
        closed = state.get("closed")
        if state.get("status") != "cancelled" or not isinstance(closed, dict):
            raise HarnessError("run_not_closed", f"Run is not closed: {run_id}", run_id=run_id)
        if (state.get("workspace") or {}).get("lifecycle") in {"cleanup_pending", "cleaned"}:
            raise HarnessError("run_workspace_cleaned", f"The worktree of this run was removed: {run_id}", run_id=run_id)
        other = store.find_active_run(source_ref)
        if other is not None:
            raise HarnessError("source_run_open", f"Another run of {source_ref} is still open: {other['run_id']}",
                               run_id=run_id)
        state.update({**{key: closed.get(key) for key in _SAVED}, "updated_at": utc_now_iso()})
        del state["closed"]
        store.write_state(state)
        store.register_active_run(source_ref, run_id)
    return _response(state)


def _response(state: dict[str, object]) -> dict[str, object]:
    return {"ok": True, **{key: state.get(key) for key in ("run_id", "source_ref", "current_phase", *_SAVED)}}
