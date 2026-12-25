import json
import os
import subprocess
from pathlib import Path

import pytest

from sdlc_harness.application.hoc_read import HocReadService, MAX_FILE_BYTES, MAX_TEXT
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.storage.locks import WorkspaceFileLock
from sdlc_harness.storage.runtime import RuntimeStore
from sdlc_harness.workflows.retirement import CURRENT_CONTRACT_PINS, retired_contract_pins


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".jsonl":
        data = "".join(json.dumps(row) + "\n" for row in value)
    else:
        data = json.dumps(value)
    path.write_text(data, encoding="utf-8")


@pytest.fixture
def ops(tmp_path, monkeypatch):
    monkeypatch.setenv("SDLC_API_TOKEN", "fake-api-token")
    monkeypatch.setenv("ATLASSIAN_API_TOKEN", "fake-atlassian-token")
    roots = [tmp_path / "one", tmp_path / "two", tmp_path / "absent"]
    run = roots[0] / "runs/run_a"
    write(roots[1] / "runs/run_b/state.json", {"status": "requirement_drafting", "created_at": "2025"})
    write(run / "state.json", {
        "dataset": "conduit", "use_case": "UC4", "status": "waiting_hoc_base_review", "current_phase": "hoc_execution",
        "created_at": "2026", "updated_at": "2026-12", "pending_checkpoint": {"type": "base", "checkpoint_id": "cp"},
        "allowed_next_actions": ["approve_checkpoint"], "recoveries": [{"path": str(tmp_path)}],
        "last_error": "fake-api-token at " + str(run), "hoc_call_active": {"role": "base"},
        "acceptance_lane_config": {"target": 3}, "atlassian_api_token": "hidden-even-if-not-configured",
    })
    write(run / "hoc_execution/flow_v1.json", {"base_ready": True})
    write(run / "hoc_execution/agent_events.jsonl", [
        {"type": "StageStarted", "stage": "S0"}, {"type": "StageFinished", "stage": "S0"},
        {"type": "StageStarted", "stage": "S1"}, {"type": "TurnStarted", "stage": "S1", "message": "x" * 5000},
    ])
    write(run / "events.jsonl", [
        {"type": "other", "data": {"total_tokens": 999}},
        {"type": "codex_call_completed", "phase": "design_investigating", "data": {
            "model": "writer", "role": "designer", "effort": "max", "duration_seconds": 60,
            "prompt_tokens": 7, "cached_input_tokens": 4, "completion_tokens": 3, "total_tokens": 10,
        }},
        {"type": "codex_call_completed", "phase": "hoc_execution", "data": {
            "model": "review", "role": "reviewer-base", "effort": "high", "duration_seconds": 120,
            "prompt_tokens": 9, "completion_tokens": 5, "reasoning_output_tokens": 2, "total_tokens": 14,
        }},
    ])
    write(run / "hoc_execution/hoc_execution_metrics_v1.json", {
        "turns": [{"duration_seconds": 120, "usage": {"prompt_tokens": 8, "completion_tokens": 5,
                                                     "total_tokens": 13, "reasoning_output_tokens": 2}}],
    })
    artifacts = run / "artifacts"
    write(artifacts / "harness_manifest_design_v1.json", {"phase": "design", "prompts": [{"source": "custom"}]})
    prefix = "codex_reviewer-base_ab12_"
    (artifacts / (prefix + "answer.txt")).write_text("fake-atlassian-token\n" + "a" * 5000, encoding="utf-8")
    write(artifacts / (prefix + "commands.jsonl"), [{"event": "item.started", "command": "test"}])
    write(artifacts / (prefix + "mcp.jsonl"), [{"tool": "snapshot"}])
    write(artifacts / "codex_ux_cd34_mcp.jsonl", [{"tool": "evaluate_script", "error_code": "hoc_forbidden_command"}])
    (artifacts / (prefix + "stderr.txt")).touch()
    (artifacts / (prefix + "prompt.txt")).write_text("Sent <prompt>", encoding="utf-8")
    return HocReadService(root=tmp_path, runtime_roots=roots), run


