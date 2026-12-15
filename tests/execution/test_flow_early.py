"""Exercise S0-S3 with real temporary Git worktrees and scripted worker turns."""

from __future__ import annotations

from dataclasses import replace
import json
import shutil
import subprocess
import sys
import threading
import time

import pytest

from sdlc_harness.workflows.execution.engine.merge_queue import GateResult
from sdlc_harness.workers.answers import LlmCompletion
from sdlc_harness.workers.codex import CodexTurn
from sdlc_harness.verification.policy import build_verification_stage_policy
from sdlc_harness.workflows.execution import flow, wave
from sdlc_harness.workflows.execution.engine import journal, shared, turns
from sdlc_harness.workflows.execution.qa import stage as qa_stage
from sdlc_harness.workflows.execution.ux import stage as ux_stage
from tests.workspaces import test_agent_worktrees as fixtures

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is required")

GIT = fixtures.git
WRITE = fixtures.write
COMMIT = fixtures.commit
GREEN = GateResult(True, "unit", "passed", "")
RED = GateResult(False, "unit", "failed", "gate.log")
workspace = fixtures.workspace


def plan():
    common = {"tests": [], "new_tests": []}
    return {
        "schema_version": "plan_graph_v1", "base": {**common, "units": ["U-1"], "files": ["src/base.ts"]},
        "integration": {**common, "units": [], "files": []}, "conflicts": [], "test_intents": [],
        "groups": [
            {"group_id": "G-1", **common, "units": ["U-2"], "files": ["src/a.ts"]},
            {"group_id": "G-2", **common, "units": ["U-3"], "files": ["src/b.ts"]},
            {"group_id": "G-3", **common, "units": ["U-4"], "files": ["src/c.ts"]},
        ],
        "schedule": {
            "mode_a": {"agents": [{"agent_id": "agent-1", "groups": ["G-1", "G-2", "G-3"],
                                  "turns": [["G-1"], ["G-2"], ["G-3"]]}]},
            "mode_b": {"agents": [{"agent_id": "agent-1", "groups": ["G-1", "G-3"], "turns": [["G-1"], ["G-3"]]},
                                  {"agent_id": "agent-2", "groups": ["G-2"], "turns": [["G-2"]]}]},
        },
    }


class Worker:
    def __init__(self, callback=None):
        self.callback = callback
        self.calls = []
        self.envs = []
        self.continuations = []
        self.machine = {}  # role -> (cancel, command_gate) of its latest turn (memory guard tests)
        self.lock = threading.Lock()

    def turn(self, *, role, root, task, timeout, read_only=False, env=None, continuation=None, cancel=None,
             command_gate=None):
        with self.lock:
            self.calls.append((role, task, read_only))
            self.continuations.append((role, continuation))
            self.envs.append((role, env))
            self.machine[role] = (cancel, command_gate)
        if self.callback:
            override = self.callback(role, root, task, read_only)
            if override is not None:
                return override if isinstance(override, CodexTurn) else answer(role, override)
        if role == "base":
            WRITE(root, "src/base.ts", "foundation\n")
        elif role == "reviewer-base":
            assert read_only
            assert "src/base.ts" in (root / "docs/sdlc-local/base.diff").read_text(encoding="utf-8")
            return answer(role, "none")
        else:
            group = task_group(task)
            suffix = {"G-1": "a", "G-2": "b", "G-3": "c"}[group]
            WRITE(root, f"src/{suffix}.ts", f"{suffix}\n")
        return answer(role, "DONE")


def answer(role, text, *, outside=()):
    return CodexTurn(LlmCompletion(text, usage={"total_tokens": 5}), f"session-{role}", (), outside)


def self_check(root, task, text, *, issue=None):
    command = "python -B docs/sdlc-local/turn_check.py -"
    assert command in task
    result = subprocess.run([sys.executable, *command.split()[1:]], cwd=root, input=text,
                            capture_output=True, encoding="utf-8", timeout=20)
    assert result.returncode == (0 if issue is None else 1), result.stdout + result.stderr
    assert (issue or "OK") in result.stdout


def task_group(task):
    work = task.split("## Tasks and units", 1)[1].split("## Write scope", 1)[0]
    return work.strip().split()[1].strip(chr(96))


def context(workspace, *, mode="b", callback=None, gate=None, approved=None, pause=False):
    worktrees, _, _, _ = workspace
    return shared.HocExecutionContext(
        settings=worktrees.manager.settings, store=worktrees.manager.store, run_id=fixtures.RUN,
        plan=approved or plan(), mode=mode, requirement_markdown="# Requirement", design_markdown="# Design",
        known_ids={"R-1", "D-1"}, barrels={fixtures.BARREL},
        verification_policy=build_verification_stage_policy(project=fixtures.PROJECT),
        worker=Worker(callback), worktrees=worktrees,
        gate_factory=gate or (lambda **options: lambda root: GREEN), pause_after_base=pause,
    )


def record(ctx, name):
    return ctx.store.run_dir(ctx.run_id) / "hoc_execution" / name


def events(ctx):
    path = record(ctx, "agent_events.jsonl")
    return [json.loads(line) for line in path.read_bytes().splitlines() if line.endswith(b"}")]


