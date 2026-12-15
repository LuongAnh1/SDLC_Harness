"""Late H-OC stages with local Git, fake turns and a typed fake pipeline."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from sdlc_harness.core.errors import HarnessError
from sdlc_harness.verification.runner import HARNESS_LANE_STAGES, VerificationResult, VerificationStageResult
from sdlc_harness.verification.registry import resolve_verification_stage_specs
from sdlc_harness.workflows.execution import base, flow, wave
from sdlc_harness.workflows.execution.engine import journal, locked_tests, shared
from sdlc_harness.workflows.execution.agent_tools import finding_edits as hoc_finding_edits
from sdlc_harness.workflows.execution.report import execution_metrics
from tests._support import REPO_ROOT
from tests.execution import test_flow_early as early

pytestmark = early.pytestmark
workspace = early.workspace
WRITE = early.WRITE
PRODUCT = "## Product fixes\n\n| Unit | Failing check | Evidence |\n| --- | --- | --- |\n"
FINDINGS = "## Findings\n\n| F-n | Units | Requirement/Design ID | Problem | Evidence |\n| --- | --- | --- | --- | --- |\n"
REJECTED = "## Rejected findings\n\n| F-n | Evidence |\n| --- | --- |\n"
FINDING_TESTS = "## Finding tests\n\n| F-n | Test | Level | Untestable reason |\n| --- | --- | --- | --- |\n"
RECHECK = "| F-n | Verdict | Evidence |\n| --- | --- | --- |\n"
DECISIONS = "| F-n | Decision | Units | Tests | Evidence |\n| --- | --- | --- | --- | --- |\n"
SPEC = "tests/e2e/finding.spec.ts"
ONE_FINDING = FINDINGS + "| F-1 | U-2 | R-1 | Problem | Evidence |\n"


class Pipeline:
    def __init__(self, failures=()):
        self.failures = list(failures)
        self.calls = []

    def run_harness_stages(self, *, target_path, run_id, verification_policy, stage_ids, seed_test_env=None):
        assert stage_ids == tuple(stage for stage in verification_policy.stage_ids if stage not in HARNESS_LANE_STAGES)
        self.calls.append((target_path, stage_ids))
        fail = self.failures.pop(0) if self.failures else None
        rows = []
        for stage in stage_ids:
            rows.append(VerificationStageResult(
                stage, "failed" if stage == fail else "passed", (), ".", 30, int(stage == fail), .5, "", "",
                f"{stage} result",
            ))
            if stage == fail:
                break
        return VerificationResult(
            "failed" if fail else "passed", "", str(target_path), int(bool(fail)), 1, "", "", "Pipeline result",
            planned_stage_ids=stage_ids, executed_stage_ids=tuple(row.stage_id for row in rows), stage_results=tuple(rows),
        )


def make_context(workspace, *, override=None, failures=(), mode="a", findings="none", gate=None):
    plan = early.plan()
    plan["integration"] = {"units": ["U-5"], "files": ["src/check.ts"], "tests": [],
                           "new_tests": ["tests/api.spec.ts", "tests/ui.spec.ts", "tests/other.spec.ts", SPEC]}
    plan["test_rules"] = {"e2e_roots": ["tests/e2e"]}
    plan["test_intents"] = [
        {"task": "integration", "level": level, "proves": ["R-1"], "path": path, "intent": intent}
        for level, path, intent in [
            ("api", "tests/api.spec.ts", "Only API intent"),
            ("ui", "tests/ui.spec.ts", "Only UI intent"),
            ("other", "tests/other.spec.ts", "Other check intent"),
        ]
    ]
    pipeline = Pipeline(failures)

    def worker(role, root, task, read_only):
        if override:
            response = override(role, root, task, read_only)
            if response is not None:
                return response
        if role == "integration":
            if "Work on check files" in task:
                assert "Only API intent" in task and "Other check intent" in task and "Only UI intent" not in task
                assert "Canned profile facts." in task
                WRITE(root, "src/check.ts", "check\n")
                WRITE(root, "tests/api.spec.ts", "api\n")
                return "DONE"
            if "Work on UI intents" in task:
                assert "Only UI intent" in task and "Only API intent" not in task
                WRITE(root, "tests/ui.spec.ts", "ui\n")
                return "DONE"
            if "## Write finding tests" in task:
                return FINDING_TESTS + "| F-1 | | | Requires a unit test |\nDONE"
            raise RuntimeError("Unscripted integration repair")
        if role == "reviewer-final" and task.startswith("# reviewer-final recheck"):
            assert read_only
            return RECHECK + "| F-1 | ok | Approved behavior restored |"
        if role == "reviewer-final":
            assert read_only
            local = root / "docs/sdlc-local"
            assert (local / "plan_graph_v1.md").read_text() == "# Approved Plan"
            assert "src/base.ts" in (local / "execution.diff").read_text()
            assert json.loads((local / "pipeline.json").read_text())["status"] == "passed"
            return findings
        return None

    ctx = early.context(workspace, mode=mode, callback=worker, approved=plan, gate=gate)
    return replace(ctx, integration_facts="Canned profile facts.", plan_report="# Approved Plan", pipeline_runner=pipeline)


def advance(ctx, *statuses):
    for status in statuses:
        result = flow.run_hoc_execution(ctx)
        assert result.status == status, result
    return result


def artifact(ctx, filename):
    return json.loads(early.record(ctx, filename).read_bytes())


def test_mode_a_end_to_end_stages_and_final_none(workspace):
    def worker(role, root, task, read_only):
        if role == "reviewer-final" and not task.startswith("Format-only"):
            return FINDINGS + "| F-1 | U-999 | R-1 | Unknown unit | Evidence |\n"
        return None

    ctx = make_context(workspace, override=worker)
    advance(ctx, "base_done", "wave_done", "integration_done")
    assert len(ctx.pipeline_runner.calls) == 2
    result = advance(ctx, "execution_review_pending")
    calls = len(ctx.worker.calls)
    assert advance(ctx, "execution_review_pending").artifacts == result.artifacts
    assert len(ctx.worker.calls) == calls and len(ctx.pipeline_runner.calls) == 3
    assert len([role for role, _, _ in ctx.worker.calls if role == "reviewer-final"]) == 2
    report = artifact(ctx, "hoc_execution_report_v1.json")
    assert not report["findings"]
    assert all(stage["status"] == "passed" for stage in report["pipeline"]["stages"])
    assert "ui.spec.ts" in report["diff_stat"]["integration"]
    assert early.record(ctx, "hoc_execution_report_v1.md").is_file()
    metrics = artifact(ctx, "hoc_execution_metrics_v1.json")
    assert set(metrics["stages"]) == {f"S{number}" for number in range(7)}
    assert all(value["duration_seconds"] >= 0 for value in metrics["stages"].values())
    assert metrics["commit_results"]["merged"] == 6
    assert sum(commit["queue_wait_seconds"] is not None for commit in metrics["commits"].values()) == 3
    assert metrics["idle_seconds_s3"]["agent-1"] >= 0
    assert any(row["usage"] == {"total_tokens": 5} for row in metrics["turns"])


@pytest.mark.parametrize("pinned", [False, True])
def test_sa_replaces_sq_and_sets_the_grading_head(workspace, monkeypatch, pinned):
    ctx = replace(make_context(workspace), qa_enabled=True, acceptance_target=3 if pinned else None)
    monkeypatch.setattr(flow, "lane_visibility", lambda *_: {"acceptance_lane": {"status": "waiting_sa", "step": 2}})
    ctx.store.write_state({"run_id": ctx.run_id, "status": "hoc_executing"})

    def stage(exec, *, sa):
        assert sa is pinned
        head = exec._head(exec.h)
        if sa:
            result = {"head": head, "status": "passed", "issues": [], "metrics": {"checks_satisfied": 1}}
            exec.ctx.store._write_json(exec.dir / flow.acceptance.EVIDENCE_JSON, result)
            (exec.dir / flow.acceptance.EVIDENCE_MD).write_text("Acceptance", encoding="utf-8")
            exec._qa_event("AccCompleted", head=head, metrics=result["metrics"])
            exec._save(acceptance_head=head)
        else:
            exec.ctx.store._write_json(exec.dir / "qa_evidence_v1.json", {"head": head, "status": "passed", "scenarios": {}})

    monkeypatch.setattr(flow.acceptance, "run_acceptance", lambda exec: stage(exec, sa=True))
    monkeypatch.setattr(flow._Execution, "_qa", lambda exec: stage(exec, sa=False))
    advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    stages = [row["stage"] for row in early.events(ctx) if row["type"] == "StageFinished"]
    assert stages[-3:] == ["S5", "SA" if pinned else "SQ", "S6"]
    report = artifact(ctx, "hoc_execution_report_v1.json")
    if pinned:
        assert report["acceptance_head"] == report["head"]
        assert artifact(ctx, "hoc_execution_metrics_v1.json")["acceptance"]["acceptance_head"] == report["head"]
    else:
        assert report["qa"]["head"] == report["head"] and "acceptance_head" not in report


@pytest.mark.parametrize("repair", ["tests", "product"])
def test_integration_failure_is_repaired_and_rerun(workspace, repair):
    def worker(role, root, task, read_only):
        if role == "integration" and task.startswith("# Fix"):
            assert "Pipeline failed at" in task and "browser_e2e" in task and "docs/sdlc-local/pipeline.json" in task
            assert json.loads((root / "docs/sdlc-local/pipeline.json").read_text())["status"] == "failed"
            if repair == "tests":
                WRITE(root, "tests/api.spec.ts", "repaired check\n")
                return "DONE"
            answer = (PRODUCT + "| U-1 | contract | Base evidence |\n| U-2 | browser | Agent evidence |\n"
                      "| U-2 | check | More agent evidence |\nDONE")
            early.self_check(root, task, answer.replace("U-2", "U-999"), issue="unknown units: U-999")
            early.self_check(root, task, answer)
            return answer
        if repair == "product" and task.startswith("# Fix") and role in {"agent-1", "base"}:
            target = "src/a.ts" if role == "agent-1" else "src/base.ts"
            assert ("Agent evidence" if role == "agent-1" else "Base evidence") in task
            if role == "agent-1":
                assert (root / "tests/api.spec.ts").is_file()
            WRITE(root, target, "product repair\n")
            return "DONE"
        return None

    ctx = make_context(workspace, override=worker, failures=("browser_e2e",))
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    report = artifact(ctx, "hoc_execution_report_v1.json")
    assert report["flaky_specs"] == [] and report["browser_failures"][0]["stage"] == "browser_e2e"
    if repair == "product":
        assert {row["agent_id"] for row in report["integration_routes"]} == {"agent-1", "base"}
        assert len(next(row["requests"] for row in report["integration_routes"] if row["agent_id"] == "agent-1")) == 2
        history = early.events(ctx)
        routed = next(row for row in history if row["type"] == "TurnChecked" and row.get("route_id") == "pipeline-repair-1:agent-1")
        assert any(row["type"] == "MergeFinished" and row["sha"] == routed["sha"] for row in history)
    else:
        assert report["integration_routes"] == []
    assert len(ctx.pipeline_runner.calls) == 4


def test_regular_integration_routes_product_fixes_before_running_pipeline(workspace):
    def worker(role, root, task, read_only):
        if role == "integration" and "Work on UI intents" in task:
            WRITE(root, "tests/ui.spec.ts", "keep checking the published state\n")
            return PRODUCT + "| U-2 | publish check | Editor still shows Draft |\nDONE"
        if role == "agent-1" and task.startswith("# Fix"):
            assert "Editor still shows Draft" in task and len(ctx.pipeline_runner.calls) == 1
            WRITE(root, "src/a.ts", "show Published\n")
            return "DONE"
        return None

    ctx = make_context(workspace, override=worker)
    advance(ctx, "base_done", "wave_done", "integration_done")
    history = early.events(ctx)
    route = next(row for row in history if row.get("route_id") == "integration-2:agent-1" and row["type"] == "TurnChecked")
    pipeline = next(row for row in history if row["type"] == "PipelineFinished" and row["step"] == "integration-2")
    assert route["version"] < pipeline["version"]
    assert early.GIT(workspace[2], "show", f"{pipeline['head']}:src/a.ts") == "show Published"
    assert not any(row["type"] == "PipelineRepairStarted" for row in history)


@pytest.mark.parametrize("verdict,resume", [
    ("accept", False), ("reject", False), ("revise", False), ("twice", False), ("accept", True),
])
def test_routed_s4_repair_reviews_file_claimed_by_s3_worker(workspace, monkeypatch, verdict, resume):
    path = "src/transport.ts"
    outside = f"## Out of scope\n| File | Why |\n| --- | --- |\n| {path} | Used by the draft reader |\nDONE"
    seen = []

    def worker(role, root, task, read_only):
        if role == "agent-2" and task.startswith("# Work turn"):
            WRITE(root, "src/b.ts", "b\n")
            WRITE(root, path, "transport\n")
            return outside
        if role == "reviewer-scope-agent-2":
            return f"| File | Verdict | Reason |\n| --- | --- | --- |\n| {path} | accept | Needed by G-2 |"
        if role == "integration" and "Work on UI intents" in task:
            WRITE(root, "tests/ui.spec.ts", "check draft reader\n")
            return PRODUCT + "| U-1 | open draft | View stays loading |\nDONE"
        if role == "base" and "## Fix" in task:
            if resume and "scope_rejected" in task and not task.startswith(shared._INTERRUPT):
                return f"BLOCKED: {path} Claimed by agent-2"
            if task.startswith(shared._INTERRUPT):
                assert "View stays loading" in task and "submitted for scope review" in task
                assert (root / path).read_text() == "fixed transport\n"
            if "Scope verdict for this repair" in task:
                assert path in task and "A second refusal blocks this repair" in task
                if verdict in {"revise", "twice"}:
                    WRITE(root, path, "fixed transport\nsecond proposal\n")
                    return outside
                WRITE(root, path, "transport\n")
                WRITE(root, "src/base.ts", "alternative fix\n")
                return "DONE"
            WRITE(root, path, "fixed transport\n")
            return outside
        if role == "reviewer-scope-base":
            assert read_only and "+fixed transport" in task and "Used by the draft reader" in task
            assert "agent-2" in task and "View stays loading" in task
            seen.append(role)
            if len(seen) == 2:
                assert "+second proposal" in task
            decision = verdict
            if verdict in {"twice", "revise"}:
                decision = "accept" if verdict == "revise" and len(seen) == 2 else "reject"
            return f"| File | Verdict | Reason |\n| --- | --- | --- |\n| {path} | {decision} | Scope verdict for this repair |"
        return None

    ctx = make_context(workspace, mode="b", override=worker)
    advance(ctx, "base_done", "wave_done")
    if resume:
        review = flow._Execution._review_scope
        with monkeypatch.context() as legacy:
            def old_review(run, actor, tasks, root, files, answer, scope, parent, repair_requests):
                return review(run, actor, tasks, root, files, answer, scope, parent, ())

            legacy.setattr(flow._Execution, "_review_scope", old_review)
            stopped = advance(ctx, "stopped")
            assert stopped.reason.startswith(f"BLOCKED: {path}") and not seen
        journal.resume_after_stop(ctx.store, ctx.run_id, reason="Review S4 repairs with the owner of the file recorded")
    if verdict == "twice":
        stopped = advance(ctx, "stopped")
        assert "Scope verdict for this repair" in stopped.reason and path in stopped.reason
        assert seen == ["reviewer-scope-base"] * 2
        assert len(ctx.pipeline_runner.calls) == 1
        assert early.GIT(workspace[2], "show", f"HEAD:{path}") == "transport"
        return
    advance(ctx, "integration_done")
    assert seen == ["reviewer-scope-base"] * (2 if verdict == "revise" else 1)
    expected = {"accept": "fixed transport\n", "revise": "fixed transport\nsecond proposal\n", "reject": "transport\n"}
    assert (workspace[2] / path).read_text() == expected[verdict]
    history = early.events(ctx)
    assert [r["agent_id"] for r in history if r["type"] == "ScopeExtended" and path in r["files"]] == ["agent-2"]
    route = [r for r in history if r["type"] == "TurnChecked" and r.get("route_id") == "integration-2:base"]
    decisions = [row["repair_scope_review"][path]["verdict"] for row in route if "repair_scope_review" in row]
    assert decisions == (["reject", "accept"] if verdict == "revise" else [verdict])
    assert len(ctx.pipeline_runner.calls) == 2
    if verdict == "reject":
        assert route[0]["result"] == "scope_rejected" and not route[0].get("sha")


@pytest.mark.parametrize("replay", [None, "unchanged", "changed"])
def test_s5_resume_reviews_base_submission_for_another_workers_file(workspace, monkeypatch, replay):
    path = "src/transport.ts"
    outside = f"## Out of scope\n| File | Why |\n| --- | --- |\n| {path} | Required for the base fix |\nDONE"
    reviews = []

    def worker(role, root, task, read_only):
        if role == "agent-2" and task.startswith("# Work turn"):
            WRITE(root, "src/b.ts", "b\n")
            WRITE(root, path, "original\n")
            return outside
        if role == "reviewer-scope-agent-2":
            return f"| File | Verdict | Reason |\n| --- | --- | --- |\n| {path} | accept | Needed by G-2 |"
        if role == "base" and "## Fix" in task:
            assert not (replay and reviews), "A scope replay must not call the author"
            if task.startswith(shared._INTERRUPT):
                assert (root / path).read_text() == "base repair\n"
            elif "scope_rejected" in task:
                return f"BLOCKED: {path} Claimed by agent-2"
            WRITE(root, path, "base repair\n")
            return outside
        if role == "reviewer-scope-base":
            assert read_only and "F-1" in task and "Required for the base fix" in task
            assert "scope approval does not resolve the finding" in task
            assert "behavior that worked before this diff" in task
            assert "agent-2" in task and "+base repair" in task
            reviews.append(role)
            if replay and len(reviews) == 1:
                return f"| File | Verdict | Reason |\n| --- | --- | --- |\n| {path} | reject | Old verdict |"
            return f"| File | Verdict | Reason |\n| --- | --- | --- |\n| {path} | accept | Necessary |"
        return None

    ctx = make_context(workspace, mode="b", override=worker, findings=ONE_FINDING.replace("U-2", "U-1"))
    advance(ctx, "base_done", "wave_done", "integration_done")
    review = flow._Execution._review_scope
    with monkeypatch.context() as legacy:
        if replay:
            legacy.setattr(base, "_S5_SCOPE_REVIEW_LIMIT", 1)
            legacy.setattr(wave, "_S5_SCOPE_REVIEW_LIMIT", 1)
            assert "Old verdict" in advance(ctx, "stopped").reason
        else:
            legacy.setattr(flow._Execution, "_review_scope",
                           lambda run, *args: review(run, *args[:-1], ()))
            assert advance(ctx, "stopped").reason.startswith(f"BLOCKED: {path}")
    if replay:
        run = flow._Execution(ctx)
        check = run._actor_events(run.actors["base"], "TurnChecked")[-1]
        patch = flow.git._git(run.h, "diff", "--no-ext-diff", "--binary", "HEAD").stdout
        run._save(scope_review_replay={"check_version": check["version"], "head": run._head(run.h),
                                       "patch_sha256": sha256(patch).hexdigest(), "answer": outside})
        if replay == "changed":
            WRITE(run.h, path, "different submission\n")
    journal.resume_after_stop(ctx.store, ctx.run_id, reason="Use scope review for S5 product repairs")
    if replay == "changed":
        assert "no longer matches" in advance(ctx, "stopped").reason
        assert len(reviews) == 1
        return
    advance(ctx, "execution_review_pending")
    assert reviews == ["reviewer-scope-base"] * (2 if replay else 1)
    if replay:
        assert any(r.get("replays_scope_check") == check["version"] for r in early.events(ctx))
    assert (workspace[2] / path).read_text() == "base repair\n"
    assert [r["agent_id"] for r in early.events(ctx) if r["type"] == "ScopeExtended" and path in r["files"]] == ["agent-2"]


def test_s5_scope_limit_counts_four_verdicts_across_resume(workspace):
    run = flow._Execution(make_context(workspace))
    route = {"agent_id": "base", "route_id": "final-review:base"}
    check = {**route, "type": "TurnChecked", "result": "scope_rejected",
             "repair_scope_review": {"src/transport.ts": {"verdict": "reject", "reason": "Incomplete fix"}}}
    run.events = [{**route, "version": 1, "type": "FixRequested", "kind": "reviewer"},
                  {**check, "version": 2}, {**check, "version": 3},
                  {"type": "ExecutionResumed", "version": 4, "agent_id": "integration"}]
    assert run._fix_packet(run.events[2])["scope_reviews_remaining"] == 2
    run.events.append({**check, "version": 5})
    assert run._fix_packet(run.events[-1])["scope_reviews_remaining"] == 1
    run.events.append({**check, "version": 6})
    with pytest.raises(shared._Stopped, match="4.*final-review:base.*Incomplete fix"):
        run._fix_packet(run.events[-1])


def test_pipeline_repair_keeps_existing_smoke_assertions_and_routes_product_defect(workspace):
    from sdlc_harness.verification.policy import build_verification_stage_policy_version
    from sdlc_harness.verification.policy import BROWSER_STAGE_POLICY_VERSION

    _, _, h, _ = workspace
    smoke = "packages/db/src/smoke.ts"
    original = "assert(await aliceFollowsBob());\nassert(await aliceHasFavorite());\n"
    early.COMMIT(h, "package.json", json.dumps({"scripts": {"db:smoke": "npm run smoke -w @demo/db"},
                                              "workspaces": ["packages/*"]}))
    early.COMMIT(h, "packages/db/package.json", json.dumps({"name": "@demo/db", "scripts": {"smoke": "tsx src/smoke.ts"}}))
    early.COMMIT(h, smoke, original)

    def worker(role, root, task, read_only):
        if role == "reviewer-scope-integration" and task.startswith("# reviewer-scope existing checks"):
            assert read_only and "-assert(await aliceFollowsBob());" in task and "DD-8" in task
            return ("| File | Verdict | Approved ID | Evidence |\n| --- | --- | --- | --- |\n"
                    f"| {smoke} | weakened | none | DD-8 governs reruns, while this check covers fresh seed data. |")
        if role == "reviewer-scope-integration":
            return f"| File | Verdict | Reason |\n| --- | --- | --- |\n| {smoke} | accept | Unowned smoke file |"
        if role == "integration" and task.startswith("# Fix"):
            if "scope_rejected" in task:
                assert "fresh seed data" in task
                WRITE(root, smoke, original)
                return PRODUCT + "| U-2 | db:smoke | Fresh seed no longer creates relationships |\nDONE"
            WRITE(root, smoke, "// Check only that seeding completes.\n")
            return (f"## Out of scope\n| File | Why |\n| --- | --- |\n| {smoke} | Align with DD-8 |\n\n"
                    f"## Test disputes\n| File | Why |\n| --- | --- |\n| {smoke} | DD-8 preserves existing rows on reruns. |\nDONE")
        if role == "agent-1" and task.startswith("# Fix"):
            assert "Fresh seed no longer creates relationships" in task
            WRITE(root, "src/a.ts", "seed relationships\n")
            return "DONE"
        return None

    class SmokePipeline(Pipeline):
        def run_harness_stages(self, **kwargs):
            root = kwargs["target_path"]
            if (root / smoke).read_text() == original and (root / "src/a.ts").read_text() != "seed relationships\n":
                self.failures.append("api_database_integration")
            return super().run_harness_stages(**kwargs)

    policy = build_verification_stage_policy_version(project=early.fixtures.PROJECT,
                                                    policy_version=BROWSER_STAGE_POLICY_VERSION)
    ctx = replace(make_context(workspace, override=worker), verification_policy=policy,
                  pipeline_runner=SmokePipeline(), known_ids={"R-1", "DD-8"},
                  design_markdown="# Design\nDD-8: Preserve existing relationships when seed runs again.")
    advance(ctx, "base_done", "wave_done", "integration_done")
    assert early.GIT(h, "show", f"HEAD:{smoke}") == original.strip()
    events = early.events(ctx)
    assert any(e["type"] == "TurnChecked" and e["result"] == "scope_rejected" and e["files"] == [smoke] for e in events)
    assert any(e["type"] == "TurnChecked" and e.get("route_id") == "pipeline-repair-1:agent-1" for e in events)


def test_existing_in_scope_test_can_change_to_match_an_approved_expectation(workspace):
    _, _, h, _ = workspace
    spec = "tests/ui.spec.ts"
    early.COMMIT(h, spec, "expect(article).toHaveTitle('Draft');\n")

    def worker(role, root, task, read_only):
        if role == "integration" and "Work on UI intents" in task:
            WRITE(root, spec, "expect(article).toHaveTitle('Published');\n")
            return ("## Test disputes\n| File | Why |\n| --- | --- |\n"
                    f"| {spec} | R-1 requires the Published title after publishing. |\nDONE")
        if role == "reviewer-scope-integration":
            assert read_only and task.startswith("# reviewer-scope existing checks")
            assert "-expect(article).toHaveTitle('Draft');" in task
            return ("| File | Verdict | Approved ID | Evidence |\n| --- | --- | --- | --- |\n"
                    f"| {spec} | justified | R-1 | The assertion still checks the title after publishing. |")
        return None

    ctx = replace(make_context(workspace, override=worker),
                  requirement_markdown="# Requirement\nR-1: Show the Published title after publishing.")
    ctx.plan["test_rules"]["test_suffixes"] = [".spec.ts"]
    advance(ctx, "base_done", "wave_done", "integration_done")
    assert early.GIT(h, "show", f"HEAD:{spec}") == "expect(article).toHaveTitle('Published');"
    check = next(e for e in early.events(ctx) if e["type"] == "TurnChecked" and e.get("step") == "integration-2")
    assert check["existing_check_review"][spec]["approved_ids"] == "R-1"


def test_integration_typecheck_failure_is_repaired_before_the_pipeline(workspace):
    spec = "tests/ui.spec.ts"

    def worker(role, root, task, read_only):
        if role == "integration" and "Work on UI intents" in task:
            if task.startswith("# Fix"):
                assert "gate.log" in task and "nullable value assigned to string" in task
                assert len(ctx.pipeline_runner.calls) == 1
                WRITE(root, spec, "const slug: string = value ?? '';\n")
            else:
                WRITE(root, spec, "const slug: string = value;\n")
            return "DONE"
        return None

    def gate(**options):
        def check(root):
            if (root / spec).is_file():
                assert options.get("typecheck_only")
                if "??" not in (root / spec).read_text():
                    return flow.git.GateResult(False, "typecheck", "nullable value assigned to string", "gate.log")
                return flow.git.GateResult(True, "typecheck", "passed", "gate.log")
            return early.GREEN
        return check

    ctx = make_context(workspace, override=worker, gate=gate)
    advance(ctx, "base_done", "wave_done", "integration_done")
    checks = [event for event in early.events(ctx) if event["type"] == "TurnChecked" and event.get("step") == "integration-2"]
    assert [check["result"] for check in checks] == ["own_gate_failed", "queued"]
    assert all(check["gate"]["stage"] == "typecheck" and check["gate"]["log_ref"] == "gate.log" for check in checks)
    assert len(ctx.pipeline_runner.calls) == 2


@pytest.mark.parametrize(("rows", "reason"), [
    ("| U-1 | check | |", "Invalid or duplicate"),
    ("| U-999 | check | evidence |", "G14"),
])
def test_product_request_must_parse_before_commit(workspace, rows, reason):
    def worker(role, root, task, read_only):
        if role == "integration" and task.startswith("# Fix"):
            WRITE(root, "tests/api.spec.ts", "unchecked repair\n")
            return PRODUCT + rows + "\nDONE"
        return None

    ctx = make_context(workspace, failures=("unit",), override=worker)
    advance(ctx, "base_done", "wave_done")
    result = advance(ctx, "stopped", "stopped")
    assert reason in result.reason and result.agent == "integration"
    assert len(ctx.pipeline_runner.calls) == 1
    assert not any(row["type"] == "FixRequested" for row in early.events(ctx))
    assert "unchecked repair" in (ctx.worktrees.root(None) / "tests/api.spec.ts").read_text()
    assert early.GIT(ctx.worktrees.root(None), "show", "HEAD:tests/api.spec.ts") == "api"


def test_integration_pipeline_repair_budget(workspace):
    def worker(role, root, task, read_only):
        if role == "integration" and task.startswith("# Fix"):
            file = root / "tests/api.spec.ts"
            WRITE(root, "tests/api.spec.ts", file.read_text() + "try again\n")
            return "DONE"
        return None

    ctx = make_context(workspace, failures=("unit", "unit", "unit"), override=worker)
    advance(ctx, "base_done", "wave_done")
    stopped = advance(ctx, "stopped")
    assert "Integration repair budget exhausted" in stopped.reason
    assert sum(row["type"] == "PipelineRepairStarted" for row in early.events(ctx)) == 2
    with pytest.raises(HarnessError, match="must exceed the current 2"):
        journal.extend_integration_budget(ctx.store, ctx.run_id, limit=2, reason="same")

    # the owner raises the budget: the run resumes the same repair loop in place and finishes S4
    event = journal.extend_integration_budget(ctx.store, ctx.run_id, limit=3, reason="UI specs need more rounds")
    assert (event["previous"], event["limit"]) == (2, 3)
    head = early.GIT(ctx.worktrees.root(None), "rev-parse", "HEAD")
    advance(ctx, "integration_done")
    history = early.events(ctx)
    assert sum(row["type"] == "PipelineRepairStarted" for row in history) == 3
    assert early.GIT(ctx.worktrees.root(None), "merge-base", "--is-ancestor", head, "HEAD") == ""
    finishes = [row["status"] for row in history if row["type"] == "StageFinished" and row["stage"] == "S4"]
    assert finishes == ["stopped", "done"]
    with pytest.raises(HarnessError, match="did not stop on its integration repair budget"):
        journal.extend_integration_budget(ctx.store, ctx.run_id, limit=4, reason="not stopped")


def test_integration_turns_run_specs_inside_an_e2e_session(workspace):
    opened = []

    @contextmanager
    def session(root):
        opened.append(root)
        yield {"SDLC_E2E_CONFIG": "docs/sdlc-local/playwright.harness.config.ts", "DATABASE_URL": "postgresql://x"}

    def worker(role, root, task, read_only):
        if role == "integration":
            assert "## Running your specs" in task and "--config docs/sdlc-local/playwright.harness.config.ts" in task
        elif not read_only:
            assert "## Running your specs" not in task
        return None

    ctx = replace(make_context(workspace, override=worker), e2e_session=session)
    advance(ctx, "base_done", "wave_done", "integration_done")
    envs = [env for role, env in ctx.worker.envs if role == "integration"]
    assert len(envs) == 2 and all(env["DATABASE_URL"] == "postgresql://x" for env in envs)
    assert all(env is None for role, env in ctx.worker.envs if role != "integration")
    assert opened == [ctx.worktrees.root(None)] * 2


class PlaywrightPipeline(Pipeline):
    """A browser_e2e failure whose output looks like Playwright's line reporter."""

    OUTPUT = (
        "[1/3] [chromium] › tests\\e2e\\a.spec.ts:5:1 › first\n"
        "  1) [chromium] › tests\\e2e\\a.spec.ts:5:1 › first ────\n\n"
        "    Error: strict mode violation: getByRole('button', { name: 'Publish Article' }) resolved to 2 elements\n"
        "    Error Context: test-results\\a-first-chromium\\error-context.md\n\n"
        "    attachment #2: trace (application/zip) ──\n    test-results\\a-first-chromium\\trace.zip\n\n"
        "  2) [chromium] › tests\\e2e\\b.spec.ts:9:1 › second ────\n\n"
        "    Error: element(s) not found\n"
        "    Error Context: test-results\\b-second-chromium\\error-context.md\n\n"
        "  2 failed\n  14 passed (24.7s)\n"
    )

    def run_harness_stages(self, **kwargs):
        result = super().run_harness_stages(**kwargs)
        return replace(result, stage_results=tuple(
            replace(row, stdout=self.OUTPUT) if row.status == "failed" else row for row in result.stage_results
        ))