def test_runs_and_header(ops):
    service, run = ops
    assert service.roots()["roots"] == [{"root": "one", "exists": True, "run_count": 1},
                                        {"root": "two", "exists": True, "run_count": 1},
                                        {"root": "absent", "exists": False, "run_count": 0}]
    rows = service.list_runs(limit=2)["runs"]
    assert [r["run_id"] for r in rows] == ["run_a", "run_b"]
    assert rows[0] == {"run_id": "run_a", "root": "one", "status": "waiting_hoc_base_review",
                       "current_phase": "hoc_execution", "stage": "S1", "dataset": "conduit", "use_case": "UC4",
                       "pending_checkpoint": {"id": "cp", "kind": "base"}, "created_at": "2026", "updated_at": "2026-12",
                       "owner_interventions": 1, "acceptance_enabled": True, "prompt_source": "custom",
                       "minutes": 3, "total_tokens": 24, "run_locked": False, "writable": False}
    assert service.list_runs("two")["runs"][0]["prompt_source"] == "unknown"
    assert service.manifest("run_b") == {"known": False}
    assert service.manifest("run_a")["phases"]["design"]["phase"] == "design"
    assert service.journal("run_b") == {"rows": [], "next_cursor": 0}
    header = service.run_header("run_a")
    assert header["flow"]["base_ready"] and header["hoc_call_active"]["role"] == "base"
    assert header["phases"]["execution"]["status"] == "current" and header["phases"]["plan"]["status"] == "done"
    manifest, = header["phases"]["design"]["artifacts"]
    assert manifest["path"] == "artifacts/" + manifest["name"] and manifest["size"] > 0
    assert "fake-api-token" not in header["last_error"] and str(service.root) not in str(header)
    assert header["run_locked"] is False
    assert not (run.parent.parent / "locks").exists()
    store = RuntimeStore(repo_root=service.root, runtime_root=run.parent.parent)
    with store.run_lock("run_a"):
        assert service.run_header("run_a")["run_locked"] is True
        assert service.list_runs("one")["runs"][0]["run_locked"] is True
    assert service.run_header("run_a")["run_locked"] is False
    write(service.root / "two/runs/run_a/state.json", {})
    with pytest.raises(HarnessError) as exc:
        service.run_header("run_a")
    assert exc.value.error_code == "run_ambiguous"


def test_pending_checkpoint_preserves_full_questions_and_checks_runtime_root(ops):
    original, run = ops
    service = HocReadService(original.root, original.locations.values(), runtime_root=run.parent / "..")
    question = {"id": "Q-1", "question": "ấ" * (MAX_TEXT + 1), "category": "scope", "proposed_blocking": True,
                "recommended_option": "B", "suggested_answer": "Một gợi ý",
                "options": [{"key": "B", "answer": "Giữ bản nháp"}]}
    checkpoint = {"checkpoint": "requirement_markdown_questions", "questions": [question],
                  "artifact_path": str(run / "artifacts"), "note": "fake-api-token"}
    write(run / "state.json", {"status": "waiting_requirement_clarification", "pending_checkpoint": checkpoint,
                               "allowed_next_actions": ["answer_markdown_questions"]})
    pending = service.pending("run_a")
    assert pending["writable"] is service.run_header("run_a")["writable"] is True
    assert pending["run_id"] == "run_a" and pending["status"] == "waiting_requirement_clarification"
    assert pending["allowed_next_actions"] == ["answer_markdown_questions"]
    assert pending["pending_checkpoint"]["questions"] == [question]
    assert "truncated" not in pending
    assert str(original.root) not in pending["pending_checkpoint"]["artifact_path"]
    assert pending["pending_checkpoint"]["note"] == "********"
    foreign = service.pending("run_b")
    assert foreign["writable"] is service.run_header("run_b")["writable"] is False
    assert foreign["pending_checkpoint"] is None and foreign["allowed_next_actions"] == []


