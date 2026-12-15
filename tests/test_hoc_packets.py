from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pytest

from sdlc_harness.workflows.execution.engine.agent_state import project_agent, undelivered
from sdlc_harness.agents.execution.answers import TurnEnd, parse_turn_end
from sdlc_harness.agents.execution.findings import parse_finding_tests, parse_product_fixes
from sdlc_harness.agents.execution.review import (
    parse_dispute_review,
    reviewer_base_packet,
    reviewer_final_packet,
)
from sdlc_harness.agents.execution.scope import (
    OutsideFile,
    ScopeVerdict,
    classify_outside_files,
    parse_existing_check_review,
    parse_out_of_scope,
    parse_scope_review,
    reasons_only_packet,
    reviewer_scope_packet,
    write_scope,
)
from sdlc_harness.agents.execution.turn import parse_test_disputes, parse_test_first, turn_packet


def test_disputed_red_requires_an_action_and_an_assigned_target():
    case = "tests/e2e/list.spec.ts:12"
    context = {"F-1": {"disputed": True, "units": ["U-1", "U-2"], "tests": [case], "status": "failed"}}
    header = "| F-n | Decision | Units | Tests | Evidence |\n| --- | --- | --- | --- | --- |\n"
    def parse(action, units="-", tests="-"):
        return parse_dispute_review(header + f"| F-1 | {action} | {units} | {tests} | Fixture uses two sessions |", context)
    assert parse("repair_test", tests=case)["F-1"]["tests"] == [case]
    assert parse("repair_product", units="U-2")["F-1"]["units"] == ["U-2"]
    assert parse("invalid_finding", tests=case)["F-1"]["verdict"] == "invalid_finding"
    for args in [("ok",), ("resolved",), ("repair_product", "U-9"), ("repair_test", "-", "unknown")]:
        with pytest.raises(ValueError):
            parse(*args)


def test_finding_owns_each_selected_case():
    path = "tests/e2e/list.spec.ts"
    answer = ("## Finding tests\n| F-n | Test | Level | Untestable reason |\n| --- | --- | --- | --- |\n"
              f"| F-1 | {path}:12; {path}:18 | ui | |\n| F-2 | {path}:24 | api | |\n\nDONE")
    args = (["F-1", "F-2"], {path}, ["tests/e2e"])
    rows = parse_finding_tests(answer, *args)
    assert [case["line"] for case in rows[0]["selectors"]] == [12, 18]
    for conflict in (path, f"{path}:18"):
        with pytest.raises(ValueError, match="F-1.*F-2|F-2.*F-1"):
            parse_finding_tests(answer.replace(f"{path}:24", conflict), *args)
    retry = answer.splitlines()
    del retry[3]
    with pytest.raises(ValueError, match="F-1.*F-2"):
        parse_finding_tests("\n".join(retry).replace(f"{path}:24", f"{path}:12"), ["F-2"], *args[1:],
                            correction=True, previous_selections=rows)


@pytest.fixture
def plan() -> dict[str, object]:
    fixture = Path(__file__).parent / "fixtures" / "hoc_plan_r4" / "plan_graph_v1.json"
    return json.loads(fixture.read_bytes())


def test_r4_scopes_include_design_files_attached_tests_and_barrels(plan):
    barrels = {"apps/api/src/controllers/articlesController/index.ts"}
    shared = barrels | {"packages/db/src/index.ts"}
    for task_id, task in [("G-1", plan["groups"][0]), ("base", plan["base"]), ("integration", plan["integration"])]:
        assert write_scope(plan, [task_id], barrels=barrels) == (
            set(task["files"]) | set(task["tests"]) | set(task["new_tests"]) | shared
        )


def test_r4_classifies_outside_files_from_the_selected_schedule(plan):
    other_group_file = "apps/web/src/types/error.ts"
    other_group_test = "apps/web/src/components/App/App.test.tsx"
    base_test = "apps/api/src/view/articleViewer.test.ts"
    integration_test = "tests/e2e/article-draft-write-api.spec.ts"
    own_group_file = "packages/db/prisma/migrations/20261126000100_add_article_drafts/migration.sql"
    facts_barrel = "apps/api/src/controllers/articlesController/index.ts"
    files = {
        other_group_file, other_group_test, base_test, integration_test, own_group_file, facts_barrel,
        "packages/db/src/index.ts", "packages/db/src/adapter.ts",
    }

    def classify(mode):
        return classify_outside_files(plan, files, mode=mode, agent_id="agent-1", barrels={facts_barrel}, claims={})

    assert classify("b") == {
        other_group_file: OutsideFile("parallel", ("G-2", "base"), ("agent-2",)),
        other_group_test: OutsideFile("parallel", ("G-2",), ("agent-2",)),
        base_test: OutsideFile("shared", ("base",)),
        integration_test: OutsideFile("shared", ("integration",)),
        own_group_file: OutsideFile("shared", ("G-8",)),
        "packages/db/src/adapter.ts": OutsideFile("unowned", ()),
    }
    result = classify("a")
    assert all(file.kind != "parallel" for file in result.values())
    assert result[other_group_file] == OutsideFile("shared", ("G-2", "base"))
    assert result[other_group_test] == OutsideFile("shared", ("G-2",))