def execute(ctx):
    base = flow.run_hoc_execution(ctx)
    assert base.status == "base_done", base
    return flow.run_hoc_execution(ctx)


@pytest.mark.parametrize("lane", ["off", "running", "blocked", "target_zero", "target_three", "respawn", "dead_twice"])
def test_s0_waits_for_acceptance_tests_before_starting_workers(workspace, monkeypatch, lane):
    ctx = replace(context(workspace), acceptance_target={"off": None, "target_zero": 0, "target_three": 3}.get(lane, 2))
    polled, sleeps = [], []
    ctx.store.write_state({"run_id": ctx.run_id, "status": "hoc_executing"})

    def progress(store, state):
        assert store is ctx.store and state["run_id"] == ctx.run_id and not ctx.worker.calls
        assert any(row["type"] == "StageStarted" and row["stage"] == "S0" for row in events(ctx))
        polled.append(lane)
        if lane == "blocked":
            return {"acceptance_lane": {"status": "blocked", "last_error": {"message": "Reviewer left a finding"}}}
        if lane == "target_zero":
            return {"acceptance_lane": {"status": "completed", "step": 0}}
        if lane == "target_three":
            return {"acceptance_lane": {"status": "waiting_sa", "step": 2}}
        if lane in {"respawn", "dead_twice"}:
            if len(polled) == 1 or lane == "dead_twice":
                return {"acceptance_lane": {"status": "running", "step": 1, "pid": 11 if len(polled) == 1 else 12}}
        if len(polled) == 1:
            return {"acceptance_lane": {"status": "running", "step": 1, "pid": 13}}
        return {"acceptance_lane": {"status": "completed", "step": 2}}

    monkeypatch.setattr(flow, "lane_visibility", progress)
    monkeypatch.setattr(flow, "sleep", sleeps.append)
    monkeypatch.setattr(flow, "process_alive", lambda pid: pid == 13)
    monkeypatch.setattr(flow, "spawn_lane", lambda store, run_id: 12)
    result = flow.run_hoc_execution(ctx)
    waits = [row for row in events(ctx) if row["type"] == "AcceptanceWait"]
    if lane == "off":
        assert result.status == "base_done" and not polled and not waits
    elif lane in {"target_zero", "target_three"}:
        assert result.status == "base_done" and polled and not waits
    elif lane in {"running", "respawn"}:
        assert result.status == "base_done" and len(polled) == 2 and sleeps == [20]
        wait, = waits
        assert wait["status"] == "completed" and wait["started_at"] <= wait["ended_at"]
        assert next(row["version"] for row in events(ctx) if row["type"] == "TurnStarted") > wait["version"]
    else:
        assert result.status == "stopped" and not ctx.worker.calls
        assert waits[0]["status"] == "blocked"
        assert ("Reviewer left a finding" if lane == "blocked" else "lane.log") in result.reason
    respawns = [row for row in events(ctx) if row["type"] == "AcceptanceRespawn"]
    assert len(respawns) == int(lane in {"respawn", "dead_twice"})


@pytest.mark.parametrize("ready", [True, False])
def test_s0_prepares_the_base_worktree_before_its_first_turn(workspace, monkeypatch, ready):
    base_prepared = []
    def on_turn(role, root, task, read_only):
        if role == "base":
            assert base_prepared == [root]
    ctx = context(workspace, callback=on_turn)
    original = ctx.worktrees.prepare
    def prepare(number, **kwargs):
        if number is None:
            assert not ctx.worker.calls
            base_prepared.append(ctx.worktrees.root(None))
            if not ready:
                raise RuntimeError("base dependencies unavailable")
        return original(number, **kwargs)
    monkeypatch.setattr(ctx.worktrees, "prepare", prepare)
    result = flow.run_hoc_execution(ctx)
    if ready:
        assert result.status == "base_done", result.reason
    else:
        assert result.status == "stopped" and "base dependencies unavailable" in result.reason
        assert not ctx.worker.calls


def wait_for(predicate):
    deadline = time.monotonic() + 12
    while not predicate():
        if time.monotonic() > deadline:
            raise RuntimeError("Test synchronization timed out")
        time.sleep(0.01)


@pytest.mark.parametrize("mode", ["a", "b"])
def test_wave_happy_path_union_and_no_idle_wake(workspace, mode):
    _, owner, h, initial = workspace

    def worker(role, root, task, read_only):
        if role.startswith("agent-") and task_group(task) in {"G-1", "G-2"}:
            suffix = "a" if task_group(task) == "G-1" else "b"
            existing = (root / fixtures.BARREL).read_text(encoding="utf-8")
            WRITE(root, fixtures.BARREL, existing + f'export {{ {suffix} }} from "./{suffix}";\n')
        return None

    ctx = context(workspace, mode=mode, callback=worker)
    result = execute(ctx)
    assert result.status == "wave_done", result
    assert {line for line in (h / fixtures.BARREL).read_text(encoding="utf-8").splitlines()} == {
        'export { base } from "./base";', 'export { a } from "./a";', 'export { b } from "./b";',
    }
    assert GIT(owner, "rev-parse", "HEAD") == initial
    assert GIT(owner, "branch", "--show-current") == "main"
    calls = [role for role, _, _ in ctx.worker.calls if role.startswith("agent-")]
    assert sorted(calls) == (["agent-1"] * 3 if mode == "a" else ["agent-1", "agent-1", "agent-2"])
    assert len([event for event in events(ctx) if event["type"] == "Delivered" and event["agent_id"] != "base"]) == 3
    for actor in sorted(set(calls)):
        state = json.loads(record(ctx, f"{actor}.json").read_bytes())
        assert state["status"] == "done"
        root = ctx.worktrees.root(int(actor[-1]))
        assert json.loads((root / "docs/sdlc-local/agent-state.json").read_bytes()) == state
    assert json.loads(record(ctx, "flow_v1.json").read_bytes())["wave_done"]
    assert len(ctx.worker.calls) == 5