def test_journal_turns_cost_and_file(ops):
    service, run = ops
    page = service.journal("run_a", cursor=1, type="StageStarted", stage="S1", limit=1)
    assert page == {"rows": [{"type": "StageStarted", "stage": "S1"}], "next_cursor": 3}
    page = service.journal("run_a", cursor=3)
    assert page["next_cursor"] == 4 and page["truncated"] and len(page["rows"][0]["message"]) == MAX_TEXT
    assert service.journal("run_a", stage="S2")["next_cursor"] == 4
    row, blocked = sorted(service.turns("run_a")["turns"], key=lambda t: t["role"] != "reviewer-base")
    assert service.turn("run_a", blocked["id"])["g15_blocked"] == 1
    assert (row["id"], row["role"]) == ("reviewer-base_ab12", "reviewer-base") and row["mtime"] > 0
    turn = service.turn("run_a", row["id"])
    assert turn["commands"][0]["command"] == "test" and turn["mcp"][0]["tool"] == "snapshot"
    assert turn["stderr"] == "" and turn["g15_blocked"] is None and "measurement" not in turn
    assert turn["prompt"] == "Sent <prompt>" and row["files"]["prompt.txt"].endswith("_prompt.txt")
    assert turn["truncated"] and "fake-atlassian-token" not in turn["answer"]
    answer, mime = service.read_file("run_a", row["files"]["answer.txt"])
    assert mime.startswith("text/plain") and len(answer) > MAX_TEXT and b"fake-atlassian-token" not in answer
    body, _ = service.read_file("run_a", "state.json")
    assert b"hidden-even-if-not-configured" not in body and b"fake-api-token" not in body
    cost = service.cost("run_a")
    assert cost["total"] == {"turns": 2, "minutes": 3, "prompt_tokens": 16, "cached_input_tokens": 4,
                             "completion_tokens": 8, "reasoning_output_tokens": 2, "total_tokens": 24}
    assert cost["by_model"]["writer"]["minutes"] == 1 and cost["by_role"]["reviewer-base"]["total_tokens"] == 14
    assert cost["by_phase"]["hoc_execution"]["turns"] == 1
    assert {(r["model"], r["effort"], r["turns"]) for r in cost["by_model_effort"]} == {
        ("writer", "max", 1), ("review", "high", 1)}
    assert {k: v["total_tokens"] for k, v in cost["mismatch"].items()} == {"events": 14, "metrics": 13}
    image = run / "artifacts/test.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n")
    assert service.read_file("run_a", "artifacts/test.png") == (image.read_bytes(), "image/png")


@pytest.mark.parametrize(("phase", "stem", "key", "when"), [
    ("requirement", "requirement_markdown", "requirement_trace", "approved_at"),
    ("design", "design_markdown", "design_trace", "design_approved_at"),
    ("plan", "plan_graph", "plan_graph", "plan_approved_at"),
])
def test_phase_records(ops, phase, stem, key, when):
    service, run = ops
    status = service.run_header(run.name)["phases"][phase]["status"]
    empty = service.phase(run.name, phase)
    assert empty["status"] == status and empty["flow"] is None and empty["approved"] is None
    assert empty["documents"] == {"requirement": {"questions": None, "answers": None},
                                  "design": {}, "plan": {"graph": None}}[phase]

    path = run / "artifacts" / (phase + ".md")
    path.touch()
    relative = path.relative_to(run).as_posix()
    outside = "one/runs/another/artifacts/draft.md"
    write(run / "artifacts" / (stem + "_flow_v1.json"), {
        "paths": [str(path), path.relative_to(service.root).as_posix(), outside, "docs/sdlc-local/draft.md"]})
    state = json.loads((run / "state.json").read_bytes())
    state["approved_artifacts"] = {key: str(path), when: "2026-12-04T10:00:00Z"}
    write(run / "state.json", state)
    view = service.phase(run.name, phase)
    assert view["flow"]["paths"] == [relative, relative, outside, "docs/sdlc-local/draft.md"]
    assert view["approved"] == {"paths": [relative], "at": state["approved_artifacts"][when]}


