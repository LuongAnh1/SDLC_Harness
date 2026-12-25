"""Khai báo lệnh và đối số để API kiểm các yêu cầu thao tác trên run."""

from __future__ import annotations

from typing import Any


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
    "cancel_run": {
        "command": "cancel-run",
        "required": set(),
        "optional": set(),
        "confirmation": "confirm",
    },
    "reopen_run": {
        "command": "reopen-run",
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