@pytest.mark.parametrize("verdict", ["ok", "not_ok", "malformed"])
def test_base_pauses_then_runs_wave_after_review_and_repair(workspace, verdict):
    _, _, h, approval = workspace
    finding = "## Findings\n\n| F-n | Units | Requirement/Design ID | Problem | Evidence |\n| --- | --- | --- | --- | --- |\n| F-1 | U-1 | R-1, D-1 | Missing guard | The base diff |\n"
    reviewed_head = []

    def worker(role, root, task, read_only):
        if role == "reviewer-base":
            assert read_only
            if "## Review again" in task:
                assert "F-1" in task and "Missing guard" in task and "new findings" in task
                diff = (root / "docs/sdlc-local/base-repair.diff").read_text(encoding="utf-8")
                assert "-foundation\n+guarded" in diff
                table = f"| F-n | Verdict | Evidence |\n| --- | --- | --- |\n| F-1 | {verdict} | Checked the guard in src/base.ts |"
                if verdict != "malformed":
                    self_check(root, task, table.replace("F-1", "F-99"), issue="per requested F-n")
                    self_check(root, task, table)
                return table
            if not task.startswith("Format-only"):
                reviewed_head.append(GIT(root, "rev-parse", "HEAD"))
                return finding.replace("R-1", "R-unknown")
            return finding
        if role == "base" and task.startswith("# Fix"):
            assert "F-1" in task and "Missing guard" in task
            WRITE(root, "src/base.ts", "guarded\n")
            self_check(root, task, "## Rejected findings\n| F-n | Evidence |\n| --- | --- |\n| F-1 | Base diff |\nDONE")
            return "DONE"
        return None

    ctx = context(workspace, callback=worker, pause=True)
    first = flow.run_hoc_execution(ctx)
    if verdict == "malformed":
        assert first.status == "stopped" and "one ok/not_ok recheck verdict" in first.reason
        assert not record(ctx, "base_report_v1.json").exists()
        assert sum("## Review again" in task for _, task, _ in ctx.worker.calls) == 2
        return
    assert first.status == "base_review_pending", first
    assert flow.run_hoc_execution(ctx).status == "base_review_pending"
    report = json.loads(record(ctx, "base_report_v1.json").read_bytes())
    assert report["approval_commit"] == approval and report["base_commit"] == GIT(h, "rev-parse", "HEAD")
    assert report["findings"][0]["finding_id"] == "F-1"
    assert report["disposition"]["result"] == "queued" and len(report["gate_results"]) == 2
    assert report["recheck"] == {"before": reviewed_head[0], "head": report["base_commit"], "verdicts": [
        {"finding_id": "F-1", "verdict": verdict, "evidence": "Checked the guard in src/base.ts"},
    ]}
    assert [role for role, _, _ in ctx.worker.calls] == ["base", "reviewer-base", "reviewer-base", "base", "reviewer-base"]
    assert flow.run_hoc_execution(replace(ctx, pause_after_base=False)).status == "wave_done"


def test_base_review_explanation_skips_recheck(workspace):
    def worker(role, root, task, read_only):
        if role == "reviewer-base":
            assert not task.startswith("## Review again")
            return ("## Findings\n| F-n | Units | Requirement/Design ID | Problem | Evidence |\n"
                    "| --- | --- | --- | --- | --- |\n| F-1 | U-1 | R-1 | Review a Plan entry | Read-only Plan |")
        if role == "base" and task.startswith("# Fix"):
            return "The approved Plan owns that entry.\nDONE"
        return None

    ctx = context(workspace, callback=worker, pause=True)
    assert flow.run_hoc_execution(ctx).status == "base_review_pending"
    report = json.loads(record(ctx, "base_report_v1.json").read_bytes())
    assert report["recheck"] is None
    assert report["disposition"]["result"] == "no_changes"
    assert "approved Plan owns" in report["disposition"]["answer"]
    assert [role for role, _, _ in ctx.worker.calls] == ["base", "reviewer-base", "base"]