def test_phase_documents(ops):
    service, run = ops
    artifacts = run / "artifacts"
    for attempt in (2, 10):
        write(artifacts / f"requirement_markdown_questions_a{attempt}.json", {"questions": [{"id": attempt}]})
    write(artifacts / "requirement_markdown_answers_v1.json", {"answers": [{"question_id": 10}]})
    assert service.phase(run.name, "requirement")["documents"] == {"questions": [{"id": 10}], "answers": [{"question_id": 10}]}
    task = {"units": ["U-1"], "files": ["f"], "tests": ["t"], "new_tests": [], "weight": 2}
    agent = {"agent_id": "A", "groups": ["G"], "load": 2}
    group = {**task, "group_id": "G"}
    graph = {"k": 1, "units": ["U-1"], "edges": [], "conflicts": [], "base": task, "integration": task,
             "groups": [{**group, "slices": []}], "schedule": {"mode_b": {"agents": [{**agent, "turns": 1}]}}}
    write(artifacts / "plan_graph_v1.json", graph)
    expected = {"k": 1, "units": 1, "edges": 0, "conflicts": 0, "base": task, "integration": task,
                "groups": [group], "agents": [agent]}
    assert service.phase(run.name, "plan")["documents"] == {"graph": expected}
    del graph["schedule"]
    write(artifacts / "plan_graph_v1.json", graph)
    assert service.phase(run.name, "plan")["documents"]["graph"]["agents"] == []
    with pytest.raises(HarnessError) as exc:
        service.phase(run.name, "execution")
    assert exc.value.error_code == "invalid_phase"


def test_diff_uses_public_file_contents_and_boundaries(ops):
    service, run = ops
    a, b = "artifacts/before.mmd", "artifacts/after.diff"
    (run / a).write_text("fake-api-token\nold\n", encoding="utf-8")
    (run / b).write_text("fake-atlassian-token\nold\n", encoding="utf-8")
    assert service.diff(run.name, a, b) == {"a": a, "b": b, "diff": "", "identical": True}
    (run / b).write_text("fake-atlassian-token\nnew\n", encoding="utf-8")
    diff = service.diff(run.name, a, b)
    assert not diff["identical"] and diff["diff"].splitlines()[-2:] == ["-old", "+new"]
    assert "fake-" not in diff["diff"]
    (run / b).write_text("".join(f"line {i}\n" for i in range(2000)), encoding="utf-8")
    diff = service.diff(run.name, a, b)
    assert "truncated" not in diff and len(diff["diff"]) > MAX_TEXT and diff["diff"].splitlines()[-1] == "+line 1999"
    for bad in ("artifacts/../state.json", "audit/x.txt", "artifacts/x.html", "artifacts/x.png"):
        with pytest.raises(HarnessError) as exc:
            service.diff(run.name, a, bad)
        assert exc.value.error_code == "invalid_path_parameter"


def test_file_boundary(ops):
    service, run = ops
    for path in ("artifacts/../state.json", "/artifacts/x.txt", str(run / "state.json"), "audit/state.json",
                 "artifacts/C:/state.json", "artifacts/note.txt:stream", "artifacts/unsupported.bin"):
        with pytest.raises(HarnessError):
            service.read_file("run_a", path)
    big = run / "artifacts/large.txt"
    with big.open("wb") as stream:
        stream.truncate(MAX_FILE_BYTES + 1)
    with pytest.raises(HarnessError) as exc:
        service.read_file("run_a", "artifacts/large.txt")
    assert exc.value.error_code == "artifact_too_large"


