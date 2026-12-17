"""N3-A checks, replay, and parallel Design wiring with fake Codex turns."""

from dataclasses import replace
from contextlib import contextmanager, nullcontext
import base64
import json
import os
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from sdlc_harness.application import ApplicationCommand, ApplicationReadService, ApplicationService
from sdlc_harness.application.action_specs import ACTION_SPECS
from sdlc_harness.core.config import load_settings
from sdlc_harness.workers.phase import pin_phase_worker
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.events import EventStore, emit_current
from sdlc_harness.cli import build_parser, command_from_args
from sdlc_harness.workers.answers import LlmCompletion
from sdlc_harness.workers.codex import CodexTurn
from sdlc_harness.workflows.retirement import CURRENT_CONTRACT_PINS
from sdlc_harness.profiles import build_profile_snapshot
from sdlc_harness.storage import RuntimeStore
from sdlc_harness.workflows.acceptance import lane as lane
from sdlc_harness.workflows.design import flow as design
from sdlc_harness.workflows.design import workflow as hoc_design
from sdlc_harness.workflows.plan import workflow as hoc_plan
from sdlc_harness.workflows.acceptance import runtime as acceptance_runtime
from sdlc_harness.workflows.acceptance import repair_check as repair_check
from sdlc_harness.workflows.acceptance import stage as sa
from sdlc_harness.workflows.acceptance.checks import parse_addendum, parse_checks, parse_review
from sdlc_harness.workflows.acceptance.self_check import check_adapter, check_api_adapter, check_tests
from tests.workspaces.test_agent_worktrees import git as git_command
from tests.workspaces import test_agent_worktrees as worktree_fixtures

workspace = worktree_fixtures.workspace

RUN = "run_acceptance_1"
APPROVED = b"# Approved Requirement\r\n\r\n- AC-1 The request can be accepted.\r\n"
CHECK = "- AC-1.1 [api] Given an authorized visitor; When they send the request; Then it is accepted"
ADDENDUM = "Q-1 (agent decision, acceptance) | AC-1.1 | Scope of a request | One request | AC-1 describes one request\r\n"
PASS = (
    "Reviewed against the approved text.\n\n| Check | Verdict | Problem |\n| --- | --- | --- |\n"
    "| AC-1.1 | faithful | |\n\n| AC | Missing outcome |\n| --- | --- |\n"
)
FINDINGS = PASS.replace("faithful | |", "adds | Drop the incidental detail |").replace(
    "| AC | Missing outcome |\n| --- | --- |\n",
    "| AC | Missing outcome |\n| --- | --- |\n| AC-1 | Include acceptance of the request |\n",
)
TEST_PASS = "| Check | Verdict | Problem |\n| --- | --- | --- |\n| AC-1.1 | tested | |\n"
TEST_FINDING = TEST_PASS.replace("tested | |", "over_specified | Remove the extra expectation |")
SOURCE = """import { test, expect, qaStep } from './harness';
import { app } from './adapter';
test('accepted', async () => {
  await qaStep(['AC-1.1'], 'api', 'accepts the request', async () => {
    expect(await app.createDraft('owner')).toBe(true);
  });
});
"""
ADAPTER = "export interface AcceptanceApp { /** Returns whether the draft was accepted. */ createDraft(user: string): Promise<boolean>; }\n"
API = """import { requestApi } from '../transport';
export const api = {
  async createDraft(user: string) {
    const result = await requestApi('POST', '/articles', { data: { user } });
    return result.status === 201;
  },
};
"""
HONEST = "| Action | Verdict | Problem |\n| --- | --- | --- |\n| createDraft | honest | |\n"
HOLDS = TEST_PASS.replace("tested", "already_holds_ok")
TRIAGE = "| Check | Verdict | Problem | Unit |\n| --- | --- | --- | --- |\n"


@pytest.fixture
def rig(tmp_path, monkeypatch):
    if not shutil.which("git"):
        pytest.skip("git is required")
    runtime = tmp_path / "runtime"
    settings = load_settings(root=tmp_path, runtime_root=runtime, overrides={
        "SDLC_ACCEPTANCE_LANE": "on", "SDLC_ACCEPTANCE_TURN_TIMEOUT": "4200",
    })
    store = RuntimeStore(repo_root=tmp_path, runtime_root=runtime)
    trace = store.write_json_artifact(RUN, "requirement_trace_v1.json", {"acceptance_criteria": [{"id": "AC-1"}]})
    requirement = store.artifact_path(RUN, "requirement.md")
    requirement.write_bytes(APPROVED)
    approved = {"requirement_trace": store.relative(trace), "requirement_markdown": store.relative(requirement)}
    pins = {**lane.pin_lane(settings, store, RUN, approved), "target": 0}
    store.write_state({
        "run_id": RUN, "status": "design_investigating", "current_phase": "design_investigating",
        "requirement_opencode_flow": "markdown_first_v3", "phase_worker_config": pin_phase_worker(settings),
        **CURRENT_CONTRACT_PINS,
        "profile_snapshot": build_profile_snapshot(
            project_profile_id="typescript_fullstack_v1", target_remote="local-target", target_base_branch="main",
        ).to_dict(),
        "approved_artifacts": approved, "acceptance_lane_config": pins, "acceptance_lane": lane.lane_state("queued"),
    })
    calls, constructors, timeouts = [], [], []
    result = SimpleNamespace(settings=settings, store=store, root=lane.lane_root(store, RUN),
                             calls=calls, constructors=constructors, timeouts=timeouts, replies=[],
                             approved=approved, pins=pins)

    class Worker:
        def __init__(self, settings, **config):
            constructors.append(config)

        def turn(self, *, role, root, task, timeout, read_only, env=None):
            calls.append((role, read_only, task))
            timeouts.append((role, timeout))
            assert root == result.root and (root / ".git").is_dir()
            assert (root / "requirement.md").read_bytes() == APPROVED
            if role == "acceptance-adapter":
                assert env[acceptance_runtime.API_ORIGIN] == "http://127.0.0.1:45000"
            if (root / "repair_check.py").exists():
                assert role == "acceptance" and "python repair_check.py AC-n.k" in task
            elif env:
                assert "SDLC_ACCEPTANCE_REPAIR_TOKEN" not in env
            action = result.replies.pop(0)
            if callable(action):
                action = action(root, task)
            if isinstance(action, CodexTurn):
                return action
            return CodexTurn(LlmCompletion(action, finish_reason="stop"), "session-" + role, (), ())

    monkeypatch.setattr(lane, "CodexWorker", Worker)
    return result


def write_checks(text=CHECK, *, addendum=None):
    def write(root, prompt):
        (root / "checks.md").write_bytes((text + "\n").encode())
        if addendum is not None:
            (root / "addendum.md").write_bytes(addendum.encode())
        return "DONE"
    return write


def run(rig, *, through_cli=False, reason=None):
    if through_cli:
        args = build_parser().parse_args(["acceptance-lane", "--run-id", RUN,
                                         "--runtime-root", str(rig.store.runtime_root),
                                         *(["--resume", "--reason", reason] if reason else [])])
        return ApplicationService(root=rig.store.repo_root).execute(command_from_args(args))["acceptance_lane"]
    return lane.run_lane(rig.settings, run_id=RUN, resume=bool(reason), reason=reason)["acceptance_lane"]


@pytest.mark.parametrize("through_cli", [False, True])
def test_lane_turn_event_has_its_own_phase(rig, through_cli):
    def write(root, task):
        emit_current(category="llm", event_type="codex_call_completed", message="Codex call completed.",
                     data={"role": "acceptance"})
        return write_checks()(root, task)

    rig.replies[:] = [write, PASS]
    assert run(rig, through_cli=through_cli)["status"] == "completed"
    events = EventStore(runtime_root=rig.store.runtime_root).read(run_id=RUN)["events"]
    turn, = [row for row in events if row["type"] == "codex_call_completed"]
    assert (turn["phase"], turn["status"], turn["data"]["role"]) == ("acceptance_lane", "running", "acceptance")


def self_check(root, *args, answer=None):
    return subprocess.run([sys.executable, "self_check.py", *args], cwd=root, input=answer,
                          encoding="utf-8", capture_output=True)


def enable_tests(rig):
    state = rig.store.read_state(RUN)
    state["acceptance_lane_config"]["target"] = 1
    rig.store.write_state(state)


def write_tests(root, task, *, source=SOURCE, adapter=ADAPTER):
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests/ac-1.acc.ts").write_text(source, encoding="utf-8")
    (root / "adapter.d.ts").write_text(adapter, encoding="utf-8")
    return "DONE"


@pytest.mark.parametrize("tamper", [False, True])
def test_step_one_reads_pinned_baseline_facts_and_reuses_them_after_resume(rig, monkeypatch, tamper):
    base_sha = "a" * 40
    state = rig.store.read_state(RUN)
    state["acceptance_lane_config"] = {
        **lane.pin_lane(rig.settings, rig.store, RUN, rig.approved, base_sha=base_sha), "target": 1,
    }
    rig.store.write_state(state)
    collected = []
    facts = {"schema": "acceptance_baseline_facts_v1", "base_sha": base_sha, "tables": {"User": ["username"]},
             "keys": [{"type": "primary", "table": "User", "columns": ["username"]}],
             "seed_accounts": [{"username": "alice"}], "routes": ["web /login"]}

    def collect(settings, store, run_id, state, sha):
        assert run_id == RUN and "acceptance_design" not in state
        collected.append(sha)
        return facts

    monkeypatch.setattr(lane, "collect_baseline_facts", collect)

    def check_facts(root, prompt):
        assert "baseline-facts.json" in prompt
        assert json.loads((root / "baseline-facts.json").read_bytes()) == facts

    def pause(root, prompt):
        check_facts(root, prompt)
        raise ValueError("Scripted failure after preparing facts")

    def write(root, prompt):
        check_facts(root, prompt)
        assert "expected behavior" in prompt
        return write_tests(root, prompt)

    def review(root, prompt):
        check_facts(root, prompt)
        return TEST_PASS

    rig.replies[:] = [write_checks(), PASS, pause]
    assert run(rig)["last_error"]["message"] == "Scripted failure after preparing facts"
    if tamper:
        (rig.root / "baseline-facts.json").write_text("{}", encoding="utf-8")
    rig.replies[:] = [write, review]
    result = run(rig, reason="retry step 1")
    assert collected == [base_sha]
    if tamper:
        assert result["status"] == "blocked" and "baseline facts changed" in result["last_error"]["message"]
        assert len(rig.replies) == 2
    else:
        assert result["status"] == "completed" and not rig.replies
        assert "baseline-facts.json" not in git_command(rig.root, "ls-files")


def test_collect_baseline_facts_uses_pinned_tree_and_seeded_database_without_api(tmp_path, monkeypatch):
    base_sha = "b" * 40
    state = {"run_id": RUN}
    settings = SimpleNamespace(target_repo_path=tmp_path / "canonical")
    snapshot = SimpleNamespace(base_sha=base_sha, project_profile_id="typescript_fullstack_v1",
                               resolved_component_roots=(("api", ("api",)), ("web", ("web",))))
    policy = SimpleNamespace(project_profile_id=snapshot.project_profile_id)
    for directory, name, text in (("api", "router.ts", "router.get('/articles', handler);"),
                                  ("web", "routes.tsx", "const route = <Route path='/login' />;")):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / name).write_text(text, encoding="utf-8")

    @contextmanager
    def worktree(canonical, sha, pinned_policy, run_id):
        assert (canonical, sha, pinned_policy, run_id) == (settings.target_repo_path, base_sha, policy, RUN)
        yield tmp_path

    actions = []
    admin_url = "postgresql://test@127.0.0.1:5432/test_baseline"
    columns = [{"table_name": "User", "column_name": name} for name in ("username", "email", "password")]
    keys = [{"table_name": "User", "key_type": "primary", "columns": ["username"]}]

    def record_stage(root, argv, env, **kwargs):
        actions.append((argv[0], env["DATABASE_URL"]))

    def execute(root, argv, env, **kwargs):
        query = argv[-1]
        url = env["SDLC_ACCEPTANCE_CATALOG_URL"]
        assert url == actions[2][1] != admin_url
        if query == acceptance_runtime._COLUMNS_SQL:
            rows = columns
        elif query == acceptance_runtime._KEYS_SQL:
            rows = keys
        else:
            assert query == 'SELECT "username", "email" FROM "public"."User" ORDER BY "username", "email"'
            rows = [{"username": "alice", "email": "alice@example.test"}]
        return SimpleNamespace(stdout=json.dumps(rows))

    ready = SimpleNamespace(stage_id="database_ready", argv=("ready",), fixed_env={}, cwd=".", timeout_seconds=1)
    seed = SimpleNamespace(stage_id="migrate_and_seed", argv=("migrate",), additional_argv=(("seed",),),
                           fixed_env={}, cwd=".", timeout_seconds=1)
    monkeypatch.setattr(acceptance_runtime, "read_profile_snapshot", lambda *a, **kw: snapshot)
    monkeypatch.setattr(acceptance_runtime, "verification_stage_policy_from_snapshot", lambda *a, **kw: policy)
    monkeypatch.setattr(acceptance_runtime, "resolve_verification_stage_specs", lambda *a, **kw: [ready, seed])
    monkeypatch.setattr(acceptance_runtime, "seed_argv", lambda *a, **kw: ["seed"])
    monkeypatch.setattr(acceptance_runtime, "run_scoped_env", lambda run_id: {"DATABASE_URL": admin_url})
    monkeypatch.setattr(acceptance_runtime, "_baseline_worktree", worktree)
    monkeypatch.setattr(acceptance_runtime, "_database", lambda root, url, action, template, name: actions.append((action, name)))
    monkeypatch.setattr(acceptance_runtime, "_must_run", record_stage)
    monkeypatch.setattr(acceptance_runtime, "_execute", execute)
    monkeypatch.setattr(acceptance_runtime.subprocess, "Popen", lambda *a, **kw: pytest.fail("facts must not start the API"))

    monkeypatch.setattr(acceptance_runtime, "prepare_blind_compiler", lambda root, modules: None)
    facts = acceptance_runtime.collect_baseline_facts(settings, SimpleNamespace(run_dir=lambda _: tmp_path), RUN, state, base_sha)
    assert facts == {"schema": "acceptance_baseline_facts_v1", "base_sha": base_sha,
                     "tables": {"User": ["username", "email", "password"]}, "keys": keys,
                     "seed_accounts": [{"username": "alice", "email": "alice@example.test"}],
                     "routes": ["GET /articles", "web /login"]}
    assert [action for action, _ in actions] == ["ready", "fresh", "migrate", "seed", "drop"]
    assert actions[1][1] == actions[-1][1]


@pytest.mark.parametrize("markdown", [
    "",
    CHECK + "\n" + CHECK,
    CHECK.replace("AC-1", "AC-2"),
    CHECK.replace("[api]", "[unit]"),
    CHECK.replace("When they send the request; ", ""),
    CHECK + " Allowed: one",
    CHECK + "\n" + CHECK.replace("AC-1.1", "AC-1.2").replace("they send the request", " "),
])
def test_checks_reject_invalid_shape(markdown):
    with pytest.raises(ValueError):
        parse_checks(markdown, {"AC-1"})


