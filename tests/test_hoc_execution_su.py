"""SU uses real local Git and canned browser, gate and Codex responses."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import replace
import json
import re
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from sdlc_harness.agents.developer import hoc_ux_packets as packets
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.workflows.hoc_execution import HocExecutionWorkflow
from sdlc_harness.workflows import hoc_execution_flow as flow, hoc_qa, hoc_ux
from tests import test_hoc_execution_flow as early, test_hoc_execution_flow_late as late, test_hoc_qa as sq
from tests import test_hoc_ux_packets as answers

pytestmark = late.pytestmark
workspace = late.workspace
WEB = "apps/web"
FILE = f"{WEB}/src/components/Errors.tsx"
WEB_TEST = f"{WEB}/src/pages/ArticlePage.test.tsx"
WEB_SNAPSHOT = f"{WEB}/src/pages/__snapshots__/ArticlePage.test.tsx.snap"
TEST_ENV = {"SDLC_E2E_CONFIG": "docs/sdlc-local/playwright.harness.config.ts", "SDLC_QA_WEB_URL": "http://localhost:5179"}
DESIGN = {**sq.DESIGN, "units": [sq.DESIGN["units"][0],
                                {"id": "U-2", "kind": "component", "status": "modify", "files": [FILE]}]}
AX = {"id": "listitem", "impact": "serious", "help": "Use a list", "helpUrl": "https://axe.invalid/listitem",
      "nodes": [{"target": [".errors > li"], "html": "<li>Title taken</li>", "failureSummary": "Missing list"}]}


def browser_report(root, *, axe=False, failed=False):
    report, code = sq.report(root, failed=failed)
    attachments = report["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"]
    attachments[:] = [item for item in attachments if item["name"] != "qa-1-url"]
    payload = json.dumps({"violations": [AX] if axe else []})
    for kind, mime, text in (("url", "text/plain", "http://127.0.0.1:4173/#/editor"),
                             ("axe", "application/json", payload), ("axe-phone", "application/json", payload),
                             ("screenshot-phone", "image/png", "fake PNG"), ("aria-phone", "text/plain", "main")):
        attachments.append({"name": f"qa-1-{kind}", "contentType": mime, "body": base64.b64encode(text.encode()).decode()})
    return report, code


@pytest.fixture
def make_su(workspace, monkeypatch):
    def make(*, enabled=True, sq_done=True, mode="b", callback=None, reports=(), verdicts=(), pipeline=(), gates=(),
             qa_reviews=()):
        worktrees, _, root, _ = workspace
        early.WRITE(root, ".gitignore", "/docs/sdlc-local/\n/test-results/\n")
        early.WRITE(root, "package.json", '{"name":"root","workspaces":["apps/*"]}\n')
        early.WRITE(root, WEB + "/package.json", '{"name":"web"}\n')
        early.WRITE(root, FILE, "old UI\n")
        early.WRITE(root, WEB_TEST, "old expectation\n")
        if sq_done:
            early.WRITE(root, sq.SPEC, "journey\n")
        early.GIT(root, "add", "--all")
        early.GIT(root, "commit", "-m", "SU fixture")
        labels, events, launches, measurements = [], [], [], []
        state = SimpleNamespace(dev=False, reports=iter(reports), verdicts=iter(verdicts), calls=[], gates=0,
                                qa_reviews=iter(qa_reviews), qa_tasks=[], turns=[], resets=[])
        gate_results = iter(gates)

        def sq_worker(role, root, task, read_only):
            if sq.base_role(role) == "reviewer-qa":
                state.qa_tasks.append((role, task))
                return next(state.qa_reviews, sq.review())
            if sq.base_role(role) == "qa":
                early.WRITE(root, sq.SPEC, "journey\n")
                return sq.answer()
            return None

        def runner(where, *, extra_env=None, **kwargs):
            assert where == root and not state.dev
            if not extra_env:
                events.append("SQ")
                return sq.report(root)
            assert extra_env == {"SDLC_QA_UX": "1", "SDLC_QA_AXE_PATH": str(worktrees.manager.store.runtime_root / "axe.js")}
            measurements.append(early.GIT(root, "rev-parse", "HEAD"))
            axe, failed = next(state.reports, (False, False))
            return browser_report(root, axe=axe, failed=failed)

        @contextmanager
        def session(where):
            assert where == root and not state.dev
            state.dev = True
            launches.append("dev")
            try:
                yield {"web_url": "http://localhost:5179", "mcp": lambda role, log: (role, log),
                       "guidance": root / "mwg.mjs", "test_env": TEST_ENV}
            finally:
                state.dev = False

        def gate(**kwargs):
            def check(where):
                assert where == root and not state.dev
                state.gates += 1
                return next(gate_results, early.GREEN)
            return check

        ctx = late.make_context(workspace, override=sq_worker, mode=mode, gate=gate)
        original = ctx.worker

        def turn(*, role, task, read_only=False, mcp=None, **kwargs):
            if role not in {"ux", "reviewer-ux"}:
                return original.turn(role=role, task=task, read_only=read_only, **kwargs)
            state.calls.append((role, task, read_only, mcp))
            state.turns.append({"role": role, "env": kwargs.get("env"), "timeout": kwargs.get("timeout"),
                                "qa_config": (root / sq.packets.QA_CONFIG).is_file()})
            data = json.loads((root / packets.UX_CHECK).read_bytes())
            rechecking = "## Recheck: round " in task
            assert read_only == (role == "reviewer-ux")
            if rechecking:
                assert not state.dev and mcp is None and data["test_files"] is not None
            else:
                assert state.dev and mcp[0] == role and mcp[1].name.endswith("_mcp.log")
            result = callback(state, role, root, task, data) if callback else None
            if result is not None:
                return early.answer(role, result)
            if role == "ux":
                early.WRITE(root, FILE, f"fix {len(state.calls)}\n")
                result = answers.fixes(*((ident, "fixed", FILE, "changed UI") for ident in data["ax_ids"] + data["ux_ids"]))
            elif rechecking:
                verdict = next(state.verdicts, "resolved")
                result = answers.recheck(*((ident, verdict, "comparison") for ident in data["ux_ids"]))
                if data["test_files"]:
                    result += "\n\n" + answers.table("Test changes", packets.TEST_CHANGES,
                                                      *((file, "kept", "") for file in data["test_files"]))
            else:
                result = answers.review(answers.FINDING)
            return early.answer(role, result)

        ctx = replace(ctx, worker=SimpleNamespace(turn=turn), qa_enabled=True, requirement_trace=sq.REQ,
                      design_trace=DESIGN, design_markdown=sq.MARKDOWN, qa_runner=runner, ux_enabled=enabled,
                      qa_source_checker=lambda _, files: {file: [] for file in files}, ux_session=session,
                      ux_web_package=WEB, database_reset=state.resets.append)
        ctx.pipeline_runner.failures = list(pipeline)
        monkeypatch.setattr(hoc_ux, "axe_script", lambda where: where / "axe.js")
        monkeypatch.setattr(hoc_ux, "label_shots", lambda e, r, tag: labels.append((tag, e["head"])))
        execution = flow._Execution(ctx)
        execution.dir.mkdir(parents=True)
        head = early.GIT(root, "rev-parse", "HEAD")
        execution._save(base_commit=head, wave_done=True, integration_done=True, final_review_done=True,
                        qa_done=sq_done, package_dirs=[WEB], db_package=None)
        execution._append(execution.actors["integration"], "FinalReview", findings=[])
        # This records the passing pipeline S5 left on H. The tests can queue SU failures after it.
        failures, ctx.pipeline_runner.failures = ctx.pipeline_runner.failures, []
        execution._pipeline("pre-sq")
        ctx.pipeline_runner.failures = failures
        if sq_done:
            execution._stage_start("SQ")
            execution._stage_finish("SQ")
            planned, _ = hoc_qa.build_scenarios(sq.REQ, DESIGN, sq.MARKDOWN)
            choices = sq.packets.parse_qa_answer(sq.answer(), ["SC-1"], {"U-1", "U-2"})["results"]
            raw, code = sq.report(root)
            evidence = hoc_qa.build_evidence(raw, exit_code=code, head=head, packets=planned, choices=choices,
                                             root=root, output=root / flow.QA_OUTPUT, directory=execution.dir / "sq",
                                             relative=ctx.store.relative)
            assert not evidence["issues"]
            ctx.store._write_json(execution.dir / "qa_evidence_v1.json", evidence)
        return SimpleNamespace(ctx=ctx, root=root, head=head, state=state, measurements=measurements,
                               labels=labels, events=events, launches=launches)

    return make


def rows(rig, kind):
    return [row for row in early.events(rig.ctx) if row["type"] == kind and row.get("ux_epoch") == 0]


def commits(rig):
    return early.GIT(rig.root, "log", "--format=%s", f"{rig.head}..HEAD").splitlines()


def test_sq_then_su_then_s6_with_no_findings(make_su):
    rig = make_su(sq_done=False, callback=lambda *args: answers.review())
    late.advance(rig.ctx, "execution_review_pending")
    events = early.events(rig.ctx)
    assert [row["stage"] for row in events if row["type"] == "StageStarted"] == ["SQ", "SU", "S6"]
    assert rig.events == ["SQ"] and [role for role, *_ in rig.state.calls] == ["reviewer-ux"]
    assert len(rig.measurements) == 1 and not rows(rig, "UxRoundStarted")
    proof = late.artifact(rig.ctx, "ux_evidence_v1.json")
    assert proof["head"] == proof["sq_head"] and not proof["commits"]


def test_inconclusive_before_evidence_is_journaled_and_skips_s6(make_su):
    rig = make_su(reports=[(False, True), (False, True)])
    result = late.advance(rig.ctx, "stopped")
    assert "SU before evidence is inconclusive" in result.reason
    assert [row["step"] for row in rows(rig, "UxEvidenceRun")] == ["ux-0-before", "ux-0-before-flaky"]
    flaky, = rows(rig, "UxFlakyRerun")
    assert flaky["step"] == "ux-0-before" and flaky["status"] == "failed" and flaky["specs"]
    assert not rig.state.calls
    assert not any(row.get("stage") == "S6" for row in early.events(rig.ctx))
    assert rows(rig, "AgentStopped")


def test_a_flaky_before_journey_reruns_once_and_is_listed_for_the_owner(make_su):
    rig = make_su(reports=[(False, True)], callback=lambda *args: answers.review())
    late.advance(rig.ctx, "execution_review_pending")
    flaky, = rows(rig, "UxFlakyRerun")
    assert flaky["step"] == "ux-0-before" and flaky["status"] == "passed" and len(rig.measurements) == 2
    proof = late.artifact(rig.ctx, "ux_evidence_v1.json")
    assert [(row["step"], row["status"]) for row in proof["flaky_reruns"]] == [("ux-0-before", "passed")]


def test_one_round_fixes_axe_and_ux_and_rechecks_the_web_unit_test(make_su):
    def worker(state, role, root, task, data):
        if role == "ux":
            assert "npm run typecheck" in task and "npm run test:unit" in task
            early.WRITE(root, FILE, "show API message once\n")
            early.WRITE(root, WEB_TEST, "expect API message once\n")
            early.WRITE(root, WEB_SNAPSHOT, "snapshot shows API message once\n")
            return answers.fixes(("AX-1", "fixed", FILE, "correct list markup"),
                                 ("UX-1", "fixed", f"{FILE}, {WEB_TEST}, {WEB_SNAPSHOT}", "single message"))
        if "## Recheck: round 1" in task:
            assert set(data["test_files"]) == {WEB_TEST, WEB_SNAPSHOT}
            assert "+expect API message once" in task and "+snapshot shows API message once" in task
            assert "lighthouse_audit" not in task
        return None

    rig = make_su(callback=worker, reports=[(True, False)])
    late.advance(rig.ctx, "execution_review_pending")
    assert commits(rig) == ["H-OC ux-0-round-1"]
    proof = late.artifact(rig.ctx, "ux_evidence_v1.json")
    assert proof["ax_before"][0]["id"] == "AX-1" and not proof["ax_after"]
    assert [verdict["verdict"] for verdict in proof["verdicts"]] == ["resolved"]
    assert {row["file"]: row["verdict"] for row in proof["test_changes"]} == {WEB_TEST: "kept", WEB_SNAPSHOT: "kept"}
    assert rig.labels == [("before", rig.head), ("after", proof["head"])]
    report = late.artifact(rig.ctx, "hoc_execution_report_v1.json")
    assert report["qa"]["head"] == report["ux"]["sq_head"] == proof["sq_head"] == rig.head
    assert report["ux"]["ax_before"] == 1 and report["ux"]["ax_after"] == 0
    for key in ("findings", "verdicts", "fixes", "test_changes", "outside_web", "commits"):
        assert report["ux"][key] == proof[key]
    notes = early.record(rig.ctx, "hoc_execution_report_v1.md").read_text(encoding="utf-8")
    assert f"Grade the A/B comparison at the SQ head `{rig.head}`" in notes
    html_path = rig.ctx.store.repo_root / report["ux"]["evidence_page"]
    html = html_path.read_text(encoding="utf-8")
    assert "<h3>AX-1</h3>" in html and "<h3>UX-1</h3>" in html
    assert "correct list markup" in html and "axe recheck · cleared" in html and "resolved" in html
    assert WEB_TEST in html and "kept" in html
    assert "http://" not in html and "https://" not in html
    assert html.count('class="shots"') == len(proof["comparisons"][0]["steps"]) == 1
    sources = re.findall(r'<img src="([^"]+)"', html)
    assert len(sources) == 4
    assert all(src.startswith("ux/") and (html_path.parent / unquote(src)).is_file() for src in sources)
    assert "before" in sources[0] and "after" in sources[1]
    assert "phone" not in sources[0] and "phone" not in sources[1]
    assert "phone" in sources[2] and "phone" in sources[3]
    metrics = late.artifact(rig.ctx, "hoc_execution_metrics_v1.json")
    assert metrics["ux"] == {
        "epoch": 0, "stage_seconds": metrics["stages"]["SU"]["duration_seconds"],
        "turns": {"ux": 1, "reviewer-ux": 2}, "tokens": {"ux": 5, "reviewer-ux": 10},
        "rounds": 1, "repairs": 0, "repair_rounds": 0, "verification_repairs": 0, "turn_fixes": 0,
    }


def test_rejected_ax_gets_one_format_retry_then_stops(make_su):
    def worker(state, role, root, task, data):
        if role == "ux":
            return answers.fixes(("AX-1", "rejected", "", "not a bug"))
        return answers.review()

    rig = make_su(callback=worker, reports=[(True, False)])
    result = late.advance(rig.ctx, "stopped")
    assert "an AX-n cannot be rejected" in result.reason
    first, retry = [(task, mcp) for role, task, _, mcp in rig.state.calls if role == "ux"]
    assert retry[0].startswith("Format-only retry") and retry[1] == first[1]
    assert not commits(rig) and rig.state.gates == 0


def test_outside_web_change_is_repaired_without_a_commit_or_round_charge(make_su):
    outside = "apps/api/src/Article.ts"

    def worker(state, role, root, task, data):
        if role == "ux" and not task.startswith("# Repair feedback"):
            early.WRITE(root, outside, "out of scope\n")
            return answers.fixes(("UX-1", "fixed", outside, "bad edit"))
        if role == "ux":
            assert "UX1" in task and len(rows(rig, "UxCommit")) == 0
            (root / outside).unlink()
        return None

    rig = make_su(callback=worker)
    late.advance(rig.ctx, "execution_review_pending")
    assert [row["status"] for row in rows(rig, "UxTurnChecked")] == ["rejected", "accepted"]
    assert commits(rig) == ["H-OC ux-0-round-1"] and rig.state.gates == 1
    assert not rows(rig, "UxRepairStarted")


@pytest.mark.parametrize("failure", ["journey", "pipeline"])
def test_after_failure_repairs_ux_and_spends_one_budget_slot(make_su, failure):
    def worker(state, role, root, task, data):
        if role == "ux" and "Repair feedback" in task:
            assert "After your change some journeys, browser specs or checks failed" in task
            assert "update the test (web steps only, same step list)" in task
            assert "journey_issues" in task if failure == "journey" else '"stage": "unit"' in task
            assert data["round_base"] == rig.head
        return None

    # A journey the ux change broke stays red on the flaky rerun before it goes back to ux.
    rig = make_su(callback=worker, reports=[(False, False), *([(False, True)] * 2 if failure == "journey" else [])],
                  pipeline=["unit"] if failure == "pipeline" else [])
    late.advance(rig.ctx, "execution_review_pending")
    assert commits(rig) == ["H-OC ux-0-round-1-repair-1", "H-OC ux-0-round-1"]
    repair, = rows(rig, "UxRepairStarted")
    assert repair["cost"] == 1 and repair["scope"] == "verification"
    assert len(rig.measurements) == 3 + (failure == "journey")
    assert [row["status"] for row in rows(rig, "UxFlakyRerun")] == (["failed"] if failure == "journey" else [])
    metrics = late.artifact(rig.ctx, "hoc_execution_metrics_v1.json")["ux"]
    assert metrics["rounds"] == 1 and metrics["repairs"] == metrics["verification_repairs"] == 1


def test_not_resolved_starts_a_paid_round_and_then_passes(make_su):
    rig = make_su(verdicts=["not_resolved"])
    late.advance(rig.ctx, "execution_review_pending")
    assert commits(rig) == ["H-OC ux-0-round-2", "H-OC ux-0-round-1"]
    assert [row["cost"] for row in rows(rig, "UxRoundStarted")] == [0, 1]


def test_own_gate_failure_is_repaired_before_commit_without_spending_round_budget(make_su):
    rig = make_su(gates=[early.RED])
    late.advance(rig.ctx, "execution_review_pending")
    assert commits(rig) == ["H-OC ux-0-round-1"]
    assert rig.state.gates == 2 and not rows(rig, "UxRepairStarted")
    rejected, accepted = rows(rig, "UxTurnChecked")
    assert rejected["issues"][0]["stage"] == "unit" and accepted["status"] == "accepted"


def test_a_weakened_web_test_reopens_its_finding_even_after_a_resolved_verdict(make_su):
    def worker(state, role, root, packet, data):
        if role == "ux":
            assert data["ux_ids"] == ["UX-1"]
            if '"weakened"' in packet:
                early.WRITE(root, WEB_TEST, "restore complete assertion\n")
                return answers.fixes(("UX-1", "fixed", WEB_TEST, "restored check"))
            early.WRITE(root, FILE, "show message once\n")
            early.WRITE(root, WEB_TEST, "weaker assertion\n")
            return answers.fixes(("UX-1", "fixed", f"{FILE}, {WEB_TEST}", "updated UI"))
        if "## Recheck: round 1" in packet:
            return (answers.recheck(("UX-1", "resolved", "")) + "\n\n"
                    + answers.table("Test changes", packets.TEST_CHANGES, (WEB_TEST, "weakened", "lost a check")))
        return None

    rig = make_su(callback=worker)
    late.advance(rig.ctx, "execution_review_pending")
    assert [row["cost"] for row in rows(rig, "UxRoundStarted")] == [0, 1]
    proof = late.artifact(rig.ctx, "ux_evidence_v1.json")
    assert [row["verdict"] for row in proof["test_changes"]] == ["weakened", "kept"]


def test_budget_stop_skips_s6_and_resumes_only_after_extension(make_su):
    rig = make_su(verdicts=["not_resolved"] * 4)  # hoc_ux_repairs defaults to 3 (owner 2026-12-01)
    stopped = late.advance(rig.ctx, "stopped")
    assert "UX repair budget exhausted at ux-0-round-5" == stopped.reason
    assert len(commits(rig)) == 4 and not any(row.get("stage") == "S6" for row in early.events(rig.ctx))
    calls = len(rig.state.calls)
    with pytest.raises(HarnessError) as error:
        flow.resume_after_stop(rig.ctx.store, rig.ctx.run_id, reason="try again")
    assert error.value.error_code == "execution_resume_budget"
    rig.ctx.store.write_state({"run_id": rig.ctx.run_id, "current_phase": "hoc_execution", "status": "blocked",
                               "latest_artifacts": {}, "approved_artifacts": {}})
    adjusted = HocExecutionWorkflow(rig.ctx.settings).adjust_budget(
        run_id=rig.ctx.run_id, budget_id="hoc_ux_repairs", limit=4, reason="one more",
    )
    assert adjusted["status"] == "hoc_executing"
    event, = rows(rig, "BudgetExtended")
    assert event["budget"] == "ux_repairs" and event["limit"] == 4
    late.advance(rig.ctx, "execution_review_pending")
    assert len(commits(rig)) == 5 and len(rig.state.calls) == calls + 2


def test_interruption_after_each_recorded_su_step_never_repeats_it(make_su, monkeypatch):
    rig = make_su()

    class Killed(BaseException):
        pass

    append = flow._Execution._append
    stops = iter(["UxEvidenceRun", "UxDossier", "UxReview", "UxRoundStarted", "UxFixAnswer", "UxTurnChecked",
                  "UxCommit", "UxEvidenceRun", "PipelineFinished", "UxRecheck", "UxCompleted", "StageFinished"])
    target = next(stops)

    def kill_after(self, actor, kind, **fields):
        nonlocal target
        row = append(self, actor, kind, **fields)
        if row.get("ux_epoch") == 0 and row["type"] == target:
            target = next(stops, None)
            raise Killed
        return row

    monkeypatch.setattr(flow._Execution, "_append", kill_after)
    for _ in range(12):
        with pytest.raises(Killed):
            flow.run_hoc_execution(rig.ctx)
    late.advance(rig.ctx, "execution_review_pending")
    assert len(rig.state.calls) == 3 and rig.state.gates == 1
    assert len(rig.measurements) == 2 and len(rig.labels) == 2
    assert len(rows(rig, "UxDossier")) == len(rows(rig, "UxCommit")) == len(rows(rig, "PipelineFinished")) == 1
    assert commits(rig) == ["H-OC ux-0-round-1"]


def test_resume_adopts_a_checked_commit_created_before_its_journal_row(make_su, monkeypatch):
    rig = make_su()

    class Killed(BaseException):
        pass

    original = flow._Execution._qa_commit
    with monkeypatch.context() as patch:
        def kill_after_commit(self, files, message):
            original(self, files, message)
            raise Killed

        patch.setattr(flow._Execution, "_qa_commit", kill_after_commit)
        with pytest.raises(Killed):
            flow.run_hoc_execution(rig.ctx)
    assert not rows(rig, "UxCommit") and commits(rig) == ["H-OC ux-0-round-1"]
    late.advance(rig.ctx, "execution_review_pending")
    assert len(rows(rig, "UxCommit")) == 1 and len(commits(rig)) == 1 and rig.state.gates == 1


@pytest.mark.parametrize(("enabled", "mode"), [(False, "b"), (True, "a")])
def test_su_is_opt_in_and_only_runs_in_mode_b(make_su, enabled, mode):
    rig = make_su(enabled=enabled, mode=mode)
    late.advance(rig.ctx, "execution_review_pending")
    assert not rig.launches and not rig.measurements
    assert not any(row.get("stage") == "SU" or "ux_epoch" in row for row in early.events(rig.ctx))


def test_ux_fix_turn_runs_tests_on_its_session_for_an_hour_and_pipelines_start_clean(make_su):
    # owner 2026-12-01: ux adapts and runs the journeys and browser specs itself; every pipeline starts from a new DB
    rig = make_su()
    late.advance(rig.ctx, "execution_review_pending")
    fix, = [turn for turn in rig.state.turns if turn["role"] == "ux"]
    assert fix["env"] == TEST_ENV and fix["timeout"] == 3600 and fix["qa_config"]
    assert all(turn["env"] is None for turn in rig.state.turns if turn["role"] == "reviewer-ux")
    pipelines = [row for row in early.events(rig.ctx) if row["type"] == "PipelineFinished"]
    assert len(rig.state.resets) == len(pipelines) >= 2 and set(rig.state.resets) == {rig.root}


def test_ux_adapts_a_journey_and_reviewer_qa_judges_that_group_again(make_su):
    def worker(state, role, root, task, data):
        if role == "ux":
            early.WRITE(root, FILE, f"new UI {len(state.calls)}\n")
            early.WRITE(root, sq.SPEC, f"journey adapted to the new UI {len(state.calls)}\n")
            return answers.fixes(*((ident, "fixed", f"{FILE}, {sq.SPEC}", "changed the UI and its journey")
                                   for ident in data["ax_ids"] + data["ux_ids"]))
        return None

    rig = make_su(callback=worker, qa_reviews=[sq.review("not_satisfied")])
    late.advance(rig.ctx, "execution_review_pending")
    assert commits(rig) == ["H-OC ux-0-round-1-repair-1", "H-OC ux-0-round-1"]
    assert [role for role, _ in rig.state.qa_tasks] == ["reviewer-qa-g1", "reviewer-qa-g1"]
    # the SQ session reviews again in SU: always a new header (r4 epoch 5 lesson)
    assert all("## Review again: ux-0-round-1" in task for _, task in rig.state.qa_tasks)
    repair, = rows(rig, "UxRepairStarted")
    assert repair["feedback"]["qa_review"][0]["verdict"] == "not_satisfied"
    assert [row["step"] for row in rows(rig, "QaReview")] == ["ux-0-round-1-qa-review", "ux-0-round-1-repair-1-qa-review"]
    recheck, = rows(rig, "UxRecheck")
    assert sq.SPEC in {row["file"] for row in recheck["test_changes"]}


def test_a_journey_step_list_change_goes_back_to_ux_before_any_pipeline(make_su, monkeypatch):
    seen = []

    def changes(before, after):
        seen.append(after["head"])
        return [{"code": "UX5", "sc": "SC-1", "detail": "SC-1 journey changed its step list"}] if len(seen) == 1 else []

    monkeypatch.setattr(hoc_ux, "journey_step_changes", changes)
    rig = make_su()
    late.advance(rig.ctx, "execution_review_pending")
    repair, = rows(rig, "UxRepairStarted")
    assert repair["feedback"]["journey_issues"][0]["code"] == "UX5"
    steps = [row["step"] for row in early.events(rig.ctx) if row["type"] == "PipelineFinished"]
    assert "ux-0-round-1-pipeline" not in steps and "ux-0-round-1-repair-1-pipeline" in steps
    assert commits(rig) == ["H-OC ux-0-round-1-repair-1", "H-OC ux-0-round-1"]