def test_base_recheck_is_replayed_after_report_write_is_interrupted(workspace, monkeypatch):
    def worker(role, root, task, read_only):
        if role == "reviewer-base":
            if task.startswith("## Review again"):
                return "| F-n | Verdict | Evidence |\n| --- | --- | --- |\n| F-1 | ok | Guard added |"
            return ("## Findings\n| F-n | Units | Requirement/Design ID | Problem | Evidence |\n"
                    "| --- | --- | --- | --- | --- |\n| F-1 | U-1 | R-1 | Missing guard | The base diff |")
        if role == "base" and task.startswith("# Fix"):
            WRITE(root, "src/base.ts", "guarded\n")
            return "DONE"
        return None

    ctx = context(workspace, callback=worker, pause=True)
    report_path = record(ctx, "base_report_v1.json")
    write_json = ctx.store._write_json

    def interrupt(path, data):
        if path == report_path:
            raise KeyboardInterrupt
        write_json(path, data)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(ctx.store, "_write_json", interrupt)
        with pytest.raises(KeyboardInterrupt):
            flow.run_hoc_execution(ctx)
    assert flow.run_hoc_execution(ctx).status == "base_review_pending"
    report = json.loads(report_path.read_bytes())
    assert report["recheck"]["verdicts"][0]["verdict"] == "ok"
    assert sum(task.startswith("## Review again") for _, task, _ in ctx.worker.calls) == 1


def test_base_gate_failure_is_repaired_before_reviewer_base(workspace):
    _, _, h, _ = workspace

    def worker(role, root, task, read_only):
        if role == "base" and task.startswith("# Fix"):
            assert "own_gate_failed" in task
            WRITE(root, "src/base.ts", "repaired\n")
            return "DONE"
        return None

    def gate(**options):
        return lambda root: RED if root == h and (root / "src/base.ts").read_text() != "repaired\n" else GREEN

    ctx = context(workspace, callback=worker, gate=gate)
    result = flow.run_hoc_execution(ctx)
    assert result.status == "base_done", result
    assert [role for role, _, _ in ctx.worker.calls] == ["base", "base", "reviewer-base"]
    report = json.loads(record(ctx, "base_report_v1.json").read_bytes())
    assert [gate["ok"] for gate in report["gate_results"]] == [False, True]


@pytest.mark.parametrize("introduces_violation", ["initial", "review_repair"])
def test_base_g11_catches_an_invalid_barrel_until_base_fixes_it(workspace, introduces_violation):
    barrel = fixtures.BARREL
    original = 'export { base } from "./base";\n'
    invalid = original + 'export type ArticleStatus = "draft";\n'
    corrected = original + 'export type { ArticleStatus } from "./base";\n'
    fixes = []

    def worker(role, root, task, read_only):
        if role == "reviewer-base":
            assert read_only
            if task.startswith("## Review again"):
                assert (root / barrel).read_text(encoding="utf-8") == corrected
                return "| F-n | Verdict | Evidence |\n| --- | --- | --- |\n| F-1 | ok | Re-export reaches the base type |"
            if introduces_violation == "review_repair":
                assert (root / barrel).read_text(encoding="utf-8") == original
                return ("## Findings\n| F-n | Units | Requirement/Design ID | Problem | Evidence |\n"
                        "| --- | --- | --- | --- | --- |\n| F-1 | U-1 | R-1 | Missing exported status type | Base diff |")
            assert (root / barrel).read_text(encoding="utf-8") == corrected
            return "none"
        assert role == "base"
        if "own_gate_failed" in task:
            assert f"{barrel} must contain only re-exports" in task
            assert "Gate log ``" not in task
            fixes.append(task)
            WRITE(root, "src/base.ts", f'export type ArticleStatus = "draft";\n// Repair {len(fixes)}\n')
            if len(fixes) == 2:
                WRITE(root, barrel, corrected)
            return "DONE"
        WRITE(root, "src/base.ts", "foundation\n")
        if introduces_violation == "initial" or "Missing exported status type" in task:
            WRITE(root, barrel, invalid)
        return "DONE"

    ctx = context(workspace, callback=worker, pause=True)
    result = flow.run_hoc_execution(ctx)
    assert result.status == "base_review_pending", result
    rejected = [row for row in events(ctx) if row.get("result") == "own_gate_failed"]
    assert len(rejected) == len(fixes) == 2
    assert all(row["agent_id"] == "base" and row["gate"]["stage"] == "G11" for row in rejected)
    assert (workspace[2] / barrel).read_text(encoding="utf-8") == corrected
    report = json.loads(record(ctx, "base_report_v1.json").read_bytes())
    assert report["gate_results"][-1]["ok"]
    if introduces_violation == "review_repair":
        assert report["recheck"]["verdicts"][0]["verdict"] == "ok"


def test_base_cannot_carry_an_invalid_barrel_past_the_gate_with_no_edits(workspace):
    def worker(role, root, task, read_only):
        assert role == "base"
        if "own_gate_failed" not in task:
            WRITE(root, fixtures.BARREL, 'export type ArticleStatus = "draft";\n')
        return "DONE"

    ctx = context(workspace, callback=worker, pause=True)
    result = flow.run_hoc_execution(ctx)
    assert result.status == "stopped" and "Base gate failed" in result.reason
    checks = [row for row in events(ctx) if row["type"] == "TurnChecked"]
    assert [row["result"] for row in checks] == ["own_gate_failed", "no_changes"]
    assert [row["gate"]["stage"] for row in checks] == ["G11", "G11"]
    assert not record(ctx, "base_report_v1.json").exists()


def test_base_g11_skips_a_barrel_unchanged_from_plan_approval(workspace):
    _, _, h, _ = workspace
    existing = 'export type Legacy = "draft";\n'
    approved = COMMIT(h, fixtures.BARREL, existing)
    ctx = replace(context(workspace, pause=True), approval_commit=approved)
    result = flow.run_hoc_execution(ctx)
    assert result.status == "base_review_pending", result
    assert (h / fixtures.BARREL).read_text(encoding="utf-8") == existing