def test_repair_packet_lists_every_failing_test_and_page_snapshot(workspace):
    def worker(role, root, task, read_only):
        if role == "integration" and task.startswith("# Fix"):
            assert "check the whole spec before DONE" in task
            assert "a.spec.ts:5:1 › first" in task and "b.spec.ts:9:1 › second" in task
            assert "Publish Article" in task and "attachment #2" not in task
            assert ("`test-results/a-first-chromium/error-context.md`, `test-results/b-second-chromium/error-context.md`"
                    in task)
            WRITE(root, "tests/api.spec.ts", "repaired check\n")
            return "DONE"
        return None

    ctx = make_context(workspace, override=worker)
    ctx = replace(ctx, pipeline_runner=PlaywrightPipeline(["browser_e2e"]))
    advance(ctx, "base_done", "wave_done", "integration_done")


def test_routed_finding_runs_base_then_groups_then_integration_across_restart(workspace, monkeypatch):
    paths = {"base": "src/base.ts", "agent-1": "src/a.ts", "agent-2": "src/b.ts", "integration": "src/check.ts"}
    findings = ONE_FINDING.replace("U-2", "U-1, U-2, U-3, U-5")

    def worker(role, root, task, read_only):
        if role in paths and task.startswith("# Fix"):
            if role in {"agent-1", "agent-2"}:
                assert (root / paths["base"]).read_text() == "base repaired\n"
            if role == "integration":
                for group in ("agent-1", "agent-2"):
                    assert (root / paths[group]).read_text() == f"{group} repaired\n"
            WRITE(root, paths[role], f"{role} repaired\n")
            return "DONE"

    ctx = make_context(workspace, mode="b", override=worker, findings=findings)
    advance(ctx, "base_done", "wave_done", "integration_done")
    wave = flow._Execution._wave

    def stop_after_merges(run):
        wave(run)
        run._fail(run.actors["agent-1"], "Pause after group merges")

    with monkeypatch.context() as paused:
        paused.setattr(flow._Execution, "_wave", stop_after_merges)
        assert advance(ctx, "stopped").reason == "Pause after group merges"
    history = early.events(ctx)
    requests = [row["agent_id"] for row in history if row["type"] == "FixRequested" and row.get("route_id")]
    assert requests == ["base", "agent-1", "agent-2"]
    journal.resume_after_stop(ctx.store, ctx.run_id, reason="Continue on the merged group fixes")
    advance(ctx, "execution_review_pending")
    history = early.events(ctx)
    for event in ("FixRequested", "TurnStarted"):
        roles = [row["agent_id"] for row in history if row["type"] == event and row.get("route_id")]
        assert roles == ["base", "agent-1", "agent-2", "integration"]