def test_base_turn_sees_later_task_files_as_shared(plan):
    files = {"apps/web/src/types/error.ts", "apps/web/src/components/App/App.test.tsx"}
    result = classify_outside_files(
        plan, files, mode="b", agent_id="base", barrels=set(), claims={"src/claimed.ts": "agent-2"}, concurrent=(),
    )
    assert {path: item.kind for path, item in result.items()} == dict.fromkeys(files, "shared")
    assert result["apps/web/src/components/App/App.test.tsx"].tasks == ("G-2",)
    tasks = ["base"]
    packet = turn_packet(
        plan, tasks, mode="b", role="base", barrels=set(), new_design_files=set(),
        typecheck=["npm", "run", "typecheck"], unit=["npm", "run", "test:unit"], events=[],
    )
    assert "No agent has started yet: the gate runs typecheck and unit tests on the whole repository" in packet
    assert "never accepted" not in packet


def test_claims_take_precedence_over_plan_ownership():
    empty_task = {"files": [], "tests": [], "new_tests": []}
    plan = {
        "base": {**empty_task, "files": ["src/base.ts"]},
        "integration": empty_task,
        "groups": [{"group_id": "G-1", **empty_task, "new_tests": ["src/group.test.ts"]}],
        "schedule": {"mode_a": {"agents": [{"agent_id": "agent-1", "groups": ["G-1"]}]}},
        "conflicts": [],
    }
    claims = {"src/base.ts": "agent-2", "src/claimed.ts": "agent-2", "src/index.ts": "agent-2"}
    assert classify_outside_files(
        plan, [*claims, "src/group.test.ts"], mode="a", agent_id="agent-1", barrels=["src/index.ts"], claims=claims,
    ) == {
        "src/base.ts": OutsideFile("parallel", ("base",), ("agent-2",)),
        "src/claimed.ts": OutsideFile("parallel", (), ("agent-2",)),
        "src/group.test.ts": OutsideFile("shared", ("G-1",)),
    }


def test_r4_group_packet_includes_intents_and_undelivered_feedback(plan):
    tasks = plan["schedule"]["mode_a"]["agents"][0]["turns"][0]
    check = {
        "type": "TurnChecked", "agent_id": "agent-1", "version": 1,
        "seq": 1, "sha": "a1b2c3d", "groups": ["G-1"], "result": "queued",
    }
    events = [
        check, {"type": "Delivered", "agent_id": "agent-1", "version": 2, "delivered_version": 1},
        {"type": "MergeFinished", "agent_id": "agent-1", "version": 3, "sha": "a1b2c3d",
         "result": "integration_gate_failed", "integration_head": "234abcd",
         "gate": {"stage": "unit", "summary": "unit failed", "log_ref": "gate.log"}, "suspects": ["123abcd"]},
        {**check, "version": 4, "agent_id": "agent-2", "sha": "unrelated"},
        {"type": "ScopeExtended", "agent_id": "agent-1", "version": 5, "groups": ["G-1"],
         "files": ["packages/db/src/adapter.ts"]},
    ]
    state = project_agent("agent-1", "hoc/agent-1", {"G-1": plan["groups"][0]["units"]}, events, fix_budget=2)
    packet = turn_packet(
        plan, tasks, mode="a", role="agent-1", barrels={"apps/api/src/controllers/articlesController/index.ts"},
        new_design_files={"packages/db/src/article/articleSaveDraftPrisma.ts"},
        typecheck=["npm", "run", "typecheck"], unit=["npm", "run", "unit", "--", "filter value"],
        events=undelivered(state, events), extensions=["packages/db/src/adapter.ts"],
    )
    assert "Mode A." in packet
    assert "your own agent worktree" in packet
    assert "The Harness commits" in packet
    assert "docs/sdlc-local/" in packet
    assert "`G-1` · U-5, U-6" in packet
    assert "`G-8`" not in packet
    assert "packages/db/src/article/articleSaveDraftPrisma.ts` (new)" in packet
    assert "packages/db/src/article/articleSlug.test.ts` (new)" in packet
    assert "articlesCreateValidator.test.ts" in packet
    assert "| Proves | Level | File | What it checks |" in packet
    intent = next(row for row in plan["test_intents"] if row["task"] == "G-1")
    assert intent["intent"] in packet
    assert "article-draft-write-api.spec.ts" not in packet
    assert "an intent states what must be proven, not a literal assert; if an intent contradicts the Requirement, " \
        "follow the Requirement and say so in your answer" in packet
    assert '["npm", "run", "unit", "--", "filter value"]' in packet
    assert "packages/db/src/adapter.ts` (extended)" in packet
    assert "keep the changes and add a `## Out of scope` table" in packet
    assert "| File | Why |" in packet
    assert "A reviewer decides before anything is committed." in packet
    assert "Files owned by or already claimed by another agent are never accepted." in packet
    assert "Never run docker, database clients or migrations" in packet
    assert "BLOCKED: <file> <why>" in packet
    feedback = packet.split("## Since your last turn", 1)[1]
    assert "a1b2c3d" in feedback
    assert "integration_gate_failed (unit) unit failed gate.log" in feedback
    assert "suspects 123abcd" in feedback
    assert "Scope extended for G-1 · files packages/db/src/adapter.ts" in feedback
    assert "queued" not in feedback
    assert "unrelated" not in feedback