def test_base_g11_blocks_a_replayed_report_with_a_previously_unchecked_barrel(workspace, monkeypatch):
    def worker(role, root, task, read_only):
        if role == "base":
            WRITE(root, fixtures.BARREL, 'export type ArticleStatus = "draft";\n')
        return None

    ctx = context(workspace, callback=worker, pause=True)
    report_path = record(ctx, "base_report_v1.json")
    write_json = ctx.store._write_json

    def interrupt(path, data):
        if path == report_path:
            raise KeyboardInterrupt
        write_json(path, data)

    with monkeypatch.context() as earlier:
        earlier.setattr(flow.git, "barrel_gate", lambda *_: None)
        earlier.setattr(ctx.store, "_write_json", interrupt)
        with pytest.raises(KeyboardInterrupt):
            flow.run_hoc_execution(ctx)
    assert [role for role, _, _ in ctx.worker.calls] == ["base", "reviewer-base"]
    result = flow.run_hoc_execution(ctx)
    assert result.status == "stopped"
    assert result.reason == f"G11: {fixtures.BARREL} must contain only re-exports"
    assert not report_path.exists()
    assert [role for role, _, _ in ctx.worker.calls] == ["base", "reviewer-base"]


def test_protocol_failure_after_one_format_retry_stops_without_a_commit(workspace):
    def worker(role, root, task, read_only):
        if role == "agent-1":
            if not task.startswith("Format-only"):
                WRITE(root, "src/a.ts", "draft\n")
            return "invalid completion"
        return None

    ctx = context(workspace, mode="a", callback=worker)
    result = execute(ctx)
    assert result.status == "stopped" and result.agent == "agent-1"
    assert "Turn protocol error" in result.reason
    inventoried = [row for row in events(ctx) if row["type"] == "TurnMeasured" and row["agent_id"] == "agent-1"]
    assert [row["format_only"] for row in inventoried] == [False, True]
    assert len({row["session_id"] for row in inventoried}) == 1
    assert not any(row["type"] == "MergeStarted" for row in events(ctx))
    assert (ctx.worktrees.root(1) / "src/a.ts").exists()


@pytest.mark.parametrize("always_fail", [False, True])
def test_own_gate_fix_precedes_next_group_and_obeys_budget(workspace, always_fail):
    _, _, h, _ = workspace

    def worker(role, root, task, read_only):
        if role == "agent-1" and task_group(task) == "G-1":
            repair = task.startswith("# Fix")
            if repair:
                assert "own_gate_failed" in task and "already merged the latest H" not in task
            phase = sum(1 for name, _, _ in ctx.worker.calls if name == role)
            WRITE(root, "src/a.ts", f"{'bad' if not repair or always_fail else 'good'} {phase}\n")
            return "DONE"
        return None

    def gate(**options):
        def check(root):
            candidate = root / "src/a.ts"
            return RED if root != h and candidate.is_file() and candidate.read_text().startswith("bad") else GREEN
        return check

    ctx = context(workspace, mode="a", callback=worker, gate=gate)
    result = execute(ctx)
    calls = [task_group(task) for role, task, _ in ctx.worker.calls if role == "agent-1"]
    if always_fail:
        assert result.status == "stopped" and "budget" in result.reason and result.agent == "agent-1"
        assert calls == ["G-1", "G-1", "G-1"]
    else:
        assert result.status == "wave_done", result
        assert calls == ["G-1", "G-1", "G-2", "G-3"]


def test_owner_resume_gives_an_agent_its_fix_budget_back(workspace):
    _, _, h, _ = workspace
    fixed = []

    def worker(role, root, task, read_only):
        if role == "agent-1" and task_group(task) == "G-1":
            phase = sum(1 for name, _, _ in ctx.worker.calls if name == role)
            WRITE(root, "src/a.ts", f"{'good' if fixed else 'bad'} {phase}\n")
            return "DONE"
        return None

    def gate(**options):
        def check(root):
            candidate = root / "src/a.ts"
            return RED if root != h and candidate.is_file() and candidate.read_text().startswith("bad") else GREEN
        return check

    ctx = context(workspace, mode="a", callback=worker, gate=gate)
    first = execute(ctx)
    assert first.status == "stopped" and "budget" in first.reason and first.agent == "agent-1"
    fixed.append(True)  # the Harness defect behind the spent budget is fixed
    journal.resume_after_stop(ctx.store, ctx.run_id, reason="defect fixed")
    # r4 2026-12-03: fix turns spent before an owner resume must not stop the agent again at once
    assert flow.run_hoc_execution(ctx).status == "wave_done"