def test_redirected_directory(ops):
    service, run = ops
    outside = service.root / "outside"
    write(outside / "private.json", {"private": True})
    link = run / "artifacts/redirect"
    if os.name == "nt":
        from _winapi import CreateJunction
        try:
            CreateJunction(str(outside), str(link))
        except OSError as exc:
            pytest.skip(f"Cannot create a junction: {exc}")
    else:
        Path(link).symlink_to(outside, target_is_directory=True)
    try:
        assert not any(f["name"] == "redirect" for f in service.list_files("run_a", "artifacts")["files"])
        for call in (lambda: service.read_file("run_a", "artifacts/redirect/private.json"),
                     lambda: service.list_files("run_a", "artifacts/redirect")):
            with pytest.raises(HarnessError):
                call()
    finally:
        os.rmdir(link) if os.name == "nt" else link.unlink()


def test_stages_follow_markers_and_keep_only_display_fields(ops):
    service, run = ops
    log = "artifacts/gate.log"
    (run / log).touch()
    report = "hoc_execution/base_report_v1.json"
    write(run / report, {})
    journal = run / "hoc_execution/agent_events.jsonl"
    write(journal, [
        {"type": "Delivered"},
        {"type": "StageFinished", "stage": "S5", "status": "done"},
        {"type": "StageStarted", "stage": "S0", "qa_epoch": 0},
        {"type": "StageStarted", "stage": "S1"},
        {"type": "StageStarted", "stage": "S2"},
        {"type": "StageFinished", "stage": "S0", "status": "done"},
        {"type": "StageStarted", "stage": "S4"},
        {"type": "PipelineFinished", "stage": "browser_e2e", "stages": [{"status": "failed"}]},
        {"type": "AcceptanceWait", "stage": "S0", "finding_tests": None, "fix_packet": None},
        {"type": "TurnChecked", "gate": {"log_ref": str(run / log)}, "fix_packet": {}, "finding_tests": [],
         "review_answer": "omit", "ref": "other/runs/run_b/artifacts/x.md", "flag": False, "error": None},
        {"type": "StageStarted", "stage": "SQ", "qa_epoch": 0, "started_at": "a"},
        {"type": "StageFinished", "stage": "SQ", "status": "stopped", "ended_at": "b"},
        {"type": "StageFinished", "stage": "SQ", "status": "stopped", "ended_at": "c"},
        {"type": "StageStarted", "stage": "SQ", "qa_epoch": 1},
        {"type": "StageStarted", "stage": "SQ", "qa_epoch": 2},
        {"type": "StageStarted", "stage": "SA", "qa_epoch": 3},
        {"type": "StageStarted", "stage": "SU", "qa_epoch": 3, "ux_epoch": 4},
    ])
    with journal.open("ab") as stream:
        stream.write(b'{"type":')
    view = service.stages("run_a")
    assert view["unassigned"] == [{"line": 1, "type": "Delivered"}]
    stages = view["stages"]
    base = stages["S0-S2"]
    assert base["status"] == "done" and base["documents"] == [report]
    assert [s["stage"] for s in base["spans"]] == ["S0", "S1", "S2"]
    assert all(s["epoch"] is None for s in base["spans"])
    assert base["rows"] == [{"line": 9, "type": "AcceptanceWait", "stage": "S0"}]
    assert stages["S4"]["rows"] == [
        {"line": 8, "type": "PipelineFinished", "stage": "browser_e2e", "stages": [{"status": "failed"}]},
        {"line": 10, "type": "TurnChecked", "gate": {"log_ref": log},
         "ref": "other/runs/run_b/artifacts/x.md", "flag": False, "error": None},
    ]
    sq = stages["SQ"]
    assert sq["documents"] == [] and sq["status"] == "started"
    assert sq["spans"][0] == {"stage": "SQ", "started_at": "a", "ended_at": "c", "epoch": 0,
                              "stops": 2, "status": "stopped"}
    assert [s["status"] for s in sq["spans"]] == ["stopped", "abandoned", "started"]
    assert stages["SA"]["spans"][0]["epoch"] == 3 and stages["SU"]["spans"][0]["epoch"] == 4

    empty = service.stages("run_b")
    assert list(empty["stages"]) == ["S0-S2", "S3", "S4", "S5", "SQ", "SA", "SU", "S6"]
    assert not empty["unassigned"]
    assert all(s == {"status": "not_started", "spans": [], "rows": [], "documents": []}
               for s in empty["stages"].values())


