"""Late H-OC stages with local Git, fake turns and a typed fake pipeline."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import json

import pytest

from sdlc_harness.core.errors import HarnessError
from sdlc_harness.verification.runner import HARNESS_LANE_STAGES, VerificationResult, VerificationStageResult
from sdlc_harness.workflows import hoc_execution_flow as flow
from sdlc_harness.workflows.hoc_execution_report import execution_metrics
from tests import test_hoc_execution_flow as early

pytestmark = early.pytestmark
workspace = early.workspace
WRITE = early.WRITE
PRODUCT = "## Product fixes\n\n| Unit | Failing check | Evidence |\n| --- | --- | --- |\n"
FINDINGS = "## Findings\n\n| F-n | Units | Requirement/Design ID | Problem | Evidence |\n| --- | --- | --- | --- | --- |\n"
REJECTED = "## Rejected findings\n\n| F-n | Evidence |\n| --- | --- |\n"
FINDING_TESTS = "## Finding tests\n\n| F-n | Test | Level | Untestable reason |\n| --- | --- | --- | --- |\n"
RECHECK = "| F-n | Verdict | Evidence |\n| --- | --- | --- |\n"
SPEC = "tests/e2e/finding.spec.ts"
ONE_FINDING = FINDINGS + "| F-1 | U-2 | R-1 | Problem | Evidence |\n"


class Pipeline:
    def __init__(self, failures=()):
        self.failures = list(failures)
        self.calls = []

    def run_harness_stages(self, *, target_path, run_id, verification_policy, stage_ids):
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
            return (PRODUCT + "| U-1 | contract | Base evidence |\n| U-2 | browser | Agent evidence |\n"
                    "| U-2 | check | More agent evidence |\nDONE")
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
        flow.extend_integration_budget(ctx.store, ctx.run_id, limit=2, reason="same")

    # the owner raises the budget: the run resumes the same repair loop in place and finishes S4
    event = flow.extend_integration_budget(ctx.store, ctx.run_id, limit=3, reason="UI specs need more rounds")
    assert (event["previous"], event["limit"]) == (2, 3)
    head = early.GIT(ctx.worktrees.root(None), "rev-parse", "HEAD")
    advance(ctx, "integration_done")
    history = early.events(ctx)
    assert sum(row["type"] == "PipelineRepairStarted" for row in history) == 3
    assert early.GIT(ctx.worktrees.root(None), "merge-base", "--is-ancestor", head, "HEAD") == ""
    finishes = [row["status"] for row in history if row["type"] == "StageFinished" and row["stage"] == "S4"]
    assert finishes == ["stopped", "done"]
    with pytest.raises(HarnessError, match="did not stop on its integration repair budget"):
        flow.extend_integration_budget(ctx.store, ctx.run_id, limit=4, reason="not stopped")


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


@pytest.mark.parametrize("pipeline_red", [False, True])
def test_final_finding_routes_to_both_owners_and_can_repair_pipeline(workspace, pipeline_red):
    findings = FINDINGS + "| F-1 | U-2, U-3 | D-1 | Problem | Evidence |\n"

    def worker(role, root, task, read_only):
        if task.startswith("# Fix") and role in {"agent-1", "agent-2"}:
            assert "F-1" in task
            WRITE(root, "src/a.ts" if role == "agent-1" else "src/b.ts", "review repair\n")
            return "DONE"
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
    assert {row["agent_id"] for row in dispositions} == {"agent-1", "agent-2"}
    assert len(dispositions) == 2 and all(row["result"] == "fixed_reviewed" and row["sha"] for row in dispositions)
    assert len(report["findings"][0]["rechecks"][0]["fixes"]) == 2
    assert len(ctx.pipeline_runner.calls) == (4 if pipeline_red else 3)
    metrics = artifact(ctx, "hoc_execution_metrics_v1.json")
    assert metrics["findings"] == {"fixed": 0, "fixed_reviewed": 1, "rejected": 0}
    assert metrics["finding_dispositions"] == {"fixed": 0, "fixed_reviewed": 2, "rejected": 0}


@pytest.mark.parametrize("evidence", ["untestable", "not_reproduced", "reproduced"])
def test_final_finding_owner_rejection(workspace, evidence):
    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task and evidence != "untestable":
            WRITE(root, SPEC, "finding test\n")
            return specify_test()
        if role == "agent-1" and task.startswith("# Fix"):
            assert "## Rejected findings" in task
            return REJECTED + "| F-1 | The approved requirement covers this case. |\nDONE"
        return None

    statuses = {"untestable": (), "not_reproduced": ("passed", "passed"), "reproduced": ("failed",)}
    runner = SelectedTests(*statuses[evidence])
    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING), selected_test_runner=runner)
    advance(ctx, "base_done", "wave_done", "integration_done")
    if evidence == "reproduced":
        stopped = advance(ctx, "stopped")
        assert stopped.reason == (
            f"owner rejected F-1 although its test {SPEC}:12 reproduces it (selected-1.json); the owner must decide"
        )
        assert len(ctx.pipeline_runner.calls) == 2
        assert len(runner.calls) == 1
        history = early.events(ctx)
        assert not any(row["type"] in {"FindingDisposition", "PipelineRepairStarted"} for row in history)
        assert any(row.get("rejections", {}).get("F-1") for row in history)
        return

    advance(ctx, "execution_review_pending")
    assert len(runner.calls) == len(statuses[evidence])
    report = artifact(ctx, "hoc_execution_report_v1.json")
    assert report["findings"][0]["dispositions"] == [{
        "agent_id": "agent-1", "finding_id": "F-1", "units": ["U-2"], "result": "rejected",
        "evidence": "The approved requirement covers this case.",
    }]
    assert artifact(ctx, "hoc_execution_metrics_v1.json")["findings"]["rejected"] == 1


def test_base_reviewer_repair_gets_own_gate_fix(workspace):
    def worker(role, root, task, read_only):
        if role == "reviewer-base":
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
    assert [role for role, _, _ in ctx.worker.calls].count("reviewer-base") == 1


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


@pytest.mark.parametrize("extension", [False, True])
def test_red_then_green_records_both_results_and_commit(workspace, extension):
    roots = []

    @contextmanager
    def session(root):
        roots.append(root)
        yield {"DATABASE_URL": "fake"}

    def worker(role, root, task, read_only):
        if role == "integration" and "## Write finding tests" in task:
            assert "Problem · Evidence" in task and "U-2 · R-1" in task
            assert "reproduce the findings on current H" in task
            assert "use the line where the test( call starts" in task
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
                  selected_test_runner=selected, e2e_session=session)
    if extension:
        ctx.plan["integration"]["new_tests"].remove(SPEC)
    advance(ctx, "base_done", "wave_done", "integration_done", "execution_review_pending")
    assert roots == [workspace[2]] * 3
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


def test_passing_red_selector_gets_one_correction_then_review(workspace):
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
    assert row["dispositions"][0]["result"] == "fixed_reviewed"
    assert row["rechecks"][0]["verdict"] == "ok"
    metrics = artifact(ctx, "hoc_execution_metrics_v1.json")
    assert metrics["finding_tests"] == {"red": 0, "green": 0, "not_reproduced": 1}
    assert metrics["finding_repair_rounds"] == 0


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
    assert len(fixes) == len(rechecks) == 2 and "Still wrong" in fixes[1]
    row = artifact(ctx, "hoc_execution_report_v1.json")["findings"][0]
    assert row["untestable_reason"] == "Requires a unit test"
    assert [check["verdict"] for check in row["rechecks"]] == ["not_ok", "ok"]
    assert row["dispositions"][0]["recheck_ref"] == row["rechecks"][1]["version"]
    assert artifact(ctx, "hoc_execution_metrics_v1.json")["finding_repair_rounds"] == 1


def test_failed_green_exhausts_shared_budget_and_can_resume_after_extension(workspace):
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

    runner = SelectedTests("passed", "failed", "failed", "failed", "failed", "passed")
    ctx = replace(make_context(workspace, override=worker, findings=ONE_FINDING), selected_test_runner=runner)
    advance(ctx, "base_done", "wave_done", "integration_done")
    assert "Integration repair budget exhausted" in advance(ctx, "stopped").reason
    assert len(fixes) == 3 and len(runner.calls) == 5
    assert "Previous fix evidence: selected-3.json" in fixes[1]
    history = early.events(ctx)
    repairs = [row for row in history if row["type"] == "FindingRepairStarted"]
    assert [row["reasons"] for row in repairs] == [["red_retry"], ["green_failed"], ["green_failed"]]
    assert [row.get("round") for row in repairs] == [None, 1, 2]
    assert not any(row["type"] == "FindingDisposition" for row in history)
    assert execution_metrics(history)["finding_repair_rounds"] == 2
    flow.extend_integration_budget(ctx.store, ctx.run_id, limit=3, reason="owner extends")
    advance(ctx, "execution_review_pending")
    assert len(fixes) == 4 and len(runner.calls) == 6
    assert artifact(ctx, "hoc_execution_metrics_v1.json")["finding_repair_rounds"] == 3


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


@pytest.mark.parametrize("phase", ["red", "green"])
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
    advance(ctx, "execution_review_pending")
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


@pytest.mark.parametrize("scenario", ["red_green", "extra_failure", "red_retry", "green_failed"])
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
                expected = "passes on current H" if scenario == "red_retry" else "Unexpected failing unit test files"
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

    def gate(*, extra_stage_ids=(), allowed_red_unit_files=frozenset(), finding_unit_files=frozenset(), unit_file=None):
        def check(root):
            if finding_unit_files:
                file, = finding_unit_files
                assert "test version" in early.GIT(root, "show", f"HEAD:{file}")
                finding_gates.append(file)
                if scenario == "extra_failure" and len(finding_gates) == 1:
                    return early.GateResult(False, "unit", f"Unexpected failing unit test files: {EXISTING_UNIT}", "own-red.json")
                status = "passed" if scenario == "red_retry" and len(finding_gates) == 1 else "failed"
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
    if scenario == "red_retry":
        assert finding_gates == [UNIT_SPEC, UNIT_RETRY]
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
        specs = flow.resolve_verification_stage_specs

        def without_unit_reporting(*args, **kwargs):
            return tuple(replace(spec, result_report=None) for spec in specs(*args, **kwargs))

        monkeypatch.setattr(flow, "resolve_verification_stage_specs", without_unit_reporting)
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