def test_interaction_fix_syncs_h_and_carries_later_commit(workspace):
    _, _, h, _ = workspace

    def worker(role, root, task, read_only):
        if role == "agent-1" and task_group(task) == "G-1":
            wait_for(lambda: (h / "src/b.ts").is_file())
            if task.startswith("# Fix"):
                assert "integration_gate_failed" in task and "merged the latest H" in task
                assert (root / "src/b.ts").is_file() and (root / "src/c.ts").is_file()
                WRITE(root, "src/a.ts", "fixed\n")
            else:
                WRITE(root, "src/a.ts", "bad together\n")
            return "DONE"
        return None

    def gate(**options):
        def check(root):
            a = root / "src/a.ts"
            if root == h and a.is_file() and a.read_text().startswith("bad"):
                wait_for(lambda: any(event["type"] == "TurnChecked" and event.get("groups") == ["G-3"]
                                     for event in events(ctx)))
                return RED
            return GREEN
        return check

    ctx = context(workspace, callback=worker, gate=gate)
    result = execute(ctx)
    assert result.status == "wave_done", result
    history = events(ctx)
    failed = next(event for event in history if event.get("result") == "integration_gate_failed")
    assert failed["suspects"]
    assert failed["held"]
    fixed = next(event for event in history if event["type"] == "MergeFinished" and event.get("carried"))
    assert {failed["sha"], *failed["held"]} <= set(fixed["carried"])


@pytest.mark.parametrize("resolved", [True, False])
def test_preexisting_g11_allows_one_repair_without_charging_an_exhausted_budget(workspace, monkeypatch, resolved):
    _, _, h, _ = workspace
    barrel = fixtures.BARREL
    existing = 'export { base } from "./base";\nexport type ArticleStatus = "draft";\n'
    COMMIT(h, barrel, existing)
    monkeypatch.setattr(journal, "_FIX_BUDGET", 1)
    monkeypatch.setattr(wave, "_FIX_BUDGET", 1)
    monkeypatch.setattr(qa_stage, "_FIX_BUDGET", 1)
    monkeypatch.setattr(ux_stage, "_FIX_BUDGET", 1)

    def worker(role, root, task, read_only):
        if role != "agent-1" or task_group(task) != "G-1":
            return None
        if "integration_gate_failed" in task:
            assert "already present on H" in task and barrel in task
            WRITE(root, "src/a.ts", 'export type ArticleStatus = "draft";\n')
            if resolved:
                WRITE(root, barrel, 'export { base } from "./base";\nexport type { ArticleStatus } from "./a";\n')
        elif "own_gate_failed" in task:
            WRITE(root, "src/a.ts", "ready\n")
        else:
            WRITE(root, "src/a.ts", "bad\n")
            WRITE(root, barrel, existing + 'export { a } from "./a";\n')
        return "DONE"

    def gate(**options):
        def check(root):
            path = root / "src/a.ts"
            return RED if path.is_file() and path.read_text(encoding="utf-8") == "bad\n" else GREEN
        return check

    ctx = context(workspace, mode="a", callback=worker, gate=gate)
    result = execute(ctx)
    history = events(ctx)
    repairs = [row for row in history if row["type"] == "TurnStarted" and row["agent_id"] == "agent-1"
               and row["turn_kind"] == "fix"]
    assert [row["fix"] for row in repairs] == [True, False]
    failure = next(row for row in history if row["type"] == "MergeFinished" and row["result"] == "integration_gate_failed")
    assert failure["preexisting_gate"] == {"head": failure["integration_head"], "files": [barrel]}
    assert repairs[-1]["fix_packet"]["preexisting_gate"] == failure["preexisting_gate"]
    after_replay = flow._Execution(ctx)
    assert after_replay._state(after_replay.actors["agent-1"])["groups"][0]["fix_attempts"] == 1
    if resolved:
        assert result.status == "wave_done", result
    else:
        assert result.status == "stopped" and "Pre-existing G11" in result.reason


@pytest.mark.parametrize("foreign_edit", [False, True])
def test_conflict_is_kept_and_rechecked_against_h(workspace, foreign_edit):
    _, _, h, _ = workspace
    approved = plan()
    approved["groups"][0]["files"].append("src/shared.ts")
    approved["groups"][1]["files"].append("src/shared.ts")

    def worker(role, root, task, read_only):
        if role == "agent-2":
            WRITE(root, "src/shared.ts", "from H\n")
        if role != "agent-1" or task_group(task) != "G-1":
            return None
        if not task.startswith("# Fix"):
            wait_for(lambda: (h / "src/b.ts").is_file())
            WRITE(root, "src/shared.ts", "agent change\n")
        else:
            assert GIT(root, "rev-parse", "--verify", "MERGE_HEAD")
            if "scope_rejected" in task:
                assert "parallel" in task and "src/b.ts" in task
                WRITE(root, "src/b.ts", "b\n")
            else:
                assert "<<<<<<<" in (root / "src/shared.ts").read_text()
                WRITE(root, "src/shared.ts", "resolved\n")
                if foreign_edit:
                    WRITE(root, "src/b.ts", "overwritten\n")
        return "DONE"

    ctx = context(workspace, approved=approved, callback=worker)
    result = execute(ctx)
    assert result.status == "wave_done", result
    assert (h / "src/shared.ts").read_text() == "resolved\n"
    assert (h / "src/b.ts").read_text() == "b\n"
    rejected = [event for event in events(ctx) if event.get("result") == "scope_rejected"]
    assert len(rejected) == int(foreign_edit)
    if foreign_edit:
        assert rejected[0]["causes"][0]["cause"] == "parallel"