def test_checks_allow_light_markdown_framing_and_preserve_approved_literals():
    text = (
        "# Approved checks\n\n* `AC-1.1` [web] [timing] Given a pending save; When it is submitted twice; "
        "Then the page shows `saved`\n  Allowed: a single receipt | an existing receipt\n"
        "\n2. AC-2.1 [data] Given a request; When accepted; Then one row exists\n"
    )
    one, two = parse_checks(text, {"AC-1", "AC-2"})
    assert one == {"id": "AC-1.1", "ac_id": "AC-1", "layer": "web", "timing": True, "given": "a pending save",
                   "when": "it is submitted twice", "then": "the page shows `saved`",
                   "allowed": ["a single receipt", "an existing receipt"]}
    assert two["layer"] == "data" and not two["timing"] and not two["allowed"]
    with pytest.raises(ValueError, match="Missing checks for AC-3"):
        parse_checks(text, {"AC-1", "AC-2", "AC-3"})
    assert parse_addendum(ADDENDUM, {"AC-1.1"})[0]["id"] == "Q-1"


def test_reviewer_parser_requires_complete_known_verdicts_and_reads_missing_outcomes():
    assert parse_review(PASS, {"AC-1.1"}, {"AC-1"}) == []
    assert parse_review(FINDINGS, {"AC-1.1"}, {"AC-1"}) == [
        {"check": "AC-1.1", "verdict": "adds", "problem": "Drop the incidental detail"},
        {"ac_id": "AC-1", "verdict": "drops", "problem": "Include acceptance of the request"},
    ]
    with pytest.raises(ValueError, match="missing outcomes table"):
        parse_review(PASS.replace("Missing outcome", "Missing outcomes"), {"AC-1.1"}, {"AC-1"})
    with pytest.raises(ValueError, match="Unknown AC"):
        parse_review(FINDINGS.replace("| AC-1 |", "| AC-2 |"), {"AC-1.1"}, {"AC-1"})


@pytest.mark.parametrize(("mode", "ids", "answer", "wrong", "error"), [
    ("checks-review", [["AC-1.1"], ["AC-1"]], FINDINGS, ("| AC-1 |", "| AC-2 |"), "Unknown AC"),
    ("tests-review", [["AC-1.1"]], TEST_PASS, ("AC-1.1", "AC-2.1"), "AC-2.1"),
    ("adapter-honesty", [["createDraft"]], HONEST, ("createDraft", "deleteDraft"), "deleteDraft"),
    ("baseline-review", [["AC-1.1"]], HOLDS, ("already_holds_ok", "tested"), "Invalid reviewer verdict"),
    ("triage", [["AC-1.1"], ["U-2"]], TRIAGE + "| AC-1.1 | product | Missing outcome | U-2 |",
     ("U-2", "U-3"), "Invalid product owner"),
    ("decision-review", [["AC-1.1"]], TEST_PASS.replace("tested", "faithful"), ("AC-1.1", "AC-2.1"), "AC-2.1"),
])
def test_reviewer_self_check_reads_stdin_with_the_staged_ids(rig, mode, ids, answer, wrong, error):
    active = lane._Lane(rig.settings, rig.store, RUN, rig.pins)
    active.root.mkdir(parents=True, exist_ok=True)
    active._initialize()
    active._stage_check_input(mode, arguments=ids)
    result = self_check(rig.root, mode, "--review", "-", answer=answer)
    assert (result.returncode, result.stdout, result.stderr) == (0, "OK\n", "")
    result = self_check(rig.root, mode, "--review", "-", answer=answer.replace(*wrong))
    assert result.returncode == 1 and error in result.stdout and not result.stderr


def test_reviewer_retries_only_the_format_in_the_same_session(rig):
    def malformed(root, prompt):
        assert "'@ | python self_check.py checks-review --review -" in prompt
        assert "| AC | Missing outcome |" in prompt and "answer only when it prints OK" in prompt
        return PASS.replace("Missing outcome", "Missing outcomes")

    def corrected(root, prompt):
        assert "Format-only retry. Keep your verdicts." in prompt
        assert "Expected exactly one verdict table and one missing outcomes table" in prompt
        result = self_check(root, "checks-review", "--review", "-", answer=PASS)
        assert (result.returncode, result.stdout) == (0, "OK\n")
        return PASS

    rig.replies[:] = [write_checks(), malformed, corrected]
    assert run(rig)["status"] == "completed"
    assert [call[:2] for call in rig.calls] == [("acceptance", False), ("acceptance-reviewer", True),
                                              ("acceptance-reviewer", True)]
    rows = lane._journal(rig.root)
    retry, = [row for row in rows if row["type"] == "ReviewerFormatRetry"]
    reviewed, = [row for row in rows if row["type"] == "Reviewed"]
    assert retry["session_id"] == "session-acceptance-reviewer" and reviewed["findings"] == []


def test_acceptance_turn_timeout_config(tmp_path, monkeypatch):
    key = "SDLC_ACCEPTANCE_TURN_TIMEOUT"
    monkeypatch.delenv(key, raising=False)
    assert load_settings(root=tmp_path).acceptance_turn_timeout == 3600
    for value in (600, 7200):
        assert load_settings(root=tmp_path, overrides={key: str(value)}).acceptance_turn_timeout == value
    for invalid in ("599", "7201", "soon"):
        with pytest.raises(HarnessError, match=key):
            load_settings(root=tmp_path, overrides={key: invalid})


@pytest.mark.parametrize(("reason", "limit", "elapsed"), [("slow", 4200, 1801), ("timeout", 600, 600)])
def test_turn_alert_records_slow_and_timed_out_turns(rig, monkeypatch, reason, limit, elapsed):
    state = rig.store.read_state(RUN)
    state["acceptance_lane_config"]["turn_timeout"] = limit
    rig.store.write_state(state)
    ticks = iter([0, elapsed, elapsed + 1, elapsed + 2])
    monkeypatch.setattr(lane, "monotonic", lambda: next(ticks))

    def timeout(root, prompt):
        raise subprocess.TimeoutExpired(["codex"], limit)

    rig.replies[:] = [timeout] if reason == "timeout" else [write_checks(), PASS]
    result = run(rig)
    assert result["status"] == ("blocked" if reason == "timeout" else "completed")
    alert, = [row for row in lane._journal(rig.root) if row["type"] == "TurnAlert"]
    assert {key: alert[key] for key in ("role", "step", "minutes", "reason", "limit_seconds")} == {
        "role": "acceptance", "step": 0, "minutes": round(elapsed / 60, 3), "reason": reason, "limit_seconds": limit,
    }


def test_cli_uses_pinned_workers_and_replays_one_finished_commit(rig):
    assert ACTION_SPECS["acceptance_lane"]["command"] == "acceptance-lane"
    assert rig.pins["model"] == "gpt-6-luna" and rig.pins["effort"] == "max"
    assert rig.pins["reviewer_model"] == "gpt-6-sol" and rig.pins["reviewer_effort"] == "high"
    assert rig.pins["turn_timeout"] == 4200
    rig.replies[:] = [write_checks(addendum=ADDENDUM), PASS]
    assert run(rig, through_cli=True) == lane.lane_state("completed")
    assert [call[:2] for call in rig.calls] == [("acceptance", False), ("acceptance-reviewer", True)]
    assert [timeout for _, timeout in rig.timeouts] == [4200, 4200]
    assert rig.constructors[0] == {"run_id": RUN, "model": "gpt-6-luna", "effort": "max",
                                   "reviewer_model": "gpt-6-sol", "reviewer_effort": "high", "check_stop": False}
    assert json.loads((rig.root / "checks.json").read_bytes())["checks"][0]["id"] == "AC-1.1"
    assert set(git_command(rig.root, "ls-tree", "--name-only", "HEAD").splitlines()) == set(lane._FILES)
    assert git_command(rig.root, "rev-list", "--count", "HEAD") == "1"
    finished = git_command(rig.root, "rev-parse", "HEAD")
    journal = (rig.root / "journal.jsonl").read_bytes()
    assert lane._journal(rig.root)[-1]["sha"] == finished
    assert run(rig)["status"] == "completed"
    assert git_command(rig.root, "rev-parse", "HEAD") == finished
    assert len(rig.calls) == 2 and (rig.root / "journal.jsonl").read_bytes() == journal


@pytest.mark.parametrize("cause", ["blank_review", "invalid_final_draft"])
def test_resume_keeps_checked_drafts_and_recorded_reviews(rig, cause):
    rig.replies[:] = ([write_checks(), "", "Still missing the table"]
                      if cause == "blank_review"
                      else [write_checks(), FINDINGS] * 2 + [write_checks("")] * 2)
    assert run(rig)["status"] == "blocked"
    before = (rig.root / "journal.jsonl").read_bytes()
    rig.replies[:] = [PASS] if cause == "blank_review" else [write_checks()]
    assert run(rig, through_cli=True, reason="Owner resumed after inspecting the lane")["status"] == "completed"
    assert (rig.root / "journal.jsonl").read_bytes().startswith(before)
    rows = lane._journal(rig.root)
    resumed, = [row for row in rows if row["type"] == "LaneResumed"]
    assert resumed["reason"] == "Owner resumed after inspecting the lane"
    reviewed = [row["revision"] for row in rows if row["type"] == "Reviewed"]
    assert reviewed == ([0] if cause == "blank_review" else [0, 1])
    retries = [row for row in rows if row["type"] == "ReviewerFormatRetry"]
    assert len(retries) == int(cause == "blank_review")
    if retries:
        assert sum(row["type"] == "DraftChecked" for row in rows) == 1


@pytest.mark.parametrize("where", ["target", "worktree", "snapshot"])
def test_independence_blocks_logged_paths_with_mixed_case_and_separators(rig, where):
    def ordinary_turn(root, prompt):
        write_checks()(root, prompt)
        log = rig.store.artifact_path(RUN, "commands.jsonl")
        path = {"target": str(rig.settings.target_repo_path), "worktree": str(rig.settings.target_worktree_root),
                "snapshot": "docs/sdlc-local"}[where]
        log.write_text(json.dumps({"command": f"Get-ChildItem '{path.upper().replace('/', chr(92))}/example'"}) + "\n",
                       encoding="utf-8")
        return CodexTurn(LlmCompletion("DONE", finish_reason="stop"), "session-acceptance", (), (), log)

    rig.replies[:] = [ordinary_turn]
    status = run(rig)
    assert status["status"] == "blocked" and "independence violation" in status["last_error"]["message"]
    assert [row["type"] for row in lane._journal(rig.root)] == ["LaneBlocked"]


def test_step_one_runs_the_self_check_then_commits_in_the_same_lane(rig):
    enable_tests(rig)

    def author(root, task):
        assert "python self_check.py" in task and "Promise.all" in task and "Allowed" in task
        assert "checks.md and addendum.md" in task and "AcceptanceApp" in task
        write_tests(root, task)
        result = subprocess.run([sys.executable, "self_check.py"], cwd=root, text=True, capture_output=True)
        assert result.returncode == 0, result.stderr + result.stdout
        return "DONE"

    rig.replies[:] = [write_checks(addendum=ADDENDUM), PASS, author, TEST_PASS]
    assert run(rig) == lane.lane_state("completed", step=1)
    assert git_command(rig.root, "log", "-2", "--format=%s").splitlines() == list(reversed(lane._COMMITS[:2]))
    steps = [row for row in lane._journal(rig.root) if row["type"] == "StepFinished"]
    assert [row["step"] for row in steps] == [0, 1]
    assert git_command(rig.root, "diff-tree", "-r", "HEAD^", "HEAD", "--name-only").splitlines() == [
        "adapter.d.ts", "tests/ac-1.acc.ts",
    ]
    assert lane.design_addendum(rig.store, RUN) == ADDENDUM
    assert run(rig)["step"] == 1 and len(rig.calls) == 4


@pytest.mark.parametrize(("source", "adapter", "file", "error"), [
    (SOURCE, ADAPTER, "ac-2.acc.ts", "one file per AC"),
    (SOURCE.replace("qaStep(['AC-1.1']", "ordinaryStep(['AC-1.1']"), ADAPTER, "ac-1.acc.ts", "Missing qaStep"),
    (SOURCE.replace("AC-1.1", "AC-1.2"), ADAPTER, "ac-1.acc.ts", "unknown check"),
    (SOURCE.replace("'api'", "'web'"), ADAPTER, "ac-1.acc.ts", "requires layer api"),
    (SOURCE.replace("'./adapter'", "'../implementation'"), ADAPTER, "ac-1.acc.ts", "allowed named bindings"),
    (SOURCE + "\nimport('./implementation');", ADAPTER, "ac-1.acc.ts", "allowed named bindings"),
    (SOURCE.replace("await app.", "await globalThis.app."), ADAPTER, "ac-1.acc.ts", "denied name"),
    (SOURCE.replace("app.createDraft", "app.deleteDraft"), ADAPTER, "ac-1.acc.ts", "undeclared app action"),
    (SOURCE, ADAPTER.replace("AcceptanceApp", "Other"), "ac-1.acc.ts", "AcceptanceApp interface"),
    (SOURCE, ADAPTER.replace("/** Returns whether the draft was accepted. */ ", ""), "ac-1.acc.ts", "doc comment"),
    (SOURCE, ADAPTER.replace(": Promise<boolean>", ""), "ac-1.acc.ts", "explicit result type"),
    (SOURCE, ADAPTER.replace("export ", ""), "ac-1.acc.ts", "must export"),
])
def test_step_one_mechanical_rules(tmp_path, source, adapter, file, error):
    write_tests(tmp_path, "", source=source, adapter=adapter)
    if file != "ac-1.acc.ts":
        (tmp_path / "tests/ac-1.acc.ts").rename(tmp_path / "tests" / file)
    with pytest.raises(ValueError, match=error):
        check_tests(tmp_path, parse_checks(CHECK, {"AC-1"}))


@pytest.mark.parametrize("recover", [False, True])
def test_step_one_scope_retry_and_review_revision(rig, recover):
    enable_tests(rig)

    def first(root, task):
        # r5 P7: without the helper API the agent searched the Harness source and tripped the independence audit.
        assert "qaStep<T>(ids: string[]" in task and "reseed(): Promise<void>" in task
        # r5 P11: results are observations, not verdicts; assertions are as strict as the check, no stricter.
        assert "never a verdict" in task and "assert every item" in task and "accept exactly the listed" in task
        assert "Declare every observed field optional" in task  # r5 P19
        assert "toBeDefined()" in task and "call reseed() from './harness'" in task  # r5 baseline red, P20
        assert "Use separate result types for web actions" in task
        assert "private draft address" in task and "public address" in task
        assert "inside one qaStep callback, for example with Promise.all" in task
        (root / "notes.txt").write_text("outside the files", encoding="utf-8")
        return write_tests(root, task)

    def correction(root, task):
        assert "Format retry" in task and "notes.txt" in task
        if recover:
            (root / "notes.txt").unlink()
        return write_tests(root, task)

    def revised(root, task):
        assert "Revise the tests" in task and "Remove the extra expectation" in task
        return write_tests(root, task)

    def reviewer(root, task):
        assert task.startswith("## Review again")
        assert "inside one qaStep callback, for example with Promise.all" in task
        assert "Never run multiple qaStep calls in parallel" in task
        return TEST_PASS

    rig.replies[:] = [write_checks(), PASS, first, correction, TEST_FINDING, revised, reviewer]
    result = run(rig)
    assert result["step"] == 1
    if recover:
        assert result["status"] == "completed"
        assert [row["revision"] for row in lane._journal(rig.root) if row["type"] == "Reviewed" and row["step"] == 1] == [0, 1]
    else:
        assert result["status"] == "blocked" and "one retry" in result["last_error"]["message"]
        assert git_command(rig.root, "rev-list", "--count", "HEAD") == "1"