def test_r4_mode_b_packet_contains_all_groups_in_the_scheduled_turn(plan):
    tasks = plan["schedule"]["mode_b"]["agents"][0]["turns"][0]
    packet = turn_packet(
        plan, tasks, mode="b", role="agent-1", barrels=(), new_design_files=(),
        typecheck=["tsc"], unit=["vitest", "run"],
    )
    assert "Other agents work in parallel" in packet
    assert "`G-1`" in packet and "`G-8` · U-2" in packet
    assert "20261126000100_add_article_drafts/migration.sql" in packet


@pytest.mark.parametrize(("mode", "role", "expected"), [
    ("a", "base", "1af47c9c930b6a8129a4c10ee9bc02818faba5b9b1a8a152c67fd8d3b66dc47a"),
    ("b", "agent-1", "7d36a799a9cc8be4982143c51867de2e34097b1393655a54547aed64ac45ffa7"),
])
def test_legacy_packet_bytes_match_the_pre_test_first_packet(plan, mode, role, expected):
    tasks = ["base"] if role == "base" else plan["schedule"]["mode_b"]["agents"][0]["turns"][0]
    packet = turn_packet(plan, tasks, mode=mode, role=role, barrels=(), new_design_files=(),
                         typecheck=["tsc"], unit=["vitest", "run"])
    assert sha256(packet.encode("utf-8")).hexdigest() == expected


def test_test_first_packet_limits_scope_intents_and_commands_and_lists_corrections(plan):
    intent = next(row for row in plan["test_intents"] if row["task"] == "G-1" and row["new"])
    existing = plan["groups"][0]["tests"][0]
    tasks = plan["schedule"]["mode_b"]["agents"][0]["turns"][0]
    step = {"intents": [intent], "existing_tests": [existing]}
    args = dict(mode="b", role="agent-1", barrels=("packages/db/src/index.ts",),
                new_design_files=(), typecheck=["tsc"], unit=["vitest", "run"])
    packet = turn_packet(plan, tasks, **args, test_first_step=step)
    assert "The Harness commits your changes" not in packet
    assert "Test-first step T" in packet and "fixtures, helpers" in packet
    # r4 2026-12-03: a sandbox that cannot start the runner must not stop the run; the Harness runs each file itself
    assert "do not return BLOCKED" in packet and "Expect is exactly `red` or `already_holds`" in packet
    assert "a new Design file that does not exist yet" in packet
    scope = packet.split("## Write scope", 1)[1].split("## Existing tests", 1)[0]
    assert f"`{intent['path']}` (new)" in scope and f"`{existing}`" in scope
    assert scope.count("- `") == 2
    assert intent["intent"] in packet
    assert "`red`" in packet and "`already_holds`" in packet
    assert "## Test-first" in packet and "| File | Proves | Expect | Why |" in packet
    assert 'unit argv `["vitest", "run"]`' in packet and "typecheck argv" not in packet
    assert "## Out of scope" not in packet and "## Test-first correction" not in packet

    problems = ("declared red but passes", "already_holds but fails", "cannot load: transform error", "intent file missing")
    correction = [{"file": f"src/probe-{i}.test.ts", "problem": problem} for i, problem in enumerate(problems)]
    corrected = turn_packet(plan, tasks, **args, test_first_step={**step, "correction": correction})
    assert "return a corrected table" in corrected
    for row in correction:
        assert f"`{row['file']}` · {row['problem']}" in corrected