@pytest.mark.parametrize("outcome", ["parallel", "accepted", "rejected", "protected_path"])
def test_scope_review_policy(workspace, outcome):
    outside = {"parallel": "src/b.ts", "protected_path": "playwright.config.ts"}.get(outcome, "src/new.ts")

    def worker(role, root, task, read_only):
        if role == "reviewer-scope-agent-1":
            assert outcome in {"accepted", "rejected"} and read_only
            assert "| src/new.ts | unowned | none | Needed by U-2 |" in task and "+temporary" in task
            verdict = "accept" if outcome == "accepted" else "reject"
            return f"| File | Verdict | Reason |\n| --- | --- | --- |\n| src/new.ts | {verdict} | Scope review reason |"
        if role != "agent-1":
            return None
        if "Out-of-scope reasons" in task:
            return "## Out of scope\n\n| File | Why |\n| --- | --- |\n| src/new.ts | Needed by U-2 |\n\nDONE"
        if task_group(task) == "G-1":
            if task.startswith("# Fix"):
                detail = outcome if outcome in {"parallel", "protected_path"} else "Scope review reason"
                assert detail in task
                (root / outside).unlink()
                return "DONE"
            WRITE(root, "src/a.ts", "a\n")
            WRITE(root, outside, "temporary\n")
            if outcome == "protected_path":
                return ("## Out of scope\n| File | Why |\n| --- | --- |\n"
                        f"| {outside} | Claimed by the worker |\nDONE")
            return "DONE"
        if outcome == "accepted":
            assert "src/new.ts" + chr(96) + " (extended)" in task
        return None

    ctx = context(workspace, callback=worker)
    result = execute(ctx)
    assert result.status == "wave_done", result
    history = events(ctx)
    assert sum(event["type"] == "ScopeExtended" for event in history) == int(outcome == "accepted")
    assert sum(event["type"] == "TurnMeasured" and event["turn_kind"] == "reasons" for event in history) == (
        0 if outcome in {"parallel", "protected_path"} else 1
    )
    rejected = [event for event in history if event.get("result") == "scope_rejected"]
    if outcome != "accepted":
        cause = "review_rejected" if outcome == "rejected" else outcome
        assert rejected[0]["causes"][0]["cause"] == cause
    if outcome == "protected_path":
        assert not any(role.startswith("reviewer-scope") for role, _, _ in ctx.worker.calls)
        assert not (workspace[2] / outside).exists()


def test_base_may_extend_into_a_later_task_which_keeps_its_file(workspace):
    _, _, h, _ = workspace

    def worker(role, root, task, read_only):
        if role == "base":
            if "Out-of-scope reasons" in task:
                return "## Out of scope\n\n| File | Why |\n| --- | --- |\n| src/b.ts | The base type breaks it |\n\nDONE"
            assert "No agent has started yet" in task
            WRITE(root, "src/base.ts", "foundation\n")
            WRITE(root, "src/b.ts", "adapted by base\n")
            return "DONE"
        if role == "reviewer-scope-base":
            assert read_only and "| src/b.ts | shared | G-2 |" in task
            return "| File | Verdict | Reason |\n| --- | --- | --- |\n| src/b.ts | accept | Keeps the gate green |"
        if role == "agent-2":
            assert "`src/b.ts`" in task.split("## Write scope", 1)[1].split("## Existing tests", 1)[0]
            assert (root / "src/b.ts").read_text(encoding="utf-8") == "adapted by base\n"
        return None

    ctx = context(workspace, callback=worker)
    result = execute(ctx)
    assert result.status == "wave_done", result
    history = events(ctx)
    assert [event["agent_id"] for event in history if event["type"] == "ScopeExtended"] == ["base"]
    assert not [event for event in history if event.get("result") == "scope_rejected"]
    assert (h / "src/b.ts").read_text(encoding="utf-8") == "b\n"


def test_turn_check_fixes_scope_reasons_before_agents_submit(workspace):
    def worker(role, root, task, read_only):
        if role == "base":
            self_check(root, task, "Finished!", issue="expected DONE or BLOCKED")
            self_check(root, task, "BLOCKED: src/base.ts required", issue="inside the turn scope")
            self_check(root, task, "DONE")
        elif role == "reviewer-scope-agent-1":
            assert read_only
            return "| File | Verdict | Reason |\n| --- | --- | --- |\n| src/new.ts | accept | Needed by U-2 |"
        elif role == "agent-1" and task_group(task) == "G-1":
            WRITE(root, "src/a.ts", "a\n")
            WRITE(root, "src/new.ts", "needed\n")
            table = "## Out of scope\n| File | Why |\n| --- | --- |\n| src/new.ts | Needed by U-2 |\nDONE"
            self_check(root, task, table.replace("src/new.ts", "src/wrong.ts"), issue="do not match the actual changed files")
            self_check(root, task, table)
            return table
        return None

    ctx = context(workspace, callback=worker)
    assert execute(ctx).status == "wave_done"
    assert not any(row.get("turn_kind") == "reasons" for row in events(ctx))
    assert GIT(workspace[2], "ls-files", "docs/sdlc-local") == ""


