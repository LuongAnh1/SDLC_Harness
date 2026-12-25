import pytest

from sdlc_harness.application.eval_read import EvalReadService
from sdlc_harness.application.hoc_read import HocReadService
from sdlc_harness.core.errors import HarnessError
from tests.application.test_hoc_read import write


@pytest.fixture
def service(tmp_path):
    return EvalReadService(HocReadService(tmp_path, ["one", "two"]))


def make_run(root, name, *, uc="UC4", runtime="one", **state):
    run = root / runtime / "runs" / name
    write(run / "state.json", {"use_case": uc, "created_at": name, "status": "requirement_drafting", **state})
    return run


def manifest(run, phase="requirement", **fields):
    write(run / f"artifacts/harness_manifest_{phase}_v1.json", fields)


def test_acceptance_lane_and_evidence(service, tmp_path):
    run = make_run(tmp_path, "a")

    def ac():
        return service.scorecard("a")["criteria"]["ac_pass"]

    assert ac() == {"status": "not_scored", "value": None, "detail": "Chỉ chấm khi bật nghiệm thu độc lập."}
    manifest(run, config={"values": {"SDLC_ACCEPTANCE_LANE": "1"}})
    assert service.scorecard("a")["acceptance_lane"] is True
    assert ac()["status"] == "pending"
    manifest(run, config={"values": {"SDLC_ACCEPTANCE_LANE": "0"}})
    make_run(tmp_path, "a", acceptance_lane_config={"enabled": True})
    assert ac() == {"status": "pending", "value": None, "detail": "Chưa có kết quả nghiệm thu độc lập."}
    write(run / "hoc_execution/acceptance_evidence_v1.json", {"checks": {
        "1": {"status": "passed"}, "2": {"status": "passed"}, "3": {"status": "failed"},
        "4": {"status": "passed"}, "5": {"status": "passed"}}})
    assert ac()["status"] == "pending"
    write(run / "acceptance/checks.json", {"checks": [
        {"id": str(i), "ac_id": ac_id} for i, ac_id in enumerate(["C", "C", "A", "A", "B", "B"], 1)]})
    assert ac()["value"] == {"passed": 1, "total": 3, "rate": 0.333, "failed": ["A", "B"],
                             "checks_passed": 4, "checks_total": 6}


def test_missing_data_questions_cost_and_recoveries(service, tmp_path):
    run = make_run(tmp_path, "a", recoveries=[{"code": "resume"}, {"code": "restart"}, {"code": "resume"}])
    card = service.scorecard("a")
    criteria = card["criteria"]
    assert criteria["ambiguity"]["status"] == criteria["cost"]["status"] == "pending"
    assert criteria["ambiguity"]["value"] is criteria["cost"]["value"] is None
    assert criteria["existing_tests_broken"]["status"] == "no_source"
    assert criteria["existing_tests_broken"]["value"] is None
    assert criteria["owner_interventions"]["value"] == {"count": 3, "codes": {"resume": 2, "restart": 1}}
    assert card["diagnostics"] == dict(requirement=None, design=None, plan=None, execution=None)
    questions = run / "artifacts/requirement_markdown_questions_a1.json"
    write(questions, {"questions": []})
    empty = service.scorecard("a")["criteria"]["ambiguity"]
    assert empty["status"] == "measured"
    assert empty["value"] == dict(questions=0, answered=0, blocking=0, owner_written=0, recommended=0, unanswered=0,
                                  not_asked=0)
    write(questions, {"questions": [{"id": "Q1", "proposed_blocking": True}, {"id": "Q2"}, {"id": "Q3"},
                                   {"id": "Q4", "proposed_disposition": "deferred_to_design"}]})
    write(run / "artifacts/requirement_markdown_answers_v1.json", {"answers": [
        {"question_id": "Q1", "source": "owner"}, {"question_id": "Q2", "source": "recommended_option"},
        {"question_id": "Q3", "source": "suggested_answer"}, {"question_id": "Q0", "source": "owner"}]})
    write(run / "events.jsonl", [{"type": "codex_call_completed", "phase": "hoc_execution", "data": {
        "model": "m", "duration_seconds": 90, "total_tokens": 1234}}])
    write(run / "hoc_execution/hoc_execution_metrics_v1.json", {"turns": []})
    criteria = service.scorecard("a")["criteria"]
    assert criteria["ambiguity"]["value"] == dict(questions=4, answered=3, blocking=1, owner_written=1,
                                                  recommended=2, unanswered=0, not_asked=1)
    totals = {"minutes": 1.5, "total_tokens": 1234, "turns": 1}
    assert criteria["cost"]["value"] == {**totals, "by_model": {"m": totals}}
    assert "lệch" in criteria["cost"]["detail"]
    unmetered = {"type": "codex_call_completed", "phase": "hoc_execution", "data": {"model": "m"}}
    write(run / "events.jsonl", [unmetered, unmetered])
    cost = service.scorecard("a")["criteria"]["cost"]
    assert (cost["status"], cost["value"]) == ("no_source", None) and "2 lượt" in cost["detail"]
    write(run / "events.jsonl", [unmetered, {**unmetered, "data": {"model": "m", "duration_seconds": 60,
                                                                    "total_tokens": 7}}])
    cost = service.scorecard("a")["criteria"]["cost"]
    assert cost["status"] == "measured" and cost["value"]["unmetered_turns"] == 1 and "1 lượt" in cost["detail"]