def test_run_config_compares_typed_values_before_masking_paths(tmp_path, monkeypatch):
    root = tmp_path
    server_root = root / "server"
    run = root / "one/runs/run_a"
    write(run / "state.json", {})
    write(root / "two/runs/run_b/state.json", {})
    target = root.parent / "conduit"
    parallel = "SDLC_HOC_QA_PARALLEL"
    enabled = "SDLC_HOC_QA_ENABLED"
    repo = "SDLC_TARGET_REPO_PATH"
    worktree = "SDLC_TARGET_WORKTREE_ROOT"
    worker = "SDLC_PHASE_WORKER"
    monkeypatch.setenv(repo, "../conduit")
    monkeypatch.setenv(worktree, str(root.parent.parent / "outside"))
    monkeypatch.setenv(enabled, "true")
    monkeypatch.delenv(parallel, raising=False)
    write(server_root / "config.json", {parallel: 3})
    service = HocReadService(root, [run.parents[1], root / "two"], runtime_root=server_root)
    values = {enabled: "1", parallel: "5", repo: str(target), worktree: str(root.parent.parent / "elsewhere"),
              worker: "obsolete-worker", "OLD_FIELD": "old", "OLD_ACCESS_TOKEN": "private-retired",
              "ATLASSIAN_API_TOKEN": "private-schema"}
    write(run / "artifacts/harness_manifest_requirement_v1.json",
          {"config": {"values": values, "sources": {parallel: "os"}}})
    write(run / "artifacts/harness_manifest_execution_v1.json", {"config": {"values": {parallel: "3"}}})
    result = service.run_config("run_a")
    assert result["known"] and result["phases"] == ["requirement", "execution"]
    fields = {f["name"]: f for f in result["fields"]}
    assert fields[parallel] == {"name": parallel, "section": "qa_ux", "pinned": {"requirement": 5, "execution": 3},
                                "pinned_sources": {"requirement": "os", "execution": None}, "current": 3,
                                "current_source": "runtime", "differs": True}
    assert fields[enabled]["pinned"] == {"requirement": True, "execution": None} and not fields[enabled]["differs"]
    assert fields[repo]["pinned"]["requirement"] == fields[repo]["current"] == "../conduit" and not fields[repo]["differs"]
    assert fields[worktree]["pinned"]["requirement"] == fields[worktree]["current"] == "<local-path>"
    assert fields[worktree]["differs"]
    assert fields[worker]["pinned"]["requirement"] == "obsolete-worker"
    assert not {"SDLC_API_TOKEN", "ATLASSIAN_API_TOKEN"} & fields.keys()
    assert result["retired"] == [{"name": "OLD_FIELD", "pinned": {"requirement": "old"}},
                                 {"name": "OLD_ACCESS_TOKEN", "pinned": {"requirement": "********"}}]
    assert "private-" not in str(result) and str(target) not in str(result)
    assert service.manifest("run_a")["phases"]["requirement"]["config"]["values"][repo] == "../conduit"
    assert service.run_config("run_b") == {"known": False}