def test_test_first_code_packet_keeps_locked_tests_and_routes_disputes(plan):
    locked, = plan["base"]["tests"]
    packet = turn_packet(plan, ["base"], mode="a", role="base", barrels=(), new_design_files=(),
                         typecheck=["tsc"], unit=["vitest", "run"], test_first_locked=[locked])
    assert "The Harness commits your changes" in packet
    assert f"## Locked unit tests\n\n- `{locked}`" in packet
    assert "Make these locked tests pass with product changes" in packet
    assert "approved Requirement or Design" in packet and "Reviewer-scope decides" in packet
    assert "## Test disputes" in packet and "| File | Why |" in packet
    assert "Test-first step T" not in packet


def test_slice_scope_and_packet_assign_each_test_file_once(plan):
    group = plan["groups"][0]
    group["slices"] = [group["units"][:1], group["units"][1:]]
    first_new, = group["new_tests"]
    shared, second_existing = group["tests"]
    next(item for item in plan["tests"] if item["path"] == shared)["units"].append(group["units"][0])
    legacy = "src/legacy.test.ts"
    group["tests"].append(legacy)
    plan["tests"].append({"path": legacy, "task": "G-1"})
    plan["test_intents"].append({"task": "G-1", "path": legacy, "level": "unit",
                                 "proves": ["AC-1"], "intent": "Legacy test without an anchor"})
    agent = next(row for row in plan["schedule"]["mode_b"]["agents"] if "G-1" in row["groups"])
    agent["turns"] = [["G-1#1"], ["G-1#2"]]
    first = write_scope(plan, ["G-1#1"], barrels=())
    second = write_scope(plan, ["G-1#2"], barrels=())
    assert "packages/db/src/slugfy.ts" in first
    assert "packages/db/src/article/articleCreatePrisma.ts" not in first
    assert first_new in first and first_new not in second
    later_tests = {shared, second_existing, legacy}
    assert later_tests <= second and not later_tests & first
    assert first | second == write_scope(plan, ["G-1"], barrels=())

    def shown(task):
        packet = turn_packet(plan, [task], mode="b", role=agent["agent_id"], barrels=(),
                             new_design_files=(), typecheck=["tsc"], unit=["vitest", "run"])
        return packet.split("## Test intents", 1)[1].split("## Allowed commands", 1)[0]

    first_intents, second_intents = shown("G-1#1"), shown("G-1#2")
    assert first_new in first_intents and not any(path in first_intents for path in later_tests)
    assert first_new not in second_intents and all(path in second_intents for path in later_tests)


@pytest.mark.parametrize(("fix", "details"), [
    ({"kind": "own_gate_failed", "log_ref": "own.log"}, ["own_gate_failed", "own.log"]),
    ({"kind": "merge_conflict", "files": ["src/file.ts"]}, ["merge_conflict", "src/file.ts"]),
    ({"kind": "integration_gate_failed", "log_ref": "integration.log", "suspects": ["123abcd"]},
     ["integration_gate_failed", "integration.log", "123abcd"]),
    ({"kind": "reviewer", "finding_id": "F-2"}, ["Reviewer finding", "F-2"]),
])
def test_fix_packet_reports_failure_and_latest_h(plan, fix, details):
    packet = turn_packet(
        plan, ["G-1"], mode="b", role="agent-1", barrels=(), new_design_files=(),
        typecheck=["tsc"], unit=["vitest", "run"], fix=fix,
    )
    assert "# Fix turn" in packet
    assert "The Harness already merged the latest H into your branch." in packet
    assert all(detail in packet for detail in details)


def test_scope_rejected_fix_packet_explains_the_uncommitted_changes(plan):
    files = ["src/outside.ts", "src/new.ts"]
    causes = [
        {"file": files[0], "cause": "parallel", "detail": "Owned by G-2 on agent-2"},
        {"file": files[1], "cause": "review_rejected", "detail": "The unit does not need this adapter."},
    ]
    packet = turn_packet(
        plan, ["G-1"], mode="b", role="agent-1", barrels=(), new_design_files=(),
        typecheck=["tsc"], unit=["vitest", "run"], fix={"kind": "scope_rejected", "causes": causes},
        events=[
            {"type": "TurnChecked", "result": "scope_rejected", "groups": ["G-1"], "files": files, "causes": causes},
            {"type": "TurnChecked", "result": "no_changes", "groups": ["G-2"]},
        ],
    )
    assert "The Harness did not commit anything." in packet
    assert "Your changes are still in the worktree." in packet
    assert "`src/outside.ts` · `parallel` · Owned by G-2 on agent-2" in packet
    assert "`src/new.ts` · `review_rejected` · The unit does not need this adapter." in packet
    assert "Undo your changes to those files or return `BLOCKED: <file> <why>`." in packet
    assert "The Harness already merged the latest H into your branch." not in packet
    feedback = packet.split("## Since your last turn", 1)[1]
    assert "scope_rejected for G-1 · files src/outside.ts, src/new.ts" in feedback
    assert "no_changes for G-2" in feedback