def test_step_one_findings_after_two_revisions_are_recorded_not_blocking(rig):
    # Owner 2026-12-03 (r5 P10): as in Design, two test revisions then go on; SA triage covers over-specified reds.
    enable_tests(rig)
    # The second revision is checked mechanically only: no third review reply is queued.
    rig.replies[:] = [write_checks(), PASS, write_tests, TEST_FINDING, write_tests, TEST_FINDING, write_tests]
    result = run(rig)
    assert result["status"] == "completed" and result["step"] == 1
    rows = lane._journal(rig.root)
    accepted = [row for row in rows if row["type"] == "AcceptedWithFindings"]
    assert [(row["revision"], row["not_rereviewed"]) for row in accepted] == [(2, True)]
    assert accepted[0]["findings"][0]["check"] == "AC-1.1" and not rig.replies
    assert [row["revision"] for row in rows if row["type"] == "Reviewed" and row["step"] == 1] == [0, 1]
    shown = lane.lane_visibility(rig.store, rig.store.read_state(RUN), checkpoint=True)["acceptance_lane"]
    assert shown["accepted_test_findings"][0]["verdict"] == "over_specified"


def test_step_zero_checks_the_second_revision_and_starts_writing_tests(rig):
    enable_tests(rig)
    rig.replies[:] = [write_checks(), FINDINGS, write_checks(), FINDINGS,
                      write_checks(CHECK + " immediately"), write_tests, TEST_PASS]

    assert run(rig) == lane.lane_state("completed", step=1)
    rows = lane._journal(rig.root)
    assert [row["revision"] for row in rows if row["type"] == "Reviewed" and row["step"] == 0] == [0, 1]
    accepted, = [row for row in rows if row["type"] == "AcceptedWithFindings" and row["step"] == 0]
    assert accepted["revision"] == 2 and accepted["not_rereviewed"] is True
    assert accepted["findings"] == [row for row in rows if row["type"] == "Reviewed"][1]["findings"]
    assert "immediately" in git_command(rig.root, "show", "HEAD^:checks.md")
    shown = lane.lane_visibility(rig.store, rig.store.read_state(RUN), checkpoint=True)["acceptance_lane"]
    assert shown["accepted_check_findings"] == accepted["findings"] and not rig.replies


def test_format_retry_then_review_revision_and_append(rig):
    def malformed(root, prompt):
        assert "python self_check.py checks" in prompt and "only when it prints OK" in prompt
        write_checks(CHECK.replace("[api]", "[unit]"), addendum="Q-1 invalid row\n")(root, prompt)
        result = self_check(root, "checks")
        assert result.returncode == 1, result.stderr
        assert "checks.md: Invalid check" in result.stdout and "addendum.md:" in result.stdout
        assert "one layer tag, such as `AC-3.2 [api]`" in result.stdout  # r5 P4: the reason, not only the line
        return "DONE"

    def fixed(root, prompt):
        assert "## Format retry" in prompt and "Invalid check" in prompt
        write_checks(addendum=ADDENDUM)(root, prompt)
        result = self_check(root, "checks")
        assert (result.returncode, result.stdout) == (0, "OK\n")
        return "DONE"

    def revised(root, prompt):
        assert "## Revise the checks" in prompt and "Include acceptance" in prompt
        write_checks(addendum=ADDENDUM.replace("\r\n", "\n"))(root, prompt)
        result = self_check(root, "checks")
        assert result.returncode == 1 and "append-only" in result.stdout
        write_checks(addendum=ADDENDUM + ADDENDUM.replace("Q-1", "Q-2"))(root, prompt)
        result = self_check(root, "checks")
        assert (result.returncode, result.stdout) == (0, "OK\n")
        return "DONE"

    def reviewed(root, prompt):
        assert prompt.startswith("## Review again")
        return PASS

    rig.replies[:] = [malformed, fixed, FINDINGS, revised, reviewed]
    assert run(rig)["status"] == "completed"
    assert [row["type"] for row in lane._journal(rig.root)] == [
        "DraftInvalid", "DraftChecked", "Reviewed", "DraftChecked", "Reviewed", "StepFinished",
    ]
    assert (rig.root / "addendum.md").read_bytes().startswith(ADDENDUM.encode())


@pytest.mark.parametrize("cause", ["syntax", "blank_review", "final_syntax", "rewritten_addendum"])
def test_lane_blocks_and_retains_journal_without_restarting_failed_work(rig, cause):
    if cause == "syntax":
        rig.replies[:] = [write_checks(""), write_checks("")]
    elif cause == "blank_review":
        rig.replies[:] = [write_checks(), "", ""]
    elif cause == "final_syntax":
        rig.replies[:] = [write_checks(), FINDINGS] * 2 + [write_checks("")] * 2
    else:
        replace_earlier = write_checks(addendum=ADDENDUM.replace("Scope of a request", "Changed ambiguity"))
        rig.replies[:] = [write_checks(addendum=ADDENDUM), FINDINGS, replace_earlier, replace_earlier]
    result = run(rig)
    assert result["status"] == "blocked"
    assert {"syntax": "one retry", "blank_review": "Inconclusive", "final_syntax": "one retry",
            "rewritten_addendum": "append-only"}[cause] in result["last_error"]["message"]
    assert not any(row["type"] in {"AcceptedWithFindings", "StepFinished"} for row in lane._journal(rig.root))
    if cause == "rewritten_addendum":
        assert (rig.root / "addendum.md").read_bytes() == ADDENDUM.encode()
    before = len(rig.calls)
    assert run(rig) == result
    assert len(rig.calls) == before
    assert lane._journal(rig.root)[-1]["type"] == "LaneBlocked"


def test_interrupted_review_resumes_from_the_checked_draft(rig):
    def interrupted(root, prompt):
        raise KeyboardInterrupt

    rig.replies[:] = [write_checks(), interrupted]
    with pytest.raises(KeyboardInterrupt):
        run(rig)
    assert [row["type"] for row in lane._journal(rig.root)] == ["DraftChecked"]
    rig.replies[:] = [PASS]
    assert run(rig)["status"] == "completed"
    assert [role for role, _, _ in rig.calls].count("acceptance") == 1


def test_interrupted_finish_adopts_an_existing_valid_commit(rig, monkeypatch):
    append = lane._Lane._append

    def interrupted(self, kind, **fields):
        if kind == "StepFinished":
            raise KeyboardInterrupt
        append(self, kind, **fields)

    rig.replies[:] = [write_checks(), PASS]
    with monkeypatch.context() as patch:
        patch.setattr(lane._Lane, "_append", interrupted)
        with pytest.raises(KeyboardInterrupt):
            run(rig)
    before = git_command(rig.root, "rev-parse", "HEAD")
    assert run(rig)["status"] == "completed"
    assert git_command(rig.root, "rev-parse", "HEAD") == before and len(rig.calls) == 2


def test_lane_uses_its_own_lock_and_rejects_reviewer_writes(rig):
    def reviewer_write(root, prompt):
        write_checks(CHECK + " now")(root, prompt)
        return PASS

    rig.replies[:] = [write_checks(), reviewer_write]
    with rig.store.run_lock(RUN):
        outcome = run(rig, through_cli=True)
    assert outcome["status"] == "blocked" and "outside its write scope" in outcome["last_error"]["message"]


@pytest.mark.parametrize("enabled", [False, True])
def test_design_approval_starts_the_lane_before_design_only_when_enabled(rig, monkeypatch, enabled):
    state = rig.store.read_state(RUN)
    state.update(CURRENT_CONTRACT_PINS)
    state.pop("acceptance_lane_config")
    state.pop("acceptance_lane")
    base_sha = "c" * 40
    snapshot = build_profile_snapshot(
        project_profile_id="typescript_fullstack_v1", target_remote="https://github.com/example/target.git",
        target_base_branch="main",
    )
    project, _ = snapshot.resolve_profiles()
    roots = tuple(sorted((item.component_id, item.editable_roots) for item in project.components))
    state["profile_snapshot"] = snapshot.bind_workspace(
        target_manifest_schema=project.target_manifest_schema, target_manifest_digest="sha256:" + "d" * 64,
        base_sha=base_sha, resolved_component_roots=roots,
    ).to_dict()
    state["latest_artifacts"] = {
        "requirement_trace": rig.approved["requirement_trace"],
        "requirement_markdown_draft": rig.approved["requirement_markdown"],
    }
    rig.store.write_state(state)
    timeline = []

    def spawn(store, run_id):
        saved = store.read_state(run_id)
        assert saved["acceptance_lane"]["status"] == "queued"
        assert saved["acceptance_lane_config"]["model"] == "owner-approved-model"
        assert saved["acceptance_lane_config"]["turn_timeout"] == 4200
        assert saved["acceptance_lane_config"]["baseline_facts_commit"] == base_sha
        timeline.append("spawn")
        return 123

    def design_run(**kwargs):
        assert bool(kwargs.get("acceptance_enabled")) is enabled
        timeline.append("design")
        return design.DesignMarkdownResult({"units": [], "design_decisions": [], "scenario_paths": []},
                                           "design.md", "design.mmd", {}, [], None)

    monkeypatch.setattr(hoc_design, "spawn_lane", spawn)
    monkeypatch.setattr(hoc_design, "run_markdown_design", design_run)
    settings = replace(rig.settings, acceptance_lane=enabled, acceptance_codex_model="owner-approved-model")
    result = hoc_design.HocDesignWorkflow(settings)._start_hoc_design(state=state, run_id=RUN)
    assert timeline == (["spawn", "design"] if enabled else ["design"])
    checkpoint = result["pending_checkpoint"]
    assert "approve_checkpoint" in result["allowed_next_actions"]
    assert ("acceptance_lane" in result) is enabled and ("acceptance_lane" in checkpoint) is enabled
    if not enabled:
        with pytest.raises(HarnessError, match="not enabled at Requirement approval"):
            run(rig, through_cli=True)
        return
    assert checkpoint["acceptance_lane"]["pid"] == 123
    legacy = rig.store.read_state(RUN)
    legacy["allowed_next_actions"] = ["get_status", "cancel_run"]
    legacy["pending_checkpoint"]["acceptance_lane"] = checkpoint["acceptance_lane"]
    rig.store.write_state(legacy)
    monkeypatch.setattr(lane, "collect_baseline_facts", lambda *a: {"base_sha": base_sha})
    rig.replies[:] = [write_checks(addendum=ADDENDUM), PASS, write_tests, TEST_PASS]
    assert run(rig, through_cli=True)["status"] == "waiting_design"
    assert rig.constructors[-1]["model"] == "owner-approved-model"
    got = ApplicationService(root=rig.store.repo_root).execute(
        ApplicationCommand(name="get-status", arguments={"run_id": RUN}, runtime_root=rig.store.runtime_root)
    )
    assert got["acceptance_lane"] == lane.lane_state("waiting_design", step=2)
    shown = got["pending_checkpoint"]["acceptance_lane"]
    assert "approve_checkpoint" in got["allowed_next_actions"]
    assert shown["checks_ref"].endswith("/acceptance/checks.md")
    assert shown["addendum"][0]["check"] == "AC-1.1"
    reader = ApplicationReadService(root=rig.store.repo_root, runtime_root=rig.store.runtime_root)
    dashboard = reader.dashboard_snapshot()["runs"][0]
    assert dashboard["pending_checkpoint"]["acceptance_lane"] == shown
    assert "approve_checkpoint" in dashboard["allowed_next_actions"]
    assert rig.store.read_state(RUN) == legacy


def test_spawn_uses_detached_cli_and_a_lane_log(rig, monkeypatch):
    def launch(argv, **kwargs):
        assert argv[1:4] == ["-m", "sdlc_harness.cli", "acceptance-lane"]
        assert argv[4:] == ["--run-id", RUN, "--runtime-root", str(rig.store.runtime_root)]
        assert kwargs["cwd"] == rig.store.repo_root
        assert kwargs.get("start_new_session") or kwargs.get("creationflags")
        assert Path(kwargs["stdout"].name) == rig.root / "lane.log"
        return SimpleNamespace(pid=123)
    monkeypatch.setattr(lane.subprocess, "Popen", launch)
    assert lane.spawn_lane(rig.store, RUN) == 123


def test_design_turn_stages_only_the_reviewed_addendum(rig):
    rig.replies[:] = [write_checks(addendum=ADDENDUM), PASS]
    assert run(rig)["status"] == "completed"
    flow = object.__new__(design._DesignFlow)
    flow.store, flow.run_id = rig.store, RUN
    flow.review_mode = {"review_input": False, "review_output": False}
    prompts, staged = [], []

    def stage(label, suffix, text):
        staged.append(text)
        assert suffix.endswith("addendum.md")
        return "docs/sdlc-local/acceptance-addendum.md"

    def call(prompt):
        prompts.append(prompt)
        return LlmCompletion("DONE", finish_reason="stop"), {}, ()

    worker = SimpleNamespace(stage=stage)
    flow.acceptance_enabled = True
    flow._reviewed(worker, "probe-on", "Design turn", "Approved design prompt", call)
    assert staged == [ADDENDUM]
    assert "docs/sdlc-local/acceptance-addendum.md" in prompts[0]
    assert "agent decisions about ambiguous ACs that the Design must follow" in prompts[0]
    assert "checks.md" not in prompts[0]
    flow.acceptance_enabled = False
    flow._reviewed(worker, "probe-off", "Design turn", "Approved design prompt", call)
    assert prompts[1] == "Approved design prompt" and len(staged) == 1


@pytest.mark.parametrize("target", [2, 3])
def test_approved_hoc_design_pins_baseline_and_starts_adapter_lane(rig, monkeypatch, target):
    state = rig.store.read_state(RUN)
    state["acceptance_lane_config"]["target"] = target
    state["status"] = "waiting_design_approval"
    state["pending_checkpoint"] = {"type": "design_approval", "checkpoint_id": "design"}
    artifact = rig.store.artifact_path(RUN, "design.md")
    artifact.write_text("Approved Design", encoding="utf-8")
    ref = rig.store.relative(artifact)
    state["latest_artifacts"] = {"design_markdown": ref, "design_trace": ref}
    rig.store.write_state(state)
    workflow = hoc_plan.HocPlanWorkflow(rig.settings)
    monkeypatch.setattr(workflow.workspace_manager, "create_for_run", lambda _: SimpleNamespace(head_sha="baseline-sha"))
    monkeypatch.setattr(workflow, "_run_hoc_plan", lambda *, run_id: rig.store.read_state(run_id))
    starts = []

    def spawn(store, run_id):
        assert store.read_state(run_id)["acceptance_design"]["approval_commit"] == "baseline-sha"
        starts.append(run_id)
        return 51

    monkeypatch.setattr(lane, "spawn_lane", spawn)
    monkeypatch.setattr(lane, "process_alive", lambda pid: False)
    out = workflow._start_hoc_plan(state=state, run_id=RUN, checkpoint_id="design")
    assert starts == [RUN]
    assert out["acceptance_lane"] == lane.lane_state("queued", step=2, pid=51)
    assert out["acceptance_design"]["ref"] == ref