def test_resume_routed_finding_with_an_integration_commit_from_the_old_order(workspace, monkeypatch):
    findings = ONE_FINDING.replace("U-2", "U-2, U-5")

    def worker(role, root, task, read_only):
        if task.startswith("# Fix"):
            if role == "integration":
                WRITE(root, "src/check.ts", "integration repaired\n")
                return "DONE"
            if role == "agent-1":
                assert (root / "src/check.ts").read_text() == "integration repaired\n"
                WRITE(root, "src/a.ts", "group repaired\n")
                return "DONE"

    ctx = make_context(workspace, mode="b", override=worker, findings=findings)
    advance(ctx, "base_done", "wave_done", "integration_done")
    route = flow._Execution._route_fixes

    def legacy_route(run, batch, kind, items):
        return route(run, batch, kind, [dict(item, units=["U-5"]) for item in items])

    def pause_after_commit(run, actor, sha, gate):
        raise shared._Stopped("Pause before recording the integration merge")

    with monkeypatch.context() as old:
        old.setattr(flow._Execution, "_route_fixes", legacy_route)
        old.setattr(flow._Execution, "_finish_direct_commit", pause_after_commit)
        assert advance(ctx, "stopped").reason == "Pause before recording the integration merge"
    journal.resume_after_stop(ctx.store, ctx.run_id, reason="Finish the existing integration commit")
    advance(ctx, "execution_review_pending")
    history = early.events(ctx)
    roles = [row["agent_id"] for row in history if row["type"] == "TurnStarted" and row.get("route_id")]
    assert roles == ["integration", "agent-1"]