def test_reasons_only_packet_lists_files_and_forbids_edits():
    packet = reasons_only_packet(["src/outside.ts", "src/new.ts"])
    assert "Do not change any file." in packet
    assert "- `src/outside.ts`" in packet and "- `src/new.ts`" in packet
    assert "Add the `## Out of scope` table with columns `| File | Why |` for exactly these files." in packet
    assert "End with `DONE` or `BLOCKED: <file> <why>`." in packet


def test_reviewer_scope_packet_supplies_tasks_reasons_and_diff(plan):
    outside = {"src/base.ts": OutsideFile("shared", ("base",)), "src/new.ts": OutsideFile("unowned", ())}
    reasons = {"src/base.ts": "Expose the adapter.", "src/new.ts": "Support a new branch."}
    diff = "diff --git a/src/base.ts b/src/base.ts\n+export { adapter };"
    packet = reviewer_scope_packet(plan, ["G-1"], outside=outside, reasons=reasons, diff=diff)
    assert "# reviewer-scope" in packet
    assert "Read-only review. Do not change any file." in packet
    assert "`G-1` · U-5, U-6" in packet
    assert "| src/base.ts | shared | base | Expose the adapter. |" in packet
    assert "| src/new.ts | unowned | none | Support a new branch. |" in packet
    assert diff in packet
    assert "needed for the turn's units and acceptable for the tasks that own or use the file." in packet
    assert "tasks that have not started yet" in packet and "minimal edit that only keeps such a file compiling" in packet
    assert "| File | Verdict | Reason |" in packet


def test_reviewer_scope_packet_rejects_parallel_files(plan):
    with pytest.raises(ValueError, match="Only shared or unowned"):
        reviewer_scope_packet(
            plan, ["G-1"], outside={"src/other.ts": OutsideFile("parallel", ("G-2",), ("agent-2",))},
            reasons={"src/other.ts": "Need an API."}, diff="",
        )


def test_reviewer_scope_packet_includes_exact_evidence_for_locked_tests(plan):
    locked = "src/locked.test.ts"
    shared = "src/shared.ts"
    args = dict(outside={locked: OutsideFile("test_first_locked", ("G-1",)), shared: OutsideFile("shared", ("base",))},
                reasons={locked: "AC-2 allows this", shared: "Caller uses it"}, diff="- old\n+ new")
    evidence = {locked: {"expect": "already_holds", "log_ref": "logs/t.json", "why": "The old code covers AC-2"}}
    packet = reviewer_scope_packet(plan, ["G-1"], **args, test_first_evidence=evidence)
    assert f"| {locked} | test_first_locked | G-1 | AC-2 allows this |" in packet
    assert f"| {locked} | already_holds | logs/t.json | The old code covers AC-2 |" in packet
    assert "For each shared or unowned file" in packet
    assert "approved Requirement or Design does not require" in packet
    assert "Reject any edit that drops or weakens an AC assertion" in packet
    with pytest.raises(ValueError, match="exactly the locked files"):
        reviewer_scope_packet(plan, ["G-1"], **args)


@pytest.mark.parametrize(("render", "args"), [
    (reviewer_base_packet, (["U-1"], "base.diff")),
    (reviewer_final_packet, ("plan.md", "final.diff", "pipeline.md")),
])
def test_reviewers_check_test_first_evidence_only_when_supplied(render, args):
    assert "test-first evidence" not in render(*args)
    packet = render(*args, test_first_ref="docs/sdlc-local/test-first.md")
    assert "`docs/sdlc-local/test-first.md`" in packet
    assert "red/green log refs" in packet
    # r5 P23/P35: the Proves list is the Plan's; a unit test covers only its unit's part, at S2 and at S5 alike
    assert "Proves repeats the ACs the approved Plan's test intent assigns" in packet
    assert "do not report that one file alone does not prove a whole AC" in packet
    assert "each red test proves its claimed ACs" not in packet
    assert "Check every already_holds claim and every accepted dispute" in packet
    assert "normal F-n finding" in packet