def adapter_ready(rig, monkeypatch, outcomes):
    state = rig.store.read_state(RUN)
    state["acceptance_lane_config"]["target"] = 2
    path = rig.store.artifact_path(RUN, "design.md")
    path.write_text("Approved Design", encoding="utf-8")
    state["approved_artifacts"]["design_markdown"] = rig.store.relative(path)
    lane.pin_design_input(rig.store, state, "baseline")
    rig.store.write_state(state)
    rig.checked, rig.controls, rig.contexts = [], [], []

    class Baseline:
        root = rig.root.parent / "temp-baseline"

        @contextmanager
        def control_environment(self):
            yield {"SDLC_QA_API_URL": "http://127.0.0.1:45000"}, set()

        def typecheck(self, root, checks):
            rig.checked.append(checks)

        def run(self, root, checks):
            rig.controls.append(checks)
            result = outcomes.pop(0)
            return {"AC-1.1": {"evidence_ref": "fake-evidence.json",
                               **(result if isinstance(result, dict) else {"status": result})}}

    @contextmanager
    def session(settings, store, run_id, state):
        assert state["acceptance_design"]["approval_commit"] == "baseline"
        rig.contexts.append("opened")
        try:
            yield Baseline()
        finally:
            rig.contexts.append("closed")

    monkeypatch.setattr(lane, "baseline_session", session)
    rig.replies[:] = [write_checks(), PASS, write_tests, TEST_PASS]


def write_api(root, task, *, source=API, baseline=True):
    if baseline:
        assert (root / "adapter_action.py").is_file() and "adapter_action.py ACTION" in task
    assert (root / "approved-design.md").read_text() == "Approved Design"
    assert "adapter_check.py" in task and "adapter_probe.py" in task
    (root / "adapter").mkdir(exist_ok=True)
    (root / acceptance_runtime.API_FILE).write_text(source, encoding="utf-8")
    return "DONE"


@pytest.mark.parametrize("variant", ["red", "holds", "weak", "error", "dishonest", "dishonest_twice", "format", "scope"])
def test_adapter_review_control_and_lock(rig, monkeypatch, variant):
    statuses = {"red": ["failed"], "holds": ["passed"], "weak": ["passed", "failed"], "error": ["error", "failed"],
                "dishonest": ["failed"], "dishonest_twice": ["failed"], "format": ["failed"], "scope": ["failed"]}[variant]
    adapter_ready(rig, monkeypatch, statuses)

    def revised_adapter(root, task):
        assert ("Format retry" if variant in {"format", "scope"} else "Revise the adapter") in task
        if variant == "scope":
            assert "Adapter scope violation: tests/ac-1.acc.ts" in task
            assert (root / "tests/ac-1.acc.ts").read_text(encoding="utf-8") == SOURCE
        return write_api(root, task)

    def rereview(root, task):
        assert task.startswith("## Review again")
        return HONEST

    if variant == "red":
        rig.replies += [write_api, HONEST]
    if variant == "holds":
        rig.replies += [write_api, HONEST, HOLDS]
    if variant == "weak":
        revise = lambda root, task: write_tests(root, task, source=SOURCE.replace("accepted'", "accepted once'"))
        rig.replies += [write_api, HONEST, HOLDS.replace("already_holds_ok | |", "too_weak | Check one draft |"),
                        revise, TEST_PASS]
    if variant == "error":
        rig.replies += [write_api, HONEST, revised_adapter]
    if variant == "dishonest":
        rig.replies += [write_api, HONEST.replace("honest | |", "invents | Map the response |"), revised_adapter, rereview]
    if variant == "dishonest_twice":
        # Owner 2026-12-03 (r5), as Design: the second revision gets no honesty review; its findings are recorded.
        invents = HONEST.replace("honest | |", "invents | Map the response |")
        rig.replies += [write_api, invents, revised_adapter, invents, revised_adapter]
    if variant == "format":
        rig.replies += [lambda root, task: write_api(root, task, source="export const api = {};"),
                        revised_adapter, HONEST]
    if variant == "scope":
        def edit_test(root, task):
            (root / "tests/ac-1.acc.ts").write_text("changed by adapter writer", encoding="utf-8")
            return write_api(root, task)

        rig.replies += [edit_test, revised_adapter, HONEST]
    assert run(rig) == lane.lane_state("completed", step=2)
    journal = lane._journal(rig.root)
    assert [row["step"] for row in journal if row["type"] == "StepFinished"] == [0, 1, 2]
    assert rig.contexts == ["opened", "closed"] and rig.checked
    observations = [row["outcomes"]["AC-1.1"]["status"] for row in journal if row["type"] == "AcceptanceBaseline"]
    assert observations[-1] == ("passed" if variant == "holds" else "failed")
    locked, = [row for row in journal if row["type"] == "AcceptanceLocked"]
    assert locked["blobs"] == {"tests/ac-1.acc.ts": git_command(rig.root, "rev-parse", "HEAD:tests/ac-1.acc.ts")}
    assert git_command(rig.root, "log", "-3", "--format=%s").splitlines() == list(reversed(lane._COMMITS))
    if variant == "holds":
        assert next(row["already_holds_ok"] for row in journal if row["type"] == "AcceptancePassingReviewed") == ["AC-1.1"]
    if variant == "weak":
        revised, = [row for row in journal if row["type"] == "AcceptanceTestsRevised"]
        assert revised["reviewed"] is True
    if variant == "error":
        assert [r["revision"] for r in journal if r["type"] == "AcceptanceAdapterReviewed"] == [0]
        assert [r["revision"] for r in journal if r["type"] == "AcceptanceBaseline"] == [0, 1]
    if variant == "dishonest_twice":
        accepted, = [row for row in journal if row["type"] == "AcceptedWithFindings" and row["step"] == 2]
        assert accepted["revision"] == 2 and accepted["not_rereviewed"] and accepted["findings"][0]["verdict"] == "invents"
    assert len(rig.replies) == 0
    assert run(rig)["status"] == "completed" and rig.contexts == ["opened", "closed"]


def test_resume_adapter_after_a_second_scope_error(rig, monkeypatch):
    adapter_ready(rig, monkeypatch, ["failed"])

    def write_outside(root, task):
        (root / "notes.txt").write_text("outside adapter", encoding="utf-8")
        return write_api(root, task)

    def fix_scope(root, task):
        assert "Format retry" in task and "notes.txt" in task
        (root / "notes.txt").unlink()
        return write_api(root, task)

    rig.replies += [write_outside, write_outside]
    assert run(rig)["status"] == "blocked"
    rig.replies += [fix_scope, HONEST]
    assert run(rig, reason="Allow the adapter writer to remove its extra file") == lane.lane_state("completed", step=2)
    assert [row["step"] for row in lane._journal(rig.root) if row["type"] == "StepFinished"] == [0, 1, 2]


def test_baseline_test_repair_uses_blind_writer_and_rechecks_same_adapter(rig, monkeypatch):
    adapter_ready(rig, monkeypatch, [{"status": "error", "repair_owner": "test",
                                      "reason": "No check evidence. ac-1.acc.ts:12: private baseline detail"}, "failed"])
    def revise(root, prompt):
        assert "ac-1.acc.ts:12" in prompt and "private baseline detail" not in prompt
        assert "python repair_check.py AC-n.k" in prompt and (root / "repair_check.py").is_file()
        return write_tests(root, prompt, source=SOURCE.replace("accepted'", "accepted independently'"))
    rig.replies += [write_api, HONEST, revise]
    assert run(rig) == lane.lane_state("completed", step=2)
    assert sum(role == "acceptance-adapter" for role, _, _ in rig.calls) == 1
    assert len(rig.controls) == 2 and not rig.replies
    assert lane._latest(lane._journal(rig.root), "AcceptanceTestsRevised")["reviewed"] is False
    assert not (rig.root / "repair_check.py").exists()


def test_unclassified_baseline_errors_go_directly_to_tester(rig, monkeypatch):
    adapter_ready(rig, monkeypatch, [{"status": "error", "repair_owner": "diagnosis",
                                      "reason": "Error: Missing acceptance prerequisite: fixture ID"}, "failed"])

    def tester(root, prompt):
        assert "AC-1.1" in prompt and "fixture ID" in prompt
        assert "Before editing" in prompt and "python repair_check.py --all" in prompt
        assert (root / "repair_check.py").is_file()
        return write_tests(root, prompt)

    rig.replies += [write_api, HONEST, tester]
    assert run(rig)["status"] == "completed"
    assert [role for role, _, _ in rig.calls][-1:] == ["acceptance"]
    assert len(rig.controls) == 2 and not rig.replies


def test_tester_report_only_defers_reproduced_missing_prerequisites():
    from sdlc_harness.workflows.acceptance.tester_report import observations, validate_claims
    check = "AC-1.1"
    action = {"name": "prepare", "returned": {"httpStatus": 404}, "calls": [
        {"method": "POST", "path": "/resources", "actor": "owner", "status": 404, "body": "Route missing"}]}
    def observe(actions, detail="Error: Missing acceptance prerequisite: resource id"):
        record = {"ids": [check], "title": "order", "layer": "api", "status": "error", "detail": detail,
                  "actions": actions}
        return observations({"suites": [{"specs": [{"tests": [{"results": [
            {"status": "passed", "attachments": [_attachment(record)]}]}]}]}]})
    packet = observe([action])
    witness, = packet["evidence"]
    claim = [{"checks": [check], "evidence": witness, "field": "resource.id",
              "reason": "The correct create action returned no resource; ordering needs its identity."}]
    assert validate_claims(claim, packet, {check})[check]["evidence"] == witness
    for wrong in (observe([]), observe([action], "TypeError: undefined"), observe([
        {**action, "calls": [{**action["calls"][0], "status": 401}]}]),
        observe([{**action, "returned": {"resource": {"id": "exists"}}}])):
        with pytest.raises(ValueError):
            validate_claims(claim, wrong, {check})


@pytest.mark.parametrize("same_evidence", [True, False])
def test_tester_report_reaches_lane_without_semantic_review(rig, monkeypatch, same_evidence):
    import io
    from sdlc_harness.workflows.acceptance.tester_report import observations
    record = {"ids": ["AC-1.1"], "status": "error", "detail": "Error: Missing acceptance prerequisite: item id",
              "actions": [{"name": "prepare", "returned": {"httpStatus": 404}, "calls": [
                  {"method": "POST", "path": "/items", "actor": "owner", "status": 404, "body": "missing"}]}]}
    def report():
        return {"errors": [], "stats": {}, "suites": [{"specs": [{"tests": [{"results": [
            {"status": "passed", "attachments": [_attachment(record)]}]}]}]}]}
    packet = observations(report())
    if not same_evidence:
        record["actions"][0]["calls"][0]["actor"] = "another-user"
    path = rig.store.write_json_artifact(RUN, "official-control.json", {"report": report()})
    outcome = {"status": "error", "repair_owner": "diagnosis", "evidence_ref": rig.store.relative(path)}
    adapter_ready(rig, monkeypatch, [outcome, outcome])
    @contextmanager
    def tool(script, baseline, allowed, adapter, contract, *, assigned):
        script.write_text("")
        folder = rig.root.parent / "tester-receipt"
        folder.mkdir()
        files = {f: sha256((rig.root / f).read_bytes()).hexdigest() for f in ("adapter.d.ts", "tests/ac-1.acc.ts")}
        (folder / "last-suite.json").write_text(json.dumps({"files": files, "adapter": adapter,
            "assigned": list(assigned), "packet": packet, "checks": {"AC-1.1": "error"}, "error_steps": {}, "outside": {}}))
        monkeypatch.setenv(repair_check.REPORT_DIR, str(folder))
        try:
            yield {repair_check.REPORT_DIR: str(folder)}
        finally:
            script.unlink()
    monkeypatch.setattr(lane, "repair_tool", tool)
    def tester(root, prompt):
        assert "repair_check.py --report -" in prompt
        witness, = packet["evidence"]
        claim = [{"checks": ["AC-1.1"], "evidence": witness, "field": "item.id", "reason": "Create returned no item"}]
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(claim)))
        assert repair_check.main(root, ["--report", "-"]) == 0
        return "DONE"
    rig.replies += [write_api, HONEST, tester]
    result = run(rig)
    assert result["status"] == ("completed" if same_evidence else "blocked")
    resolved = lane._latest(lane._journal(rig.root), "AcceptanceBaselineDiagnosed")
    assert resolved["outcomes"]["AC-1.1"]["status"] == ("blocked_on_baseline" if same_evidence else "error")
    assert not rig.replies


def test_report_flags_errors_remaining_in_latest_full_suite(tmp_path, monkeypatch, capsys):
    import io
    monkeypatch.setenv(repair_check.REPORT_DIR, str(tmp_path))
    receipt = {"files": {}, "adapter": "checked", "assigned": ["AC-1.1"], "packet": {"errors": {}, "evidence": {}},
               "checks": {"AC-1.1": "failed", "AC-2.1": "error"}, "outside": {},
               "error_steps": {"AC-2.1": [{"test_line": "ac-2.acc.ts:15", "assertion": "toHaveLength",
                                           "received": "undefined"}]}}
    def submit():
        (tmp_path / "last-suite.json").write_text(json.dumps(receipt))
        monkeypatch.setattr(sys, "stdin", io.StringIO("[]"))
        return repair_check.main(tmp_path, ["--report", "-"])

    assert submit() == 1
    output = capsys.readouterr().out
    assert all(s in output for s in ("AC-2.1", "ac-2.acc.ts:15", "toHaveLength", "undefined"))
    assert "AC-1.1" not in output
    receipt["checks"]["AC-2.1"] = "passed"
    receipt["outside"] = {"ac-1.acc.ts": "test"}
    assert submit() == 1 and "ac-1.acc.ts" in capsys.readouterr().out
    receipt["outside"] = {}
    assert submit() == 0 and "No unresolved" in capsys.readouterr().out


def test_control_reruns_after_each_runtime_repair_and_stops_if_test_error_remains(rig, monkeypatch):
    test_error = {"status": "error", "repair_owner": "test"}
    adapter_error = {"status": "error", "repair_owner": "adapter"}
    adapter_ready(rig, monkeypatch, [adapter_error, test_error, test_error])
    rig.replies += [write_api, HONEST, write_api, write_tests]
    result = run(rig)
    assert result["status"] == "blocked" and "remain after" in result["last_error"]["message"]
    assert len(rig.controls) == 3 and not rig.replies
    journal = lane._journal(rig.root)
    assert [row["revision"] for row in journal if row["type"] == "AcceptanceAdapterReviewSkipped"] == [1]
    assert lane._latest(journal, "AcceptanceTestsRevised")["reviewed"] is False