def test_rerun_commit_choices_use_git_history_and_engine_rules(ops, tmp_path, monkeypatch):
    from sdlc_harness.workspaces.agent_worktrees import AgentWorktrees

    original, run = ops
    service = HocReadService(original.root, original.locations.values(), runtime_root=run.parent.parent)
    h = tmp_path / "worktree"
    h.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(h), "-c", "user.name=Test", "-c", "user.email=test@localhost",
                                        "-c", "commit.gpgsign=false", *args], text=True).strip()

    def commit(path, subject):
        dest = h / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(subject)
        git("add", path)
        git("commit", "-qm", subject)
        return git("rev-parse", "HEAD")

    assert service.rerun_commits(run.name, "qa") == {"kind": "qa", "available": False, "commits": []}
    write(run / "state.json", {"allowed_next_actions": ["rerun_qa", "rerun_ux"]})
    write(original.root / "two/runs/run_b/state.json", {"allowed_next_actions": ["rerun_qa"]})
    assert not service.rerun_commits("run_b", "qa")["available"]
    monkeypatch.setattr(AgentWorktrees, "root", lambda self, agent: h)
    git("init", "-q")
    base = commit("product.txt", "base")
    product = commit("product.txt", "feature")
    sq = commit("tests/qa/check.txt", "journey")
    ux = commit("ui.txt", "H-OC ux-refine")
    write(run / "hoc_execution/flow_v1.json", {"qa_done": True, "ux_epoch": 1})
    write(run / "hoc_execution/qa_evidence_v1.json", {"status": "passed", "head": sq})

    for kind, valid in [("qa", {sq, product}), ("ux", {ux, sq})]:
        result = service.rerun_commits(run.name, kind)
        assert result["available"] and result["kind"] == kind
        assert [row["sha"] for row in result["commits"]] == [ux, sq, product, base]
        assert {r["sha"] for r in result["commits"] if r["valid"]} == valid
        for row in result["commits"]:
            assert row["sha"].startswith(row["short"]) and row["subject"] and row["committed_at"]
            assert bool(row["reason"]) != row["valid"]


def test_process_files_only_expose_masked_log(ops):
    service, run = ops
    directory = run / "ops_processes/op_1"
    directory.mkdir(parents=True)
    (directory / "output.log").write_text("secret: fake-api-token")
    (directory / "job.json").write_text("{}")
    (directory / "result.json").write_text("{}")
    assert [r["name"] for r in service.list_files(run.name, "ops_processes")["files"]] == ["op_1"]
    assert [r["name"] for r in service.list_files(run.name, "ops_processes/op_1")["files"]] == ["output.log"]
    raw, mime = service.read_file(run.name, "ops_processes/op_1/output.log")
    assert mime.startswith("text/plain") and b"fake-api-token" not in raw
    for name in ("job.json", "result.json", "../op_1/output.log"):
        with pytest.raises(HarnessError):
            service.read_file(run.name, "ops_processes/op_1/" + name)