def test_a_base_review_finding_outside_the_agents_files_is_answered_not_blocked():
    from sdlc_harness.agents.execution.turn import _fix_lines

    lines = "\n".join(_fix_lines({"kind": "reviewer", "findings": [
        {"finding_id": "F-1", "units": ["U-1"], "refs": ["AC-1"], "problem": "Proves is too broad", "evidence": "x"}]}))
    assert "explain the repair or give evidence for rejecting it" in lines
    assert "read-only Harness record" in lines and "do not answer BLOCKED" in lines


_TEST_FIRST = "## Test-first\n| File | Proves | Expect | Why |\n| --- | --- | --- | --- |\n"
_TEST_DISPUTES = "## Test disputes\n| File | Why |\n| --- | --- |\n"


def test_parse_test_first_lists_union_of_intents_and_changes():
    intent, changed = "src/with space.test.ts", "src/changed.test.ts"
    answer = (_TEST_FIRST + f"| {intent} | AC-1 | red | |\n"
              f"| {changed} | AC-2 | already_holds | Existing case covers it |\nDONE")
    assert parse_test_first(answer, intent_files=[intent], changed_tests=[intent, changed]) == {
        intent: {"proves": "AC-1", "expect": "red", "why": ""},
        changed: {"proves": "AC-2", "expect": "already_holds", "why": "Existing case covers it"},
    }


@pytest.mark.parametrize("table", [
    "",
    _TEST_FIRST + "| src/other.test.ts | AC-1 | red | |\n",
    _TEST_FIRST + "| src/intent.test.ts | AC-1 | red | |\n" * 2,
    _TEST_FIRST + "| src/intent.test.ts | AC-1 | RED | |\n",
    _TEST_FIRST + "| src/intent.test.ts | AC-1 | already_holds | |\n",
    _TEST_FIRST + "| src/intent.test.ts | | red | |\n",
    _TEST_FIRST + "| src/intent.test.ts | AC-1 | red | |\n| src/extra.test.ts | AC-2 | red | |\n",
])
def test_parse_test_first_rejects_bad_rows_or_incorrect_file_set(table):
    with pytest.raises(ValueError):
        parse_test_first(table + "DONE", intent_files=["src/intent.test.ts"], changed_tests=[])


@pytest.mark.parametrize("answer", [
    _TEST_FIRST + "| `src/intent.test.ts` | AC-1 | red | |\n\nThe unit run showed 3 failures.\nDONE",
    "Summary first.\n\n| File | Proves | Expect | Why |\n| --- | --- | --- | --- |\n"
    "| [intent](src/intent.test.ts) | AC-1 | red | |\nDONE",
    _TEST_FIRST + "| \"src/intent.test.ts\" | AC-1 | red | |\nDONE",
])
def test_parse_test_first_reads_tables_like_qa(answer):
    # r4 2026-12-03: a summary line after the table and a path in backticks each cost a correction turn
    assert parse_test_first(answer, intent_files=["src/intent.test.ts"], changed_tests=[]) == {
        "src/intent.test.ts": {"proves": "AC-1", "expect": "red", "why": ""},
    }


def test_parse_test_disputes_keeps_its_heading_but_not_strict_framing():
    answer = _TEST_DISPUTES + "| `src/a.test.ts` | AC-2 needs no wording |\n\nOther notes.\nDONE"
    assert parse_test_disputes(answer) == {"src/a.test.ts": "AC-2 needs no wording"}
    # The Out of scope table has the same columns, so disputes are read only under their heading
    assert parse_test_disputes("| File | Why |\n| --- | --- |\n| src/a.ts | reason |\nDONE") == {}


def test_parse_test_first_requires_each_changed_file_even_without_an_intent():
    with pytest.raises(ValueError, match="changed unit tests"):
        parse_test_first(_TEST_FIRST + "| src/intent.test.ts | AC-1 | red | |\nDONE",
                         intent_files=["src/intent.test.ts"], changed_tests=["src/changed.test.ts"])


def test_parse_test_disputes_is_optional_and_allows_other_sections():
    assert parse_test_disputes("DONE") == {}
    answer = (_TEST_DISPUTES + "| src/with space.test.ts | AC-1 allows the alternative |\n\n"
              "## Out of scope\n| File | Why |\n| --- | --- |\n| src/helper.ts | Shared |\nDONE")
    assert parse_test_disputes(answer) == {"src/with space.test.ts": "AC-1 allows the alternative"}