def test_resume_old_baseline_repair_skips_adapter_review(rig, monkeypatch):
    adapter_ready(rig, monkeypatch, ["error", "failed"])
    def interrupted(root, task):
        raise ValueError("interrupted before adapter repair")
    rig.replies += [write_api, HONEST, interrupted]
    assert run(rig)["status"] == "blocked"
    journal = lane._journal
    def legacy_rows(root):
        rows = journal(root)
        for row in rows:
            if row["type"] == "AcceptanceAdapterRepair":
                row.pop("source", None)
        return rows
    monkeypatch.setattr(lane, "_journal", legacy_rows)
    rig.replies += [write_api]
    assert run(rig, reason="continue old baseline repair")["status"] == "completed"
    assert len(rig.controls) == 2 and not rig.replies


@pytest.mark.parametrize("last_result", ["failed", "error"])
def test_adapter_has_two_separate_baseline_repairs_across_resume(rig, monkeypatch, last_result):
    adapter_ready(rig, monkeypatch, ["error", "error", last_result])
    semantic = HONEST.replace("honest | |", "wrong_mapping | Wrong outcome |")
    def interrupted(root, task):
        raise ValueError("interrupt the second baseline repair")
    rig.replies += [write_api, semantic, write_api, semantic, write_api, write_api, interrupted]
    stopped = run(rig)
    assert stopped["status"] == "blocked" and "interrupt the second" in stopped["last_error"]["message"]
    rig.replies += [write_api]
    result = run(rig, reason="resume second baseline repair")
    rows = lane._journal(rig.root)
    assert [r["revision"] for r in rows if r["type"] == "AcceptanceBaseline"] == [2, 3, 4]
    assert [r["revision"] for r in rows if r["type"] == "AcceptanceAdapterReviewed"] == [0, 1]
    assert [r["revision"] for r in rows if r["type"] == "AcceptanceAdapterReviewSkipped"] == [3, 4]
    if last_result == "failed":
        assert result["status"] == "completed"
    else:
        assert result["status"] == "blocked" and "two baseline repairs" in result["last_error"]["message"]
        assert run(rig, reason="resume without more budget")["status"] == "blocked"
    assert len(rig.controls) == 3 and not rig.replies


@pytest.mark.parametrize("killed", [False, True])
def test_restart_baseline_uses_checked_adapter_and_original_tests(rig, monkeypatch, killed):
    adapter_ready(rig, monkeypatch, [{"status": "error", "repair_owner": "test"}])
    def interrupted(root, prompt):
        (root / "tests/ac-1.acc.ts").write_text(SOURCE + "// unfinished repair\n", encoding="utf-8")
        if killed:
            raise KeyboardInterrupt
        raise ValueError("interrupted")
    rig.replies += [write_api, HONEST, interrupted]
    if killed:
        with pytest.raises(KeyboardInterrupt):
            run(rig)
        monkeypatch.setattr(lane, "process_alive", lambda pid: True)
        with pytest.raises(HarnessError, match="restart requires"):
            lane.run_lane(rig.settings, run_id=RUN, restart_baseline=True, reason="active worker")
        monkeypatch.setattr(lane, "process_alive", lambda pid: False)
    else:
        assert run(rig)["status"] == "blocked"
    recorded = (rig.root / "journal.jsonl").read_bytes()
    adapter = rig.root / acceptance_runtime.API_FILE
    original = adapter.read_bytes()
    adapter.write_bytes(original + b"// changed")
    with pytest.raises(HarnessError, match="accepted adapter"):
        lane.run_lane(rig.settings, run_id=RUN, restart_baseline=True, reason="repeat the control")
    assert (rig.root / "journal.jsonl").read_bytes() == recorded
    adapter.write_bytes(original)
    _refill_outcomes(monkeypatch, rig, ["failed"])
    args = build_parser().parse_args(["acceptance-lane", "--run-id", RUN, "--runtime-root", str(rig.store.runtime_root),
                                     "--restart-baseline", "--reason", "repeat the control"])
    out = ApplicationService(root=rig.store.repo_root).execute(command_from_args(args))["acceptance_lane"]
    assert out == lane.lane_state("completed", step=2) and len(rig.controls) == 2
    assert (rig.root / "journal.jsonl").read_bytes().startswith(recorded)
    rows = lane._visible(lane._journal(rig.root))
    restart, = [r for r in rows if r["type"] == "BaselineRestarted"]
    audit = rig.store.repo_root / restart["audit_ref"]
    assert "unfinished repair" in (audit / "tests/ac-1.acc.ts").read_text()
    assert (rig.root / "tests/ac-1.acc.ts").read_text() == SOURCE
    assert len([r for r in rows if r["type"] == "AcceptanceBaseline"]) == 1
    assert sum(role == "acceptance-adapter" for role, _, _ in rig.calls) == 1


def test_restart_baseline_keeps_final_mechanically_accepted_adapter(rig, monkeypatch):
    adapter_ready(rig, monkeypatch, ["error"])
    finding = HONEST.replace("honest | |", "wrong_mapping | Wrong outcome |")
    def interrupted(root, task):
        raise ValueError("interrupt before the first baseline repair")
    rig.replies += [write_api, finding, write_api, finding, write_api, interrupted]
    assert run(rig)["status"] == "blocked" and not rig.replies
    _refill_outcomes(monkeypatch, rig, ["error", "error", "failed"])
    rig.replies += [write_api, write_api]
    result = lane.run_lane(rig.settings, run_id=RUN, restart_baseline=True, reason="repeat the control")
    assert result["acceptance_lane"]["status"] == "completed"
    visible = lane._visible(lane._journal(rig.root))
    assert [r["revision"] for r in visible if r["type"] == "AcceptanceBaseline"] == [2, 3, 4]
    assert [r["revision"] for r in visible if r["type"] == "AcceptanceAdapterReviewed"] == [0, 1]
    assert len([r for r in visible if r["type"] == "AcceptedWithFindings" and r["step"] == 2]) == 1


def test_repair_check_capability_expires_and_rejects_other_ids(tmp_path, monkeypatch, capsys):
    starts = []

    @contextmanager
    def resources():
        starts.append("open")
        try:
            yield {}, set()
        finally:
            starts.append("closed")

    base = SimpleNamespace(root=tmp_path, control_environment=resources)
    script = tmp_path / repair_check.SCRIPT
    monkeypatch.setattr(repair_check, "_copy_runner_packages", lambda src, dest: dest.mkdir())
    monkeypatch.setattr(repair_check, "_diagnose", lambda root, check, lease: {"check": check, "status": "failed"})
    with repair_check.repair_tool(script, base, {"AC-1.1", "AC-1.2"}, "adapter", "contract") as env:
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        assert repair_check.main(tmp_path, ["AC-1.9"]) == 1 and not starts
        for selection in ("AC-1.1", "AC-1.2", "--all"):
            assert repair_check.main(tmp_path, [selection]) == 0
    assert starts == ["open", "closed"] * 3
    assert not script.exists() and repair_check.main(tmp_path, ["AC-1.1"]) == 1
    assert '"status": "failed"' in capsys.readouterr().out


@pytest.mark.skipif(not os.getenv("SDLC_TEST_ACCEPTANCE_NODE_MODULES"), reason="needs installed Playwright and pg")
@pytest.mark.parametrize("throws", [False, True])
def test_adapter_action_observes_actual_response_and_mapping(tmp_path, monkeypatch, capsys, throws):
    modules = Path(os.environ["SDLC_TEST_ACCEPTANCE_NODE_MODULES"]).resolve()
    monkeypatch.setenv(acceptance_runtime.BASELINE_ROOT, str(modules.parent))
    write_tests(tmp_path, "")
    (tmp_path / "adapter").mkdir()
    source = API.replace("return result.status === 201;", "throw new Error('Malformed response');") if throws else API
    (tmp_path / acceptance_runtime.API_FILE).write_text(source)
    (tmp_path / "checks.json").write_text(json.dumps({"checks": parse_checks(CHECK, {"AC-1"})}))
    calls = []
    class OldApi(BaseHTTPRequestHandler):
        def do_POST(self):
            calls.append(self.path)
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b'{"message":"absent","token":"secret-from-server"}')
    with HTTPServer(("127.0.0.1", 0), OldApi) as api:
        thread = Thread(target=api.serve_forever, daemon=True)
        thread.start()
        try:
            monkeypatch.setenv(acceptance_runtime.API_ORIGIN, f"http://127.0.0.1:{api.server_port}")
            code = acceptance_runtime.adapter_action(tmp_path, ["createDraft", '["owner"]'])
        finally:
            api.shutdown()
            thread.join()
    raw = capsys.readouterr().out
    assert "secret-from-server" not in raw
    result = json.loads(raw)
    assert calls == ["/articles"] and result["http"][0]["status"] == 404
    assert result["http"][0]["body"]["message"] == "absent"
    assert (code, result.get("error"), result.get("returned")) == (
        (1, "Malformed response", None) if throws else (0, None, False))


@pytest.mark.skipif(not os.getenv("SDLC_TEST_ACCEPTANCE_NODE_MODULES"), reason="needs installed Playwright and pg")
def test_repair_check_runs_real_playwright_in_the_author_process(tmp_path):
    modules = Path(os.environ["SDLC_TEST_ACCEPTANCE_NODE_MODULES"]).resolve()
    write_tests(tmp_path, "")
    (tmp_path / "adapter").mkdir()
    (tmp_path / acceptance_runtime.API_FILE).write_text(API, encoding="utf-8")
    setup_error = SOURCE.replace("AC-1.1", "AC-2.1").replace("expect(await app.createDraft('owner')).toBe(true);",
        "await app.createDraft('owner'); throw Error('Missing acceptance prerequisite: identity');")
    (tmp_path / "tests/ac-2.acc.ts").write_text(setup_error, encoding="utf-8")
    checks = parse_checks(CHECK + "\n" + CHECK.replace("AC-1", "AC-2"), {"AC-1", "AC-2"})
    (tmp_path / "checks.json").write_text(json.dumps({"checks": checks}))

    class OldApi(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(404)
            self.end_headers()

    with HTTPServer(("127.0.0.1", 0), OldApi) as api:
        thread = Thread(target=api.serve_forever, daemon=True)
        thread.start()
        try:
            @contextmanager
            def resources():
                yield {"SDLC_QA_API_URL": f"http://127.0.0.1:{api.server_port}"}, {"Article"}

            base = SimpleNamespace(root=modules.parent, control_environment=resources)
            script = tmp_path / repair_check.SCRIPT
            digest = lambda name: sha256((tmp_path / name).read_bytes()).hexdigest()
            with repair_check.repair_tool(script, base, {"AC-1.1", "AC-2.1"}, digest(acceptance_runtime.API_FILE),
                                          digest("adapter.d.ts"), assigned={"AC-2.1"}) as env:
                probe = subprocess.run([sys.executable, str(script), "AC-1.1"], cwd=tmp_path, capture_output=True,
                                       text=True, env={**os.environ, **env}, timeout=100)
                suite = subprocess.run([sys.executable, str(script), "--all"], cwd=tmp_path, capture_output=True,
                                       text=True, env={**os.environ, **env}, timeout=100)
                assert suite.returncode == 0, suite.stdout + suite.stderr
                summary = json.loads(suite.stdout)
                assert summary["checks"] == {"AC-1.1": "failed", "AC-2.1": "error"}
                assert list(summary["error_steps"]) == ["AC-2.1"]
                assert "identity" in summary["error_steps"]["AC-2.1"][0]["prerequisite"]
                proof, = summary["setup_evidence"].values()
                assert proof["checks"] == ["AC-2.1"] and proof["observed"][0]["status"] == 404
            assert probe.returncode == 0, probe.stdout + probe.stderr
            result = json.loads(probe.stdout)
            assert result["check"] == "AC-1.1" and result["status"] == "failed"
            assert result["steps"][0]["title"] == "accepts the request"
            assert result["steps"][0]["received"] == "false" and not script.exists()
        finally:
            api.shutdown()
            thread.join()


@pytest.mark.parametrize(("bad", "message"), [
    ("export const api = {};", "Missing API/data actions"),
    ("import { helper } from '../tests/ac-1.acc';\n" + API, "outside test files"),
    (API.replace("return result.status", "expect(result); return result.status"), "may not use expect"),
    (API + "\nassert(true);", "may not use assert"),
    (API + "\ntest('a', () => {});", "may not use test"),
    (API + "\nqaStep([], 'api', '', () => {});", "may not use qaStep"),
])
def test_api_adapter_static_rules(tmp_path, bad, message):
    write_tests(tmp_path, "")
    (tmp_path / "adapter").mkdir()
    (tmp_path / acceptance_runtime.API_FILE).write_text(bad, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        check_api_adapter(tmp_path, parse_checks(CHECK, {"AC-1"}))


def test_control_report_distinguishes_assertion_failures_and_errors():
    checks = parse_checks(CHECK + "\n" + CHECK.replace(".1", ".2").replace("[api]", "[data]"), {"AC-1"})
    records = [{"ids": ["AC-1.1"], "layer": "api", "status": "failed"},
               {"ids": ["AC-1.2"], "layer": "data", "status": "error"}]
    attachments = [{"name": "acceptance-check", "body": base64.b64encode(json.dumps(row).encode()).decode()}
                   for row in records]
    report = {"errors": [], "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [
        {"results": [{"status": "passed", "attachments": attachments}]},
    ]}]}]}
    assert acceptance_runtime.classify_report(report, 0, checks) == {"AC-1.1": "failed", "AC-1.2": "error"}


def test_sa_requires_three_passing_timing_trials(tmp_path):
    checks = parse_checks(CHECK.replace("[api]", "[api] [timing]"), {"AC-1"})

    def capture(statuses):
        reports = [{"status": status, "attachments": [{"name": "acceptance-check", "body": base64.b64encode(
            json.dumps({"ids": ["AC-1.1"], "layer": "api", "title": "accepts", "status": status,
                        "trial": number, "ordinal": 1}).encode()).decode()}]}
            for number, status in enumerate(statuses, 1)]
        raw = {"errors": [], "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [{"results": reports}]}]}]}
        return acceptance_runtime.build_full_evidence(raw, 0, checks, head="h", root=tmp_path, output=tmp_path,
                                                      directory=tmp_path, relative=str)["checks"]["AC-1.1"]

    assert capture(["passed"] * 3)["status"] == "passed"
    failed = capture(["passed", "failed", "passed"])
    assert failed["status"] == "failed" and len(failed["attempts"]) == 3
    assert [attempt["status"] for attempt in failed["attempts"]] == ["passed", "failed", "passed"]
    assert capture(["passed"] * 2)["status"] == "error"


@pytest.mark.parametrize("phone_result", ["failed", "passed"])
def test_su_runs_the_web_steps_at_phone_size_and_scores_the_phone_result(tmp_path, monkeypatch, phone_result):
    checks = parse_checks(SA_CHECK, {"AC-1"})
    calls = []

    def run_viewport(root, lane, checks, *, head, directory, store, run_id, policy, extra_env, ux, phone=False):
        calls.append((phone, ux, extra_env["SDLC_QA_UX"]))

        def attachment(name, content_type, body):
            return {"name": name, "contentType": content_type, "body": base64.b64encode(body.encode()).decode()}

        observations = [attachment("acceptance-check", "application/json", json.dumps({
            "ids": [f"AC-1.{number}"], "title": f"{layer} on phone" if phone and phone_result == "passed" else layer,
            "layer": layer, "trial": 1, "ordinal": number, "status": phone_result if phone else "passed",
        })) for number, layer in [(1, "api"), (2, "web")]]
        observations.extend([
            attachment("qa-2-screenshot", "image/png", "fake screenshot"),
            attachment("qa-2-url", "text/plain", "http://localhost/editor"),
            attachment("qa-2-aria", "text/plain", "button Publish"),
            attachment("qa-2-axe", "application/json", '{"violations":[]}'),
        ])
        report = {"errors": [], "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [
            {"results": [{"status": "passed", "attachments": observations}]},
        ]}]}]}
        evidence = acceptance_runtime.build_full_evidence(report, 0, checks, head=head, root=root,
                                                           output=root, directory=directory, relative=str, ux=ux, phone=phone)
        evidence["playwright_report_refs"] = {"phone" if phone else "desktop": str(directory / "report.json")}
        return evidence

    monkeypatch.setattr(acceptance_runtime, "_run_viewport", run_viewport)
    evidence = acceptance_runtime.run_full(tmp_path, tmp_path, checks, head="h", directory=tmp_path,
                                           store=None, run_id=RUN, verification_policy=None, extra_env={"SDLC_QA_UX": "1"})
    assert calls == [(False, True, "acceptance"), (True, True, "acceptance")]
    assert evidence["playwright_report_refs"] == {size: str(tmp_path / size / "report.json") for size in ("desktop", "phone")}
    assert evidence["checks"]["AC-1.1"]["status"] == "passed"
    assert evidence["checks"]["AC-1.2"]["status"] == phone_result
    assert evidence["checks"]["AC-1.2"]["phone_attempts"][0]["status"] == phone_result
    steps = evidence["scenarios"]["AC-1.2"]["tests"][0]["steps"]
    if phone_result == "passed":
        desktop, phone = steps
        assert desktop["axe"] == {"desktop": []} and phone["axe"] == {"phone": []}
    else:
        phone, = steps
        assert phone["axe"] == {"desktop": [], "phone": []}
    assert Path(phone["attachments"]["screenshot-phone"]).parent == tmp_path / "phone"