@pytest.mark.parametrize(("pipeline_red", "one_rejects"), [(False, False), (True, False), (False, True)])
def test_final_finding_routes_to_both_owners_and_can_repair_pipeline(workspace, pipeline_red, one_rejects):
    findings = FINDINGS + "| F-1 | U-2, U-3 | D-1 | Problem | Evidence |\n"

    def worker(role, root, task, read_only):
        if task.startswith("# Fix") and role in {"agent-1", "agent-2"}:
            assert "F-1" in task
            if one_rejects and role == "agent-2":
                return REJECTED + "| F-1 | U-3 already has the approved behavior. |\nDONE"
            WRITE(root, "src/a.ts" if role == "agent-1" else "src/b.ts", "review repair\n")
            return "DONE"
        if one_rejects and task.startswith("# reviewer-final recheck"):
            assert read_only and "Diff by agent-1" in task and "Rejection by agent-2" in task
            return DECISIONS + "| F-1 | resolved | - | - | U-2 is repaired and the rebuttal for U-3 holds. |"
        if task.startswith("# Fix") and role == "integration":
            assert pipeline_red and "Pipeline failed at" in task
            WRITE(root, "tests/ui.spec.ts", "post-review check\n")
            return "DONE"
        return None

    ctx = make_context(workspace, mode="b", override=worker, findings=findings,
                       failures=(None, None, "browser_e2e") if pipeline_red else ())
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    report = artifact(ctx, "hoc_execution_report_v1.json")
    dispositions = report["findings"][0]["dispositions"]
    outcomes = {row["agent_id"]: row for row in dispositions}
    assert outcomes.keys() == {"agent-1", "agent-2"}
    assert outcomes["agent-1"]["result"] == "fixed_reviewed" and outcomes["agent-1"]["sha"]
    assert outcomes["agent-2"]["result"] == ("rejected" if one_rejects else "fixed_reviewed")
    assert len(report["findings"][0]["rechecks"][0]["fixes"]) == 2 - int(one_rejects)
    assert len(ctx.pipeline_runner.calls) == (4 if pipeline_red else 3)
    metrics = artifact(ctx, "hoc_execution_metrics_v1.json")
    assert metrics["findings"] == {"fixed": 0, "fixed_reviewed": 1, "rejected": int(one_rejects), "coverage_added": 0}
    assert metrics["finding_dispositions"] == {"fixed": 0, "fixed_reviewed": 2 - int(one_rejects),
                                              "rejected": int(one_rejects), "coverage_added": 0}


@pytest.mark.parametrize("evidence", ["untestable", "not_reproduced", "reproduced"])
def test_final_finding_owner_rejection(workspace, evidence):
    rechecks = []

    def worker(role, root, task, read_only):
        if role == "integration" and "This finding is closed" in task:
            (root / SPEC).unlink()
            return FINDING_TESTS + "| F-1 | | | Removed unsupported assertion |\nDONE"
        if role == "integration" and "## Write finding tests" in task and evidence != "untestable":
            WRITE(root, SPEC, "finding test\n")
            return FINDING_TESTS + f"| F-1 | {SPEC} | api | |\nDONE"
        if role == "agent-1" and task.startswith("# Fix"):
            assert "## Rejected findings" in task
            answer = REJECTED + "| F-1 | The approved requirement covers this case. |\nDONE"
            if evidence == "untestable":
                early.self_check(root, task, answer.replace("F-1", "F-999"), issue="not assigned to this owner")
                early.self_check(root, task, answer)
            return answer
        if role == "reviewer-final" and task.startswith("# reviewer-final recheck"):
            assert read_only and "The approved requirement covers this case." in task and "agent-1" in task
            rechecks.append(task)
            targets = SPEC if evidence == "reproduced" else "-"
            return DECISIONS + f"| F-1 | invalid_finding | - | {targets} | The approved text excludes this expectation. |"
        return None

    statuses = {"untestable": (), "not_reproduced": ("passed", "passed"), "reproduced": ("failed",)}
    runner = SelectedTests(*statuses[evidence])
    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING), selected_test_runner=runner)
    advance(ctx, "base_done", "wave_done", "integration_done")
    if evidence == "reproduced":
        advance(ctx, "execution_review_pending")
        assert not (workspace[2] / SPEC).exists()
        assert len(runner.calls) == 1
        history = early.events(ctx)
        assert [r["result"] for r in history if r["type"] == "FindingDisposition"] == ["invalid_finding", "test_removed"]
        assert any(row.get("rejections", {}).get("F-1") for row in history)
        assert len(rechecks) == 1
        return

    advance(ctx, "execution_review_pending")
    assert len(runner.calls) == len(statuses[evidence])
    report = artifact(ctx, "hoc_execution_report_v1.json")
    if evidence == "not_reproduced":
        outcome, = report["findings"][0]["dispositions"]
        assert outcome["result"] == "rejected_unreviewed" and outcome["reviewed"] is False
        assert not rechecks
        return
    decision, = report["findings"][0]["rechecks"]
    assert len(rechecks) == 1 and decision["verdict"] == "invalid_finding"
    assert report["findings"][0]["dispositions"][0]["recheck_ref"] == decision["version"]
    assert artifact(ctx, "hoc_execution_metrics_v1.json")["findings"]["invalid_finding"] == 1


@pytest.fixture
def typescript_for_specs(monkeypatch):
    modules = Path(os.getenv("SDLC_TEST_TYPESCRIPT_NODE_MODULES") or
                   REPO_ROOT.parent / "SDLC_Target_Conduit/node_modules")
    if not shutil.which("node") or not (modules / "typescript/package.json").is_file():
        pytest.skip("needs Node and TypeScript")
    monkeypatch.setenv("NODE_PATH", str(modules))


def test_reviewer_authorization_only_unlocks_the_named_case(workspace, typescript_for_specs):
    root = workspace[2]
    first = "test('first', () => expect(items).toHaveLength(1));"
    second = "test('second', () => expect(other).toHaveLength(2));"
    early.COMMIT(root, SPEC, first + "\n" + second + "\n")
    WRITE(root, SPEC, first.replace("items", "selected") + "\n" + second + "\n")
    assert hoc_finding_edits.verify(root, "HEAD", {SPEC: {1}}) == ({SPEC + ":1"}, set(), {})
    longer = first.replace("expect(items)", "\n  expect(items)")
    WRITE(root, SPEC, longer + "\n" + second + "\n")
    assert hoc_finding_edits.verify(root, "HEAD", {SPEC: {1}}) == ({SPEC + ":1"}, set(), {SPEC: {"2": 3}})
    WRITE(root, SPEC, longer + "\n" + second.replace("other", "selected") + "\n")
    with pytest.raises(ValueError, match="other cases"):
        hoc_finding_edits.verify(root, "HEAD", {SPEC: {1}})
    _, _, feedback = hoc_finding_edits.assess(root, "HEAD", {SPEC: {1}}, "DONE")
    assert "protected case" in feedback[SPEC] and "original line 2" in feedback[SPEC]
    WRITE(root, SPEC, longer + "\nconst sideEffect = true;\n" + second + "\n")
    with pytest.raises(ValueError, match="other cases"):
        hoc_finding_edits.verify(root, "HEAD", {SPEC: {1}})
    WRITE(root, SPEC, second + "\n")
    assert hoc_finding_edits.verify(root, "HEAD", {SPEC: {1}}) == ({SPEC + ":1"}, {SPEC + ":1"}, {SPEC: {"2": 1}})
    WRITE(root, SPEC, first + "\n" + second.replace("other", "selected") + "\n")
    with pytest.raises(ValueError, match="other cases"):
        hoc_finding_edits.verify(root, "HEAD", {SPEC: {1}})
    early.COMMIT(root, SPEC, "test.describe('list', () => {\n  " + longer + "\n  " + second + "\n});\n")
    WRITE(root, SPEC, "test.describe('list', () => {\n  " + first + "\n  " + second + "\n});\n")
    assert hoc_finding_edits.verify(root, "HEAD", {SPEC: {2}}) == ({SPEC + ":2"}, set(), {SPEC: {"4": 3}})