@pytest.mark.parametrize("rows", [
    "| src/a.test.ts | |\n",
    "| ../a.test.ts | Reason |\n",
    "| /a.test.ts | Reason |\n",
    "| src/a.test.ts | Reason |\n" * 2,
    "| src/a.test.ts | Reason |\n" + _TEST_DISPUTES + "| src/b.test.ts | Another reason |\n",
])
def test_parse_test_disputes_rejects_bad_or_duplicate_rows(rows):
    with pytest.raises(ValueError):
        parse_test_disputes(_TEST_DISPUTES + rows + "DONE")


_OUT_OF_SCOPE = "## Out of scope\n\n| File | Why |\n| --- | --- |\n"
_REVIEW = "| File | Verdict | Reason |\n| --- | --- | --- |\n"


def test_parse_out_of_scope_reads_reasons_before_turn_status():
    answer = (
        "Tests passed.\n\n" + _OUT_OF_SCOPE + "| src/my file.ts | Defines `A \\| B`. |\n"
        "| src/new.ts | Add an adapter. |\n\n## Checks\n\nRan unit tests.\n\nDONE\n"
    )
    assert parse_out_of_scope(answer) == {"src/my file.ts": "Defines `A | B`.", "src/new.ts": "Add an adapter."}


def test_every_table_reads_paths_in_backticks_quotes_or_links():
    # r4 2026-12-03: agent-3 wrote its Out of scope path in backticks twice and the run stopped
    answer = (_OUT_OF_SCOPE + "| `packages/db/src/smoke.ts` | Null checks for the new contract. |\n"
              "| [web](src/web.ts) | Type default. |\n| \"src/q.ts\" | Fixture. |\nDONE")
    assert parse_out_of_scope(answer) == {
        "packages/db/src/smoke.ts": "Null checks for the new contract.", "src/web.ts": "Type default.", "src/q.ts": "Fixture.",
    }
    review = _REVIEW + "| `src/one.ts` | accept | Needed for U-5. |"
    assert parse_scope_review(review, {"src/one.ts"}) == {"src/one.ts": ScopeVerdict("accept", "Needed for U-5.")}


@pytest.mark.parametrize("answer", [
    "DONE",
    _OUT_OF_SCOPE + "DONE",
    _OUT_OF_SCOPE + "| src/new.ts | |\nDONE",
    _OUT_OF_SCOPE + "| src/new.ts | First reason. |\n| src/new.ts | Second reason. |\nDONE",
    _OUT_OF_SCOPE + "| ../src/new.ts | Not relative to the repo. |\nDONE",
    _OUT_OF_SCOPE + "| src/new.ts\t | Contains a control character. |\nDONE",
    _OUT_OF_SCOPE + "| src/new.ts | A reason. |\n",
    _OUT_OF_SCOPE + "\n| src/new.ts | A reason. |\nDONE",
    _OUT_OF_SCOPE.replace("| --- | --- |", "| -- | --- |") + "| src/new.ts | A reason. |\nDONE",
])
def test_parse_out_of_scope_rejects_malformed_tables(answer):
    with pytest.raises(ValueError):
        parse_out_of_scope(answer)


def test_parse_scope_review_requires_one_verdict_per_file():
    answer = _REVIEW + "| src/one.ts | accept | Needed for U-5. |\n| src/two.ts | reject | Conflicts with G-2. |"
    assert parse_scope_review(answer, {"src/one.ts", "src/two.ts"}) == {
        "src/one.ts": ScopeVerdict("accept", "Needed for U-5."),
        "src/two.ts": ScopeVerdict("reject", "Conflicts with G-2."),
    }


@pytest.mark.parametrize("rows", [
    "| src/one.ts | accept | Needed. |",
    "| src/one.ts | accept | Needed. |\n| src/two.ts | accept | Also needed. |\n| src/three.ts | reject | Extra. |",
    "| src/one.ts | maybe | Unclear. |\n| src/two.ts | reject | Conflicts with G-2. |",
    "| src/one.ts | accept | |\n| src/two.ts | reject | Conflicts with G-2. |",
    "| src/one.ts | accept | Needed. |\n| src/two.ts | reject | Unneeded. |\n| src/two.ts | accept | Duplicate. |",
])
def test_parse_scope_review_rejects_invalid_verdicts_or_files(rows):
    with pytest.raises(ValueError):
        parse_scope_review(_REVIEW + rows, {"src/one.ts", "src/two.ts"})


