"""Phân loại khoảng trống của Requirement theo quy tắc cố định trước khi chọn bước tiếp.

Workflow Requirement dùng module này để kiểm, lưu và đọc báo cáo khoảng trống của run."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json

from ...core.errors import HarnessError
from ...storage.runtime import RuntimeStore
from ...core.coerce import dict_items as _dict_items


GAP_REPORT_VERSION = "requirement_gap_report_v1"
GAP_TYPES = frozenset(
    {"missing_evidence", "source_unavailable", "source_conflict", "business_decision"}
)
SOURCE_UNAVAILABLE_CODES = frozenset(
    {
        "source_snapshot_corrupted",
        "requirement_source_catalog_invalid",
        "requirement_source_input_drift",
        "source_snapshot_missing",
        "source_fingerprint_mismatch",
    }
)
_TYPE_ORDER = {
    "source_unavailable": 0,
    "missing_evidence": 1,
    "source_conflict": 2,
    "business_decision": 3,
}


def finish_gap_report(
    *, run_id: str, candidates: list[dict[str, object]], error: HarnessError | None = None,
    revision: int | None = None, source_manifest_input_hash: str | None = None,
) -> dict[str, object]:
    if error is not None and error.error_code in SOURCE_UNAVAILABLE_CODES:
        candidates.append(
            {
                "type": "source_unavailable",
                "status": "unresolved",
                "owner": (
                    "harness"
                    if error.error_code == "requirement_source_catalog_invalid"
                    else "environment"
                ),
                "route": "fail",
                "retryable": False,
                "question_ref": None,
                "affects": [],
                "evidence_refs": [],
                "source_ids": [],
                "error_code": error.error_code,
                "location": "source",
                "message": error.message,
            }
        )

    gaps = _normalize_gaps(candidates, final_model_present=revision is not None)
    unresolved_routes = {
        str(item.get("route") or "")
        for item in gaps
        if item.get("status") == "unresolved"
    }
    if error is not None or "fail" in unresolved_routes:
        status = "failed"
    elif "clarification" in unresolved_routes:
        status = "clarification_required"
    else:
        status = "clear"
    payload: dict[str, object] = {
        "schema_version": GAP_REPORT_VERSION,
        "run_id": run_id,
        "requirement_revision": revision,
        "source_manifest_input_hash": source_manifest_input_hash or None,
        "status": status,
        "gaps": gaps,
        "summary": gap_report_summary({"status": status, "gaps": gaps}),
    }
    payload["report_digest"] = _digest(payload)
    return payload


def validate_requirement_gap_report(report: object, *, run_id: str) -> None:
    if not isinstance(report, dict):
        raise HarnessError("requirement_gap_report_invalid", "Requirement gap report must be an object.")
    if report.get("schema_version") != GAP_REPORT_VERSION or report.get("run_id") != run_id:
        raise HarnessError(
            "requirement_gap_report_invalid",
            "Requirement gap report identity is invalid.",
            run_id=run_id,
        )
    gaps = report.get("gaps")
    if not isinstance(gaps, list) or any(not isinstance(item, dict) for item in gaps):
        raise HarnessError(
            "requirement_gap_report_invalid",
            "Requirement gap report gaps must be a list of objects.",
            run_id=run_id,
        )
    expected_ids = [f"GAP-{index}" for index in range(1, len(gaps) + 1)]
    if [item.get("id") for item in gaps] != expected_ids:
        raise HarnessError(
            "requirement_gap_report_invalid",
            "Requirement gap report IDs are not stable and contiguous.",
            run_id=run_id,
        )
    if any(item.get("type") not in GAP_TYPES for item in gaps):
        raise HarnessError(
            "requirement_gap_report_invalid",
            "Requirement gap report contains an unknown gap type.",
            run_id=run_id,
        )
    expected = deepcopy(report)
    digest = expected.pop("report_digest", None)
    if digest != _digest(expected):
        raise HarnessError(
            "requirement_gap_report_invalid",
            "Requirement gap report digest does not match its content.",
            run_id=run_id,
        )


def gap_report_summary(report: dict[str, object]) -> dict[str, object]:
    gaps = _dict_items(report.get("gaps"))
    by_type = {
        gap_type: sum(1 for item in gaps if item.get("type") == gap_type)
        for gap_type in sorted(GAP_TYPES)
    }
    return {
        "status": str(report.get("status") or "clear"),
        "total": len(gaps),
        "unresolved": sum(1 for item in gaps if item.get("status") == "unresolved"),
        "by_type": by_type,
    }


def _normalize_gaps(
    candidates: list[dict[str, object]],
    *,
    final_model_present: bool,
) -> list[dict[str, object]]:
    deduplicated: dict[str, dict[str, object]] = {}
    for raw in candidates:
        item = deepcopy(raw)
        if final_model_present and item.get("type") == "missing_evidence":
            item["status"] = "resolved"
        identity = _gap_identity(item)
        deduplicated[identity] = item
    ordered = sorted(
        deduplicated.values(),
        key=lambda item: (
            _TYPE_ORDER.get(str(item.get("type") or ""), 99),
            str(item.get("question_ref") or ""),
            str(item.get("error_code") or ""),
            str(item.get("location") or ""),
            str(item.get("message") or ""),
        ),
    )
    return [{"id": f"GAP-{index}", **item} for index, item in enumerate(ordered, start=1)]


def _gap_identity(item: dict[str, object]) -> str:
    if item.get("question_ref"):
        return f"question:{item.get('question_ref')}"
    return "|".join(
        str(item.get(key) or "")
        for key in ("type", "error_code", "location", "message")
    )


def _digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


GAP_REPORT_FILENAME = "requirement_gap_report_v1.json"


def write_requirement_gap_report(
    *,
    store: RuntimeStore,
    run_id: str,
    report: dict[str, object],
) -> str:
    validate_requirement_gap_report(report, run_id=run_id)
    path = store.write_json_artifact(run_id, GAP_REPORT_FILENAME, report)
    return store.relative(path)


def read_requirement_gap_report(
    *,
    store: RuntimeStore,
    run_id: str,
    artifact_ref: str,
) -> dict[str, object]:
    path = (store.repo_root / artifact_ref).resolve()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessError(
            "requirement_gap_report_invalid",
            f"Cannot read Requirement gap report: {artifact_ref}",
            run_id=run_id,
        ) from exc
    validate_requirement_gap_report(payload, run_id=run_id)
    return payload
