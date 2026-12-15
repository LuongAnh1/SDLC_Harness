"""Exercise test-first turns with the existing temporary worktrees and fake worker."""

from dataclasses import replace
from threading import Barrier

import pytest

from sdlc_harness.agents.execution.turn import turn_packet
from sdlc_harness.workflows.execution.engine.merge_queue import GateResult
from sdlc_harness.workflows.execution import flow
from sdlc_harness.workflows.execution.engine import shared
from tests import test_hoc_execution_flow as early
from tests import test_hoc_execution_flow_late as late

pytestmark = early.pytestmark
workspace = early.workspace

TEST = {"base": "src/base.test.ts", "G-1": "src/a.test.ts", "G-2": "src/b.test.ts"}
PRODUCT = {task: path.replace(".test.ts", ".ts") for task, path in TEST.items()}


def declaration(path, expect="red"):
    why = "Already returns the approved result" if expect == "already_holds" else ""
    return f"## Test-first\n| File | Proves | Expect | Why |\n| --- | --- | --- | --- |\n| {path} | AC-1 | {expect} | {why} |\nDONE"


def rig(workspace, *, tasks=("G-1",), mode="a", behavior=None, enabled=True, status=None, full=False):
    checked = []

    def worker(role, root, packet, read_only):
        if behavior:
            answer = behavior(role, root, packet, read_only)
            if answer is not None:
                return answer
        if "Test-first step T." in packet:
            task = early.task_group(packet)
            early.WRITE(root, TEST[task], f"tests for {task}\n")
            return declaration(TEST[task])
        return None

    def gate(*, unit_file=None, required_green_unit_files=(), **options):
        def run(root):
            checked.append((root, unit_file, set(required_green_unit_files)))
            if unit_file:
                assert (root / unit_file).is_file()
                verdict = status(root, unit_file) if status else "failed"
                summary = "Cannot find module './a.js' imported from src/a.test.ts" if verdict == "load_error" else verdict
                return GateResult(verdict == "passed", "unit", summary, f"red-{unit_file}.json", {unit_file: verdict})
            for path in required_green_unit_files:
                assert (root / path).is_file() and (root / path.replace(".test.ts", ".ts")).is_file()
            return GateResult(True, "unit", "passed", "green.json")
        return run

    ctx = (late.make_context(workspace, mode=mode, override=worker, gate=gate) if full else
           early.context(workspace, mode=mode, callback=worker, gate=gate))
    ctx.plan.setdefault("test_rules", {})["test_suffixes"] = [".test.ts"]
    plans = {row["group_id"]: row for row in ctx.plan["groups"]}
    plans["base"] = ctx.plan["base"]
    for task in tasks:
        plans[task]["new_tests"] = [TEST[task]]
        ctx.plan["test_intents"].append({"task": task, "level": "unit", "path": TEST[task],
                                         "proves": ["AC-1"], "intent": f"Check {task}"})
    return replace(ctx, test_first=enabled, new_design_files=set(PRODUCT.values())), checked


def rows(ctx, kind):
    return [row for row in early.events(ctx) if row["type"] == kind]


@pytest.mark.parametrize("mode", ["a", "b"])
def test_two_group_turns_test_then_code_then_merge(workspace, mode):
    _, _, h, _ = workspace
    entered = Barrier(2)
    t_heads = {}

    def worker(role, root, packet, read_only):
        if not role.startswith("agent-"):
            return None
        task = early.task_group(packet)
        if task in ("G-1", "G-2") and "Test-first step T." in packet:
            t_heads[task] = early.GIT(root, "rev-parse", "HEAD")
            if mode == "b":
                entered.wait(timeout=25)
            else:
                early.WRITE(root, TEST[task], f"tests for {task}\n")
                early.self_check(root, packet, "DONE", issue="must list exactly")
                answer = declaration(TEST[task])
                early.self_check(root, packet, answer)
                return answer
        elif task in t_heads:
            assert "## Locked unit tests" in packet and TEST[task] in packet
            assert (root / TEST[task]).is_file()
            assert early.GIT(root, "rev-parse", "HEAD") == t_heads[task]
        return None

    ctx, checked = rig(workspace, tasks=("G-1", "G-2"), mode=mode, behavior=worker)
    late.advance(ctx, "base_done", "wave_done")
    tested = rows(ctx, "TestFirstChecked")
    assert {tuple(row["groups"]) for row in tested} == {("G-1",), ("G-2",)}
    for row in tested:
        task, = row["groups"]
        path = TEST[task]
        assert (h / path).is_file()
        assert early.GIT(h, "rev-parse", f"HEAD:{path}") == row["files"][0]["blob"]
        code = next(check for check in rows(ctx, "TurnChecked") if check["groups"] == [task])
        assert row["version"] < code["version"] and code["session_id"] == row["session_id"]
        assert code["gate"]["ok"] and code["sha"]
        assert early.GIT(h, "diff-tree", "--no-commit-id", "--name-only", "-r", code["sha"]).splitlines() == [
            path, PRODUCT[task],
        ]
    assert {path for _, path, _ in checked if path} == {TEST["G-1"], TEST["G-2"]}
    assert {tuple(row["groups"]) for row in rows(ctx, "TestFirstSkipped")} == {("base",), ("G-3",)}
    assert len(rows(ctx, "MergeStarted")) == 3