def test_progress_tells_active_turn_reviews_and_facts(ops, monkeypatch):
    service, run = ops
    artifacts, locks = run / "artifacts", run.parent.parent / "locks"
    write(run / "state.json", {"status": "requirement_drafting", "source_ref": "dataset_use_case:conduit:UC4"})

    def turn(role, ident, heading, at, answer=""):
        for name, text in (("prompt", heading + "\n<b>"), ("answer", answer)):
            path = artifacts / f"codex_{role}_{ident}_{name}.txt"
            path.write_text(text, encoding="utf-8")
            os.utime(path, (at, at))

    def finished(role, at):
        return {"type": "codex_call_completed", "timestamp": f"1970-01-01T00:{at:02d}:00Z", "phase": "requirement_drafting",
                "data": {"role": role, "duration_seconds": 60, "total_tokens": 5}}

    turn("phase-refiner", "a1", "# Write the requirements", 60, "docs/draft.md")
    turn("phase-reviewer", "b1", "# Review the requirements", 180, "docs/r.md")
    turn("phase-reviewer", "b2", "# Review the requirements", 300, "OK\n")
    turn("phase-refiner", "a2", "# My own heading", 420)
    write(artifacts / "codex_phase-refiner_a2_commands.jsonl", [{"event": "item.started"}, {"event": "item.completed"}])
    write(run / "events.jsonl", [{"type": "workflow_created", "timestamp": "1970-01-01T00:00:00Z"}, finished("phase-refiner", 2),
                                 finished("phase-reviewer", 4), finished("phase-reviewer", 6)])
    (artifacts / "d1.md").write_text("- **AC-1** one\n- **AC-2** two\n", encoding="utf-8")
    os.utime(artifacts / "d1.md", (90, 90))  # stored after the draft turn and before the review
    write(artifacts / "requirement_markdown_flow_v1.json", {"rounds": [{"markdown_artifact": "x/d1.md", "review": {
        "status": "needs_fix", "feedback_ref": "docs/r.md", "feedback_artifact": "x/review_r1.md"}}]})
    monkeypatch.setattr("sdlc_harness.application.hoc_read.defined_ids", lambda text: {"AC-1", "AC-2", "UC-1"})

    idle = service.progress("run_a")
    assert idle["active"] == [] and service.run_header("run_a")["run_locked"] is False
    assert idle["phases"]["requirement"]["facts"] == {"criteria": 2, "questions": None, "answered": False, "reviews": 1}
    assert idle["phases"]["requirement"]["turns"] == 3 and idle["phases"]["design"]["facts"] == {}
    assert [(row.get("step"), row.get("verdict"), row.get("number")) for row in idle["story"]] == [
        (None, None, None), ("requirement_draft", None, None), ("requirement_review", "needs_fix", 1), ("requirement_review", "ok", 2)]
    details = [service.turn("run_a", "phase-" + t) for t in ("refiner_a1", "reviewer_b1", "reviewer_b2", "refiner_a2")]
    assert [(d["step"], d["verdict"], d["output"], d["active"]) for d in details] == [
        ("requirement_draft", None, "artifacts/d1.md", False), ("requirement_review", "needs_fix", "artifacts/review_r1.md", False),
        ("requirement_review", "ok", None, False), (None, None, None, False)]
    assert details[0]["measurement"]["duration_seconds"] == 60 and "measurement" not in details[3]
    store = RuntimeStore(repo_root=service.root, runtime_root=run.parent.parent)
    with store.source_lock("dataset_use_case:conduit:UC4"), WorkspaceFileLock(locks / "codex-run_a-phase-refiner.lock"):
        assert service.run_header("run_a")["run_locked"] is True  # creating a run holds the lock of its source
        active, = service.progress("run_a")["active"]
        assert service.turn("run_a", "phase-refiner_a2")["active"] and not service.turn("run_a", "phase-refiner_a1")["active"]
    assert (active["role"], active["step"], active["turn_id"], active["commands"]) == ("phase-refiner", None, "phase-refiner_a2", 1)


def test_use_cases_are_the_loadable_ones_in_number_order(tmp_path):
    folder = tmp_path / "fixtures/conduit"
    folder.mkdir(parents=True)
    for name, text in {"UC10": "Use case name: Ten\nDescription: x", "UC2": "no name", "UC3": " ", "bad name": "x"}.items():
        (folder / f"{name}.txt").write_text(text, encoding="utf-8")
    service = HocReadService(tmp_path, [tmp_path / "rt"], runtime_root=tmp_path / "rt")
    expected = [{"use_case": "UC2", "name": "", "text": "no name", "open_run": None},
                {"use_case": "UC10", "name": "Ten", "text": "Use case name: Ten\nDescription: x", "open_run": None}]
    assert service.use_cases("conduit") == {"dataset": "conduit", "use_cases": expected}

    store = RuntimeStore(repo_root=tmp_path, runtime_root=tmp_path / "rt")
    ref = "dataset_use_case:conduit:UC2"
    store.register_active_run(ref, "run_a")
    # The page must promise exactly what starting the use case would do.
    for status, pins in (("waiting_requirement_approval", CURRENT_CONTRACT_PINS), ("hoc_execution_approved", CURRENT_CONTRACT_PINS),
                         ("failed", CURRENT_CONTRACT_PINS), ("waiting_requirement_approval", {})):
        write(tmp_path / "rt/runs/run_a/state.json", {"run_id": "run_a", "status": status, "source_ref": ref, **pins})
        found = store.find_active_run(ref)
        opens = "run_a" if found and not retired_contract_pins(found) else None
        assert service.use_cases("conduit")["use_cases"][0]["open_run"] == opens
        assert opens == ("run_a" if pins and status != "failed" else None)
