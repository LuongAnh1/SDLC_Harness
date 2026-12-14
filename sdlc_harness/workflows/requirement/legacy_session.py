"""Đọc và kiểm session của vòng Requirement đã lưu cho run H-API cũ.

Chỉ đường đọc trạng thái `get-status` của run cũ còn dùng bản tóm tắt công khai này."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from ...core.errors import HarnessError
from ...storage.runtime import RuntimeStore


SESSION_VERSION = "requirement_loop_session_v1"
SESSION_FILENAME = "requirement_loop_session_v1.json"
_SESSION_STATUSES = {"created", "running", "paused", "completed", "blocked"}
_CALL_ID = re.compile(r"^RST-[1-9][0-9]*$")


def canonical_json_hash(value: object) -> str:
    """Băm JSON theo thứ tự ổn định để bind input/output audit."""

    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise HarnessError("role_tool_result_invalid", "Tool result payload is not canonical JSON.") from exc
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def read_requirement_session(*, store: RuntimeStore, run_id: str) -> dict[str, Any]:
    path = store.artifact_path(run_id, SESSION_FILENAME)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessError(
            "requirement_session_invalid",
            "Requirement loop session is missing or unreadable.",
            run_id=run_id,
        ) from exc
    validate_requirement_session(payload, run_id=run_id)
    return payload


def requirement_session_summary(session: dict[str, Any]) -> dict[str, object]:
    validate_requirement_session(session, run_id=str(session.get("run_id") or ""))
    budgets = _dict(session["budgets"], code="requirement_session_invalid", run_id=str(session["run_id"]))
    cursor = _dict(session["cursor"], code="requirement_session_invalid", run_id=str(session["run_id"]))
    return {
        "schema_version": SESSION_VERSION,
        "status": session["status"],
        "next_action_index": cursor["next_action_index"],
        "action_budget": {
            "used": budgets["action_used"],
            "remaining": budgets["action_remaining"],
            "limit": budgets["action_limit"],
        },
        "candidate_budget": {
            "used": budgets["candidate_used"],
            "remaining": budgets["candidate_remaining"],
            "limit": budgets["candidate_limit"],
        },
        "resume_count": session["resume_count"],
    }


def validate_requirement_session(value: object, *, run_id: str) -> None:
    if not isinstance(value, dict):
        raise HarnessError("requirement_session_invalid", "Requirement session must be an object.", run_id=run_id)
    if (
        value.get("schema_version") != SESSION_VERSION
        or value.get("run_id") != run_id
        or value.get("role") != "requirement"
        or value.get("executor") != "requirement_refiner_v2"
        or value.get("status") not in _SESSION_STATUSES
        or not isinstance(value.get("authority"), dict)
        or value.get("authority_sha256") != canonical_json_hash(value.get("authority"))
    ):
        raise HarnessError("requirement_session_invalid", "Requirement session identity is invalid.", run_id=run_id)
    budgets = _dict(value.get("budgets"), code="requirement_session_invalid", run_id=run_id)
    cursor = _dict(value.get("cursor"), code="requirement_session_invalid", run_id=run_id)
    working = _dict(value.get("working"), code="requirement_session_invalid", run_id=run_id)
    integer_fields = (
        "action_limit", "action_used", "action_remaining", "action_retry_limit",
        "candidate_limit", "candidate_used", "candidate_remaining", "invalid_failures",
        "truncated_failures",
    )
    if any(not isinstance(budgets.get(key), int) or int(budgets[key]) < 0 for key in integer_fields):
        raise HarnessError("requirement_session_invalid", "Requirement session budgets are invalid.", run_id=run_id)
    if budgets["action_used"] + budgets["action_remaining"] != budgets["action_limit"]:
        raise HarnessError("requirement_session_invalid", "Requirement action budget does not balance.", run_id=run_id)
    if budgets["candidate_used"] + budgets["candidate_remaining"] != budgets["candidate_limit"]:
        raise HarnessError("requirement_session_invalid", "Requirement candidate budget does not balance.", run_id=run_id)
    if not isinstance(cursor.get("next_action_index"), int) or int(cursor["next_action_index"]) < 1:
        raise HarnessError("requirement_session_invalid", "Requirement session cursor is invalid.", run_id=run_id)
    pending = cursor.get("pending_call")
    if pending is not None and (
        not isinstance(pending, dict)
        or not _CALL_ID.fullmatch(str(pending.get("call_id") or ""))
        or pending.get("status") not in {"llm_requested", "action_persisted"}
    ):
        raise HarnessError("requirement_session_invalid", "Requirement pending call is invalid.", run_id=run_id)
    if not isinstance(working.get("attempts"), list) or not isinstance(
        working.get("delta_artifact_paths"), list
    ):
        raise HarnessError("requirement_session_invalid", "Requirement working state is invalid.", run_id=run_id)
    if not isinstance(value.get("resume_count"), int) or int(value["resume_count"]) < 0:
        raise HarnessError("requirement_session_invalid", "Requirement resume count is invalid.", run_id=run_id)


def _dict(value: object, *, code: str, run_id: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise HarnessError(code, "Requirement session object is invalid.", run_id=run_id)
    return value