def test_phase_diagnostics_and_both_g15_sources(service, tmp_path):
    run = make_run(tmp_path, "a")
    artifacts = run / "artifacts"
    write(artifacts / "requirement_markdown_flow_v1.json", {
        "rounds": [{"review": {"status": "needs_fix"}}, {"review": {}}],
        "answered_rounds": [{"kind": "revise", "review": {"status": "pass"}}, {"kind": "revise"}]})
    write(artifacts / "design_markdown_flow_v1.json", {"drafts": [{}], "revisions": [
        {"findings": [1]}, {"findings": [2, 3]}]})
    write(artifacts / "plan_graph_flow_v1.json", {"planner": [{}, {}]})
    repairs = ("QaRepairStarted", "PipelineRepairStarted", "UxRepairStarted", "FindingRepairStarted", "AccRepairStarted")
    write(run / "hoc_execution/agent_events.jsonl", [
        {"type": "TurnMeasured", "error": "G15 forbidden MCP"}, {"type": "TurnMeasured", "error": "ok"},
        {"type": "FixRequested", "kind": "lint"}, {"type": "FixRequested", "kind": "lint"},
        *({"type": event} for event in repairs),
        {"type": "FinalReview", "findings": [1, 2]}, {"type": "UxReview", "findings": [1]},
        {"type": "TurnChecked", "gate": {"ok": False}}, {"type": "TurnChecked", "gate": {"ok": True}},
        {"type": "MergeFinished", "result": "merged"}, {"type": "MergeFinished", "result": "failed"},
        {"type": "PipelineFinished", "status": "failed"}, {"type": "PipelineFinished", "status": "passed"},
        {"type": "UxFlakyRerun"}, {"type": "QaReviewRerun"}, {"type": "TurnAlert"}, {"type": "AgentStopped"},
        {"type": "QaPaused", "waited_seconds": 3.5}, {"type": "QaPaused", "waited_seconds": "1"},
        {"type": "QaBrowserQueue", "waited_seconds": 2}, {"type": "AccBrowserQueue", "waited_seconds": 5}])
    write(run / "audit/agent_events.jsonl", [{"type": "TurnMeasured", "error": "G15 forbidden shell"}])
    card = service.scorecard("a")
    assert card["criteria"]["g15_blocked"]["value"] == {"count": 1, "execution_only": False}
    for role in ("writer", "reviewer"):
        write(artifacts / f"codex_{role}_commands.jsonl", [{"error_code": "hoc_forbidden_command"}, {"other": 1}])
    write(artifacts / "codex_ux_mcp.jsonl", [{"error_code": "hoc_forbidden_command"}])
    card = service.scorecard("a")
    assert card["criteria"]["g15_blocked"]["value"] == {"count": 3, "execution_only": True}  # marked logs, which include the journal's stop
    for role in ("writer", "reviewer"):
        write(artifacts / f"codex_{role}_prompt.txt", "p")
    assert service.scorecard("a")["criteria"]["g15_blocked"]["value"] == {"count": 3, "execution_only": False}
    assert card["diagnostics"] == {
        "requirement": {"reviews": 2, "needs_fix": 1, "revisions": 2},
        "design": {"drafts": 1, "revisions": 2, "findings": 3}, "plan": {"planner_attempts": 2},
        "execution": {"fix_requests": {"lint": 2}, "repairs": dict.fromkeys(repairs, 1),
                      "findings": {"final_review": 2, "ux_review": 1},
                      "gate_failures": {"turn": 1, "merge": 1, "pipeline": 1}, "flaky_reruns": 2,
                      "long_turns": 1, "stops": 1, "memory_wait_seconds": 3.5, "browser_wait_seconds": 7}}