def test_split_group_runs_test_first_only_for_the_slice_that_owns_the_test(workspace):
    test, source = "src/later.test.ts", "src/later.ts"
    work = []

    def worker(role, root, packet, read_only):
        if role != "agent-1":
            return None
        task = early.task_group(packet)
        if task == "G-1#1":
            assert "Test-first step T." not in packet and test not in packet
            assert not (root / test).exists()
            early.WRITE(root, "src/a.ts", "first unit\n")
            work.append("first code")
            return "DONE"
        if task == "G-1#2":
            assert test in packet
            if "Test-first step T." in packet:
                assert not (root / source).exists()
                early.WRITE(root, test, "checks the later unit\n")
                work.append("second test")
                return declaration(test)
            assert f"## Locked unit tests\n\n- `{test}`" in packet
            early.WRITE(root, source, "second unit\n")
            work.append("second code")
            return "DONE"
        return None

    ctx, checked = rig(workspace, tasks=(), behavior=worker)
    group = ctx.plan["groups"][0]
    group["units"].append("U-5")
    group["files"].append(source)
    group["slices"] = [["U-2"], ["U-5"]]
    group["new_tests"] = [test]
    ctx.plan["units"] = [{"id": "U-2", "files": ["src/a.ts"]}, {"id": "U-5", "files": [source]}]
    ctx.plan["schedule"]["mode_a"]["agents"][0]["turns"] = [["G-1#1"], ["G-1#2"], ["G-2"], ["G-3"]]
    ctx.plan["test_intents"] = [{"task": "G-1", "anchor": "U-5", "level": "unit", "path": test,
                                  "proves": ["AC-1"], "intent": "Checks the later unit"}]

    late.advance(ctx, "base_done", "wave_done")
    assert work == ["first code", "second test", "second code"]
    tested, = rows(ctx, "TestFirstChecked")
    assert tested["groups"] == ["G-1#2"]
    assert [path for _, path, _ in checked if path] == [test]
    assert {frozenset(required) for _, _, required in checked if required} == {frozenset({test})}


@pytest.mark.parametrize("problem", ["passes", "non_test", "parse_error", "second_miss", "already_holds", "load_error"])
def test_red_green_declarations_and_one_correction(workspace, problem):
    calls = 0
    path = TEST["G-1"]

    def worker(role, root, packet, read_only):
        nonlocal calls
        if "Test-first step T." not in packet:
            return None
        calls += 1
        early.WRITE(root, path, "passes\n" if problem == "second_miss" or problem == "passes" and calls == 1 else "test\n")
        if problem == "non_test":
            other = root / PRODUCT["G-1"]
            if calls == 1:
                early.WRITE(root, PRODUCT["G-1"], "too early\n")
            else:
                assert "only in-scope unit test files" in packet
                other.unlink()
        if problem == "parse_error" and calls == 1:
            return "DONE"
        if problem in {"passes", "second_miss"} and calls == 2:
            assert "declared red but passes" in packet
        return declaration(path, "already_holds" if problem == "already_holds" else "red")

    def status(root, path):
        if problem == "load_error":
            return "load_error"
        return "passed" if problem == "already_holds" or (root / path).read_text() == "passes\n" else "failed"

    ctx, _ = rig(workspace, behavior=worker, status=status)
    late.advance(ctx, "base_done")
    outcome = flow.run_hoc_execution(ctx)
    expected_calls = 1 if problem in {"already_holds", "load_error"} else 2
    assert calls == expected_calls
    assert len(rows(ctx, "TestFirstCorrection")) == expected_calls - 1
    if problem == "second_miss":
        assert outcome.status == "stopped" and "Test-first correction failed" in outcome.reason
        assert not rows(ctx, "TestFirstChecked") and not rows(ctx, "MergeStarted")
    else:
        assert outcome.status == "wave_done", outcome
        assert rows(ctx, "TestFirstChecked")[0]["files"][0]["status"] == {
            "already_holds": "passed", "load_error": "load_error",
        }.get(problem, "failed")
    assert not any(row["fix"] for row in rows(ctx, "TurnStarted"))


