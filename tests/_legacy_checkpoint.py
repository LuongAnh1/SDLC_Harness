"""Minimal persisted checkpoints for exercising sync after the legacy writers were retired."""

import json
from pathlib import Path

from sdlc_harness.workflows.run_intake import RunIntake
from sdlc_sync.command import sync_run


def saved_checkpoint(settings, checkpoint):
    intake = RunIntake(settings)
    run_id = "run_legacy_checkpoint"
    artifacts = {}
    fixture = Path(__file__).parent / "fixtures" / "legacy_sync.json"
    for key, content in json.loads(fixture.read_text(encoding="utf-8")).items():
        path = intake.store.artifact_path(run_id, key + (".md" if isinstance(content, str) else ".json"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        artifacts[key] = str(path)
    status = {"requirement_approval": "waiting_requirement_approval", "design_approval": "waiting_design_approval",
              "implementation_plan_review": "waiting_implementation_plan_review"}[checkpoint]
    state = {"run_id": run_id, "source_ref": "dataset_use_case:eTour:UC1", "status": status,
             "current_phase": status, "allowed_next_actions": ["get_status", "sync_run"],
             "pending_checkpoint": {"type": checkpoint}, "latest_artifacts": artifacts}
    intake.store.write_state(state)
    return sync_run(settings, run_id=run_id, state=state)