@pytest.mark.parametrize("region_verdict", [None, "accept", "reject"])
def test_shifted_shared_case_uses_original_red_and_current_line_after_resume(workspace, typescript_for_specs, monkeypatch,
                                                                           region_verdict):
    findings = ONE_FINDING + "| F-2 | U-2 | R-1 | Missing fallback | Empty result |"
    first = "test('first', () => expect(items).toHaveLength(1));"
    second = "test('second', () => expect(other).toHaveLength(2));"
    calls = []
    submissions, reviews = [], []
    final_line = 4 if region_verdict == "accept" else 3

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            if calls:
                extra = bool(region_verdict and not (region_verdict == "reject" and reviews))
                prefix = "import 'node:assert';\n" if extra else ""
                WRITE(root, SPEC, prefix + first.replace("expect(items)", "\n  expect(items)") + "\n" + second + "\n")
                answer = specify_test(2 if extra else 1)
                if submissions and extra:
                    answer = answer.replace("DONE", f"## Out of scope\n| File | Why |\n| --- | --- |\n"
                                                    f"| {SPEC} | F-1 needs the fixture import. |\nDONE")
                if extra:
                    assert "--regions" in task
                    preview = subprocess.run([sys.executable, "-B", "docs/sdlc-local/turn_check.py", "--regions"],
                                             cwd=root, capture_output=True, text=True, timeout=20)
                    assert preview.returncode == 0 and "+import 'node:assert'" in preview.stdout
                    early.self_check(root, task, answer, issue=None if submissions else "shared-source edits")
                submissions.append(answer)
                return answer
            WRITE(root, SPEC, first + "\n" + second + "\n")
            return FINDING_TESTS + f"| F-1 | {SPEC}:1 | api | |\n| F-2 | {SPEC}:2 | api | |\nDONE"
        if role == "agent-1" and task.startswith("# Fix"):
            if len(calls) == 1:
                return REJECTED + "| F-1 | Fixture uses the wrong list. |\n| F-2 | Fallback exists. |\nDONE"
            assert f"{SPEC}:{final_line}" in task
            WRITE(root, "src/a.ts", "fallback repaired\n")
            return "DONE"
        if role == "reviewer-final" and task.startswith("# reviewer-final recheck"):
            return (DECISIONS + f"| F-1 | repair_test | - | {SPEC}:1 | Correct the fixture. |\n"
                    "| F-2 | repair_product | U-2 | - | Restore the fallback. |")
        if task.startswith("# reviewer-scope shared finding tests"):
            assert read_only and "+import 'node:assert'" in task and "F-1 needs the fixture import" in task
            reviews.append(task)
            return f"| File | Verdict | Reason |\n| --- | --- | --- |\n| {SPEC} | {region_verdict} | Fixture review. |"

    def runner(root, tests, **kwargs):
        calls.append([c["line"] for c in tests])
        return [{"status": "failed" if len(calls) == 1 else "passed", "log_ref": f"case-{len(calls)}-{c['line']}"}
                for c in tests]

    ctx = replace(make_context(workspace, override=worker, findings=findings), selected_test_runner=runner)
    advance(ctx, "base_done", "wave_done", "integration_done")
    route = flow._Execution._route_fixes
    with monkeypatch.context() as patch:
        def pause(run, batch, kind, items):
            if batch == "final-review-repair-1":
                raise KeyboardInterrupt
            return route(run, batch, kind, items)
        patch.setattr(flow._Execution, "_route_fixes", pause)
        with pytest.raises(KeyboardInterrupt):
            flow.run_hoc_execution(ctx)
    advance(ctx, "execution_review_pending")
    assert len(reviews) == int(region_verdict is not None)
    assert len(submissions) == {None: 1, "accept": 2, "reject": 3}[region_verdict]
    assert calls == [[1, 2], [final_line - 2], [final_line]]
    second_result = artifact(ctx, "hoc_execution_report_v1.json")["findings"][1]["dispositions"][-1]
    assert (second_result["red_ref"], second_result["green_ref"]) == ("case-1-2", f"case-3-{final_line}")


@pytest.mark.parametrize("corrected", ["passed", "failed"])
def test_disputed_test_is_corrected_before_routing_product(workspace, corrected):
    turns = []

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            turns.append("correct" if "Submit the corrected test" in task else "write")
            WRITE(root, SPEC, turns[-1] + "\n")
            return FINDING_TESTS + f"| F-1 | {SPEC} | api | |\nDONE"
        if role == "agent-1" and task.startswith("# Fix"):
            if "correct" not in turns:
                turns.append("dispute")
                return REJECTED + "| F-1 | Fixture compares different lists. |\nDONE"
            turns.append("fix")
            WRITE(root, "src/a.ts", "return the right list\n")
            return "DONE"
        if role == "reviewer-final" and task.startswith("# reviewer-final recheck"):
            turns.append("review")
            answer = DECISIONS + f"| F-1 | repair_test | - | {SPEC} | Compare the same list. |"
            early.self_check(root, task, answer)
            return answer
        return None

    outcomes = ["failed", corrected] + (["passed"] if corrected == "failed" else [])
    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING),
                  selected_test_runner=SelectedTests(*outcomes))
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    assert turns == ["write", "dispute", "review", "correct"] + (["fix"] if corrected == "failed" else [])
    history = early.events(ctx)
    assert [r["status"] for r in history if r["type"] == "FindingTest"] == outcomes
    assert [r["result"] for r in history if r["type"] == "FindingDisposition"] == [
        "fixed" if corrected == "failed" else "corrected_test_passed"]


def test_unsupported_finding_rejection_returns_with_reviewer_evidence(workspace):
    turns = []
    other_turns = []

    def worker(role, root, task, read_only):
        if role == "agent-2" and task.startswith("# Fix"):
            other_turns.append(task)
            return REJECTED + "| F-1 | U-3 supplies the expected input. |\nDONE"
        if role == "agent-1" and task.startswith("# Fix"):
            turns.append(task)
            if len(turns) == 1:
                return REJECTED + "| F-1 | Existing fallback already satisfies R-1. |\nDONE"
            assert "The fallback is unreachable in this case." in task
            WRITE(root, "src/a.ts", "make fallback reachable\n")
            return "DONE"
        if role == "reviewer-final" and task.startswith("# reviewer-final recheck"):
            assert read_only
            if len(turns) == 1:
                assert "Existing fallback already satisfies R-1." in task
                return DECISIONS + "| F-1 | repair_product | U-2 | - | The fallback is unreachable in this case. |"
            return RECHECK + "| F-1 | ok | The fallback now runs. |"
        return None

    ctx = make_context(workspace, mode="b", override=worker, findings=ONE_FINDING.replace("U-2", "U-2, U-3"))
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    row, = artifact(ctx, "hoc_execution_report_v1.json")["findings"]
    assert len(turns) == 2 and [check["verdict"] for check in row["rechecks"]] == ["repair_product"]
    assert len(other_turns) == 1 and row["rechecks"][0]["units"] == ["U-2"]
    assert [result["result"] for result in row["dispositions"]] == ["fixed_unreviewed"]


def test_base_reviewer_repair_gets_own_gate_fix(workspace):
    def worker(role, root, task, read_only):
        if role == "reviewer-base":
            if task.startswith("## Review again"):
                diff = (root / "docs/sdlc-local/base-repair.diff").read_text(encoding="utf-8")
                assert "-foundation\n+good" in diff and "bad" not in diff
                return RECHECK + "| F-1 | ok | The full repair fixes the finding |"
            return FINDINGS + "| F-1 | U-1 | R-1 | Problem | Evidence |\n"
        if role == "base" and task.startswith("# Fix"):
            WRITE(root, "src/base.ts", "good\n" if "own_gate_failed" in task else "bad\n")
            return "DONE"
        return None

    def gate(**options):
        return lambda root: early.RED if (root / "src/base.ts").read_text() == "bad\n" else early.GREEN

    ctx = make_context(workspace, override=worker, gate=gate)
    advance(ctx, "base_done")
    checks = artifact(ctx, "base_report_v1.json")["gate_results"]
    assert [item["ok"] for item in checks] == [True, False, True]
    assert [role for role, _, _ in ctx.worker.calls].count("reviewer-base") == 2


def test_metrics_are_computed_only_from_typed_journal_evidence():
    def time(seconds):
        return f"2026-11-28T00:00:{seconds:02}+00:00"

    def event(kind, **fields):
        return {"type": kind, "agent_id": "agent-1", **fields}

    rows = [
        event("StageStarted", stage="S3", agents=["agent-1"], started_at=time(0)),
        event("TurnStarted", started_at=time(1)),
        event("TurnMeasured", role="agent-1", turn_kind="group", started_at=time(1), ended_at=time(5),
              usage={"input_tokens": 12, "cached_input_tokens": 4}),
        event("TurnChecked", sha="abc", result="queued", received_at=time(6)),
        event("MergeStarted", sha="abc", started_at=time(9)),
        event("MergeFinished", sha="abc", result="merged", merged_at=time(11)),
        event("StageFinished", stage="S3", ended_at=time(12), status="done"),
    ]
    metrics = execution_metrics(rows)
    assert metrics["stages"]["S3"]["duration_seconds"] == 12
    assert metrics["turns"][0]["duration_seconds"] == 4
    assert metrics["turns"][0]["usage"]["cached_input_tokens"] == 4
    assert metrics["idle_seconds_s3"] == {"agent-1": 7}
    assert metrics["commits"]["abc"]["queue_wait_seconds"] == 3
    assert metrics["commit_results"]["merged"] == 1


class SelectedTests:
    def __init__(self, *outcomes):
        self.outcomes = iter(outcomes)
        self.calls = []

    def __call__(self, root, tests, *, run_id, policy, store):
        self.calls.append((early.GIT(root, "rev-parse", "HEAD"), tests))
        outcome = next(self.outcomes)
        if isinstance(outcome, BaseException):
            raise outcome
        return [{"status": outcome, "log_ref": f"selected-{len(self.calls)}.json"} for _ in tests]


def specify_test(line=12):
    return FINDING_TESTS + f"| F-1 | {SPEC}:{line} | api | |\nDONE"


@pytest.mark.parametrize("accept", [True, False])
def test_outside_finding_test_can_be_revised_after_review_and_resume(workspace, accept):
    path = "tests/e2e/other-finding.spec.ts"
    reason = "Discovery must work before opening the fixture."
    verdicts, writes = [], []

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            assert not read_only
            if verdicts:
                assert reason in task and "revise the rejected test file in place" in task
                assert "Undo your changes to those files" not in task
                if len(writes) == 1:
                    writes.append("interrupted")
                    return f"BLOCKED: {path} interrupted after receiving reviewer feedback"
            writes.append("edit")
            WRITE(root, path, f"// proposal {len(writes)}\n")
            return (FINDING_TESTS + f"| F-1 | {path} | api | |\n## Out of scope\n"
                    f"| File | Why |\n| --- | --- |\n| {path} | Covers F-1 in a separate spec. |\nDONE")
        if role == "reviewer-scope-integration" and path in task:
            assert read_only and "impact of its diff" in task
            verdict = "accept" if accept and verdicts else "reject"
            verdicts.append(verdict)
            return f"| File | Verdict | Reason |\n| --- | --- | --- |\n| {path} | {verdict} | {reason} |"

    def official(root, tests, **kwargs):
        assert tests[0]["path"] == path and verdicts == ["reject", "accept"]
        raise KeyboardInterrupt

    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING), selected_test_runner=official)
    advance(ctx, "base_done", "wave_done", "integration_done")
    assert "interrupted after receiving" in advance(ctx, "stopped").reason
    journal.resume_after_stop(ctx.store, ctx.run_id, reason="Resume at the rejected test's writable fix")
    if accept:
        with pytest.raises(KeyboardInterrupt):
            flow.run_hoc_execution(ctx)
        assert writes == ["edit", "interrupted", "edit"]
    else:
        assert reason in advance(ctx, "stopped").reason
        assert verdicts == ["reject"] * shared._S5_SCOPE_REVIEW_LIMIT