@pytest.mark.parametrize("dispute", ["none", "accept", "reject"])
@pytest.mark.parametrize("restore_baseline", [False, True])
def test_locked_edit_requires_a_dispute_and_acceptance(workspace, dispute, restore_baseline):
    path = TEST["G-1"]
    _, _, h, _ = workspace
    if restore_baseline:
        early.WRITE(h, path, "refined test\n")
        early.GIT(h, "add", path)
        early.GIT(h, "commit", "-m", "Existing test on the base")

    def worker(role, root, packet, read_only):
        if role.startswith("reviewer-scope-"):
            assert read_only and dispute != "none"
            assert "test_first_locked" in packet and "T log ref" in packet
            assert "-tests for G-1" in packet and "+refined test" in packet
            return f"| File | Verdict | Reason |\n| --- | --- | --- |\n| {path} | {dispute} | Checked AC-1 |\n"
        if role != "agent-1" or early.task_group(packet) != "G-1" or "Test-first step T." in packet:
            return None
        if packet.startswith("# Fix"):
            assert "test_first_locked" in packet
            early.WRITE(root, path, "tests for G-1\n")
            return None
        early.WRITE(root, path, "refined test\n")
        early.WRITE(root, PRODUCT["G-1"], "a\n")
        if dispute == "none":
            return "DONE"
        answer = f"## Test disputes\n| File | Why |\n| --- | --- |\n| {path} | Removes an incidental constraint |\nDONE"
        if dispute == "accept":
            early.self_check(root, packet, "DONE", issue="No Test disputes row for the locked test")
            early.self_check(root, packet, answer.replace("Removes an incidental constraint", ""),
                             issue="Invalid or duplicate File row")
            early.self_check(root, packet, answer)
        return answer

    ctx, _ = rig(workspace, behavior=worker)
    late.advance(ctx, "base_done", "wave_done")
    edits = rows(ctx, "TestDispute")
    rejections = [cause for row in rows(ctx, "TurnChecked") for cause in row["causes"]]
    if dispute == "accept":
        edit, = edits
        assert edit["file"] == path and edit["old_blob"] != edit["new_blob"]
        assert edit["new_blob"] == early.GIT(h, "rev-parse", f"HEAD:{path}")
        assert edit["reason"] == "Checked AC-1" and not rejections
        assert (h / path).read_text() == "refined test\n"
    else:
        assert not edits and rejections[0]["cause"] == "test_first_locked"
        assert (h / path).read_text() == "tests for G-1\n"
        assert len(rows(ctx, "TestDisputeRejected")) == int(dispute == "reject")
    assert len(rows(ctx, "TestFirstChecked")) == 1


def test_merge_rechecks_a_locked_test_missing_from_the_submitted_diff(workspace):
    _, _, h, _ = workspace
    path = TEST["G-1"]
    early.WRITE(h, path, "baseline\n")
    early.GIT(h, "add", path)
    early.GIT(h, "commit", "-m", "Existing test")
    ctx, _ = rig(workspace)
    late.advance(ctx, "base_done")
    run = flow._Execution(ctx)
    run._sync_agents()
    actor = run.actors["agent-1"]
    started, inbox, _ = run._next(actor)
    run._receive_turn(actor, started, run._turn_job(actor, started, inbox))
    root = ctx.worktrees.root(1)
    early.WRITE(root, path, "baseline\n")
    early.WRITE(root, PRODUCT["G-1"], "implementation\n")
    early.GIT(root, "add", PRODUCT["G-1"])
    early.GIT(root, "commit", "-m", "Historical submission missing its locked test")
    sha = early.GIT(root, "rev-parse", "HEAD")
    run.events.append({"type": "TurnChecked", "test_first_turn": started["version"], "sha": sha, "result": "queued"})
    previous = early.GIT(h, "rev-parse", "HEAD")
    result = run._integrate(flow.git.Commit(1, actor.id, sha), (), previous)
    assert result.result == "integration_gate_failed" and path in result.gate.summary
    assert early.GIT(h, "rev-parse", "HEAD") == previous


def test_base_and_final_review_see_green_evidence_and_report(workspace):
    base, group = TEST["base"], TEST["G-1"]

    def worker(role, root, packet, read_only):
        if role in {"reviewer-base", "reviewer-final"}:
            assert read_only and "test_first.md" in packet
            evidence = (root / "docs/sdlc-local/test_first.md").read_text()
            assert base in evidence and "green.json" in evidence
            assert (group in evidence) == (role == "reviewer-final")
        return None

    ctx, _ = rig(workspace, tasks=("base", "G-1"), behavior=worker, full=True)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    report = late.artifact(ctx, "hoc_execution_report_v1.json")["test_first"]
    assert report["totals"]["red"] == 2 and report["totals"]["tokens"] == 10
    assert report["totals"]["skipped"] == 2
    assert [row["green_log_ref"] for row in report["turns"]] == ["green.json", "green.json"]