@pytest.mark.parametrize(("verdict", "ref", "allowed"), [
    ("preserved", "none", True),
    ("justified", "DD-8", True),
    ("justified", "AC-1.2", False),  # approved but absent from the writer's statement
    ("justified", "R-999", False),  # cited by the writer but absent from the approved artifacts
    ("justified", "none", False),
])
def test_existing_check_review_requires_a_valid_cited_id_for_a_justified_change(verdict, ref, allowed):
    path = "src/one.test.ts"
    answer = ("| File | Verdict | Approved ID | Evidence |\n| --- | --- | --- | --- |\n"
              f"| {path} | {verdict} | {ref} | Concrete evidence from the test. |")
    args = {"reasons": {path: "DD-8 and R-999 change this expectation."}, "known_ids": {"DD-8", "AC-1.2"}}
    if allowed:
        assert parse_existing_check_review(answer, {path}, **args)[path]["verdict"] == verdict
    else:
        with pytest.raises(ValueError, match="needs approved IDs"):
            parse_existing_check_review(answer, {path}, **args)


def test_parse_done_and_blocked_with_new_repo_path():
    assert parse_turn_end("Work complete.\nDONE\n\n") == TurnEnd("done")
    assert parse_turn_end("Details\r\nBLOCKED: src/new.ts needs a shared adapter\r\n") == (
        TurnEnd("blocked", "src/new.ts", "needs a shared adapter")
    )
    assert parse_turn_end('BLOCKED: "src/with space.ts" need an API') == (
        TurnEnd("blocked", "src/with space.ts", "need an API")
    )
    assert parse_turn_end("BLOCKED: LICENSE needs an update") == TurnEnd("blocked", "LICENSE", "needs an update")


@pytest.mark.parametrize("answer", [
    "", "done", "DONE.", " DONE", "DONE ", "DONE\nMore text", "`DONE`", "BLOCKED: src/other.ts",
    'BLOCKED: "src/unclosed.ts reason',
    "BLOCKED: /src/other.ts reason", "BLOCKED: C:/src/other.ts reason", "BLOCKED: C:other.ts reason",
    "BLOCKED: ../src/other.ts reason", "BLOCKED: src/./other.ts reason", "BLOCKED: src//other.ts reason",
    "BLOCKED: src/other.ts/ reason", "BLOCKED: src\\other.ts reason", "BLOCKED: .GIT/config reason",
    "BLOCKED: src/.git/config reason", "BLOCKED: src/other:ts reason", "BLOCKED: src/oth\x00er.ts reason",
    'BLOCKED: "src/oth\ter.ts" reason', "BLOCKED: src/oth\ter.ts reason", "BLOCKED: src/oth\x9fer.ts reason",
])
def test_parse_rejects_a_protocol_error(answer):
    with pytest.raises(ValueError, match="Turn protocol error"):
        parse_turn_end(answer)


def test_integration_turn_routes_product_defects_instead_of_editing_product_code(plan):
    # r5 P29: the first integration turn edited product code after HTTP 500s and stopped on the non-reloading API.
    packet = turn_packet(
        plan, ["integration"], mode="b", role="integration", barrels=(), new_design_files=(), typecheck=["tsc"],
        unit=["vitest", "run"], integration_pass=1, e2e_command="npm run test:e2e:hoc -- tests/e2e/conduit.spec.ts",
    )
    assert "do not change product code: keep the spec, name the unit and the failing check" in packet
    assert "routes the product fix to that unit's owner" in packet


def test_product_fixes_read_a_summary_after_the_table_and_several_units_per_row():
    # r5 P31: the integration answer put a sentence under the table and `U-4, U-6` in one cell; the run stopped twice.
    answer = "\n".join([
        "## Product fixes", "", "| Unit | Failing check | Evidence |", "| --- | --- | --- |",
        "| U-4, U-6 | Draft update status | 500 at line 360 |", "| U-7 | Publish | 500 at line 664 |", "",
        "I checked the rest of the failing blocks; the specs remain unchanged.", "", "DONE",
    ])
    fixes = parse_product_fixes(answer, {"U-4", "U-6", "U-7"})
    assert [row["unit"] for row in fixes] == ["U-4", "U-6", "U-7"]
    assert fixes[0]["failing_check"] == fixes[1]["failing_check"] == "Draft update status"
    with pytest.raises(ValueError, match="unknown units: U-9"):
        parse_product_fixes(answer.replace("U-7 |", "U-9 |"), {"U-4", "U-6", "U-7"})


def test_known_ids_include_questions_the_design_decided():
    # r5 P35: reviewer-final cited Q-38, a Design-decided question stored as {"id": "D-33", "question_id": "Q-38"}.
    from sdlc_harness.workflows.execution.workflow import _trace_ids

    design = {"design_decisions_from_questions": [{"id": "D-33", "question_id": "Q-38"}], "units": [{"id": "U-1"}]}
    assert set(_trace_ids(design)) == {"D-33", "Q-38", "U-1"}