@pytest.mark.parametrize("violation", ["blocked", "g13"])
def test_stop_drains_inflight_turn_without_starting_another_job(workspace, violation):
    entered = threading.Barrier(2)

    def worker(role, root, task, read_only):
        if role not in {"agent-1", "agent-2"}:
            return None
        entered.wait(12)
        if role == "agent-1":
            if violation == "blocked":
                return "BLOCKED: src/unplanned.ts dependency"
            return answer(role, "DONE", outside=("../another-project.ts",))
        wait_for(lambda: any(event["agent_id"] == "agent-1" and event["type"] == "TurnStopped" for event in events(ctx)))
        return None

    ctx = context(workspace, callback=worker)
    result = execute(ctx)
    assert result.status == "stopped" and result.agent == "agent-1"
    assert ("BLOCKED" if violation == "blocked" else "G13") in result.reason
    history = events(ctx)
    assert not any(event["type"] == "MergeStarted" for event in history)
    assert any(event["type"] == "TurnChecked" and event["agent_id"] == "agent-2" for event in history)


def test_owner_resume_after_a_blocked_base_runs_the_base_again(workspace):
    calls = []

    def worker(role, root, task, read_only):
        if role == "base":
            calls.append(task)
            if len(calls) == 1:
                return "BLOCKED: src/unplanned.ts the runner could not start"
        return None

    ctx = context(workspace, mode="a", callback=worker)
    first = flow.run_hoc_execution(ctx)
    assert first.status == "stopped" and first.agent == "base" and "BLOCKED" in first.reason
    journal.resume_after_stop(ctx.store, ctx.run_id, reason="environment fixed")
    # r4 2026-12-03: the base stayed "stopped" after the resume and the flow claimed a spent fix budget
    assert flow.run_hoc_execution(ctx).status == "base_done"
    assert len(calls) == 2


def test_resume_interrupted_turn_reuses_role_and_worktree(workspace):
    def worker(role, root, task, read_only):
        if role == "agent-1" and task_group(task) == "G-1":
            assert task.startswith(shared._INTERRUPT)
            assert (root / "src/a.ts").read_text() == "partial\n"
        return None

    ctx = context(workspace, mode="a", callback=worker)
    assert flow.run_hoc_execution(ctx).status == "base_done"
    state = flow._Execution(ctx)
    state._sync_agents()
    state._save(wave_prepared=True)
    state._start(state.actors["agent-1"], ["G-1"], "group")
    WRITE(ctx.worktrees.root(1), "src/a.ts", "partial\n")
    result = flow.run_hoc_execution(ctx)
    assert result.status == "wave_done", result
    assert len([row for row in events(ctx) if row["type"] == "TurnStarted" and row["groups"] == ["G-1"]]) == 1
    assert any(row.get("session_id") == "session-agent-1" for row in events(ctx))


@pytest.mark.parametrize("pending_merge", [False, True])
def test_resume_interrupted_merge_goes_back_to_last_green_and_requeues(workspace, pending_merge):
    _, _, h, _ = workspace
    ctx = context(workspace, mode="a")
    assert flow.run_hoc_execution(ctx).status == "base_done"
    state = flow._Execution(ctx)
    state._sync_agents()
    state._save(wave_prepared=True)
    actor = state.actors["agent-1"]
    started, inbox = state._start(actor, ["G-1"], "group")
    state._receive_turn(actor, started, state._turn_job(actor, started, inbox))
    ticket, _ = state.queue.take()
    green = GIT(h, "rev-parse", "HEAD")
    state._append(actor, "MergeStarted", sha=ticket.sha, integration_head=green)
    flags = ["--no-commit"] if pending_merge else []
    GIT(h, "merge", "--no-ff", "--no-edit", *flags, ticket.sha)
    result = flow.run_hoc_execution(ctx)
    assert result.status == "wave_done", result
    attempts = [row for row in events(ctx) if row["type"] == "MergeStarted" and row["sha"] == ticket.sha]
    assert len(attempts) == 2 and all(row["integration_head"] == green for row in attempts)
    assert GIT(h, "status", "--porcelain") == ""


def test_q5_uses_the_workspace_owning_the_pinned_trigger(workspace, monkeypatch):
    _, _, h, _ = workspace
    package = "packages/storage"
    trigger = f"{package}/schema.prisma"
    COMMIT(h, f"{package}/package.json", '{"name":"arbitrary-name"}\n')
    monkeypatch.setattr(turns, "resolve_verification_preparation_specs", lambda *a, **k: [
        type("Preparation", (), {"preparation_id": "generated_source_setup", "trigger_path": trigger})(),
    ])
    approved = plan()
    approved["base"]["files"].append(trigger)
    approved["groups"][0]["files"].append(f"{package}/repository.ts")
    gate_calls = []

    def gate(*, extra_stage_ids):
        def check(root):
            gate_calls.append((root, extra_stage_ids))
            return GREEN
        return check

    def worker(role, root, task, read_only):
        if role == "base":
            WRITE(root, trigger, "schema\n")
        elif role == "agent-1" and task_group(task) == "G-1":
            WRITE(root, f"{package}/repository.ts", "data\n")
        return None

    ctx = context(workspace, mode="a", approved=approved, callback=worker, gate=gate)
    result = execute(ctx)
    assert result.status == "wave_done", result
    assert [extra for root, extra in gate_calls if root == h] == [turns._DB_STAGES, turns._DB_STAGES, (), ()]
    assert all(not extra for root, extra in gate_calls if root != h)
