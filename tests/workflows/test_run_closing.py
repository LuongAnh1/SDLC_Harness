"""Closing a run keeps its data and frees the use case; reopening returns to the exact stop."""

from __future__ import annotations

import json

import pytest

from sdlc_harness.application import ApplicationCommand, ApplicationService
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.profiles import build_profile_snapshot
from sdlc_harness.storage.locks import RuntimeActionLock
from sdlc_harness.storage.runtime import RuntimeStore
from sdlc_harness.workflows.retirement import CURRENT_CONTRACT_PINS

from tests._support import REPO_ROOT

SOURCE = "dataset_use_case:conduit:UC4"


@pytest.fixture
def rig(tmp_path):
    store = RuntimeStore(repo_root=REPO_ROOT, runtime_root=tmp_path)

    def write(run_id, **changes):
        store.write_state({
            "run_id": run_id, "source_ref": SOURCE, "current_phase": "requirement", "status": "waiting_requirement_approval",
            "requirement_opencode_flow": True, "allowed_next_actions": ["approve_checkpoint", "cancel_run"],
            "summary_for_user": "Chờ duyệt.", "pending_checkpoint": {"checkpoint_id": "cp-1", "type": "requirement_approval"},
            **CURRENT_CONTRACT_PINS, "profile_snapshot": build_profile_snapshot(
                project_profile_id="typescript_fullstack_v1", target_remote="https://github.com/example/target.git",
                target_base_branch="main").to_dict(), **changes})
        store.register_active_run(SOURCE, run_id)

    def execute(name, run_id):
        return ApplicationService(root=REPO_ROOT).execute(
            ApplicationCommand(name=name, arguments={"run_id": run_id}, runtime_root=tmp_path))

    write("run_a")
    return store, write, execute


def refused(execute, name, run_id):
    with pytest.raises(HarnessError) as error:
        execute(name, run_id)
    return error.value.error_code


def test_close_frees_the_use_case_and_reopen_restores_the_stop(rig):
    store, _, execute = rig
    before = store.read_state("run_a")
    assert execute("cancel-run", "run_a")["status"] == "cancelled"
    assert store.find_active_run(SOURCE) is None
    assert refused(execute, "approve-checkpoint", "run_a") == refused(execute, "continue-run", "run_a") == "run_closed"
    assert refused(execute, "cancel-run", "run_a") == "run_closed"
    assert execute("reopen-run", "run_a")["allowed_next_actions"] == before["allowed_next_actions"]
    after = store.read_state("run_a")
    assert {**after, "updated_at": 0} == {**before, "updated_at": 0}
    assert store.find_active_run(SOURCE)["run_id"] == "run_a"
    assert refused(execute, "reopen-run", "run_a") == "run_not_closed"
    events = [json.loads(line)["type"] for line in (store.run_dir("run_a") / "events.jsonl").read_text("utf-8").splitlines()]
    assert "checkpoint_approved" not in events


def test_reopen_waits_until_the_other_run_of_the_use_case_is_closed(rig):
    store, write, execute = rig
    execute("cancel-run", "run_a")
    write("run_b")
    assert refused(execute, "reopen-run", "run_a") == "source_run_open"
    assert store.read_state("run_a")["status"] == "cancelled" and store.find_active_run(SOURCE)["run_id"] == "run_b"
    execute("cancel-run", "run_b")
    execute("reopen-run", "run_a")
    assert store.find_active_run(SOURCE)["run_id"] == "run_a"
    assert refused(execute, "reopen-run", "run_b") == "source_run_open"


def test_a_working_run_cannot_be_closed(rig):
    store, _, execute = rig
    locks = {"run_action_locked": store.run_lock("run_a"), "source_action_locked": store.source_lock(SOURCE),
             "acceptance_lane_locked": RuntimeActionLock(store.runtime_root / "locks" / "acceptance-run_a.lock", run_id="run_a")}
    for code, lock in locks.items():
        with lock:
            assert refused(execute, "cancel-run", "run_a") == code
    assert store.read_state("run_a")["status"] == "waiting_requirement_approval"


def test_ended_runs_and_removed_worktrees_are_refused(rig):
    _, write, execute = rig
    write("run_f", status="failed")
    assert refused(execute, "cancel-run", "run_f") == "run_already_ended"
    write("run_w", workspace={"lifecycle": "cleaned"})
    execute("cancel-run", "run_w")
    assert refused(execute, "reopen-run", "run_w") == "run_workspace_cleaned"