def test_shared_spec_records_only_the_cases_of_each_finding(workspace):
    findings = ONE_FINDING + "| F-2 | U-2 | R-1 | Missing coverage | Two more cases |"

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            WRITE(root, SPEC, "three cases\n")
            return (FINDING_TESTS + f"| F-1 | {SPEC}:12 | api | |\n| F-2 | {SPEC}:21; {SPEC}:30 | api | |\n"
                    "## Coverage additions\n| F-n | Evidence |\n| --- | --- |\n| F-2 | Two edge cases |\nDONE")
        if role == "agent-1" and task.startswith("# Fix"):
            assert "F-2" not in task
            WRITE(root, "src/a.ts", "fixed\n")
            return "DONE"
        if role == "reviewer-final" and task.startswith("# reviewer-final recheck"):
            return "| F-n | Verdict | Evidence |\n| --- | --- | --- |\n| F-2 | ok | Covers both cases |"
        return None

    calls = []

    def runner(root, tests, **kwargs):
        calls.append([case["line"] for case in tests])
        return [{"status": "failed" if len(calls) == 1 and case["line"] == 12 else "passed",
                 "log_ref": f"case-{case['line']}-{len(calls)}.json"} for case in tests]

    ctx = replace(make_context(workspace, override=worker, findings=findings), selected_test_runner=runner)
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    assert calls == [[12, 21, 30], [12]]
    first, second = artifact(ctx, "hoc_execution_report_v1.json")["findings"]
    assert first["dispositions"][0]["result"] == "fixed"
    assert second["dispositions"][0]["result"] == "coverage_added"
    check, = second["finding_tests"]
    assert [(case["line"], case["status"]) for case in check["cases"]] == [(21, "passed"), (30, "passed")]


@pytest.mark.parametrize(("correction", "pipeline_red"), [(False, False), (True, False), (True, True)])
def test_passing_coverage_addition_is_verified_and_kept_by_integration(workspace, correction, pipeline_red):
    turns = []

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            turns.append(task)
            assert "## Coverage additions" in task
            if len(turns) == 2:
                assert "The save starts too late." in task
            WRITE(root, SPEC, f"race coverage version {len(turns)}\n")
            return (specify_test().removesuffix("DONE") + "\n## Coverage additions\n"
                    "| F-n | Evidence |\n| --- | --- |\n| F-1 | A save overlaps a publication that fails. |\nDONE")
        if role == "reviewer-final" and task.startswith("# reviewer-final recheck"):
            assert read_only and "A save overlaps a publication that fails." in task
            assert SPEC in task and f"selected-{len(turns)}.json" in task
            assert any(f"+race coverage version {len(turns)}" in ref.read_text(encoding="utf-8")
                       for ref in (root / "docs/sdlc-local").glob("finding-F-1-*.diff"))
            if correction and len(turns) == 1:
                return RECHECK + "| F-1 | not_ok | The save starts too late. |"
            return RECHECK + "| F-1 | ok | The test proves the missing overlapping save case. |"
        if role == "agent-1" and task.startswith("# Fix"):
            raise AssertionError("A coverage addition should stay with integration")
        return None

    findings = FINDINGS + "| F-1 | U-2 | R-1 | Missing coverage for overlapping save | Existing test starts the save too late |"
    runner = SelectedTests("passed", "passed")
    ctx = replace(make_context(workspace, override=worker, findings=findings,
                               failures=(None, None, "typecheck") if pipeline_red else ()), selected_test_runner=runner)
    advance(ctx, "base_done", "wave_done", "integration_done")
    if pipeline_red:
        assert "Final S5 pipeline failed at typecheck" in advance(ctx, "stopped").reason
        assert not any(row["type"] == "PipelineRepairStarted" for row in early.events(ctx))
        return
    advance(ctx, "execution_review_pending")
    row, = artifact(ctx, "hoc_execution_report_v1.json")["findings"]
    outcome, = row["dispositions"]
    assert len(row["rechecks"]) == 1
    expected_result = "coverage_unreviewed" if correction else "coverage_added"
    assert outcome["result"] == expected_result and outcome["agent_id"] == "integration"
    assert outcome["green_ref"] == f"selected-{int(correction) + 1}.json"
    assert len(turns) == len(runner.calls) == int(correction) + 1 and not row["not_reproduced"]
    assert early.GIT(workspace[2], "show", f"HEAD:{SPEC}") == f"race coverage version {len(turns)}"
    assert artifact(ctx, "hoc_execution_metrics_v1.json")["findings"][expected_result] == 1
    assert not any(row["type"] == "FixRequested" for row in early.events(ctx))


@pytest.mark.parametrize("extension", [False, True])
def test_red_then_green_records_both_results_and_commit(workspace, extension):
    roots = []
    tool = {"SDLC_SEED_TOOL": "case fixture"}

    @contextmanager
    def seed_session(root):
        assert root == workspace[2]
        yield tool

    class SeedPipeline(Pipeline):
        def run_harness_stages(self, *, seed_test_env, **options):
            assert seed_test_env == tool
            return super().run_harness_stages(**options)

    @contextmanager
    def session(root):
        roots.append(root)
        yield {"DATABASE_URL": "fake"}

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            assert "Problem · Evidence" in task and "U-2 · R-1" in task
            assert "run the selected finding tests on current H and check the expected outcome" in task
            assert "use the line where the test( call starts" in task
            assert "python docs/sdlc-local/run_finding.py" in task and "SEED_CASE_DATABASE_URL" in task
            assert "Omit :line to select every test in the file" in task
            WRITE(root, SPEC, "assert approved requirement\n")
            if extension:
                return (specify_test().removesuffix("DONE") + "## Out of scope\n| File | Why |\n| --- | --- |\n"
                        + f"| {SPEC} | Finding requires a new integration spec |\nDONE")
            return specify_test()
        if role == "reviewer-scope-integration":
            assert extension and read_only and SPEC in task
            return f"| File | Verdict | Reason |\n| --- | --- | --- |\n| {SPEC} | accept | Required coverage |"
        if role == "agent-1" and task.startswith("# Fix"):
            assert f"Make {SPEC}:12 turn green" in task
            assert (root / SPEC).read_text() == "assert approved requirement\n"
            WRITE(root, "src/a.ts", "fixed\n")
            return "DONE"
        return None

    selected = SelectedTests("failed", "passed")
    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING),
                  selected_test_runner=selected, e2e_session=session, seed_test_session=seed_session,
                  pipeline_runner=SeedPipeline())
    if extension:
        ctx.plan["integration"]["new_tests"].remove(SPEC)
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    assert roots == [workspace[2]] * 3
    assert [(role, env["SDLC_SEED_TOOL"]) for role, env in ctx.worker.envs if env and "SDLC_SEED_TOOL" in env] == [
        ("integration", "case fixture")]
    expected = [{"path": SPEC, "line": 12, "level": "api"}]
    assert [tests for _, tests in selected.calls] == [expected, expected]
    history = early.events(ctx)
    assert any(row["type"] == "ScopeExtended" for row in history) == extension
    red, green = [row for row in history if row["type"] == "FindingTest"]
    assert (red["phase"], red["status"], red["head"]) == ("red", "failed", selected.calls[0][0])
    assert (green["phase"], green["status"], green["head"]) == ("green", "passed", selected.calls[1][0])
    red_commit = next(row for row in history if row["type"] == "TurnChecked" and row["turn_kind"] == "finding_tests")
    assert red_commit["gate"]["stage"] == early.GREEN.stage and red_commit["sha"] == red["head"]
    row = artifact(ctx, "hoc_execution_report_v1.json")["findings"][0]
    assert (row["test"], row["level"], row["red_ref"], row["green_ref"]) == (
        f"{SPEC}:12", "api", "selected-1.json", "selected-2.json",
    )
    disposition, = row["dispositions"]
    assert disposition["result"] == "fixed" and disposition["sha"]
    assert disposition["red_ref"] == row["red_ref"] and disposition["green_ref"] == row["green_ref"]
    notes = early.record(ctx, "hoc_execution_report_v1.md").read_text(encoding="utf-8")
    assert "red · failed · selected-1.json" in notes and "green · passed · selected-2.json" in notes
    metrics = artifact(ctx, "hoc_execution_metrics_v1.json")
    assert metrics["finding_tests"] == {"red": 1, "green": 1, "not_reproduced": 0}
    assert metrics["finding_dispositions"]["fixed"] == 1


def test_passing_red_selector_gets_one_correction_then_machine_check(workspace):
    turns = []

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            turns.append(task)
            WRITE(root, SPEC, f"version {len(turns)}\n")
            return specify_test()
        if role == "agent-1" and task.startswith("# Fix"):
            assert "did not reproduce" in task
            WRITE(root, "src/a.ts", "fixed\n")
            return "DONE"
        return None

    selected = SelectedTests("passed", "passed")
    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING), selected_test_runner=selected)
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    assert len(turns) == 2 and "Your test passes on current H" in turns[1]
    row = artifact(ctx, "hoc_execution_report_v1.json")["findings"][0]
    assert row["not_reproduced"] and row["red_ref"] is None and row["green_ref"] is None
    assert row["dispositions"][0]["result"] == "fixed_unreviewed" and not row["rechecks"]
    metrics = artifact(ctx, "hoc_execution_metrics_v1.json")
    assert metrics["finding_tests"] == {"red": 0, "green": 0, "not_reproduced": 1}
    assert metrics["finding_repair_rounds"] == 1


def test_untestable_recheck_requires_a_second_fix_and_uses_one_round(workspace):
    fixes = []
    rechecks = []

    def worker(role, root, task, read_only):
        if role == "agent-1" and task.startswith("# Fix"):
            fixes.append(task)
            WRITE(root, "src/a.ts", f"fix attempt {len(fixes)}\n")
            return "DONE"
        if role == "reviewer-final" and task.startswith("# reviewer-final recheck"):
            rechecks.append(task)
            diffs = list((root / "docs/sdlc-local").glob("finding-*.diff"))
            assert read_only and any(f"+fix attempt {len(fixes)}" in path.read_text() for path in diffs)
            return RECHECK + ("| F-1 | not_ok | Still wrong |\n" if len(fixes) == 1 else "| F-1 | ok | Correct |\n")
        return None

    ctx = make_context(workspace, override=worker, findings=ONE_FINDING)
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    assert len(fixes) == 2 and len(rechecks) == 1 and "Still wrong" in fixes[1]
    row = artifact(ctx, "hoc_execution_report_v1.json")["findings"][0]
    assert row["untestable_reason"] == "Requires a unit test"
    assert [check["verdict"] for check in row["rechecks"]] == ["not_ok"]
    assert row["dispositions"][0]["reviewed"] is False
    assert artifact(ctx, "hoc_execution_metrics_v1.json")["finding_repair_rounds"] == 1


