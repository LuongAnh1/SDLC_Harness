"""Drive H-OC checkpoint and recovery commands using a local Git repository and fake turns."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import json

import pytest

from sdlc_harness.application.action_specs import public_dashboard_schema
from sdlc_harness.application.commands import ApplicationCommand
from sdlc_harness.application.service import ApplicationService
from sdlc_harness.core.config import load_settings
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.events import current_event_context
from sdlc_harness.interfaces.cli import build_parser
from sdlc_harness.profiles import CURRENT_CONTRACT_PINS, build_profile_snapshot
from sdlc_harness.workflows import hoc_execution as wiring
from sdlc_harness.workflows import hoc_execution_flow as flow
from sdlc_harness.workspaces.agent_worktrees import AgentWorktrees
from sdlc_harness.workspaces.manager import WORKSPACE_ARTIFACT
from tests import test_agent_worktrees as git_fixture
from tests import test_hoc_execution_flow as early
from tests import test_hoc_execution_flow_late as late
from tests import test_hoc_qa as sq
from tests._support import populate_typescript_target

pytestmark = early.pytestmark
workspace = git_fixture.workspace
RUN = git_fixture.RUN
PLAN = "waiting_implementation_plan_review"
BASE = "waiting_hoc_base_review"
FINAL = "waiting_hoc_execution_review"
RUNNING = "hoc_executing"
GIT = early.GIT


@pytest.fixture
def run(workspace, monkeypatch):
    worktrees, owner, h, _ = workspace
    store = worktrees.manager.store
    record = worktrees.manager.read(RUN)
    GIT(owner, "remote", "add", "origin", record.remote)
    populate_typescript_target(h)
    GIT(h, "add", "-A")
    GIT(h, "commit", "-m", "Target verification profile")
    baseline = GIT(h, "rev-parse", "HEAD")
    store.write_json_artifact(RUN, WORKSPACE_ARTIFACT, replace(record, head_sha=baseline).to_dict())
    plan = late.make_context(workspace).plan
    plan["test_rules"] = {"e2e_roots": ["tests/e2e"]}
    docs = {
        "requirement_markdown": "# Approved Requirement",
        "design_markdown": "# Approved Design",
        "requirement_trace": {"acceptance_criteria": [{"id": "R-1"}], "decisions": [{"id": "Q-1"}]},
        "design_trace": {
            "units": [{"id": "U-1", "status": "new", "files": ["src/base.ts", "src/shared.ts"]}],
            "design_decisions": [{"id": "D-1"}],
            "scenario_paths": [{"scenario": "SC-1", "units": ["U-1"]}],
        },
        "plan_graph": plan,
        "plan_graph_report": "# Approved Plan",
        "plan_repo_facts": {"barrels": [git_fixture.BARREL]},
    }
    refs = {}
    for key, data in docs.items():
        if isinstance(data, str):
            path = store.artifact_path(RUN, f"{key}.md")
            path.write_text(data, encoding="utf-8")
        else:
            path = store.write_json_artifact(RUN, f"{key}.json", data)
        refs[key] = store.relative(path)
    checkpoint = {"checkpoint_id": "checkpoint-plan", "type": "implementation_plan_review", "artifact_path": refs["plan_graph"]}
    store.write_state({
        "run_id": RUN, "source_ref": record.source_ref, "status": PLAN, "current_phase": "implementation_planning",
        "plan_opencode_flow": "plan_graph_v1", "latest_artifacts": refs,
        "approved_artifacts": {key: ref for key, ref in refs.items() if not key.startswith("plan_")},
        "pending_checkpoint": checkpoint, **CURRENT_CONTRACT_PINS,
        "profile_snapshot": build_profile_snapshot(
            project_profile_id="typescript_fullstack_v1", target_remote=record.remote, target_base_branch="main",
        ).to_dict(),
    })
    service = ApplicationService(root=store.repo_root)
    overrides = {
        "SDLC_TARGET_REPO_PATH": str(owner), "SDLC_TARGET_WORKTREE_ROOT": str(h.parent),
        "SDLC_LLM_MODE": "fake", "SDLC_SYNC_MODE": "mock", "SDLC_HOC_QA_ENABLED": "off",
    }

    def execute(name, settings=None, **args):
        return service.execute(ApplicationCommand(
            name=name, arguments={"run_id": RUN, **args}, runtime_root=store.runtime_root,
            settings_overrides={**overrides, **(settings or {})},
        ))

    def default_turn(role, root, task, read_only):
        context = current_event_context()
        assert context is not None and context.run_id == RUN
        if role == "integration":
            assert "E2E roots: tests/e2e" in task
            assert "All specs share that seeded database." in task
            early.WRITE(root, "tests/api.spec.ts" if "Work on check files" in task else "tests/ui.spec.ts", "spec\n")
            return "DONE"
        if role == "reviewer-final":
            assert read_only
            assert (root / "docs/sdlc-local/plan_graph_v1.md").read_text(encoding="utf-8") == "# Approved Plan"
            return "none"
        return None

    fakes = {"turn": default_turn, "worker_args": [], "contexts": []}
    worker = early.Worker(lambda *args: fakes["turn"](*args))
    fakes["worker"] = worker
    pipeline = late.Pipeline()

    def new_worker(settings, *, run_id, model, effort, reviewer_model, reviewer_effort):
        assert run_id == RUN
        fakes["worker_args"].append((model, effort, reviewer_model, reviewer_effort))
        return worker

    def advance(context):
        fakes["contexts"].append(context)
        return flow.run_hoc_execution(replace(
            context, pipeline_runner=pipeline, qa_runner=fakes.get("qa_runner", context.qa_runner),
            qa_source_checker=lambda _, files: {file: [] for file in files},
        ))

    monkeypatch.setattr(wiring, "CodexWorker", new_worker)
    monkeypatch.setattr(wiring, "run_hoc_execution", advance)
    def fake_gate(*, store, run_id, verification_policy, extra_stage_ids=()):  # the keywords of make_merge_gate
        assert store is not None and run_id == RUN and verification_policy.stage_ids
        fakes["gates"].append(tuple(extra_stage_ids))
        return lambda root: early.GREEN

    @contextmanager
    def fake_e2e_session(root, *, store, run_id, verification_policy):  # the keywords of integration_e2e_session
        assert run_id == RUN and root == h
        yield {}

    fakes["gates"] = []
    fakes["pipeline"] = pipeline
    monkeypatch.setattr(wiring, "make_merge_gate", fake_gate)
    monkeypatch.setattr(wiring, "integration_e2e_session", fake_e2e_session)
    monkeypatch.setattr(wiring, "qa_session", fake_e2e_session)
    monkeypatch.setattr(AgentWorktrees, "prepare", lambda *_args, **_kwargs: ())
    return execute, store, worktrees, h, baseline, checkpoint, fakes


def test_plan_approval_exposes_each_stage_and_pins_inputs_and_config(run):
    execute, store, _, h, _, checkpoint, fakes = run
    started = execute("approve-checkpoint", {
        "SDLC_HOC_CODEX_MODEL": "pinned-model", "SDLC_HOC_CODEX_EFFORT": "high", "SDLC_HOC_EXECUTION_MODE": "a",
        "SDLC_HOC_CODEX_REVIEWER_MODEL": "pinned-review-model", "SDLC_HOC_CODEX_REVIEWER_EFFORT": "medium",
        "SDLC_HOC_TURN_TIMEOUT": "3000",
    }, checkpoint_id=checkpoint["checkpoint_id"])
    assert started["status"] == BASE
    base = started["pending_checkpoint"]
    assert base["type"] == "hoc_base_review"
    assert (store.repo_root / base["artifact_path"]).is_file()
    state = store.read_state(RUN)
    execution = state["hoc_execution"]
    assert execution["plan_checkpoint"] == checkpoint
    assert execution["config"] == {
        "worker": "codex", "model": "pinned-model", "effort": "high", "mode": "a", "pause_after_base": True,
        "reviewer_model": "pinned-review-model", "reviewer_effort": "medium", "qa_enabled": False, "qa_parallel": 3,
        "turn_timeout": 3000, "ram_reserve_percent": 15, "ram_floor_percent": 4, "qa_copies": True,
        "qa_ram_mode": "risky",
    }
    inputs = fakes["contexts"][0]
    assert inputs.known_ids == {"R-1", "Q-1", "U-1", "D-1", "SC-1"}
    assert inputs.new_design_files == {"src/base.ts"}
    assert inputs.barrels == [git_fixture.BARREL]
    assert inputs.timeout == 3000  # pinned at plan approval (SDLC_HOC_TURN_TIMEOUT, owner 2026-11-29)
    assert fakes["gates"]  # the base gate was built through the real keyword signature
    pinned_report = execution["input_artifacts"]["plan_graph_report"]
    assert state["approved_artifacts"]["plan_graph_report"] == pinned_report["ref"]
    source = store.repo_root / pinned_report["source"]
    source.write_text("Changed after approval", encoding="utf-8")
    calls = len(fakes["worker"].calls)
    assert execute("continue-run")["status"] == BASE
    assert len(fakes["worker"].calls) == calls

    new_settings = {
        "SDLC_HOC_WORKER": "opencode", "SDLC_HOC_EXECUTION_MODE": "b",
        "SDLC_HOC_CODEX_MODEL": "different", "SDLC_HOC_CODEX_EFFORT": "low",
        "SDLC_HOC_CODEX_REVIEWER_MODEL": "different-review", "SDLC_HOC_CODEX_REVIEWER_EFFORT": "max",
    }
    assert execute("approve-checkpoint", new_settings, checkpoint_id=base["checkpoint_id"])["status"] == RUNNING
    assert (h / "src/c.ts").is_file()
    assert not (h / "tests/api.spec.ts").exists()
    assert execute("continue-run", new_settings)["status"] == RUNNING
    assert (h / "tests/ui.spec.ts").is_file()
    final = execute("continue-run", new_settings)
    assert final["status"] == FINAL
    report = final["pending_checkpoint"]
    assert report["type"] == "hoc_execution_review"
    for key in ("artifact_path", "review_projection_ref", "metrics_ref"):
        assert (store.repo_root / report[key]).is_file()
    assert fakes["worker_args"] == [("pinned-model", "high", "pinned-review-model", "medium")] * 4
    calls = len(fakes["worker"].calls)
    assert execute("approve-checkpoint", checkpoint_id=report["checkpoint_id"])["status"] == "hoc_execution_approved"
    assert execute("continue-run")["allowed_next_actions"] == ["get_status", "restart_execution", "rerun_qa"]
    assert len(fakes["worker"].calls) == calls


def test_budget_stop_offers_adjust_budget_and_resumes_in_place(run):
    execute, store, _, h, _, checkpoint, fakes = run
    default = fakes["turn"]

    def repair(role, root, task, read_only):
        if role == "integration" and task.startswith("# Fix"):
            spec = root / "tests/api.spec.ts"
            early.WRITE(root, "tests/api.spec.ts", spec.read_text(encoding="utf-8") + "again\n")
            return "DONE"
        return default(role, root, task, read_only)

    fakes["turn"] = repair
    assert execute("approve-checkpoint", checkpoint_id=checkpoint["checkpoint_id"])["status"] == BASE
    base = store.read_state(RUN)["pending_checkpoint"]
    assert execute("approve-checkpoint", checkpoint_id=base["checkpoint_id"])["status"] == RUNNING
    fakes["pipeline"].failures = ["unit"] * 3
    blocked = execute("continue-run")
    assert blocked["status"] == "blocked" and "adjust_budget" in blocked["allowed_next_actions"]
    head = early.GIT(h, "rev-parse", "HEAD")
    with pytest.raises(HarnessError) as error:
        execute("adjust-budget", budget_id="hoc_other", limit="3", reason="wrong budget")
    assert error.value.error_code == "budget_id_invalid"
    resumed = execute("adjust-budget", budget_id="hoc_integration_repairs", limit="3", reason="UI specs need rounds")
    assert resumed["status"] == RUNNING and resumed["last_error"] is None
    recovery = store.read_state(RUN)["recoveries"][-1]
    assert (recovery["code"], recovery["previous_limit"], recovery["limit"]) == ("adjust_budget", 2, 3)
    assert early.GIT(h, "rev-parse", "HEAD") == head
    assert execute("continue-run")["status"] == RUNNING
    with pytest.raises(HarnessError) as error:
        execute("adjust-budget", budget_id="hoc_integration_repairs", limit="4", reason="not blocked")
    assert error.value.error_code == "budget_not_exhausted"


def test_base_pause_off_still_advances_one_stage_per_call(run):
    execute, _, _, h, _, _, _ = run
    assert execute("approve-checkpoint", {"SDLC_HOC_BASE_REVIEW_PAUSE": "off"})["status"] == RUNNING
    assert not (h / "src/a.ts").exists()
    assert execute("continue-run")["status"] == RUNNING
    assert (h / "src/a.ts").is_file()
    assert not (h / "tests/api.spec.ts").exists()


def test_opencode_refused_with_plan_checkpoint_unchanged(run):
    execute, store, _, _, _, checkpoint, fakes = run
    with pytest.raises(HarnessError) as error:
        execute("approve-checkpoint", {"SDLC_HOC_WORKER": "opencode"})
    assert error.value.error_code == "hoc_worker_unavailable"
    assert store.read_state(RUN)["pending_checkpoint"] == checkpoint
    assert not fakes["contexts"]


@pytest.mark.parametrize("role", ["base", "reviewer-base", "agent-1"])
def test_worker_transport_failure_leaves_turn_resumable(run, role):
    execute, store, _, h, _, _, fakes = run
    original = fakes["turn"]
    attempts = []
    if role == "agent-1":
        assert execute("approve-checkpoint", {"SDLC_HOC_EXECUTION_MODE": "a"})["status"] == BASE

    def fail_once(actual, root, task, read_only):
        if actual == role and len(attempts) < 2:
            attempts.append((actual, root, read_only))
            if len(attempts) == 1:
                if role == "base":
                    early.WRITE(h, "src/base.ts", "partial\n")
                raise HarnessError("llm_transport_failed", "temporary")
            assert flow._INTERRUPT in task
            if role == "base":
                assert (h / "src/base.ts").read_text() == "partial\n"
        return original(actual, root, task, read_only)

    fakes["turn"] = fail_once
    first = execute("approve-checkpoint")
    assert first["status"] == RUNNING
    assert first["last_error"]["error_code"] == "llm_transport_failed"
    assert "continue_run" in first["allowed_next_actions"]
    ctx = fakes["contexts"][-1]
    assert not any(event["type"] == "AgentStopped" for event in early.events(ctx))
    assert "stopped" not in json.loads(early.record(ctx, "flow_v1.json").read_bytes())
    assert not any(event["type"] == "StageFinished" and event["status"] == "stopped" for event in early.events(ctx))
    resumed = execute("continue-run")
    assert resumed["status"] == (RUNNING if role == "agent-1" else BASE)
    assert resumed["last_error"] is None
    assert attempts[0] == attempts[1]
    assert len([event for event in early.events(ctx) if event["type"] == "TurnMeasured"
                and event["role"] == role and event.get("transport_failed")]) == 1
    assert not store.read_state(RUN)["hoc_call_active"]


def test_non_transport_worker_failure_blocks_and_is_persisted(run):
    execute, _, _, _, _, _, fakes = run

    def fail(*args):
        raise HarnessError("unexpected_worker_error", "permanent")

    fakes["turn"] = fail
    result = execute("approve-checkpoint")
    assert (result["status"], result["current_phase"]) == ("blocked", "hoc_execution")
    assert result["last_error"]["agent"] == "base"
    assert "continue_run" not in result["allowed_next_actions"]
    ctx = fakes["contexts"][-1]
    assert any(event["type"] == "AgentStopped" for event in early.events(ctx))
    assert json.loads(early.record(ctx, "flow_v1.json").read_bytes())["stopped"]["reason"] == "permanent"
    assert execute("continue-run")["status"] == "blocked"


@pytest.mark.parametrize("status", [RUNNING, BASE, FINAL, "blocked", "hoc_execution_approved"])
def test_restart_restores_plan_and_bundles_all_branch_tips(run, status):
    execute, store, worktrees, h, baseline, checkpoint, _ = run
    assert execute("approve-checkpoint")["status"] == BASE
    state = store.read_state(RUN)
    state["status"] = status
    state["approved_artifacts"]["hoc_execution_review"] = {"checkpoint_id": "final"}
    store.write_state(state)
    owner = h.parent.parent / "owner checkout"
    owner_tip = GIT(owner, "rev-parse", "HEAD")
    h_tip = GIT(h, "rev-parse", "HEAD")
    agent = worktrees.create(1, base_sha=baseline)
    agent_tip = early.COMMIT(agent.root, "src/agent.ts", "unmerged\n")
    early.WRITE(agent.root, "temp.txt", "scratch\n")
    early.WRITE(h, "src/base.ts", "dirty\n")
    staged_only = status == "blocked"
    if staged_only:
        GIT(h, "add", "--", "src/base.ts")
        early.WRITE(h, "src/base.ts", "foundation\n")
    else:
        early.WRITE(h, "untracked file.txt", "scratch\n")
    for name in ("codex_base_session_v1.json", "codex_base_answer.txt", "codex_base_stderr.log",
                 "hoc_gate_1.json", "hoc_pipeline_1.json", "hoc_selected_tests_1.json", "hoc_e2e_prepare_x.json"):
        store.artifact_path(RUN, name).write_bytes(b"artifact")
    outcome = execute("restart-execution", reason="owner requested")
    assert outcome["status"] == PLAN
    assert outcome["pending_checkpoint"] == checkpoint
    assert GIT(h, "rev-parse", "HEAD") == baseline
    assert not GIT(h, "status", "--porcelain")
    assert GIT(owner, "rev-parse", "HEAD") == owner_tip and GIT(owner, "branch", "--show-current") == "main"
    assert not agent.root.exists()
    assert not [ref for ref in GIT(owner, "branch", "--list").splitlines() if "-agent-" in ref]
    state = store.read_state(RUN)
    assert "hoc_execution" not in state and "hoc_execution_review" not in state["approved_artifacts"]
    recovery = state["recoveries"][-1]
    assert (recovery["code"], recovery["from_status"], recovery["reason"]) == ("restart_execution", status, "owner requested")
    audit = store.repo_root / recovery["audit_dir"]
    assert GIT(h, "bundle", "list-heads", str(audit / "integration.bundle")).split()[0] == h_tip
    assert GIT(h, "bundle", "list-heads", str(audit / "agent-1.bundle")).split()[0] == agent_tip
    assert (audit / "agent-2.bundle").is_file()
    if staged_only:
        assert "+dirty" in (audit / "integration.index.diff").read_text()
        assert (audit / "integration.diff").read_text() == ""
        assert (audit / "integration.untracked.txt").read_text() == ""
    else:
        assert "+dirty" in (audit / "integration.diff").read_text()
        assert (audit / "integration.untracked.txt").read_text().strip() == "untracked file.txt"
    assert (audit / "hoc_execution/flow_v1.json").is_file()
    assert (audit / "hoc_execution_inputs/plan_graph.json").is_file()
    assert {path.name for path in audit.glob("codex_*")} == {
        "codex_base_session_v1.json", "codex_base_answer.txt", "codex_base_stderr.log",
    }
    assert (audit / "hoc_gate_1.json").is_file() and (audit / "hoc_pipeline_1.json").is_file()
    assert (audit / "hoc_e2e_prepare_x.json").is_file()
    assert (audit / "hoc_selected_tests_1.json").is_file()
    assert worktrees.manager.read(RUN).head_sha == baseline
    assert execute("approve-checkpoint")["status"] == BASE


def test_restart_refused_while_execution_lock_is_held(run):
    execute, store, worktrees, _, _, _, _ = run
    assert execute("approve-checkpoint", {"SDLC_HOC_BASE_REVIEW_PAUSE": "off"})["status"] == RUNNING
    with worktrees.manager.hoc_execution_lock(RUN), pytest.raises(HarnessError) as error:
        execute("restart-execution", reason="busy")
    assert error.value.error_code == "run_workspace_locked"
    assert "hoc_restart" not in store.read_state(RUN)


def test_cleanup_bundles_unmerged_agents_before_removing_h(run, monkeypatch):
    execute, store, worktrees, h, baseline, _, _ = run
    assert execute("approve-checkpoint")["status"] == BASE
    agent = worktrees.create(1, base_sha=baseline)
    tip = early.COMMIT(agent.root, "src/agent.ts", "unmerged\n")
    state = store.read_state(RUN)
    state["status"] = "cancelled"
    store.write_state(state)
    monkeypatch.setattr(type(worktrees.manager), "_ensure_cleanup_recovery", lambda *_a, **_k: None)
    assert execute("cleanup-run-workspace")["cleaned"]
    assert not h.exists() and not agent.root.exists()
    owner = h.parent.parent / "owner checkout"
    assert not [ref for ref in GIT(owner, "branch", "--list").splitlines() if "-agent-" in ref]
    bundle, = (store.run_dir(RUN) / "audit").glob("agent-1-*.bundle")
    assert GIT(owner, "bundle", "list-heads", str(bundle)).split()[0] == tip


def test_restart_execution_cli_arguments_and_dashboard_config(tmp_path):
    parsed = build_parser().parse_args(["restart-execution", "--run-id", RUN, "--reason", "reset", "--runtime-root", "dry"])
    assert (parsed.run_id, parsed.reason, parsed.runtime_root) == (RUN, "reset", "dry")
    resumed = build_parser().parse_args(["resume-execution", "--run-id", RUN, "--reason", "fixed"])
    assert (resumed.run_id, resumed.reason) == (RUN, "fixed")
    settings = load_settings(root=tmp_path)
    assert (settings.hoc_worker, settings.hoc_execution_mode, settings.hoc_base_review_pause) == ("codex", "b", True)
    assert public_dashboard_schema(settings)["actions"]["restart_execution"]["required_arguments"] == ["reason"]
    assert public_dashboard_schema(settings)["actions"]["resume_execution"]["required_arguments"] == ["reason"]
    with pytest.raises(HarnessError, match="SDLC_HOC_BASE_REVIEW_PAUSE must be a boolean"):
        load_settings(root=tmp_path, overrides={"SDLC_HOC_BASE_REVIEW_PAUSE": "typo"})


@pytest.mark.parametrize("approved", [False, True])
def test_sq_pinned_cadence_and_owner_rerun_preserve_h(run, approved):
    execute, store, _, h, _, _, fakes = run
    state = store.read_state(RUN)
    for name, value in (("requirement_trace", sq.REQ), ("design_trace", sq.DESIGN)):
        store._write_json(store.repo_root / state["approved_artifacts"][name], value)
    (store.repo_root / state["approved_artifacts"]["design_markdown"]).write_text(sq.MARKDOWN, encoding="utf-8")
    base_turn = fakes["turn"]
    qa_turns = []

    def worker(role, root, packet, read_only):
        role = sq.base_role(role)
        if role == "qa":
            qa_turns.append(packet)
            early.WRITE(root, sq.SPEC, f"journey {len(qa_turns)}\n")
            return sq.answer()
        if role == "reviewer-qa":
            assert read_only
            return sq.review()
        return base_turn(role, root, packet, read_only)

    fakes["turn"] = worker
    fakes["qa_runner"] = lambda root, **_: sq.report(root)
    assert execute("approve-checkpoint", {"SDLC_HOC_QA_ENABLED": "on"})["status"] == BASE
    assert store.read_state(RUN)["hoc_execution"]["config"]["qa_enabled"] is True
    assert execute("approve-checkpoint")["status"] == RUNNING
    assert execute("continue-run")["status"] == RUNNING
    assert execute("continue-run")["status"] == RUNNING
    assert not qa_turns
    final = execute("continue-run")
    assert final["status"] == FINAL and "rerun_qa" in final["allowed_next_actions"]
    assert (store.repo_root / final["pending_checkpoint"]["qa_evidence_ref"]).is_file()
    first = GIT(h, "rev-parse", "HEAD")
    for name in ("codex_qa_session_v1.json", "codex_reviewer_qa_session_v1.json", "hoc_qa_services_fake.log"):
        store.artifact_path(RUN, name).write_text("old QA artifact", encoding="utf-8")
    if approved:
        assert execute("approve-checkpoint")["status"] == "hoc_execution_approved"
    rerun = execute("rerun-qa", reason="review a fresh QA sample")
    assert rerun["status"] == FINAL and len(qa_turns) == 2
    assert GIT(h, "merge-base", "--is-ancestor", first, "HEAD") == ""
    assert GIT(h, "show", f"HEAD:{sq.SPEC}") == "journey 2"
    assert [role for role, *_ in fakes["worker"].calls].count("reviewer-final") == 1
    recovery = store.read_state(RUN)["recoveries"][-1]
    assert recovery["code"] == "rerun_qa" and recovery["qa_epoch"] == 1
    assert recovery["from_status"] == ("hoc_execution_approved" if approved else FINAL)
    audit = store.repo_root / recovery["audit_dir"]
    assert (audit / "qa_evidence_v1.json").is_file() and (audit / "qa").is_dir()
    assert (audit / "codex_qa_session_v1.json").is_file()
    assert not store.artifact_path(RUN, "hoc_qa_services_fake.log").exists()


@pytest.mark.parametrize("blocked", [False, True])
def test_rerun_qa_from_commit_drops_only_journey_commits(run, blocked):
    """Owner 2026-11-29 (Q-UX7): rerun-qa --from-commit goes back to a pre-SQ commit (journey commits are bundled),
    also from a run SQ stopped, and refuses a commit whose drop would lose product changes."""

    execute, store, _, h, _, _, fakes = run
    state = store.read_state(RUN)
    for name, value in (("requirement_trace", sq.REQ), ("design_trace", sq.DESIGN)):
        store._write_json(store.repo_root / state["approved_artifacts"][name], value)
    (store.repo_root / state["approved_artifacts"]["design_markdown"]).write_text(sq.MARKDOWN, encoding="utf-8")
    base_turn = fakes["turn"]
    qa_turns = []
    evidence = {"failing": blocked}

    def worker(role, root, packet, read_only):
        role = sq.base_role(role)
        if role == "qa":
            qa_turns.append(packet)
            early.WRITE(root, sq.SPEC, f"journey {len(qa_turns)}\n")
            return sq.answer()
        if role == "reviewer-qa":
            return sq.review()
        return base_turn(role, root, packet, read_only)

    fakes["turn"] = worker
    fakes["qa_runner"] = lambda root, **_: sq.report(root, failed=evidence["failing"])
    execute("approve-checkpoint", {"SDLC_HOC_QA_ENABLED": "on"})
    execute("approve-checkpoint")
    execute("continue-run")
    execute("continue-run")
    first = execute("continue-run")
    assert first["status"] == ("blocked" if blocked else FINAL) and "rerun_qa" in first["allowed_next_actions"]
    log = GIT(h, "log", "--format=%H %s").splitlines()
    oldest_journey = [line.split()[0] for line in log if " H-OC qa-" in line][-1]
    pre_sq = GIT(h, "rev-parse", f"{oldest_journey}^")
    tip = GIT(h, "rev-parse", "HEAD")
    with pytest.raises(HarnessError) as error:
        execute("rerun-qa", reason="too far", from_commit=store.read_state(RUN)["hoc_execution"]["approval_commit"])
    assert error.value.error_code == "qa_rerun_commit_invalid" and "restart-execution" in error.value.message
    evidence["failing"] = False
    turns_before = len(qa_turns)
    rerun = execute("rerun-qa", reason="clean epoch from the pre-SQ commit", from_commit=pre_sq[:10])
    assert rerun["status"] == FINAL and len(qa_turns) == turns_before + 1
    import subprocess
    gone = subprocess.run(["git", "merge-base", "--is-ancestor", tip, "HEAD"], cwd=h).returncode
    assert gone == 1  # the old journey commits are no longer in H
    assert GIT(h, "rev-parse", "HEAD~1") == pre_sq and GIT(h, "show", f"HEAD:{sq.SPEC}") == f"journey {len(qa_turns)}"
    recovery = store.read_state(RUN)["recoveries"][-1]
    assert recovery["code"] == "rerun_qa" and recovery["from_commit"] == pre_sq and recovery["h_from"] == tip
    assert (store.repo_root / recovery["audit_dir"] / "h_qa_commits.bundle").is_file()


def test_rerun_qa_review_reviews_the_same_evidence_again_without_a_repair_round(run, monkeypatch):
    """Owner 2026-11-30 (r4 epoch 5): two re-reviews repeated their earlier verdicts and the next step was a repair
    round on outdated problems. rerun-qa-review sets the last review round aside (journal kept), brings H back to the
    reviewed evidence head (an interrupted turn's journey edits go to audit/) and reviews again; the replay of the
    finished batches starts no QA services (each resume rebuilt them, ~10 min on r4)."""

    execute, store, _, h, _, _, fakes = run
    sessions = []
    fake_session = wiring.qa_session

    def counted_session(root, **kwargs):
        sessions.append(root)
        return fake_session(root, **kwargs)

    monkeypatch.setattr(wiring, "qa_session", counted_session)
    state = store.read_state(RUN)
    for name, value in (("requirement_trace", sq.REQ), ("design_trace", sq.DESIGN)):
        store._write_json(store.repo_root / state["approved_artifacts"][name], value)
    (store.repo_root / state["approved_artifacts"]["design_markdown"]).write_text(sq.MARKDOWN, encoding="utf-8")
    base_turn = fakes["turn"]
    qa_turns, reviews = [], []

    def worker(role, root, packet, read_only):
        role = sq.base_role(role)
        if role == "qa":
            qa_turns.append(packet)
            early.WRITE(root, sq.SPEC, f"journey {len(qa_turns)}\n")
            return sq.answer()
        if role == "reviewer-qa":
            reviews.append(packet)
            return sq.review("weak_evidence" if len(reviews) <= 3 else "satisfied")
        return base_turn(role, root, packet, read_only)

    fakes["turn"] = worker
    fakes["qa_runner"] = lambda root, **_: sq.report(root)
    execute("approve-checkpoint", {"SDLC_HOC_QA_ENABLED": "on"})
    execute("approve-checkpoint")
    execute("continue-run")
    execute("continue-run")
    stopped = execute("continue-run")
    assert stopped["status"] == "blocked" and "QA repair budget exhausted" in stopped["last_error"]["message"]
    assert "rerun_qa_review" in stopped["allowed_next_actions"] and len(reviews) == 3 and len(qa_turns) == 3
    assert len(sessions) == 3  # the write batch and two repair rounds
    tip = GIT(h, "rev-parse", "HEAD")
    (h / sq.SPEC).write_text("half-written by an interrupted turn\n", encoding="utf-8")
    (h / "tests/qa/sc-9.qa.ts").write_text("new\n", encoding="utf-8")
    (h / "src/stray.ts").write_text("not a journey\n", encoding="utf-8")
    with pytest.raises(HarnessError) as error:
        execute("rerun-qa-review", reason="the re-review repeated its earlier table")
    assert error.value.error_code == "qa_review_rerun_unavailable" and "src/stray.ts" in error.value.message
    (h / "src/stray.ts").unlink()
    final = execute("rerun-qa-review", reason="the re-review repeated its earlier table")
    assert final["status"] == FINAL and len(reviews) == 4 and len(qa_turns) == 3  # no repair round
    assert len(sessions) == 3  # the replay rebuilt no services for the finished batches
    assert "\n## Review again: qa-0-repair-2 at H " in reviews[3]
    assert GIT(h, "rev-parse", "HEAD") == tip and GIT(h, "status", "--porcelain") == ""
    recovery = store.read_state(RUN)["recoveries"][-1]
    assert (recovery["code"], recovery["step"], recovery["h_from"]) == ("rerun_qa_review", "qa-0-repair-2", tip)
    audit = store.repo_root / recovery["audit_dir"]
    assert "half-written" in (audit / "h_uncommitted_qa.diff").read_text(encoding="utf-8")
    assert (audit / "h_untracked_qa" / "tests/qa/sc-9.qa.ts").read_text(encoding="utf-8") == "new\n"
    rows = [json.loads(line) for line in store.run_dir(RUN).joinpath(
        "hoc_execution", "agent_events.jsonl").read_text(encoding="utf-8").splitlines()]
    rerun = next(row for row in rows if row["type"] == "QaReviewRerun")
    third = [row for row in rows if row["type"] == "QaReview"][2]
    assert rerun["from_version"] == third["version"] and rerun["head"] == tip
    assert len([row for row in rows if row["type"] == "QaReview"]) == 4  # nothing deleted
    with pytest.raises(HarnessError) as error:
        execute("rerun-qa-review", reason="after the checkpoint")
    assert error.value.error_code == "qa_review_rerun_unavailable"


def test_rerun_qa_cli_and_default(tmp_path):
    command = build_parser().parse_args(["rerun-qa", "--run-id", RUN, "--reason", "later"])
    assert command.run_id == RUN and command.reason == "later"
    command = build_parser().parse_args(["rerun-qa", "--run-id", RUN, "--reason", "x", "--from-commit", "1a1d36a"])
    assert command.from_commit == "1a1d36a"
    command = build_parser().parse_args(["rerun-qa-review", "--run-id", RUN, "--reason", "stale review"])
    assert command.run_id == RUN and command.reason == "stale review"
    assert load_settings(root=tmp_path).hoc_qa_enabled is True
    assert load_settings(root=tmp_path, overrides={"SDLC_HOC_QA_ENABLED": "off"}).hoc_qa_enabled is False