SA_CHECK = CHECK + "\n" + CHECK.replace(".1", ".2").replace("[api]", "[web]")
SA_SOURCE = SOURCE.replace(
    "});\n});", "});\n  await qaStep(['AC-1.2'], 'web', 'observes acceptance in the UI', async () => {\n"
                "    expect(await app.createDraft('owner')).toBe(true);\n  });\n});")
WEB = """import { browserPage } from '../transport';
export const web = { async createDraft(user: string) { return browserPage().getByText(user).isVisible(); } };
"""
SA_TESTED = TEST_PASS + "| AC-1.2 | tested | |\n"
SA_OK = "| Check | Verdict | Steps | Problem |\n| --- | --- | --- | --- |\n" \
        "| AC-1.1 | satisfied | AC-1.1-S1 | |\n| AC-1.2 | satisfied | AC-1.2-S1 | |\n"


@pytest.mark.parametrize(("bad", "message"), [
    ("export const web = {};", "Missing web actions"),
    (WEB + "\nexpect(1);", r"adapter/web\.ts:4: Adapter may not use expect"),
    (WEB + "\n// Playwright test in an adapter.\ntest('unexpected', () => {});", r"adapter/web\.ts:5: Adapter may not use test"),
    (WEB + "\n]", r"adapter/web\.ts:4: Unbalanced delimiter"),
    (WEB + "\nconst description = `\n${test('unexpected', () => {})}`;", r"adapter/web\.ts:5: Adapter may not execute test"),
    ("import { foo } from '../tests/ac-1.acc';\n" + WEB, r"adapter/web\.ts:1: .*outside test files"),
    (WEB.replace("{ browserPage }", "{ browserPage, requestApi as send }"), "requestApi"),
    (WEB.replace("{ browserPage }", "{ browserPage, readData }"), "readData"),
    (WEB.replace("{ browserPage } from '../transport'", "{ browserPage, readData } from '../web-transport'"), "readData"),
])
def test_sa_web_adapter_rules(tmp_path, bad, message):
    write_tests(tmp_path, "", source=SA_SOURCE)
    (tmp_path / "adapter").mkdir()
    (tmp_path / acceptance_runtime.WEB_FILE).write_text(bad, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        check_adapter(tmp_path, parse_checks(SA_CHECK, {"AC-1"}), "web", full=True)


@pytest.mark.parametrize("match", ["/draft/i.test(user)", "new RegExp('draft')?.test(user)",
                                    "`${/draft/i.test(user)}` === 'true'"])
def test_sa_web_adapter_allows_regex_test_method(tmp_path, match):
    write_tests(tmp_path, "", source=SA_SOURCE)
    (tmp_path / "adapter").mkdir()
    source = WEB.replace("browserPage().getByText(user).isVisible()", match)
    (tmp_path / acceptance_runtime.WEB_FILE).write_text(source, encoding="utf-8")
    assert check_adapter(tmp_path, parse_checks(SA_CHECK, {"AC-1"}), "web", full=True) == {"createDraft"}


def test_sa_stages_only_browser_tools_for_web_adapter(tmp_path):
    checks = parse_checks(SA_CHECK, {"AC-1"})
    lane_dir, baseline = tmp_path / "lane", tmp_path / "h"
    (lane_dir / "adapter").mkdir(parents=True)
    baseline.mkdir()
    write_tests(lane_dir, "", source=SA_SOURCE)
    (lane_dir / acceptance_runtime.API_FILE).write_text(API, encoding="utf-8")
    (lane_dir / acceptance_runtime.WEB_FILE).write_text(
        WEB.replace("../transport", "../web-transport"), encoding="utf-8")
    assert check_adapter(lane_dir, checks, "web", full=True) == {"createDraft"}
    assert check_adapter(lane_dir, checks, "api", full=True) == {"createDraft"}
    with acceptance_runtime.staged_sources(baseline, lane_dir, checks, full=True) as stage:
        marker = stage / ".sdlc-acceptance-stage.json"
        owner = json.loads(marker.read_bytes())
        assert owner == {"stage": stage.name, "owner_pid": os.getpid(), "worker_pid": None}
        child = acceptance_runtime._execute(baseline, [sys.executable, "-c", "import os; print(os.getpid())"], {}, stage=stage)
        assert child.returncode == 0
        assert json.loads(marker.read_bytes())["worker_pid"] == int(child.stdout)
        web = (stage / "web-transport.ts").read_text(encoding="utf-8")
        assert web == 'export { browserPage, reseed } from "./harness";\n'
        api = (stage / "transport.ts").read_text(encoding="utf-8")
        assert "requestApi" in api and "readData" in api


@pytest.mark.parametrize("outcome", ["failed", "invalid_report", "timeout"])
def test_sa_preserves_each_playwright_report_after_staging_is_removed(tmp_path, monkeypatch, outcome):
    root, lane_dir, directory = (tmp_path / name for name in ("h", "lane", "evidence"))
    root.mkdir()
    (lane_dir / "adapter").mkdir(parents=True)
    write_tests(lane_dir, "", source=SA_SOURCE)
    (lane_dir / acceptance_runtime.API_FILE).write_text(API, encoding="utf-8")
    (lane_dir / acceptance_runtime.WEB_FILE).write_text(WEB, encoding="utf-8")
    checks = parse_checks(SA_CHECK, {"AC-1"})
    raw = b'{"suites": [' if outcome == "invalid_report" else b'{"suites": [], "errors": []}'

    def execute(root, argv, env, **kwargs):
        assert Path(argv[4]).is_file()
        Path(env["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_bytes(raw)
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        return SimpleNamespace(returncode=1, stderr="Playwright failed")

    monkeypatch.setattr(acceptance_runtime, "qa_session", lambda *a, **kw: nullcontext({}))
    monkeypatch.setattr(acceptance_runtime, "_execute", execute)
    reports = []
    for _ in range(2):
        evidence = acceptance_runtime.run_full(root, lane_dir, checks, head="h", directory=directory,
                                               store=SimpleNamespace(relative=str), run_id=RUN, verification_policy=None)
        assert evidence["status"] == "failed"
        reports.append(Path(evidence["playwright_report_refs"]["desktop"]))
        assert not list(root.glob("acceptance-*"))
    assert reports[0] != reports[1]
    assert all(report.parent == directory and report.read_bytes() == raw for report in reports)


def _interrupted_stage(root, suffix, *, worker_pid=None):
    path = root / f"acceptance-{suffix}"
    path.mkdir()
    (path / ".sdlc-acceptance-stage.json").write_text(json.dumps({
        "stage": path.name, "owner_pid": 1001, "worker_pid": worker_pid,
    }), encoding="utf-8")
    return path


def test_sa_recovery_removes_only_abandoned_harness_staging(tmp_path, monkeypatch):
    git_command(tmp_path, "init", "-q")
    abandoned = _interrupted_stage(tmp_path, "11111111")
    tracked = _interrupted_stage(tmp_path, "22222222")
    git_command(tmp_path, "add", "--", tracked.name)
    active = _interrupted_stage(tmp_path, "33333333", worker_pid=1002)
    unmarked = tmp_path / "acceptance-44444444"
    unmarked.mkdir()
    (unmarked / "keep.txt").write_text("Keep", encoding="utf-8")
    monkeypatch.setattr(acceptance_runtime, "process_alive", lambda pid: pid == 1002, raising=False)

    with pytest.raises(HarnessError, match=active.name):
        acceptance_runtime.cleanup_staged_sources(tmp_path)
    assert active.is_dir()
    monkeypatch.setattr(acceptance_runtime, "process_alive", lambda pid: False)
    acceptance_runtime.cleanup_staged_sources(tmp_path)
    assert not abandoned.exists() and not active.exists()
    assert tracked.is_dir() and unmarked.is_dir()


@pytest.mark.parametrize("route", ["none", "adapter", "test", "product", "ambiguous", "rewrite", "weak", "budget",
                                   "bad_triage", "web_format", "dishonest", "dishonest_twice", "dishonest_twice_replay"])
def test_sa_routes_review_and_grading_point(rig, workspace, monkeypatch, route):
    adapter_ready(rig, monkeypatch, ["failed"])
    shape_pass = PASS.replace("| AC-1.1 | faithful | |", "| AC-1.1 | faithful | |\n| AC-1.2 | faithful | |")
    rig.replies[:] = [write_checks(SA_CHECK, addendum=ADDENDUM), shape_pass,
                      lambda root, task: write_tests(root, task, source=SA_SOURCE), SA_TESTED, write_api, HONEST]
    prior = run(rig)
    assert prior["status"] == "completed", prior
    state = rig.store.read_state(RUN)
    state["acceptance_lane_config"]["target"] = 3
    rig.store.write_state(state)
    assert run(rig) == lane.lane_state("waiting_sa", step=2)
    assert lane.lane_visibility(rig.store, state)["acceptance_lane"] == lane.lane_state("waiting_sa", step=2)
    h = workspace[2]
    if route == "none":
        _interrupted_stage(h, "11111111")
        monkeypatch.setattr(acceptance_runtime, "process_alive", lambda pid: False, raising=False)
    observed = []
    journal = [{"type": "StageStarted", "stage": "SA", "started_at": "2026-12-03T00:00:00+00:00"}]
    green = {"none", "web_format", "dishonest", "dishonest_twice", "dishonest_twice_replay"}
    crashes = ["AccAdapterAcceptedWithFindings"] if route == "dishonest_twice_replay" else []

    def evidence(root, lane_root, checks, **kwargs):
        assert root == h and lane_root == rig.root
        status = "passed" if observed or route in green | {"weak"} else "error" if route == "adapter" else "failed"
        observed.append(status)
        steps = {check: {"id": f"{check}-S1", "status": state} for check, state in
                 [("AC-1.1", status), ("AC-1.2", "passed")]}
        return {"head": kwargs["head"], "status": status, "issues": [],
                "checks": {check: {"status": step["status"], "attempts": [
                    {"trial": 1, "status": step["status"], "evidence": ["public/response.json"]}]}
                    for check, step in steps.items()},
                "scenarios": {check: {"tests": [{"steps": [step]}]} for check, step in steps.items()}}

    def emit(kind, **row):
        event = {"type": kind, "version": len(journal) + 1, **row}
        journal.append(event)
        if kind in crashes:  # r5 P43: the run stopped right after this row was written
            crashes.remove(kind)
            raise ValueError(f"Unknown H-OC event type {kind!r}")
        return event

    routed, pipeline = [], []
    ctx = SimpleNamespace(settings=replace(rig.settings, acceptance_turn_timeout=600), store=rig.store,
                          run_id=RUN, acceptance_runner=evidence,
                          verification_policy=None, acceptance_typecheck=lambda *a, **kw: None, acceptance_browser=None)
    flow_record = {}
    flow = SimpleNamespace(ctx=ctx, h=h, dir=rig.root.parent / "hoc_execution", record=flow_record,
                           actors={"integration": object()}, unit_owners={"U-2": ("agent-1", "G-1")}, events=journal,
                           stop=SimpleNamespace(is_set=lambda: False), _browsers=None,
                           _qa_event=emit, _qa_events=lambda kind: [row for row in journal if row["type"] == kind],
                           _append=lambda actor, kind, **row: emit(kind, **row),
                           _qa_guard=lambda *a: nullcontext(), _qa_services=lambda *a, **kw: nullcontext(),
                           _qa_copy=lambda *a: nullcontext({"SDLC_QA_API_URL": "http://127.0.0.1:45000"}),
                           _save=lambda **data: flow_record.update(data), _budget_limit=lambda budget: int(route != "budget"),
                           _route_fixes=lambda step, kind, requests: routed.extend(requests),
                           _repair_pipeline=pipeline.append, _pipeline=lambda step: {"status": "passed", "step": step})

    def write_web(root, prompt):
        assert "../web-transport" in prompt and "adapter_probe.py" not in prompt
        assert "browserPage()" in prompt and "returns a Playwright Page" in prompt
        assert "confirm the requested user is signed in" in prompt
        (root / acceptance_runtime.WEB_FILE).write_text(WEB, encoding="utf-8")
        return "DONE"

    rig.replies[:] = [write_web, HONEST]
    if route == "web_format":
        def invalid_web(root, prompt):
            (root / acceptance_runtime.WEB_FILE).write_text("export const web = {};", encoding="utf-8")
            return "DONE"

        rig.replies.insert(0, invalid_web)
    if route == "dishonest":
        rig.replies[1:1] = [HONEST.replace("honest | |", "invents | Read the visible result |"), write_web]
    if route in {"dishonest_twice", "dishonest_twice_replay"}:  # r5: the second revision is checked mechanically
        invents = HONEST.replace("honest | |", "invents | Read the visible result |")
        rig.replies[:] = [write_web, invents, write_web, invents, write_web]
    verdict = {"weak": "test", "rewrite": "ambiguous"}.get(route, route)
    if route == "weak":
        rig.replies.append(SA_OK.replace("satisfied | AC-1.1-S1 | |", "weak_evidence | | The observation is indirect |"))
    if route not in green | {"budget"}:
        if route in {"bad_triage", "product"}:
            rig.replies.append("")
        rig.replies.append("" if route == "bad_triage" else TRIAGE + f"| AC-1.1 | {verdict} | "
                           f"Private tests/ac-1.acc.ts detail | {'U-2' if route == 'product' else ''} |")
    if route == "adapter":
        rig.replies += [lambda root, task: write_api(root, task, source=API + "\n// Mapping repaired", baseline=False),
                        HONEST, HONEST]
    if verdict == "test":
        def revise(root, prompt):
            (root / "tests/ac-1.acc.ts").write_text(SA_SOURCE.replace("'accepted'", "'observed'"), encoding="utf-8")
            return "DONE"
        rig.replies += [revise, SA_TESTED]
    if verdict == "ambiguous":
        def decide(root, prompt):
            with (root / "addendum.md").open("wb" if route == "rewrite" else "ab") as out:
                out.write(b"Q-2 (agent decision, acceptance) | AC-1.1 | Ambiguous | Current outcome | Approved text allows it\n")
            return "DONE"
        rig.replies.append(decide)
        if route == "ambiguous":
            rig.replies.append("| Check | Verdict | Problem |\n| --- | --- | --- |\n| AC-1.1 | faithful | |")

    failed = {"budget": "budget exhausted", "bad_triage": "triage table", "rewrite": "append-only"}
    if route in failed:
        with pytest.raises(ValueError, match=failed[route]):
            sa.run_acceptance(flow)
        assert not flow_record.get("acceptance_head")
        if route == "rewrite":
            assert (rig.root / "addendum.md").read_bytes() == ADDENDUM.encode()
        return

    def score(root, prompt):
        assert prompt.startswith("## Review again") == (route == "weak")
        return SA_OK

    rig.replies.append(score)
    if route == "dishonest_twice_replay":
        with pytest.raises(ValueError, match="Unknown H-OC event type"):
            sa.run_acceptance(flow)
        calls = len(rig.calls)
    sa.run_acceptance(flow)
    web_reviews = [prompt for _, _, prompt in rig.calls if "Check adapter/web.ts against" in prompt]
    assert web_reviews and all("confirm the requested user is signed in" in prompt for prompt in web_reviews)
    if route == "dishonest_twice_replay":  # the replay reuses the adapter: only the SA review turn runs
        assert len(rig.calls) == calls + 1
    proof = json.loads((flow.dir / sa.EVIDENCE_JSON).read_bytes())
    assert proof["head"] == flow_record["acceptance_head"] == git_command(h, "rev-parse", "HEAD")
    assert proof["metrics"]["rounds"] == int(route not in green)
    assert proof["metrics"]["checks_satisfied"] == 2
    if route == "product":
        assert routed == [{"unit": "U-2", "failing_check": sa.check_text(parse_checks(SA_CHECK, {"AC-1"})[0]),
                           "evidence": "trial 1: failed, " + (rig.store.repo_root / "public/response.json").as_posix()}]
        assert len(pipeline) == 1
        retry, = [row for row in journal if row["type"] == "TurnMeasured" and row["format_only"]]
        assert retry["role"] == "acceptance-reviewer"
        assert "Expected one acceptance triage table" in [prompt for _, _, prompt in rig.calls
                                                           if "Format-only retry" in prompt][0]
    changes = [row["locks"] for row in lane._journal(rig.root) if row["type"] == "AcceptanceStageCommit"]
    assert any(item for item in changes) == (verdict == "test")
    assert any(row["type"] == "AccFormatRetry" for row in journal) == (route == "web_format")
    assert any(row["type"] == "AccAdapterReview" for row in journal) == (
        route in {"dishonest", "dishonest_twice", "dishonest_twice_replay"})
    assert sum(row["type"] == "AccAdapterAcceptedWithFindings" for row in journal) == (
        route in {"dishonest_twice", "dishonest_twice_replay"})
    assert set(rig.timeouts) == {(role, 4200) for role in
                                 ("acceptance", "acceptance-adapter", "acceptance-reviewer", "reviewer-qa")}
    assert not rig.replies


def _attachment(row):
    return {"name": "acceptance-check", "body": base64.b64encode(json.dumps(row).encode()).decode()}


def test_baseline_preserves_recorded_red_and_routes_unreached_checks_to_test_writer():
    checks = parse_checks(CHECK + "\n" + CHECK.replace(".1", ".2"), {"AC-1"})
    result = {"status": "failed", "error": {"message": "TypeError: Cannot read properties of undefined",
              "location": {"file": "ac-1.acc.ts", "line": 17}},
              "attachments": [_attachment({"ids": ["AC-1.1"], "layer": "api", "status": "failed"})]}
    report = {"errors": [], "stats": {}, "suites": [{"specs": [{"file": "ac-1.acc.ts",
              "tests": [{"results": [result]}]}]}]}
    reasons, owners = {}, {}
    assert acceptance_runtime.classify_report(report, 1, checks, reasons=reasons, owners=owners) == {
        "AC-1.1": "failed", "AC-1.2": "error"}
    assert owners == {"AC-1.2": "test"} and "ac-1.acc.ts:17" in reasons["AC-1.2"]


@pytest.mark.skipif(not os.getenv("SDLC_TEST_ACCEPTANCE_NODE_MODULES"), reason="needs installed Playwright and pg")
def test_control_records_authenticated_raw_and_mapped_results(tmp_path):
    modules = Path(os.environ["SDLC_TEST_ACCEPTANCE_NODE_MODULES"]).resolve()
    source = SOURCE.replace("expect(await app.createDraft('owner')).toBe(true);",
                            "await app.createDraft('owner'); throw Error('Missing acceptance prerequisite: identity');")
    write_tests(tmp_path, "", source=source)
    (tmp_path / "adapter").mkdir()
    (tmp_path / acceptance_runtime.API_FILE).write_text(API.replace(
        "const result =", """const login = await requestApi('POST', '/login', {data: {password: 'test-secret'}});
    const token = (login.body as {user: {token: string}}).user.token;
    const result =""").replace("{ data: { user } }", "{headers: {Authorization: 'Token ' + token}, data: {user}}"))
    checks = parse_checks(CHECK, {"AC-1"})

    class Api(BaseHTTPRequestHandler):
        def do_POST(self):
            login = self.path == "/login"
            self.send_response(200 if login else 404)
            self.end_headers()
            self.wfile.write(b'{"user":{"token":"test-credential","username":"owner"}}' if login else b'{"error":"absent"}')

    with HTTPServer(("127.0.0.1", 0), Api) as server, acceptance_runtime.staged_sources(
            tmp_path, tmp_path, checks, standalone=True) as stage:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            report = stage / "report.json"
            result = acceptance_runtime._execute(stage, ["node", str(modules / "@playwright/test/cli.js"), "test",
                "--config", str(stage / "playwright.config.ts"), "--reporter=json"], {
                    "SDLC_QA_API_URL": f"http://127.0.0.1:{server.server_port}", "NODE_PATH": str(modules),
                    "PLAYWRIGHT_JSON_OUTPUT_FILE": str(report)})
            assert result.returncode == 0, result.stderr
            report = json.loads(report.read_bytes())
        finally:
            server.shutdown()
    owners = {}
    assert acceptance_runtime.classify_report(report, 0, checks, owners=owners) == {"AC-1.1": "error"}
    assert owners == {"AC-1.1": "diagnosis"}
    spec, = acceptance_runtime._report_specs(report["suites"])
    record, = [json.loads(base64.b64decode(a["body"])) for a in spec["tests"][0]["results"][0]["attachments"]
               if a["name"] == "acceptance-check"]
    assert all(s not in json.dumps(record) for s in ("test-credential", "test-secret"))
    action, = record["actions"]
    assert (action["name"], action["args"], action["returned"]) == ("createDraft", ["owner"], False)
    assert [(c["path"], c["actor"], c["status"]) for c in action["calls"]] == [
        ("/login", "[anonymous]", 200), ("/articles", "owner", 404)]
    assert action["calls"][1]["body"] == {"error": "absent"}


def test_browser_setup_must_be_inside_web_callback(tmp_path):
    action = ADAPTER.replace("Returns whether", "@web Returns whether")
    source = SOURCE.replace("await qaStep", "await app.createDraft('owner');\n  await qaStep").replace("'api'", "'web'")
    write_tests(tmp_path, "", source=source, adapter=action)
    with pytest.raises(ValueError, match=r"ac-1.acc.ts:4.*web qaStep"):
        check_tests(tmp_path, parse_checks(CHECK.replace("[api]", "[web]"), {"AC-1"}))


def test_unobserved_check_uses_only_its_own_test_case():
    checks = parse_checks(CHECK + "\n" + CHECK.replace(".1", ".2"), {"AC-1"})
    source = SOURCE + "\n" + SOURCE[SOURCE.index("test('accepted'"):].replace("AC-1.1", "AC-1.2")
    case_ids = acceptance_runtime.case_check_ids(source)
    specs = []
    for line, ids in case_ids.items():
        check, = ids
        result = {"status": "failed", "error": {"message": f"bad setup for {check}",
                  "location": {"file": "ac-1.acc.ts", "line": line}}, "attachments": []}
        specs.append({"file": "ac-1.acc.ts", "line": line, "tests": [{"results": [result]}]})
    reasons = {}
    report = {"errors": [], "stats": {}, "suites": [{"specs": specs}]}
    assert set(acceptance_runtime.classify_report(report, 1, checks, case_ids={"ac-1.acc.ts": case_ids},
                                                  reasons=reasons).values()) == {"error"}
    assert len(case_ids) == 2 and "AC-1.2" not in reasons["AC-1.1"] and "AC-1.1" not in reasons["AC-1.2"]


def test_restart_from_tests_preserves_checks_and_isolates_blind_writer(rig, monkeypatch):
    adapter_ready(rig, monkeypatch, ["error"] * 3)
    rig.replies += [write_api, HONEST, write_api, write_api]
    assert run(rig)["status"] == "blocked"
    old_head = git_command(rig.root, "rev-parse", "HEAD")
    checks_head = git_command(rig.root, "rev-parse", "HEAD^")
    def fresh(root, task):
        assert git_command(root, "rev-parse", "HEAD") == checks_head
        assert not any((root / f).exists() for f in ("adapter/api.ts", "adapter.d.ts", "approved-design.md",
                                                      "baseline-evidence.json", "tests/ac-1.acc.ts"))
        return write_tests(root, task, source=SOURCE.replace("accepts the request", "accepts a request"))
    rig.replies[:] = [fresh, TEST_PASS, write_api, HONEST]
    _refill_outcomes(monkeypatch, rig, ["failed"])
    result = lane.run_lane(rig.settings, run_id=RUN, restart_step=1, reason="regenerate blind tests")
    assert result["acceptance_lane"] == lane.lane_state("completed", step=2)
    assert git_command(rig.root, "rev-parse", "main") == old_head
    assert git_command(rig.root, "rev-parse", "HEAD~2") == checks_head


def test_control_reads_missing_new_schema_as_red_but_a_wrong_existing_name_as_error():
    # Owner 2026-12-03 (r5): the old database lacks the tables/columns the feature adds; reading them is red there.
    checks = parse_checks("\n".join([CHECK, CHECK.replace(".1", ".2").replace("[api]", "[data]"),
                                      CHECK.replace(".1", ".3")]), {"AC-1"})
    catalog = {"User", "username", "Comment", "id"}
    records = [{"ids": ["AC-1.1"], "layer": "api", "status": "error",
                "detail": 'error: relation "ArticleDraftOperation" does not exist'},
               {"ids": ["AC-1.2"], "layer": "data", "status": "error", "detail": "error: column u.id does not exist"},
               {"ids": ["AC-1.3"], "layer": "api", "status": "failed"}]
    report = {"errors": [], "stats": {}, "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [
        {"results": [{"status": "passed", "attachments": [_attachment(row) for row in records]}]},
    ]}]}]}
    reasons = {}
    assert acceptance_runtime.classify_report(report, 0, checks, catalog=catalog, reasons=reasons) == {
        "AC-1.1": "failed", "AC-1.2": "error", "AC-1.3": "failed"}
    assert reasons == {"AC-1.1": "schema_missing_on_baseline"}
    # Without the catalog nothing changes: an error stays an error.
    assert acceptance_runtime.classify_report(report, 0, checks)["AC-1.1"] == "error"
    # A crash before the checks ran supplies diagnostic context, never per-check red evidence.
    setup = {"errors": [], "stats": {}, "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [{"results": [
        {"status": "failed", "error": {"message": 'error: relation "ArticleDraftOperation" does not exist'}}]}]}]}]}
    reasons = {}
    assert set(acceptance_runtime.classify_report(setup, 1, checks, catalog=catalog, reasons=reasons).values()) == {"error"}
    assert set(reasons) == {"AC-1.1", "AC-1.2", "AC-1.3"}
    setup["suites"][0]["specs"][0]["tests"][0]["results"][0]["error"]["message"] = "error: column u.id does not exist"
    assert set(acceptance_runtime.classify_report(setup, 1, checks, catalog=catalog).values()) == {"error"}


