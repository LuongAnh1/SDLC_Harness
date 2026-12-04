"""N3-A checks, replay, and parallel Design wiring with fake Codex turns."""

from dataclasses import replace
from contextlib import contextmanager, nullcontext
import base64
import json
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from sdlc_harness.application import ApplicationCommand, ApplicationService
from sdlc_harness.application.action_specs import ACTION_SPECS
from sdlc_harness.core.config import load_settings
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.interfaces.cli import build_parser, command_from_args
from sdlc_harness.llm.client import LlmCompletion
from sdlc_harness.llm.codex import CodexTurn
from sdlc_harness.storage import RuntimeStore
from sdlc_harness.workflows import acceptance_lane as lane
from sdlc_harness.workflows import design_markdown_flow as design
from sdlc_harness.workflows import phase2
from sdlc_harness.workflows import phase3
from sdlc_harness.workflows import acceptance_runtime
from sdlc_harness.workflows import acceptance_stage as sa
from sdlc_harness.workflows.acceptance_checks import parse_addendum, parse_checks, parse_review
from sdlc_harness.workflows.acceptance_self_check import check_adapter, check_api_adapter, check_tests
from tests.test_agent_worktrees import git as git_command
from tests import test_agent_worktrees as worktree_fixtures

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
                                   "reviewer_model": "gpt-6-sol", "reviewer_effort": "high"}
    assert json.loads((rig.root / "checks.json").read_bytes())["checks"][0]["id"] == "AC-1.1"
    assert set(git_command(rig.root, "ls-tree", "--name-only", "HEAD").splitlines()) == set(lane._FILES)
    assert git_command(rig.root, "rev-list", "--count", "HEAD") == "1"
    finished = git_command(rig.root, "rev-parse", "HEAD")
    journal = (rig.root / "journal.jsonl").read_bytes()
    assert lane._journal(rig.root)[-1]["sha"] == finished
    assert run(rig)["status"] == "completed"
    assert git_command(rig.root, "rev-parse", "HEAD") == finished
    assert len(rig.calls) == 2 and (rig.root / "journal.jsonl").read_bytes() == journal


@pytest.mark.parametrize("cause", ["blank_review", "findings"])
def test_resume_keeps_checked_drafts_and_recorded_reviews(rig, cause):
    rig.replies[:] = ([write_checks(), "", "Still missing the table"]
                      if cause == "blank_review" else [write_checks(), FINDINGS] * 3)
    assert run(rig)["status"] == "blocked"
    before = (rig.root / "journal.jsonl").read_bytes()
    rig.replies[:] = [PASS] if cause == "blank_review" else [write_checks(), PASS]
    assert run(rig, through_cli=True, reason="Owner resumed after inspecting the lane")["status"] == "completed"
    assert (rig.root / "journal.jsonl").read_bytes().startswith(before)
    rows = lane._journal(rig.root)
    resumed, = [row for row in rows if row["type"] == "LaneResumed"]
    assert resumed["reason"] == "Owner resumed after inspecting the lane"
    reviewed = [row["revision"] for row in rows if row["type"] == "Reviewed"]
    assert reviewed == ([0] if cause == "blank_review" else [0, 1, 2, 3])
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


@pytest.mark.parametrize("cause", ["syntax", "blank_review", "findings", "rewritten_addendum"])
def test_lane_blocks_and_retains_journal_without_restarting_failed_work(rig, cause):
    if cause == "syntax":
        rig.replies[:] = [write_checks(""), write_checks("")]
    elif cause == "blank_review":
        rig.replies[:] = [write_checks(), "", ""]
    elif cause == "findings":
        rig.replies[:] = [write_checks(), FINDINGS] * 3
    else:
        replace_earlier = write_checks(addendum=ADDENDUM.replace("Scope of a request", "Changed ambiguity"))
        rig.replies[:] = [write_checks(addendum=ADDENDUM), FINDINGS, replace_earlier, replace_earlier]
    result = run(rig)
    assert result["status"] == "blocked"
    assert {"syntax": "one retry", "blank_review": "Inconclusive", "findings": "two revisions",
            "rewritten_addendum": "append-only"}[cause] in result["last_error"]["message"]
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
    state.pop("acceptance_lane_config")
    state.pop("acceptance_lane")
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
        timeline.append("spawn")
        return 123

    def design_run(**kwargs):
        assert bool(kwargs.get("acceptance_enabled")) is enabled
        timeline.append("design")
        return design.DesignMarkdownResult({"units": [], "design_decisions": [], "scenario_paths": []},
                                           "design.md", "design.mmd", {}, [], None)

    monkeypatch.setattr(phase2, "spawn_lane", spawn)
    monkeypatch.setattr(phase2, "run_markdown_design", design_run)
    settings = replace(rig.settings, acceptance_lane=enabled, acceptance_codex_model="owner-approved-model")
    result = phase2.PhaseTwoWorkflow(settings)._start_hoc_design(state=state, run_id=RUN)
    assert timeline == (["spawn", "design"] if enabled else ["design"])
    checkpoint = result["pending_checkpoint"]
    assert ("acceptance_lane" in result) is enabled and ("acceptance_lane" in checkpoint) is enabled
    if not enabled:
        with pytest.raises(HarnessError, match="not enabled at Requirement approval"):
            run(rig, through_cli=True)
        return
    assert checkpoint["acceptance_lane"]["pid"] == 123
    rig.replies[:] = [write_checks(addendum=ADDENDUM), PASS, write_tests, TEST_PASS]
    assert run(rig, through_cli=True)["status"] == "waiting_design"
    assert rig.constructors[-1]["model"] == "owner-approved-model"
    got = ApplicationService(root=rig.store.repo_root).execute(
        ApplicationCommand(name="get-status", arguments={"run_id": RUN}, runtime_root=rig.store.runtime_root)
    )
    assert got["acceptance_lane"] == lane.lane_state("waiting_design", step=2)
    shown = got["pending_checkpoint"]["acceptance_lane"]
    assert shown["checks_ref"].endswith("/acceptance/checks.md")
    assert shown["addendum"][0]["check"] == "AC-1.1"