def test_final_red_stops_even_with_unused_pipeline_budget(workspace):
    fixes = []

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            WRITE(root, SPEC, "regression\n")
            return specify_test()
        if role == "agent-1" and task.startswith("# Fix"):
            fixes.append(task)
            WRITE(root, "src/a.ts", f"fix attempt {len(fixes)}\n")
            return "DONE"
        return None

    runner = SelectedTests("failed", "failed", "failed")
    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING), selected_test_runner=runner)
    advance(ctx, "base_done", "wave_done", "integration_done")
    assert "F-1 (selected-3.json)" in advance(ctx, "stopped").reason
    assert len(fixes) == 2 and len(runner.calls) == 3
    assert "Previous fix evidence: selected-2.json" in fixes[1]
    history = early.events(ctx)
    repairs = [row for row in history if row["type"] == "FindingRepairStarted"]
    assert [row["reasons"] for row in repairs] == [["green_failed"]]
    assert not any(row["type"] == "FindingDisposition" for row in history)
    assert execution_metrics(history)["finding_repair_rounds"] == 1


def test_resume_final_review_batches_coverage_and_rejection_before_last_red_green_fix(workspace, monkeypatch):
    findings = ONE_FINDING + "| F-2 | U-2 | R-1 | Missing fallback | No reachable fallback |"
    calls = []

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            if "Final revision" in task or "final revision" in task:
                assert "Start the failing operation first" in task
                WRITE(root, SPEC, "regression for the missing ordering\n")
                return specify_test()
            WRITE(root, SPEC, "happy path only\n")
            return (FINDING_TESTS + f"| F-1 | {SPEC}:12 | api | |\n| F-2 | | | No test seam |\n"
                    "## Coverage additions\n| F-n | Evidence |\n| --- | --- |\n| F-1 | Covers ordering |\nDONE")
        if role == "agent-1" and task.startswith("# Fix"):
            if "Make " + SPEC in task:
                WRITE(root, "src/a.ts", "correct ordering\n")
                return "DONE"
            return REJECTED + "| F-2 | Existing fallback is reachable. |\nDONE"
        if role == "reviewer-final" and task.startswith("# reviewer-final recheck"):
            calls.append(task)
            assert "Covers ordering" in task and "Existing fallback is reachable" in task
            return DECISIONS + "| F-1 | not_ok | - | - | Start the failing operation first |\n| F-2 | invalid_finding | - | - | Fallback is reachable |"
        return None

    ctx = replace(make_context(workspace, override=worker, findings=findings),
                  selected_test_runner=SelectedTests("passed", "failed", "passed"))
    advance(ctx, "base_done", "wave_done", "integration_done")
    # Same boundary as N6 v103: the initial findings have been committed but repairs have not begun.
    with monkeypatch.context() as patch:
        def pause(*args):
            raise KeyboardInterrupt
        patch.setattr(flow._Execution, "_resolve_findings", pause)
        with pytest.raises(KeyboardInterrupt):
            flow.run_hoc_execution(ctx)
    assert early.events(ctx)[-1]["type"] == "FinalReview"
    with monkeypatch.context() as patch:
        append = flow._Execution._append
        def pause_after_first_verdict(self, actor, event_type, **fields):
            row = append(self, actor, event_type, **fields)
            if event_type == "FindingRecheck":
                raise KeyboardInterrupt
            return row
        patch.setattr(flow._Execution, "_append", pause_after_first_verdict)
        with pytest.raises(KeyboardInterrupt):
            flow.run_hoc_execution(ctx)
    advance(ctx, "execution_review_pending")
    rows = artifact(ctx, "hoc_execution_report_v1.json")["findings"]
    assert [row["dispositions"][0]["result"] for row in rows] == ["fixed", "invalid_finding"]
    assert len(calls) == 1 and len(ctx.selected_test_runner.calls) == 3
    assert sum(row["type"] == "FinalReview" for row in early.events(ctx)) == 1


HELPER = "tests/e2e/fixture.ts"
BRIDGE = "tests/e2e/bridge.ts"
UNRELATED = "tests/e2e/unrelated.ts"
CONFIG = "playwright.config.ts"


@pytest.mark.parametrize("edited", [SPEC, HELPER, UNRELATED])
def test_later_integration_repair_obeys_finding_import_locks(workspace, edited):
    root = workspace[2]
    for file, contents in (
        (BRIDGE, 'export { check } from "./fixture.js";\n'),
        (HELPER, "export const check = true;\n"),
        (UNRELATED, "export const unrelated = true;\n"),
        (CONFIG, "export default {};\n"),
        (".github/CODEOWNERS", "* owner\n"),
        ("packages/db/src/index.ts", "export const db = {};\n"),
    ):
        early.COMMIT(root, file, contents)
    spec = ('import { check } from "./bridge.js";\n'
            'import { db } from "@sdlc-target/db";\n'
            '// import "./not-a-real-import";\n'
            'const example = "import \'./not-a-real-import\'";\n')
    original = {SPEC: spec, HELPER: "export const check = true;\n"}
    repair_turns = []

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            WRITE(root, SPEC, spec)
            return specify_test()
        if role == "agent-1" and task.startswith("# Fix"):
            assert f"Finding tests locked for the rest of the run: .github/CODEOWNERS, {CONFIG}, " in task
            assert BRIDGE in task and HELPER in task
            WRITE(root, "src/a.ts", "fixed\n")
            return "DONE"
        if role == "integration" and "Pipeline failed at" in task:
            repair_turns.append(task)
            WRITE(root, edited, "changed during repair\n")
            return "DONE"
        if role == "integration" and "finding_test_locked" in task:
            repair_turns.append(task)
            assert early.GIT(root, "show", f"HEAD:{edited}") == original[edited].strip()
            WRITE(root, edited, original[edited])
            WRITE(root, "tests/ui.spec.ts", "separate fix\n")
            return "DONE"
        return None

    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING, failures=(None, None, "browser_e2e")),
                  selected_test_runner=SelectedTests("failed", "passed"))
    ctx.plan["integration"]["tests"] = [HELPER, UNRELATED]
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    report = artifact(ctx, "hoc_execution_report_v1.json")
    red = report["findings"][0]["finding_tests"][0]
    assert red["locked_files"] == {
        file: early.GIT(root, "rev-parse", f"{red['head']}:{file}")
        for file in (SPEC, BRIDGE, HELPER, CONFIG, ".github/CODEOWNERS")
    }
    assert report["pipeline"]["status"] == "passed"
    if edited == UNRELATED:
        assert report["scope_rejections"] == []
        assert len(repair_turns) == 1
        assert early.GIT(root, "show", f"HEAD:{edited}") == "changed during repair"
    else:
        row, = report["scope_rejections"]
        assert row["agent_id"] == "integration"
        assert row["causes"][0]["cause"] == "finding_test_locked" and row["causes"][0]["file"] == edited
        assert len(repair_turns) == 2


@pytest.mark.parametrize("second", ["not_found", "failed"])
def test_not_found_gets_one_selector_correction(workspace, second):
    attempts = []

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            attempts.append(task)
            WRITE(root, SPEC, "test\n")
            return specify_test(12 if len(attempts) == 1 else 15)
        if role == "agent-1" and task.startswith("# Fix"):
            WRITE(root, "src/a.ts", "fixed\n")
            return "DONE"
        return None

    runner = SelectedTests("not_found", second, "passed")
    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING), selected_test_runner=runner)
    advance(ctx, "base_done", "wave_done", "integration_done")
    advance(ctx, "stopped" if second == "not_found" else "execution_review_pending")
    assert len(attempts) == 2 and "selector matched no test" in attempts[1]
    assert [tests[0]["line"] for _, tests in runner.calls] == ([12, 15] if second == "not_found" else [12, 15, 15])
    if second == "not_found":
        assert not any(row["type"] == "FixRequested" for row in early.events(ctx))


@pytest.mark.parametrize("rows", [
    "",
    f"| F-1 | {SPEC} | unit | |\n",
    f"| F-1 | {SPEC} | api | also untestable |\n",
    f"| F-1 | {SPEC} | api | |\n| F-1 | {SPEC} | api | |\n",
    "| F-1 | tests/e2e/outside.spec.ts | ui | |\n",
])
def test_malformed_finding_tests_get_one_format_only_retry(workspace, rows):
    attempts = []

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            attempts.append(task)
            if len(attempts) == 1:
                WRITE(root, SPEC, "unvalidated\n")
            return FINDING_TESTS + rows + "DONE"
        return None

    ctx = make_context(workspace, override=worker, findings=ONE_FINDING)
    advance(ctx, "base_done", "wave_done", "integration_done", "stopped")
    assert len(attempts) == 2 and attempts[1].startswith("Format-only retry")
    assert (workspace[2] / SPEC).is_file()
    assert SPEC not in early.GIT(workspace[2], "ls-tree", "-r", "--name-only", "HEAD")
    assert not any(row["type"] in {"FindingTest", "FixRequested"} for row in early.events(ctx))


@pytest.mark.parametrize("phase", ["red", "green", "legacy_red"])
def test_findings_resume_after_committed_turns(workspace, phase):
    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            WRITE(root, SPEC, "test\n")
            return specify_test()
        if role == "agent-1" and task.startswith("# Fix"):
            WRITE(root, "src/a.ts", "fixed\n")
            return "DONE"
        return None

    # Interrupt outside the worker, after the relevant commit was journaled.
    outcomes = ["failed", KeyboardInterrupt(), "passed"] if phase == "green" else [KeyboardInterrupt(), "failed", "passed"]
    runner = SelectedTests(*outcomes)
    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING), selected_test_runner=runner)
    advance(ctx, "base_done", "wave_done", "integration_done")
    with pytest.raises(KeyboardInterrupt):
        flow.run_hoc_execution(ctx)
    history = early.events(ctx)
    assert any(row["type"] == "TurnChecked" and row["turn_kind"] == "finding_tests" for row in history)
    assert any(row["type"] == "FixRequested" for row in history) == (phase == "green")
    if phase == "legacy_red":
        record = artifact(ctx, "flow_v1.json")
        del record["bounded_finding_repairs"]
        early.record(ctx, "flow_v1.json").write_text(json.dumps(record), encoding="utf-8")
    advance(ctx, "execution_review_pending")
    assert artifact(ctx, "flow_v1.json")["bounded_finding_repairs"] is (phase != "legacy_red")
    assert sum(role == "integration" and "## Write finding tests" in task for role, task, _ in ctx.worker.calls) == 1
    assert sum(role == "agent-1" and task.startswith("# Fix") for role, task, _ in ctx.worker.calls) == 1
    assert [row["phase"] for row in early.events(ctx) if row["type"] == "FindingTest"] == ["red", "green"]