def test_a_complete_report_outweighs_a_crash_at_exit():
    # r5 P15: Node's libuv assertion at exit made the exit code 1 after Playwright had written a full report.
    checks = parse_checks(CHECK, {"AC-1"})
    passed = {"errors": [], "stats": {"expected": 1}, "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [
        {"results": [{"status": "passed", "attachments": [_attachment({"ids": ["AC-1.1"], "layer": "api",
                                                                       "status": "failed"})]}]}]}]}]}
    assert acceptance_runtime.classify_report(passed, 1, checks) == {"AC-1.1": "failed"}
    partial = {key: value for key, value in passed.items() if key != "stats"}
    assert acceptance_runtime.classify_report(partial, 1, checks) == {"AC-1.1": "error"}


def test_full_evidence_trusts_a_complete_report_despite_the_exit_code(tmp_path):
    checks = parse_checks(CHECK, {"AC-1"})
    step = {"ids": ["AC-1.1"], "layer": "api", "title": "accepts", "status": "passed", "trial": 1, "ordinal": 1}
    raw = {"errors": [], "stats": {"expected": 1}, "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [
        {"results": [{"status": "passed", "attachments": [_attachment(step)]}]}]}]}]}
    evidence = acceptance_runtime.build_full_evidence(raw, 1, checks, head="h", root=tmp_path, output=tmp_path,
                                                      directory=tmp_path, relative=str)
    assert evidence["checks"]["AC-1.1"]["status"] == "passed"
    del raw["stats"]
    evidence = acceptance_runtime.build_full_evidence(raw, 1, checks, head="h", root=tmp_path, output=tmp_path,
                                                      directory=tmp_path, relative=str)
    assert evidence["checks"]["AC-1.1"]["status"] == "error"


@pytest.mark.parametrize("report_error", [False, True])
def test_sa_scores_each_check_from_its_own_steps_when_the_file_fails(tmp_path, report_error):
    cases = [(1, "api", "passed"), (2, "data", "failed"), (3, "web", "error"), (4, "web", None)]
    checks = parse_checks("\n".join(CHECK.replace(".1", f".{ordinal}").replace("[api]", f"[{layer}]")
                                    for ordinal, layer, _ in cases), {"AC-1"})
    attachments = [
        _attachment({"ids": [f"AC-1.{ordinal}"], "layer": layer, "title": layer, "status": status,
                     "trial": 1, "ordinal": ordinal})
        for ordinal, layer, status in cases if status is not None
    ]
    raw = {"errors": [{"message": "Playwright reporter failed"}] if report_error else [], "stats": {"unexpected": 1},
           "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [
               {"results": [{"status": "timedOut", "attachments": attachments}]}]}]}]}
    evidence = acceptance_runtime.build_full_evidence(raw, 1, checks, head="h", root=tmp_path, output=tmp_path,
                                                       directory=tmp_path, relative=str)
    assert evidence["status"] == "failed"
    assert {check: result["status"] for check, result in evidence["checks"].items()} == {
        f"AC-1.{ordinal}": "error" if report_error or status is None else status for ordinal, _, status in cases
    }
    assert ("AC-1.1" in {issue["sc"] for issue in evidence["issues"]}) == report_error
    assert evidence["failed_specs"] == ["ac-1.acc.ts"]