def test_spawn_uses_detached_cli_and_a_lane_log(rig, monkeypatch):
    def launch(argv, **kwargs):
        assert argv[1:4] == ["-m", "sdlc_harness.interfaces.cli", "acceptance-lane"]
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
    workflow = phase3.PhaseThreeWorkflow(rig.settings)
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
        def application(self):
            yield "http://127.0.0.1:45000", "", {}

        def typecheck(self, root, checks):
            rig.checked.append(checks)

        def run(self, root, checks):
            rig.controls.append(checks)
            return {"AC-1.1": {"status": outcomes.pop(0), "evidence_ref": "fake-evidence.json"}}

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


def write_api(root, task, *, source=API):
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
        rig.replies += [write_api, HONEST, revised_adapter, rereview]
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
        assert sum(row["type"] == "AcceptanceTestsRevised" for row in journal) == 1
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
        reports = [{"status": "passed", "attachments": [{"name": "acceptance-check", "body": base64.b64encode(
            json.dumps({"ids": ["AC-1.1"], "layer": "api", "title": "accepts", "status": status,
                        "trial": number, "ordinal": 1}).encode()).decode()}]}
            for number, status in enumerate(statuses, 1)]
        raw = {"errors": [], "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [{"results": reports}]}]}]}
        return acceptance_runtime.build_full_evidence(raw, 0, checks, head="h", root=tmp_path, output=tmp_path,
                                                      directory=tmp_path, relative=str)["checks"]["AC-1.1"]

    assert capture(["passed"] * 3)["status"] == "passed"
    failed = capture(["passed", "failed", "passed"])
    assert failed["status"] == "failed" and len(failed["attempts"]) == 3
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
        return acceptance_runtime.build_full_evidence(report, 0, checks, head=head, root=root,
                                                      output=root, directory=directory, relative=str, ux=ux, phone=phone)

    monkeypatch.setattr(acceptance_runtime, "_run_viewport", run_viewport)
    evidence = acceptance_runtime.run_full(tmp_path, tmp_path, checks, head="h", directory=tmp_path,
                                           store=None, run_id=RUN, verification_policy=None, extra_env={"SDLC_QA_UX": "1"})
    assert calls == [(False, True, "acceptance"), (True, True, "acceptance")]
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
    (WEB + "\nexpect(1);", "may not use expect"),
    ("import { foo } from '../tests/ac-1.acc';\n" + WEB, "outside test files"),
])
def test_sa_web_adapter_rules(tmp_path, bad, message):
    write_tests(tmp_path, "", source=SA_SOURCE)
    (tmp_path / "adapter").mkdir()
    (tmp_path / acceptance_runtime.WEB_FILE).write_text(bad, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        check_adapter(tmp_path, parse_checks(SA_CHECK, {"AC-1"}), "web", full=True)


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
        rig.replies += [lambda root, task: write_api(root, task, source=API + "\n// Mapping repaired"), HONEST, HONEST]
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
    # A test that dies before its steps on a new table: its checks are red, not errors.
    setup = {"errors": [], "stats": {}, "suites": [{"specs": [{"file": "ac-1.acc.ts", "tests": [{"results": [
        {"status": "failed", "error": {"message": 'error: relation "ArticleDraftOperation" does not exist'}}]}]}]}]}
    reasons = {}
    assert set(acceptance_runtime.classify_report(setup, 1, checks, catalog=catalog, reasons=reasons).values()) == {"failed"}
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


def test_owner_restarts_step_two_from_scratch(rig, monkeypatch):
    # Owner 2026-12-03 (r5): step 2 runs again; its earlier rows are set aside, steps 0-1 and the tests stay.
    adapter_ready(rig, monkeypatch, ["error", "error", "error"])
    rig.replies += [write_api, HONEST, write_api, HONEST, write_api]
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
            def application(self):
                yield "http://127.0.0.1:45000", "", {}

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
    assert set(acceptance_runtime.classify_report(setup, 1, checks, reasons=reasons).values()) == {"failed"}
    assert set(reasons.values()) == {"feature_missing_on_baseline"}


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
    from sdlc_harness.workflows import hoc_execution_flow

    source = Path(sa.__file__).read_text(encoding="utf-8")
    emitted = set(_re.findall(r'_event\(\s*"([A-Za-z]+)"', source))
    assert "AccAdapterAcceptedWithFindings" in emitted
    assert emitted <= hoc_execution_flow._FLOW_EVENTS, emitted - hoc_execution_flow._FLOW_EVENTS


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