@pytest.mark.parametrize(("changed", "rerun_passed"), [(False, True), (True, True), (False, False)])
def test_only_unchanged_browser_specs_get_one_free_rerun(workspace, changed, rerun_passed):
    _, _, root, _ = workspace
    for path in ("tests/e2e/a.spec.ts", "tests/e2e/b.spec.ts"):
        early.COMMIT(root, path, "stock\n")
    repairs = []

    def worker(role, root, task, read_only):
        if role == "reviewer-scope-integration":
            assert changed and read_only and task.startswith("# reviewer-scope existing checks")
            return ("| File | Verdict | Approved ID | Evidence |\n| --- | --- | --- | --- |\n"
                    "| tests/e2e/b.spec.ts | preserved | none | No assertion was removed. |")
        if role == "integration" and "Work on check files" in task and changed:
            WRITE(root, "src/check.ts", "check\n")
            WRITE(root, "tests/api.spec.ts", "api\n")
            WRITE(root, "tests/e2e/b.spec.ts", "changed\n")
            return "DONE"
        if role == "integration" and task.startswith("# Fix"):
            repairs.append(task)
            WRITE(root, "tests/api.spec.ts", "repair\n")
            return "DONE"
        return None

    ctx = make_context(workspace, override=worker)
    ctx.plan["integration"]["tests"] = ["tests/e2e/b.spec.ts"]
    failures = ["browser_e2e"] + ([] if rerun_passed else ["browser_e2e"])
    pipeline = PlaywrightPipeline(failures)
    ctx = replace(ctx, pipeline_runner=pipeline)
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    history = early.events(ctx)
    reruns = [row for row in history if row["type"] == "FlakyRerun"]
    assert len(reruns) == int(not changed)
    assert len(repairs) == int(changed or not rerun_passed)
    report = artifact(ctx, "hoc_execution_report_v1.json")
    metrics = artifact(ctx, "hoc_execution_metrics_v1.json")
    assert metrics["flaky_reruns"]["total"] == len(reruns)
    if reruns:
        event, = reruns
        assert event["step"] == "integration-1" and event["first_log_ref"] != event["rerun_log_ref"]
        assert event["rerun_status"] == ("passed" if rerun_passed else "failed")
        assert [row["path"] for row in event["failing_tests"]] == ["tests/e2e/a.spec.ts", "tests/e2e/b.spec.ts"]
        assert len(report["flaky_specs"]) == (2 if rerun_passed else 0)
    else:
        assert report["flaky_specs"] == []


UNIT_SPEC = "src/finding.test.ts"
UNIT_RETRY = "src/finding-retry.test.ts"
EXISTING_UNIT = "src/existing.test.ts"


def _with_unit_tests(ctx, workspace):
    early.COMMIT(workspace[2], EXISTING_UNIT, "existing test\n")
    ctx.plan["tests"] = [{"path": EXISTING_UNIT, "units": ["U-2"]}]
    ctx.plan["test_rules"]["test_suffixes"] = [".test.ts"]
    return replace(ctx, selected_test_runner=SelectedTests())


@pytest.mark.parametrize("scenario", ["red_green", "extra_failure", "red_retry", "red_retry_same_file", "green_failed"])
def test_unit_findings_follow_gate_evidence(workspace, scenario):
    finding_gates, other_gates, selected, turns, fixes = [], [], [], [], []
    proof = UNIT_RETRY if scenario == "red_retry" else UNIT_SPEC
    helper = "src/finding-helper.ts"
    early.COMMIT(workspace[2], helper, "export const check = true;\n")

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            turns.append(task)
            assert "new unit test file containing only that finding's test(s)" in task
            if len(turns) == 2:
                expected = "passes on current H" if scenario.startswith("red_retry") else "Unexpected failing unit test files"
                assert expected in task
            path = UNIT_RETRY if scenario == "red_retry" and len(turns) == 2 else UNIT_SPEC
            WRITE(root, path, f'import {{ check }} from "./finding-helper.js";\n// test version {len(turns)}\n')
            return FINDING_TESTS + f"| F-1 | {path} | unit | |\nDONE"
        if role == "agent-1" and task.startswith("# Fix"):
            assert f"Make {proof} turn green" in task
            fixes.append(task)
            WRITE(root, "src/a.ts", f"product fix {len(fixes)}\n")
            return "DONE"
        return None

    def gate(*, extra_stage_ids=(), allowed_red_unit_files=frozenset(), finding_unit_files=frozenset(), unit_file=None,
             typecheck_only=False):
        def check(root):
            if finding_unit_files:
                file, = finding_unit_files
                assert "test version" in early.GIT(root, "show", f"HEAD:{file}")
                finding_gates.append(file)
                if scenario == "extra_failure" and len(finding_gates) == 1:
                    return early.GateResult(False, "unit", f"Unexpected failing unit test files: {EXISTING_UNIT}", "own-red.json")
                status = "passed" if scenario.startswith("red_retry") and len(finding_gates) == 1 else "failed"
                return early.GateResult(True, "unit", "evidence", f"unit-red-{len(finding_gates)}.json", {file: status})
            if unit_file:
                assert root == workspace[2]
                selected.append(unit_file)
                passed = scenario != "green_failed" or len(selected) == 2
                return early.GateResult(passed, "unit", "selected", f"unit-green-{len(selected)}.json",
                                        {unit_file: "passed" if passed else "failed"})
            if fixes:
                other_gates.append((root, allowed_red_unit_files))
            return early.GREEN

        return check

    ctx = _with_unit_tests(make_context(workspace, override=worker, findings=ONE_FINDING, gate=gate), workspace)
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    history = early.events(ctx)
    observation = [(row["phase"], row["status"]) for row in history if row["type"] == "FindingTest"]
    expected = [("red", "failed"), ("green", "passed")]
    if scenario.startswith("red_retry"):
        assert finding_gates == [UNIT_SPEC, proof]
        expected.insert(0, ("red", "passed"))
    if scenario == "extra_failure":
        rejected, = [row for row in history if row["type"] == "TurnChecked" and row["result"] == "own_gate_failed"]
        assert rejected["gate"]["summary"].endswith(EXISTING_UNIT)
        assert finding_gates == [UNIT_SPEC, UNIT_SPEC]
    if scenario == "green_failed":
        expected.insert(1, ("green", "failed"))
        repair, = [row for row in history if row["type"] == "FindingRepairStarted"]
        assert repair["reasons"] == ["green_failed"] and repair["round"] == 1
    assert observation == expected
    assert all(allowed == {proof} for _, allowed in other_gates)
    assert {root == workspace[2] for root, _ in other_gates} == {True, False}
    assert not flow._Execution(ctx)._allowed_red_unit_files()
    assert not ctx.selected_test_runner.calls
    report, = artifact(ctx, "hoc_execution_report_v1.json")["findings"]
    assert report["level"] == "unit" and report["test"] == proof
    red = next(row for row in report["finding_tests"] if row["phase"] == "red" and row["status"] == "failed")
    assert red["locked_files"] == {
        file: early.GIT(workspace[2], "rev-parse", f"{red['head']}:{file}") for file in (proof, helper)
    }
    assert report["red_ref"] == f"unit-red-{len(finding_gates)}.json"
    assert report["green_ref"] == f"unit-green-{len(selected)}.json"
    assert report["dispositions"][0]["result"] == "fixed"


def test_finding_turn_rejects_product_edits_even_for_a_browser_row(workspace):
    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            WRITE(root, SPEC, "browser test\n")
            if "finding_test_only_tests" in task:
                assert early.GIT(root, "show", "HEAD:src/check.ts") == "check"
                WRITE(root, "src/check.ts", "check\n")
            else:
                WRITE(root, "src/check.ts", "product edit\n")
            return specify_test()
        if role == "agent-1" and task.startswith("# Fix"):
            WRITE(root, "src/a.ts", "fixed\n")
            return "DONE"
        return None

    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING),
                  selected_test_runner=SelectedTests("failed", "passed"))
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    cause, = [cause for row in early.events(ctx) for cause in row.get("causes", ())]
    assert cause["file"] == "src/check.ts" and cause["cause"] == "finding_test_only_tests"


@pytest.mark.parametrize("invalid", ["existing_file", "line_selector", "other_directory", "no_report_capability"])
def test_unit_finding_selector_is_fail_closed(workspace, monkeypatch, invalid):
    if invalid == "no_report_capability":
        specs = resolve_verification_stage_specs

        def without_unit_reporting(*args, **kwargs):
            return tuple(replace(spec, result_report=None) for spec in specs(*args, **kwargs))

        monkeypatch.setattr(flow, "resolve_verification_stage_specs", without_unit_reporting)
        monkeypatch.setattr(locked_tests, "resolve_verification_stage_specs", without_unit_reporting)
    file = {"existing_file": EXISTING_UNIT, "other_directory": "other/finding.test.ts"}.get(invalid, UNIT_SPEC)
    selector = file + ":12" if invalid == "line_selector" else file
    turns = []

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            if not turns:
                WRITE(root, file, "proposed test\n")
            turns.append(task)
            return FINDING_TESTS + f"| F-1 | {selector} | unit | |\nDONE"
        return None

    ctx = _with_unit_tests(make_context(workspace, override=worker, findings=ONE_FINDING), workspace)
    advance(ctx, "base_done", "wave_done", "integration_done")
    result = advance(ctx, "stopped")
    assert "Expected a new unit test file" in result.reason
    assert len(turns) == 2 and turns[1].startswith("Format-only retry")
    assert ("Unit finding tests are unavailable" in turns[0]) == (invalid == "no_report_capability")
    assert not any(row["type"] == "FindingTest" for row in early.events(ctx))


@pytest.mark.parametrize("audit", ["green", "final_pipeline", "shadow"])
def test_finding_audit_stops_for_changes_outside_the_flow(workspace, monkeypatch, audit):
    early.COMMIT(workspace[2], HELPER, "export const check = true;\n")
    spec = 'import { check } from "./fixture";\n'

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            WRITE(root, SPEC, spec)
            return specify_test()
        if role == "agent-1" and task.startswith("# Fix"):
            WRITE(root, "src/a.ts", "fixed\n")
            return "DONE"
        return None

    resolve, dispose = flow._Execution._resolve_findings, flow._Execution._record_dispositions
    changed = HELPER if audit == "final_pipeline" else HELPER.removesuffix(".ts") if audit == "shadow" else SPEC

    def after_green(self, findings):
        resolve(self, findings)
        early.COMMIT(workspace[2], changed, "out-of-band change\n")

    def before_green(self, *args):
        early.COMMIT(workspace[2], changed, "out-of-band change\n")
        return dispose(self, *args)

    if audit == "final_pipeline":
        monkeypatch.setattr(flow._Execution, "_resolve_findings", after_green)
    else:
        monkeypatch.setattr(flow._Execution, "_record_dispositions", before_green)

    runner = SelectedTests("failed", "passed")
    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING), selected_test_runner=runner)
    advance(ctx, "base_done", "wave_done", "integration_done")
    stopped = advance(ctx, "stopped")
    assert stopped.reason.startswith(f"finding test {SPEC}:12 changed after its red result: ")
    assert changed in stopped.reason
    assert len(runner.calls) == (2 if audit == "final_pipeline" else 1)
    assert len(ctx.pipeline_runner.calls) == 2


def test_unresolvable_relative_import_stops_before_routing(workspace):
    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            WRITE(root, SPEC, 'import "./missing";\n')
            return specify_test()
        return None

    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING),
                  selected_test_runner=SelectedTests("failed"))
    advance(ctx, "base_done", "wave_done", "integration_done")
    assert advance(ctx, "stopped").reason == f"Unresolvable relative import in {SPEC}: ./missing"
    assert not any(row["type"] == "FixRequested" for row in early.events(ctx))