def test_compare_manifests_and_filter_roots(service, tmp_path):
    a = make_run(tmp_path, "a")
    b = make_run(tmp_path, "b", runtime="two")
    make_run(tmp_path, "c", uc="UC5")
    shared = {"id": "draft", "source": "default", "sha256": "x"}
    manifest(a, harness={"commit": "1234567890123456"}, prompts=[shared, {**shared, "id": "solo"}],
             config={"values": {"SDLC_RUNTIME_CONFIG_FILE": str(a), "NEW_FIELD": "on"}})
    manifest(b, harness={"commit": "1234567890123456", "dirty": True},
             prompts=[{**shared, "source": "custom", "version": 1}], config={"values": {"SDLC_RUNTIME_CONFIG_FILE": str(b)}})
    manifest(b, "plan")
    assert [r["run_id"] for r in service.runs()["runs"]] == ["c", "b", "a"]
    assert [r["root"] for r in service.runs("UC4")["runs"]] == ["two", "one"]
    same_uc = service.compare(["b", "a"])
    assert same_uc["single_factor"] and same_uc["phases"] == ["requirement"]
    assert [r["run_id"] for r in same_uc["runs"]] == ["b", "a"]
    assert all("diagnostics" not in r for r in same_uc["runs"])
    assert same_uc["factors"] == [{"kind": "harness", "name": "commit", "phases": ["requirement"],
                                  "values": {"a": "123456789012", "b": "123456789012+dirty"}}]
    notes = {(n["kind"], n["name"]): n["values"] for n in same_uc["notes"]}
    assert set(notes) == {("config_only_one", "NEW_FIELD"), ("prompt_only_one", "solo"),
                          ("phase_missing", "plan"), ("prompt_source", "draft")}
    assert notes["phase_missing", "plan"] == {"a": False, "b": True}
    assert notes["prompt_source", "draft"]["b"] == {"source": "custom", "version": 1}
    for phase in ("requirement", "plan"):
        for run in (a, b):
            manifest(run, phase, prompts=[{**shared, "sha256": run.name}], models={"model": phase + run.name},
                     config={"values": {"SDLC_TARGET_REPO_PATH": str(run)}})
    result = service.compare(["a", "b"])
    assert not result["single_factor"]
    assert result["notes"] == []
    assert [(f["kind"], f["name"]) for f in result["factors"]] == [
        ("config", "SDLC_TARGET_REPO_PATH"), ("model", "model"), ("prompt", "draft")]
    assert all(f["phases"] == ["requirement", "plan"] for f in result["factors"])
    assert result["factors"][1]["values"]["a"] == {"requirement": "requirementa", "plan": "plana"}
    assert result["factors"][0]["values"]["a"] == "one/runs/a"
    assert result["factors"][0]["values"]["b"] == "two/runs/b"
    make_run(tmp_path, "a", runtime="two")
    assert [(r["run_id"], r["root"]) for r in service.runs("UC4")["runs"]] == [
        ("b", "two"), ("a", "one"), ("a", "two")]


def test_compare_invalid_selection(service, tmp_path):
    manifest(make_run(tmp_path, "a"))
    manifest(make_run(tmp_path, "other", uc="UC5"))
    make_run(tmp_path, "old")
    for ids in (["a"], list("abcdefg"), ["a", "a"], ["a", "other"], ["a", "old"]):
        with pytest.raises(HarnessError) as exc:
            service.compare(ids)
        assert exc.value.error_code == "eval_compare_invalid"
        if "old" in ids:
            assert "old" in str(exc.value)
    with pytest.raises(HarnessError) as exc:
        service.compare(["a", "missing"])
    assert exc.value.error_code == "run_not_found"
