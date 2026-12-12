"""Phân loại deterministic các khoảng trống của Requirement trước khi routing."""

from __future__ import annotations

from copy import deepcopy

from ...core.errors import HarnessError
from .model_v2 import QuestionStatus, RequirementModelV2
from ...core.coerce import dict_items as _dict_items


from ...storage.requirement_gaps import (
    GAP_REPORT_VERSION, GAP_TYPES, SOURCE_UNAVAILABLE_CODES, finish_gap_report, gap_report_summary,
    validate_requirement_gap_report,
)


__all__ = [
    "GAP_REPORT_VERSION", "GAP_TYPES", "SOURCE_UNAVAILABLE_CODES", "MISSING_EVIDENCE_CODES",
    "build_requirement_gap_report", "gap_report_summary", "validate_requirement_gap_report",
]


MISSING_EVIDENCE_CODES = frozenset(
    {
        "requirement_evidence_observation_invalid",
        "evidence_not_in_source",
        "explicit_without_evidence",
        "explicit_with_invalid_evidence",
        "question_without_evidence",
        "source_conflict_evidence_insufficient",
    }
)


def build_requirement_gap_report(
    *,
    run_id: str,
    attempts: list[dict[str, object]] | None = None,
    model: RequirementModelV2 | None = None,
    error: HarnessError | None = None,
    source_manifest_input_hash: str | None = None,
    previous_report: dict[str, object] | None = None,
) -> dict[str, object]:
    """Tạo report canonical; mọi ID, owner và route đều do Python sở hữu."""

    candidates: list[dict[str, object]] = []
    if isinstance(previous_report, dict):
        for item in _dict_items(previous_report.get("gaps")):
            if item.get("type") == "missing_evidence":
                candidates.append(_without_id(item))

    for attempt in attempts or []:
        validation = attempt.get("validation_report")
        issues = validation.get("issues") if isinstance(validation, dict) else []
        for issue in _dict_items(issues):
            code = str(issue.get("code") or "")
            if code not in MISSING_EVIDENCE_CODES:
                continue
            candidates.append(
                {
                    "type": "missing_evidence",
                    "status": "resolved" if model is not None else "unresolved",
                    "owner": "requirement_agent",
                    "route": "continue_source_loop",
                    "retryable": True,
                    "question_ref": None,
                    "affects": [],
                    "evidence_refs": [],
                    "source_ids": [],
                    "error_code": code,
                    "location": str(issue.get("path") or ""),
                    "message": str(issue.get("message") or "Requirement evidence is missing."),
                }
            )

    if model is not None:
        data = model.to_dict()
        evidence_sources = {
            str(item.get("id") or ""): str(item.get("source_id") or "")
            for item in _dict_items(data.get("evidence"))
        }
        for question in _dict_items(data.get("open_questions")):
            question_id = str(question.get("id") or "")
            question_status = str(question.get("status") or "")
            gap_type = (
                "source_conflict"
                if str(question.get("category") or "") == "source_conflict"
                else "business_decision"
            )
            evidence_refs = _string_items(question.get("evidence_refs"))
            unresolved = question_status == QuestionStatus.OPEN.value
            blocking = question.get("effective_blocking") is True
            candidates.append(
                {
                    "type": gap_type,
                    "status": "unresolved" if unresolved else "resolved",
                    "owner": "human",
                    "route": "clarification" if unresolved and blocking else "record_only",
                    "retryable": False,
                    "question_ref": question_id,
                    "affects": _string_items(question.get("affects")),
                    "evidence_refs": evidence_refs,
                    "source_ids": sorted(
                        {
                            evidence_sources[ref]
                            for ref in evidence_refs
                            if evidence_sources.get(ref)
                        }
                    ),
                    "error_code": None,
                    "location": f"open_questions.{question_id}",
                    "message": str(question.get("question") or ""),
                }
            )

    return finish_gap_report(
        run_id=run_id, candidates=candidates, error=error,
        revision=model.revision if model is not None else None, source_manifest_input_hash=source_manifest_input_hash,
    )


def _without_id(item: dict[str, object]) -> dict[str, object]:
    return {key: deepcopy(value) for key, value in item.items() if key != "id"}


def _string_items(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str) and item] if isinstance(value, list) else []