def test_ux_cannot_commit_a_locked_unit_test_without_a_dispute(workspace):
    _, _, h, _ = workspace
    path = TEST["base"]

    def worker(role, root, packet, read_only):
        if role == "reviewer-scope-integration":
            assert read_only and "test_first_locked" in packet and "Only presentation changed" in packet
            return f"| File | Verdict | Reason |\n| --- | --- | --- |\n| {path} | accept | AC-1 retained |\n"
        return None

    ctx, _ = rig(workspace, tasks=("base",), behavior=worker)
    late.advance(ctx, "base_done")
    run = flow._Execution(ctx)
    run._in_su = True
    head = run._head(h)
    early.WRITE(h, path, "refined base test\n")
    fixes = [{"id": "UX-1", "status": "fixed", "files": [path], "evidence": "Changed presentation"}]

    run._ux_event("UxFixAnswer", step="ux-no-dispute", rows=fixes)
    rejected = run._ux_check_turn("ux-no-dispute", head, head, "", (), (), {}, "src", None)
    assert rejected["status"] == "rejected" and rejected["causes"][0]["cause"] == "test_first_locked"
    assert run._head(h) == head

    run._ux_event("UxFixAnswer", step="ux-dispute", rows=fixes, dispute_answer=(
        f"## Test disputes\n| File | Why |\n| --- | --- |\n| {path} | Only presentation changed |\n"
    ))
    checked = run._ux_check_turn("ux-dispute", head, head, "", (), (), {}, "src", None)
    commit = run._ux_commit("ux-dispute", checked)
    edit, = rows(ctx, "TestDispute")
    assert edit["sha"] == commit["sha"] and edit["agent_id"] == "integration"
    assert run._test_first_report()["totals"]["lock_rejections"] == 1
    run._audit_test_first_head()
    run._save(ux_epoch=1, ux_start_head=commit["sha"])
    run._audit_test_first_head()
    assert run._test_first_report()["totals"]["disputes_accepted"] == 1
    run._save(ux_epoch=2, ux_start_head=head)
    assert run._test_first_locks()[path]["blob"] == edit["old_blob"]
    assert run._test_first_report()["totals"]["disputes_accepted"] == 0


@pytest.mark.parametrize("resume", ["interrupted_t", "between", "mismatch"])
def test_resume_preserves_the_test_first_boundary(workspace, resume):
    path = TEST["G-1"]

    def worker(role, root, packet, read_only):
        if resume == "interrupted_t" and "Test-first step T." in packet:
            assert packet.startswith(shared._INTERRUPT)
            assert (root / path).read_text() == "partial\n"
        return None

    ctx, _ = rig(workspace, behavior=worker)
    late.advance(ctx, "base_done")
    run = flow._Execution(ctx)
    run._sync_agents()
    run._save(wave_prepared=True)
    actor = run.actors["agent-1"]
    started, inbox, interrupted = run._next(actor)
    assert started["turn_kind"] == "test_first" and not interrupted
    root = ctx.worktrees.root(1)
    if resume == "interrupted_t":
        early.WRITE(root, path, "partial\n")
    else:
        run._receive_turn(actor, started, run._turn_job(actor, started, inbox))
        assert run._unfinished(actor) is None and run._state(actor)["status"] != "working"
        if resume == "mismatch":
            early.WRITE(root, path, "owner edit\n")
    result = flow.run_hoc_execution(ctx)
    if resume == "mismatch":
        assert result.status == "stopped" and "changed before step C" in result.reason
        assert (root / path).read_text() == "owner edit\n"
    else:
        assert result.status == "wave_done", result
        assert len(rows(ctx, "TestFirstChecked")) == 1


def test_feature_off_keeps_legacy_packet_and_event_protocol(workspace):
    ctx, gates = rig(workspace, enabled=False, tasks=("base", "G-1"))
    late.advance(ctx, "base_done", "wave_done")
    base_packet = ctx.worker.calls[0][1]
    commands = flow._Execution(ctx).commands
    work_packet, _, self_check = base_packet.partition("\n\n## Check your draft answer")
    assert "turn_check.py -" in self_check
    assert work_packet == turn_packet(ctx.plan, ["base"], mode="a", role="base", barrels=ctx.barrels,
                                              new_design_files=ctx.new_design_files, typecheck=commands["typecheck"],
                                              unit=commands["unit"])
    assert all(not row["type"].startswith("Test") for row in early.events(ctx))
    assert all("test_first" not in row["turn_kind"] for row in rows(ctx, "TurnStarted"))
    assert all(path is None and not required for _, path, required in gates)
