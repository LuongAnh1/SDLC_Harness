"""Run or resume Phase 1 with operator review around every LLM call."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

from sdlc_harness.core.config import load_settings
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.workflows.retirement import require_run_command_allowed
from sdlc_harness.workflows.requirement.workflow import HocRequirementWorkflow


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run controlled Phase 1 and review each phase worker input/output."
    )
    parser.add_argument("--runtime-root", required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--dataset")
    parser.add_argument("--use-case")
    parser.add_argument("--requested-by", default="operator")
    parser.add_argument(
        "--review-input",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Pause before each provider call (default: enabled).",
    )
    parser.add_argument(
        "--review-output",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Pause after each provider response (default: enabled).",
    )
    parser.add_argument("--review-call-id")
    parser.add_argument("--review-decision", choices=("approve", "reject"))
    parser.add_argument("--review-note", default="")
    parser.add_argument("--answered-by", default="owner")
    parser.add_argument(
        "--markdown-answers",
        help='With --run-id: one JSON object {"Q-1": "a", ...} answering the Markdown questions; '
        "a question left out takes its recommended option.",
    )
    args = parser.parse_args()
    if bool(args.run_id) == bool(args.dataset or args.use_case):
        raise HarnessError(
            "phase1_step_review_args_invalid",
            "Choose either --run-id or both --dataset and --use-case.",
        )
    if not args.run_id and (not args.dataset or not args.use_case):
        raise HarnessError(
            "phase1_step_review_args_invalid",
            "A new run requires both --dataset and --use-case.",
        )
    if not args.review_input and not args.review_output:
        raise HarnessError(
            "phase1_step_review_args_invalid",
            "Enable at least one of --review-input or --review-output.",
        )
    if bool(args.review_call_id) != bool(args.review_decision):
        raise HarnessError(
            "phase1_step_review_args_invalid",
            "--review-call-id and --review-decision must be supplied together.",
        )
    if args.review_decision == "reject" and not str(args.review_note).strip():
        raise HarnessError(
            "phase1_step_review_args_invalid",
            "A rejected exchange requires --review-note.",
        )

    settings = load_settings(
        root=ROOT,
        runtime_root=Path(args.runtime_root).resolve(),
        overrides={
            "SDLC_SYNC_MODE": "mock",
            "SDLC_PROJECT_PROFILE": "typescript_fullstack_v1",
        },
    )
    workflow = HocRequirementWorkflow(
        settings,
        requirement_step_review={
            "enabled": True,
            "review_input": bool(args.review_input),
            "review_output": bool(args.review_output),
            "call_id": str(args.review_call_id or ""),
            "decision": str(args.review_decision or ""),
            "note": str(args.review_note or ""),
        },
    )
    if args.run_id:
        command = "answer-markdown-questions" if args.markdown_answers else "continue-run"
        require_run_command_allowed(workflow.store.read_state(args.run_id), command_name=command, run_id=args.run_id)
    if args.markdown_answers:
        if not args.run_id:
            raise HarnessError("phase1_step_review_args_invalid", "--markdown-answers needs --run-id.")
        answers = json.loads(args.markdown_answers)
        if not isinstance(answers, dict):
            raise HarnessError("phase1_step_review_args_invalid", "--markdown-answers must be a JSON object.")
        result = workflow.answer_markdown_questions(
            run_id=str(args.run_id),
            answers={str(key): str(value) for key, value in answers.items()},
            answered_by=str(args.answered_by),
        )
    else:
        result = (
            workflow.continue_requirement_run(run_id=str(args.run_id))
            if args.run_id
            else workflow.start_or_get_run(
                dataset=str(args.dataset),
                use_case=str(args.use_case),
                requested_by=str(args.requested_by),
            )
        )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if str(result.get("status") or "") in {
        "requirement_paused",
        "waiting_requirement_clarification",
        "waiting_requirement_approval",
    } else 2


if __name__ == "__main__":
    raise SystemExit(main())
