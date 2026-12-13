"""Metadata action HTTP dùng chung cho xác thực request và Ops Dashboard."""

from __future__ import annotations

from typing import Any

from ..core.config import Settings
from ..workflows.graph import dashboard_workflow


ACTION_SPECS: dict[str, dict[str, Any]] = {
    "acceptance_lane": {
        "command": "acceptance-lane",
        "required": set(),
        "optional": {"resume", "reason", "restart_step", "restart_baseline"},
        "confirmation": "standard",
    },
    "answer_markdown_questions": {
        "command": "answer-markdown-questions",
        "required": {"answers"},
        "string_maps": {"answers"},
        "optional": set(),
        "actor_argument": "answered_by",
        "confirmation": "standard",
    },
    "approve_checkpoint": {
        "command": "approve-checkpoint",
        "required": set(),
        "optional": {"checkpoint_id"},
        "confirmation": "confirm",
    },
    "continue_run": {
        "command": "continue-run",
        "required": set(),
        "optional": {"step_review_call_id", "step_review_decision", "step_review_note"},
        "confirmation": "standard",
    },
    "sync_run": {
        "command": "sync-run",
        "required": set(),
        "optional": set(),
        "confirmation": "standard",
    },
    "restart_plan": {
        "command": "restart-plan",
        "required": {"reason"},
        "optional": set(),
        "confirmation": "confirm",
    },
    "restart_execution": {
        "command": "restart-execution",
        "required": {"reason"},
        "optional": set(),
        "confirmation": "confirm",
    },
    "rerun_qa": {
        "command": "rerun-qa",
        "required": {"reason"},
        "optional": {"from_commit"},
        "confirmation": "confirm",
    },
    "rerun_ux": {
        "command": "rerun-ux",
        "required": {"reason"},
        "optional": {"from_commit"},
        "confirmation": "confirm",
    },
    "rerun_qa_review": {
        "command": "rerun-qa-review",
        "required": {"reason"},
        "optional": set(),
        "confirmation": "confirm",
    },
    "resume_execution": {
        "command": "resume-execution",
        "required": {"reason"},
        "optional": set(),
        "confirmation": "confirm",
    },
    "adjust_budget": {
        "command": "adjust-budget",
        "required": {"budget_id", "limit", "reason"},
        "optional": set(),
        "confirmation": "confirm",
    },
    "adopt_run_workspace": {
        "command": "adopt-run-workspace",
        "required": set(),
        "optional": set(),
        "confirmation": "confirm",
    },
    "cleanup_run_workspace": {
        "command": "cleanup-run-workspace",
        "required": set(),
        "optional": set(),
        "confirmation": "type_run_id",
    },
}



def public_dashboard_schema(settings: Settings) -> dict[str, object]:
    """Return safe declarative metadata consumed by the browser dashboard."""

    actions: dict[str, object] = {}
    for action, spec in ACTION_SPECS.items():
        actions[action] = {
            "required_arguments": sorted(spec["required"]),
            "optional_arguments": sorted(spec["optional"]),
            "integer_overrides": [],
            "confirmation": spec["confirmation"],
        }
    return {
        "ok": True,
        "version": "dashboard_schema_v1",
        "run_sources": {
            "dataset": {"required": ["dataset", "use_case"]},
            "jira": {"required": ["issue_key"]},
        },
        "actions": actions,
        "workflow": dashboard_workflow(),
        "refresh_seconds": {"snapshot": 5, "active_run": 3, "operation": 2},
    }