def test_sa_treats_a_failed_test_with_only_passing_steps_as_inconclusive(tmp_path):
    checks = parse_checks(CHECK, {"AC-1"})
    step = {"ids": ["AC-1.1"], "layer": "api", "title": "accepts", "status": "passed", "trial": 1, "ordinal": 1}
    raw = {"errors": [], "stats": {"unexpected": 1}, "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [
        {"results": [{"status": "failed", "attachments": [_attachment(step)]}]}]}]}]}
    evidence = acceptance_runtime.build_full_evidence(raw, 1, checks, head="h", root=tmp_path, output=tmp_path,
                                                       directory=tmp_path, relative=str)
    assert evidence["checks"]["AC-1.1"]["status"] == "error"
    assert evidence["diagnostics"] == ["ac-1.acc.ts: Playwright failed outside the recorded checks"]


def test_owner_restarts_blocked_step_zero_from_scratch(rig):
    rig.replies[:] = [write_checks(addendum=ADDENDUM), "", ""]
    assert run(rig)["status"] == "blocked"
    before = (rig.root / "journal.jsonl").read_bytes()
    sessions = [rig.store.artifact_path(RUN, f"codex_{role}_session_v1.json")
                for role in ("acceptance", "acceptance_reviewer")]
    for session in sessions:
        session.write_text("{}", encoding="utf-8")

    def fresh_checks(root, task):
        assert not (root / "checks.md").exists() and not (root / "checks.json").exists()
        assert (root / "addendum.md").read_bytes() == b""
        assert all(not path.exists() for path in sessions) and "## Revise" not in task
        return write_checks()(root, task)

    rig.replies[:] = [fresh_checks, PASS]
    args = build_parser().parse_args(["acceptance-lane", "--run-id", RUN, "--runtime-root", str(rig.store.runtime_root),
                                      "--restart-step", "0", "--reason", "Use the new step 0 rule"])
    out = ApplicationService(root=rig.store.repo_root).execute(command_from_args(args))["acceptance_lane"]
    assert out == lane.lane_state("completed") and not rig.replies
    assert (rig.root / "journal.jsonl").read_bytes().startswith(before)
    visible = lane._visible(lane._journal(rig.root))
    assert [row["type"] for row in visible] == ["StepRestarted", "DraftChecked", "Reviewed", "StepFinished"]
    audit = rig.store.repo_root / visible[0]["audit_ref"]
    assert (audit / "lane/addendum.md").read_bytes() == ADDENDUM.encode()
    assert all((audit / "artifacts" / path.name).is_file() for path in sessions)
    with pytest.raises(HarnessError, match="uncommitted blocked step 0"):
        lane.run_lane(rig.settings, run_id=RUN, restart_step=0, reason="again")


def test_owner_restarts_step_two_from_scratch(rig, monkeypatch):
    # Owner 2026-12-03 (r5): step 2 runs again; its earlier rows are set aside, steps 0-1 and the tests stay.
    adapter_ready(rig, monkeypatch, ["error", "error", "error"])
    rig.replies += [write_api, HONEST, write_api, write_api]
    blocked = run(rig)
    assert blocked["status"] == "blocked" and blocked["step"] == 2
    session = rig.store.artifact_path(RUN, "codex_acceptance_adapter_session_v1.json")
    session.write_text("{}", encoding="utf-8")
    tests_before = (rig.root / "tests/ac-1.acc.ts").read_bytes()

    def fresh_adapter(root, task):
        assert not (root / acceptance_runtime.API_FILE).exists()  # the old draft moved to audit/
        assert "read the old source at" in task and "temp-baseline" in task
        assert "stays absent" in task and "never read the database first" in task  # r5 P19
        assert "reseed() (runs the repository seed again" in task  # r5 P20
        return write_api(root, task)

    def honest(root, task):
        assert not task.startswith("## Review again") and "read the old source at" in task
        return HONEST

    rig.replies[:] = [fresh_adapter, honest]
    rig.controls.clear()
    _refill_outcomes(monkeypatch, rig, ["failed"])  # the old code shows the new check red
    args = build_parser().parse_args(["acceptance-lane", "--run-id", RUN, "--runtime-root", str(rig.store.runtime_root),
                                      "--restart-step", "2", "--reason", "adapter may read the old source"])
    out = ApplicationService(root=rig.store.repo_root).execute(command_from_args(args))["acceptance_lane"]
    assert out == lane.lane_state("completed", step=2) and not rig.replies and len(rig.controls) == 1
    journal = lane._journal(rig.root)
    restart, = [row for row in journal if row["type"] == "StepRestarted"]
    assert restart["step"] == 2 and restart["reason"] == "adapter may read the old source" and restart["set_aside"]
    assert not session.exists() and any(ref.endswith("codex_acceptance_adapter_session_v1.json") for ref in restart["moved"])
    audit = rig.store.repo_root / restart["audit_ref"]
    assert (audit / "lane" / acceptance_runtime.API_FILE).is_file()
    visible = lane._visible(journal)
    assert [row["revision"] for row in visible if row["type"] == "AcceptanceAdapterChecked"] == [0]
    assert not any(row["type"] == "LaneBlocked" for row in visible)
    assert [row["step"] for row in visible if row["type"] == "StepFinished"] == [0, 1, 2]
    assert (rig.root / "tests/ac-1.acc.ts").read_bytes() == tests_before
    with pytest.raises(HarnessError, match="before step 2 finished"):
        lane.run_lane(rig.settings, run_id=RUN, restart_step=2, reason="again")
    with pytest.raises(HarnessError, match="--restart-step"):
        lane.run_lane(rig.settings, run_id=RUN, restart_step=2, reason="")


def _refill_outcomes(monkeypatch, rig, outcomes):
    @contextmanager
    def session(settings, store, run_id, state):
        class Baseline:
            root = rig.root.parent / "temp-baseline"

            @contextmanager
            def control_environment(self):
                yield {"SDLC_QA_API_URL": "http://127.0.0.1:45000"}, set()

            def typecheck(self, root, checks):
                rig.checked.append(checks)

            def run(self, root, checks):
                rig.controls.append(checks)
                return {"AC-1.1": {"status": outcomes.pop(0), "evidence_ref": "fake-evidence.json"}}

        yield Baseline()

    monkeypatch.setattr(lane, "baseline_session", session)


def test_only_the_test_writer_is_kept_out_of_the_old_source(rig, tmp_path):
    worker = lane._Lane(rig.settings, rig.store, RUN, rig.pins)
    worker.step, worker.baseline_root = 2, worker._normalized(str(tmp_path / "old-source"))
    commands = tmp_path / "commands.jsonl"
    commands.write_text(json.dumps({"command": f"type {tmp_path / 'old-source' / 'schema.prisma'}"}) + "\n",
                        encoding="utf-8")
    worker._audit_commands(commands, "acceptance-adapter")
    worker._audit_commands(commands, "acceptance-reviewer")
    with pytest.raises(ValueError, match="independence"):
        worker._audit_commands(commands, "acceptance")


def test_control_reads_a_step_broken_by_an_absent_value_as_red():
    # Owner 2026-12-03 (r5): the old API created no draft, the adapter honestly left `article` absent and the test
    # threw on `result.article.identity`; that is the feature's absence, not a broken adapter.
    checks = parse_checks(CHECK + "\n" + CHECK.replace(".1", ".2"), {"AC-1"})
    absent = "TypeError: Cannot read properties of undefined (reading 'identity')"
    records = [{"ids": ["AC-1.1"], "layer": "api", "status": "error", "detail": absent},
               {"ids": ["AC-1.2"], "layer": "api", "status": "error", "detail": "Error: adapter mapping failed"}]
    report = {"errors": [], "stats": {}, "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [
        {"results": [{"status": "passed", "attachments": [_attachment(row) for row in records]}]}]}]}]}
    reasons = {}
    assert acceptance_runtime.classify_report(report, 0, checks, reasons=reasons) == {"AC-1.1": "failed",
                                                                                      "AC-1.2": "error"}
    assert reasons == {"AC-1.1": "feature_missing_on_baseline"}
    setup = {"errors": [], "stats": {}, "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [{"results": [
        {"status": "failed", "error": {"message": absent}}]}]}]}]}
    reasons = {}
    assert set(acceptance_runtime.classify_report(setup, 1, checks, reasons=reasons).values()) == {"error"}
    assert all("No check evidence" in reason for reason in reasons.values())


def test_resumed_adapter_revision_gets_only_what_is_still_an_error(rig):
    # Owner 2026-12-03 (r5): a red rule added after the control ran; the stored evidence is classified again.
    worker = lane._Lane(rig.settings, rig.store, RUN, rig.pins)
    worker.checks = parse_checks(CHECK + "\n" + CHECK.replace(".1", ".2"), {"AC-1"})
    records = [{"ids": ["AC-1.1"], "layer": "api", "status": "error",
                "detail": "TypeError: Cannot read properties of undefined (reading 'identity')"},
               {"ids": ["AC-1.2"], "layer": "api", "status": "error", "detail": "Error: no seed reload endpoint"}]
    report = {"errors": [], "stats": {}, "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [
        {"results": [{"status": "passed", "attachments": [_attachment(row) for row in records]}]}]}]}]}
    artifact = rig.store.write_json_artifact(RUN, "acceptance_baseline_old.json", {
        "exit_code": 1, "report": report, "catalog_names": ["User", "id"]})
    ref = rig.store.relative(artifact)
    feedback = [{"check": check, "status": "error", "evidence_ref": ref, "problem": "Baseline execution error."}
                for check in ("AC-1.1", "AC-1.2")]
    assert [row["check"] for row in worker._still_errors(feedback)] == ["AC-1.2"]
    honesty = [{"action": "createDraft", "verdict": "invents", "problem": "x"}]
    assert worker._still_errors(honesty) == honesty


def test_adapter_self_check_answers_at_once_when_the_sandbox_cannot_stage(tmp_path, monkeypatch, capsys):
    # r5 P40: tempfile retried a PermissionError ~238,000 times; one mkdir now fails at once and the tool says why.
    write_tests(tmp_path, "")
    (tmp_path / "adapter").mkdir()
    (tmp_path / acceptance_runtime.API_FILE).write_text(API, encoding="utf-8")
    (tmp_path / "checks.json").write_text(json.dumps({"checks": parse_checks(CHECK, {"AC-1"})}), encoding="utf-8")
    locked = tmp_path / "checkout"
    locked.mkdir()
    monkeypatch.setenv(acceptance_runtime.BASELINE_ROOT, str(locked))
    real_mkdir = Path.mkdir

    def denied(self, *args, **kwargs):
        if self.parent == locked:
            raise PermissionError("sandbox")
        return real_mkdir(self, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", denied)
    assert acceptance_runtime.adapter_self_check(tmp_path, "api") == 0
    assert "The Harness typechecks after your answer" in capsys.readouterr().out
    assert not list(locked.iterdir())


def test_every_event_the_acceptance_stage_emits_is_a_known_flow_event():
    # r5 2026-12-03: `AccAdapterAcceptedWithFindings` was appended but not registered; the projection stopped the run.
    import re as _re
    from sdlc_harness.workflows.execution.engine import journal

    source = Path(sa.__file__).read_text(encoding="utf-8")
    emitted = set(_re.findall(r'_event\(\s*"([A-Za-z]+)"', source))
    assert "AccAdapterAcceptedWithFindings" in emitted
    assert emitted <= journal._FLOW_EVENTS, emitted - journal._FLOW_EVENTS


def test_an_empty_evidence_file_makes_only_its_check_an_error(tmp_path):
    # r5 2026-12-03: AC-1.6's aria snapshot was empty (a blank page) and QA6 stopped the whole SA run.
    checks = parse_checks(SA_CHECK, {"AC-1"})

    def attachment(name, content_type, body):
        return {"name": name, "contentType": content_type, "body": base64.b64encode(body.encode()).decode()}

    observations = [attachment("acceptance-check", "application/json", json.dumps({
        "ids": [f"AC-1.{number}"], "title": layer, "layer": layer, "trial": 1, "ordinal": number, "status": "passed",
    })) for number, layer in [(1, "api"), (2, "web")]]
    observations += [attachment("qa-1-response", "application/json", "{}"),
                     attachment("qa-2-screenshot", "image/png", "blank page"),
                     attachment("qa-2-url", "text/plain", "http://localhost/editor"),
                     attachment("qa-2-aria", "text/plain", "")]
    raw = {"errors": [], "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [
        {"results": [{"status": "passed", "attachments": observations}]}]}]}]}
    evidence = acceptance_runtime.build_full_evidence(raw, 0, checks, head="h", root=tmp_path, output=tmp_path,
                                                      directory=tmp_path, relative=str)
    assert evidence["checks"]["AC-1.1"]["status"] == "passed"
    assert evidence["checks"]["AC-1.2"]["status"] == "error"
    step, = evidence["scenarios"]["AC-1.2"]["tests"][0]["steps"]
    assert "aria is empty" in step["error"]["message"] and "aria" not in step["attachments"]


def test_staged_config_takes_the_app_origins_from_the_repository_config(tmp_path):
    # r5 2026-12-04: the SA evidence run got no SDLC_QA_API_URL/WEB_URL; 128 of 132 checks failed on "Invalid URL".
    checks = parse_checks(SA_CHECK, {"AC-1"})
    lane_dir = tmp_path / "lane"
    (lane_dir / "tests").mkdir(parents=True)
    (lane_dir / "adapter").mkdir()
    for name in sorted(acceptance_runtime.output_paths(checks)):
        (lane_dir / name).parent.mkdir(parents=True, exist_ok=True)
        (lane_dir / name).write_text("export {};\n", encoding="utf-8")
    for name in (acceptance_runtime.API_FILE, acceptance_runtime.WEB_FILE):
        (lane_dir / name).write_text("export const api = {}; export const web = {};\n", encoding="utf-8")
    baseline = tmp_path / "h"
    baseline.mkdir()
    with acceptance_runtime.staged_sources(baseline, lane_dir, checks, full=True) as stage:
        config = (stage / "playwright.config.ts").read_text(encoding="utf-8")
        tsconfig = json.loads((stage / "tsconfig.json").read_text(encoding="utf-8"))
    assert config.startswith('import base from "../playwright.config";')
    assert 'process.env.SDLC_QA_API_URL ||= origin("api")' in config
    assert 'process.env.SDLC_QA_WEB_URL ||= String(base.use?.baseURL ?? "") || origin("web")' in config
    assert "baseURL: process.env.SDLC_QA_WEB_URL" in config
    assert "actionTimeout: 15000, navigationTimeout: 30000 } };" in config  # r5 P46
    assert tsconfig["exclude"] == ["playwright.config.ts"]
