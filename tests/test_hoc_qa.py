"""SQ checks with local Git, fake QA workers, and typed Playwright reports."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from dataclasses import replace
import json
from pathlib import Path
import os
import re
import sys
from types import SimpleNamespace

import pytest

from sdlc_harness.workflows import ASSETS
from sdlc_harness.agents.execution import qa_packets as packets
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.llm.codex import forbidden_command
from sdlc_harness.workflows.execution.qa import evidence as qa, runtime as runtime
from sdlc_harness.workflows.execution import flow
from sdlc_harness.workflows.execution.engine import journal, turns
from sdlc_harness.workflows.execution.qa import stage as qa_stage
from tests import test_hoc_execution_flow as early
from tests import test_hoc_execution_flow_late as late

workspace = late.workspace
pytestmark = late.pytestmark
SPEC = "tests/qa/sc-1.qa.ts"
RESULT = "## QA result\n| SC | Spec | Status | Evidence |\n| --- | --- | --- | --- |\n"
REVIEW = "| SC | AC | Verdict | Steps | Problem |\n| --- | --- | --- | --- | --- |\n"
REQ = {"uc_clauses": [{"id": "UC-1", "scenario": "SC-1", "kind": "main_step", "quote": "Save a draft"}],
       "acceptance_criteria": [{"id": "AC-1", "covers": ["UC-1"], "text": "Draft saved", "web": "editor", "api": "201"}]}
DESIGN = {"units": [{"id": "U-1", "kind": "data", "files": ["src/base.ts"]},
                    {"id": "U-2", "kind": "endpoint", "files": ["src/a.ts"]}],
          "scenario_paths": [{"scenario": "SC-1", "units": ["U-1", "U-2"], "acs": ["AC-1"]}],
          "endpoint_branches": [{"endpoint": "POST /articles", "scenarios": ["SC-1"]}]}
MARKDOWN = "### U-2 Endpoint\n- Kind: endpoint\n\n## Scenario paths\n| SC-1 | U-2 | AC-1 |"


def answer(status="pass", fixes=""):
    return RESULT + f"| SC-1 | {SPEC} | {status} | evidence |\n" + fixes + "DONE"


def review(verdict="satisfied"):
    problem = "" if verdict == "satisfied" else "Repair evidence"
    return REVIEW + f"| SC-1 | AC-1 | {verdict} | SC-1-T1-S1 | {problem} |"


def report(root, *, omit=(), failed=False, wrong_ref=False):
    steps, attachments = [], []
    layers = [(layer, kinds) for layer, kinds in qa._ATTACHMENTS.items() if layer not in omit]
    for ordinal, (layer, kinds) in enumerate(layers, 1):
        ac = "AC-9" if wrong_ref else "AC-1"
        steps.append({"title": f"[{ac}] {layer} · check", **({"error": {"message": "failed"}} if failed else {})})
        for kind, (mime, _) in kinds.items():
            if kind not in omit:
                attachments.append({"name": f"qa-{ordinal}-{kind}", "contentType": mime,
                                    "body": base64.b64encode(b"evidence").decode()})
    return {"config": {"rootDir": str(root / "tests/qa")}, "errors": [], "suites": [{
        "specs": [{"file": "sc-1.qa.ts", "title": "SC-1 · draft", "tests": [{
            "expectedStatus": "passed", "projectName": "chromium",
            "results": [{"status": "failed" if failed else "passed", "steps": steps, "attachments": attachments}],
        }]}],
    }]}, int(failed)


def test_build_scenarios_from_r4_shape():
    fixture = json.loads(Path("tests/fixtures/hoc_plan_r4/qa_scenario_shape.json").read_text(encoding="utf-8"))
    requirement = {
        "uc_clauses": [{"id": ident, "scenario": sc, "kind": kind} for ident, sc, kind in fixture["clauses"]],
        "acceptance_criteria": [{"id": ident, "covers": covers, "api": api, "web": web}
                                for ident, covers, api, web in fixture["acs"]],
    }
    design = {"units": [{"id": ident, "kind": kind} for ident, kind in fixture["units"]],
              "scenario_paths": fixture["paths"], "endpoint_branches": []}
    units = [f"### {ident} Unit\n- Kind: {kind}\n" for ident, kind in fixture["units"]]
    rows = [f"| {row['scenario']} | {', '.join(row['units'])} | {', '.join(row['acs'])} |" for row in fixture["paths"]]
    packets_by_sc, groups = qa.build_scenarios(requirement, design, "\n".join([*units, "## Scenario paths", *rows]))
    assert groups == fixture["groups"]
    assert len(packets_by_sc) == 15 and all(0 < len(group) <= 3 for group in groups)
    assert packets_by_sc["SC-1"]["required"]["AC-1"] == ["web", "api"]
    assert packets_by_sc["SC-1"]["endpoints"] == []
    assert all(row["data_required"] for row in packets_by_sc.values())
    assert packets_by_sc["SC-1"]["data_units"] == ["U-6", "U-12", "U-7", "U-8", "U-11", "U-15"]
    assert packets_by_sc["SC-11"]["data_units"] == ["U-2", "U-27", "U-11"]
    assert packets_by_sc["SC-15"]["data_units"] == ["U-27", "U-28", "U-12"]


def test_packets_name_related_acs_and_carry_only_the_units_design_sections():
    requirement = {**REQ, "acceptance_criteria": [*REQ["acceptance_criteria"],
                                                  {"id": "AC-2", "covers": [], "text": "Duplicate title refused"}]}
    design = {**DESIGN, "units": [{**DESIGN["units"][0], "serves": ["AC-1"]},
                                  {**DESIGN["units"][1], "serves": ["AC-1", "AC-2"]}]}
    planned, _ = qa.build_scenarios(requirement, design, MARKDOWN)
    assert [ac["id"] for ac in planned["SC-1"]["related_acs"]] == ["AC-2"]
    markdown = "### U-1 Data\n- Kind: data\n\n### U-2 Endpoint\n- Kind: endpoint\n\n### U-3 Screen\n- Kind: screen\n"
    excerpt = qa.design_excerpt(markdown, ["U-2"])
    assert "U-2 Endpoint" in excerpt and "U-1" not in excerpt and "U-3" not in excerpt


def test_data_required_ignores_database_units_outside_scenario_path():
    design = {**DESIGN, "scenario_paths": [{**DESIGN["scenario_paths"][0], "units": ["U-2"]}]}
    planned, _ = qa.build_scenarios(REQ, design, MARKDOWN)
    assert planned["SC-1"]["data_required"] is False
    assert planned["SC-1"]["data_units"] == []


@pytest.mark.parametrize(("omit", "wrong", "codes"), [
    ((), False, set()), (("data",), False, {"QA5"}), (("aria",), False, {"QA6"}),
    (("web",), False, {"QA4"}), ((), True, {"QA7", "QA4", "QA5"}),
])
def test_evidence_checks_layer_step_ids_and_attachments(tmp_path, omit, wrong, codes):
    planned, _ = qa.build_scenarios(REQ, DESIGN, MARKDOWN)
    choices = packets.parse_qa_answer(answer(), ["SC-1"], {"U-1", "U-2"})["results"]
    data, code = report(tmp_path, omit=omit, wrong_ref=wrong)
    proof = qa.build_evidence(data, exit_code=code, head="abc", packets=planned, choices=choices,
                              root=tmp_path, output=tmp_path / runtime.OUTPUT, directory=tmp_path / "attachments",
                              relative=lambda p: p.relative_to(tmp_path).as_posix())
    assert proof["head"] == "abc"
    assert proof["scenarios"]["SC-1"]["data_units"] == ["U-1"]
    assert "Cần bước data vì đường đi của kịch bản có các unit U-1." in qa.evidence_markdown(proof, [], [])
    assert set(row["code"] for row in proof["issues"]) == codes
    if not codes:
        assert proof["status"] == "passed"
        step = proof["scenarios"]["SC-1"]["tests"][0]["steps"][0]
        assert (step["id"], step["refs"], step["layer"]) == ("SC-1-T1-S1", ["AC-1"], "web")
        assert (tmp_path / step["attachments"]["screenshot"]).read_bytes() == b"evidence"


@pytest.mark.parametrize("problem", [None, "missing", "ux-error"])
def test_ux_evidence_copies_measurements_and_reports_capture_errors(tmp_path, problem):
    planned, _ = qa.build_scenarios(REQ, DESIGN, MARKDOWN)
    choices = packets.parse_qa_answer(answer(), ["SC-1"], {"U-1", "U-2"})["results"]
    data, code = report(tmp_path)
    attachments = data["suites"][0]["specs"][0]["tests"][0]["results"][0]["attachments"]
    url = "http://localhost/#/editor/draft"
    next(raw for raw in attachments if raw["name"] == "qa-1-url")["body"] = base64.b64encode(url.encode()).decode()
    output = tmp_path / runtime.OUTPUT
    output.mkdir(parents=True)
    phone = output / "phone.png"
    phone.write_bytes(b"phone screenshot")
    expected = {"axe": ("application/json", b'{"violations": []}'), "screenshot-phone": ("image/png", phone.read_bytes()),
                "aria-phone": ("text/plain", b"phone ARIA"), "axe-phone": ("application/json", b'{"violations": []}')}
    if problem == "missing":
        del expected["aria-phone"]
    for kind, (mime, body) in expected.items():
        content = {"path": str(phone)} if kind == "screenshot-phone" else {"body": base64.b64encode(body).decode()}
        attachments.append({"name": f"qa-1-{kind}", "contentType": mime, **content})
    if problem == "ux-error":
        attachments.append({"name": "qa-1-ux-error", "contentType": "application/json",
                            "body": base64.b64encode(b'"phone viewport failed"').decode()})

    proof = qa.build_evidence(data, exit_code=code, head="abc", packets=planned, choices=choices, root=tmp_path,
                              output=output, directory=tmp_path / "attachments", ux=True,
                              relative=lambda p: p.relative_to(tmp_path).as_posix())
    web, api, db = proof["scenarios"]["SC-1"]["tests"][0]["steps"]
    assert set(web["attachments"]) == {"screenshot", "aria", "url", *expected}
    for kind, (_, body) in expected.items():
        assert (tmp_path / web["attachments"][kind]).read_bytes() == body
    assert web["url"] == url and web["axe"] == {"desktop": [], "phone": []}
    assert "axe" not in api and "axe" not in db
    if problem:
        issue, = proof["issues"]
        assert proof["status"] == "failed" and issue["code"] == "UX0"
        assert web["id"] in issue["detail"]
        assert ("aria-phone" if problem == "missing" else "phone viewport failed") in issue["detail"]
    else:
        assert proof["status"] == "passed" and proof["issues"] == []


def test_a_web_step_cites_one_ac(tmp_path):
    requirement = {**REQ, "acceptance_criteria": [*REQ["acceptance_criteria"],
                                                  {"id": "AC-2", "covers": ["UC-1"], "text": "t", "web": "w"}]}
    design = {**DESIGN, "scenario_paths": [{**DESIGN["scenario_paths"][0], "acs": ["AC-1", "AC-2"]}]}
    planned, _ = qa.build_scenarios(requirement, design, MARKDOWN)
    choices = packets.parse_qa_answer(answer(), ["SC-1"], {"U-1", "U-2"})["results"]
    data, code = report(tmp_path)
    data["suites"][0]["specs"][0]["tests"][0]["results"][0]["steps"][0]["title"] = "[AC-1,AC-2] web · two at once"
    proof = qa.build_evidence(data, exit_code=code, head="abc", packets=planned, choices=choices,
                              root=tmp_path, output=tmp_path / runtime.OUTPUT, directory=tmp_path / "attachments",
                              relative=lambda p: p.relative_to(tmp_path).as_posix())
    assert any(row["code"] == "QA4" and "own web step" in row["detail"] for row in proof["issues"])


def test_parallel_sq_runs_groups_at_once_and_commits_each_group_alone(workspace):
    import threading
    scs = ["SC-1", "SC-2", "SC-3", "SC-4"]
    requirement = {
        "uc_clauses": [{"id": f"UC-{n}", "scenario": sc, "kind": "main_step", "quote": f"Step {n}"}
                       for n, sc in enumerate(scs, 1)],
        "acceptance_criteria": [{"id": f"AC-{n}", "covers": [f"UC-{n}"], "text": f"Outcome {n}", "web": "page",
                                 "api": "200"} for n in range(1, 5)],
    }
    design = {"units": [{"id": f"U-{n}", "kind": "endpoint", "files": [f"src/u{n}.ts"]} for n in range(1, 5)],
              "scenario_paths": [{"scenario": sc, "units": [f"U-{n}"], "acs": [f"AC-{n}"]} for n, sc in enumerate(scs, 1)],
              "endpoint_branches": [{"endpoint": f"GET /x{n}", "scenarios": [sc]} for n, sc in enumerate(scs, 1)]}
    markdown = "\n\n".join(f"### U-{n} Endpoint\n- Kind: endpoint" for n in range(1, 5))
    markdown += "\n\n## Scenario paths\n" + "\n".join(f"| {sc} | U-{n} | AC-{n} |" for n, sc in enumerate(scs, 1))
    _, groups = qa.build_scenarios(requirement, design, markdown)
    assert len(groups) == 2
    meet = {"qa": threading.Barrier(2, timeout=20), "reviewer-qa": threading.Barrier(2, timeout=20)}
    seen = {"qa": set(), "reviewer-qa": set()}

    def group_of(root, role):
        name = f"sc-packets-{role}.json" if role.startswith("qa") else f"review-scenarios-{role.rsplit('-', 1)[1]}.json"
        facts = json.loads((root / packets.QA_LOCAL / name).read_bytes())
        return sorted(facts.get("scenarios", facts), key=lambda sc: int(sc.split("-")[1]))

    def worker(role, root, packet, read_only):
        kind = base_role(role)
        if kind not in seen:
            return None
        group = group_of(root, role)
        if role not in seen[kind]:
            seen[kind].add(role)
            meet[kind].wait()  # both groups must be in flight at once
        if kind == "reviewer-qa":
            return REVIEW + "".join(f"| {sc} | AC-{sc[3:]} | satisfied | {sc}-T1-S1 | |\n" for sc in group)
        for sc in group:
            early.WRITE(root, f"tests/qa/sc-{sc[3:]}.qa.ts", f"journey {sc}\n")
        return RESULT + "".join(f"| {sc} | tests/qa/sc-{sc[3:]}.qa.ts | pass | evidence |\n" for sc in group) + "DONE"

    def runner(root, **_):
        body, _ = report(root)
        spec = body["suites"][0]["specs"][0]
        specs = []
        for sc in scs:
            n = sc[3:]
            test = json.loads(json.dumps(spec["tests"][0]).replace("AC-1", f"AC-{n}"))
            specs.append({**spec, "file": f"sc-{n}.qa.ts", "title": f"{sc} · journey", "tests": [test]})
        return {**body, "suites": [{"specs": specs}]}, 0

    ctx = replace(late.make_context(workspace, override=worker), qa_enabled=True, qa_parallel=2,
                  requirement_trace=requirement, design_trace=design, design_markdown=markdown,
                  qa_source_checker=lambda _, files: {file: [] for file in files}, qa_runner=runner)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    assert seen == {"qa": {"qa-g1", "qa-g2"}, "reviewer-qa": {"reviewer-qa-g1", "reviewer-qa-g2"}}
    h = workspace[2]
    for index, group in enumerate(groups, 1):
        sha = flow.git._git(h, "log", "--format=%H", "--grep", f"qa-0-group-{index} journeys").stdout.decode().split()
        assert len(sha) == 1
        changed = flow.git._git(h, "show", "--name-only", "--format=", sha[0]).stdout.decode().split()
        assert sorted(changed) == sorted(f"tests/qa/sc-{sc[3:]}.qa.ts" for sc in group)


def _two_groups(workspace, worker, *, scs=4, **extra):
    """`scs` SCs (four: two QA groups) that run in parallel, with a passing evidence report for every SC."""

    count, scs = scs, [f"SC-{n}" for n in range(1, scs + 1)]
    requirement = {
        "uc_clauses": [{"id": f"UC-{n}", "scenario": sc, "kind": "main_step", "quote": f"Step {n}"}
                       for n, sc in enumerate(scs, 1)],
        "acceptance_criteria": [{"id": f"AC-{n}", "covers": [f"UC-{n}"], "text": f"Outcome {n}", "web": "page",
                                 "api": "200"} for n in range(1, count + 1)],
    }
    design = {"units": [{"id": f"U-{n}", "kind": "endpoint", "files": [f"src/u{n}.ts"]} for n in range(1, count + 1)],
              "scenario_paths": [{"scenario": sc, "units": [f"U-{n}"], "acs": [f"AC-{n}"]} for n, sc in enumerate(scs, 1)],
              "endpoint_branches": [{"endpoint": f"GET /x{n}", "scenarios": [sc]} for n, sc in enumerate(scs, 1)]}
    markdown = "\n\n".join(f"### U-{n} Endpoint\n- Kind: endpoint" for n in range(1, count + 1))
    markdown += "\n\n## Scenario paths\n" + "\n".join(f"| {sc} | U-{n} | AC-{n} |" for n, sc in enumerate(scs, 1))

    def runner(root, **_):
        body, _ = report(root)
        spec = body["suites"][0]["specs"][0]
        specs = [{**spec, "file": f"sc-{sc[3:]}.qa.ts", "title": f"{sc} · journey",
                  "tests": [json.loads(json.dumps(spec["tests"][0]).replace("AC-1", f"AC-{sc[3:]}"))]} for sc in scs]
        return {**body, "suites": [{"specs": specs}]}, 0

    ctx = replace(late.make_context(workspace, override=worker), qa_enabled=True,
                  requirement_trace=requirement, design_trace=design, design_markdown=markdown,
                  qa_source_checker=lambda _, files: {file: [] for file in files}, qa_runner=runner,
                  **{"qa_parallel": 2, **extra})
    return ctx, qa.build_scenarios(requirement, design, markdown)[1]


def _journeys(root, packet_name, ok_result):
    facts = json.loads((root / packets.QA_LOCAL / packet_name).read_bytes())
    group = sorted(facts["scenarios"], key=lambda sc: int(sc.split("-")[1]))
    for sc in group:
        early.WRITE(root, f"tests/qa/sc-{sc[3:]}.qa.ts", f"journey {sc}\n")
    return ok_result + "".join(f"| {sc} | tests/qa/sc-{sc[3:]}.qa.ts | pass | evidence |\n" for sc in group) + "DONE"


def test_reseed_control_runs_the_profile_seed_on_the_sessions_database_behind_a_token(tmp_path):
    """Owner 2026-11-30 (SC-15): `reseed()` asks the Harness to run the seed; the agent never gets write access."""

    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    from sdlc_harness.workflows.execution.qa import control as control

    ran = []

    def runner(argv, *, cwd, timeout, env):
        ran.append((argv, env["DATABASE_URL"]))
        return SimpleNamespace(returncode=0, stdout="seeded", stderr="")

    admin = "postgresql://admin:secret@127.0.0.1:5444/run_qa_g1"
    with control.control_server(tmp_path, admin, env={"X": "1"}, argv=["npm", "run", "db:seed"], runner=runner) as keys:
        url = keys["SDLC_QA_CONTROL_URL"] + "/reseed"
        with pytest.raises(HTTPError) as refused:
            urlopen(Request(url, method="POST", headers={"X-SDLC-Token": "wrong"}), timeout=5)
        assert refused.value.code == 403 and not ran
        with urlopen(Request(url, method="POST", headers={"X-SDLC-Token": keys["SDLC_QA_CONTROL_TOKEN"]}),
                     timeout=5) as response:
            assert json.loads(response.read())["ok"] is True
    assert ran == [(["npm", "run", "db:seed"], admin)]
    with control.control_server(tmp_path, admin, env={}, argv=None) as keys:
        assert keys == {}  # a profile without a seed command offers no reseed()
    fixture = (ASSETS / "hoc_qa_fixture.ts.txt").read_text(encoding="utf-8")
    checker = (ASSETS / "hoc_qa_source.cjs").read_text(encoding="utf-8")
    assert "export async function reseed()" in fixture and '"reseed"' in checker
    assert "await reseed()" in packets.qa_packet(["SC-1"], "facts.json", "npx playwright test")


def test_a_design_deviation_that_meets_the_ac_is_listed_not_routed():
    """Owner 2026-11-30 (U-24/F-1): the product differs from the Design but still meets the AC; QA says so with both
    IDs, no product fix is required, and the evidence page lists it."""

    row = RESULT + f"| SC-1 | {SPEC} | design_deviation | U-24 requires author while Design omits it; AC-5 holds |\nDONE"
    parsed = packets.parse_qa_answer(row, ["SC-1"], {"U-1"})
    assert parsed["results"]["SC-1"]["status"] == "design_deviation" and parsed["product_fixes"] == []
    with pytest.raises(packets.QaProtocolError, match="Design ID"):
        packets.parse_qa_answer(RESULT + f"| SC-1 | {SPEC} | design_deviation | differs from the design |\nDONE",
                                ["SC-1"], {"U-1"})
    planned, _ = qa.build_scenarios(REQ, DESIGN, MARKDOWN)
    evidence = {"head": "h", "scenarios": {"SC-1": {**planned["SC-1"], "tests": [], "choice": parsed["results"]["SC-1"]}}}
    assert "Lệch Design, Requirement vẫn đạt" in qa.evidence_markdown(evidence, [], [])


def test_parallel_qa_groups_each_get_their_own_app_copy_env(workspace):
    """Owner 2026-11-29: what an agent writes is kept apart per group; each QA role runs against its own copy."""

    from contextlib import contextmanager

    opened = []

    @contextmanager
    def copies(root, roles):
        opened.append(sorted(roles))
        yield {role: {"SDLC_QA_API_URL": f"http://127.0.0.1:{41000 + n}", "SDLC_QA_COPY": role}
               for n, role in enumerate(roles)}

    def worker(role, root, packet, read_only):
        kind = base_role(role)
        if kind == "reviewer-qa":
            facts = json.loads((root / packets.QA_LOCAL / f"review-scenarios-{role.rsplit('-', 1)[1]}.json").read_bytes())
            return REVIEW + "".join(f"| {sc} | AC-{sc[3:]} | satisfied | {sc}-T1-S1 | |\n" for sc in facts)
        return _journeys(root, f"sc-packets-{role}.json", RESULT) if kind == "qa" else None

    ctx, _ = _two_groups(workspace, worker, qa_group_session=copies)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    assert opened == [["qa-c1", "qa-c2"]]  # one batch, one copy per slot
    qa_envs = {role: env for role, env in ctx.worker.envs if base_role(role) == "qa"}
    assert sorted(env["SDLC_QA_COPY"] for env in qa_envs.values()) == ["qa-c1", "qa-c2"]


def _sized_copies(memory, built, cost=400, gates=None):
    """A copies session where each copy started takes `cost` MB of the fake free RAM; `gates` collects the browser
    queue the batch hands it."""

    from sdlc_harness.workflows.execution.qa.copies import Copies

    @contextmanager
    def copies(root, names, browser_gate=None):
        if gates is not None:
            gates.append(browser_gate)

        def build(name):
            memory["free"] -= cost
            built.append(name)
            return {"SDLC_QA_COPY": name}

        envs = Copies(build)
        for name in names:
            envs.add(name)
        yield envs

    return copies


def _calibrator(calls, browser_mb=700, exit_code=0):
    def calibrate(root, env, probe=None):
        calls.append(env["SDLC_QA_COPY"])
        return {"browser_mb": browser_mb, "exit_code": exit_code, "free_before_mb": probe(), "samples": 3}

    return calibrate


def _review_or_journeys(role, root):
    kind = base_role(role)
    if kind == "reviewer-qa":
        facts = json.loads((root / packets.QA_LOCAL / f"review-scenarios-{role.rsplit('-', 1)[1]}.json").read_bytes())
        return REVIEW + "".join(f"| {sc} | AC-{sc[3:]} | satisfied | {sc}-T1-S1 | |\n" for sc in facts)
    return _journeys(root, f"sc-packets-{role}.json", RESULT) if kind == "qa" else None


def test_a_product_fix_repairs_only_the_group_that_asked_for_it(workspace):
    """Owner 2026-11-30 (r4 epoch 4): only qa-g5 answered product_defect with a Product fixes row, yet the repair round
    would have sent all five groups a turn while the other journeys passed; the fix is routed after the round and the
    next evidence run covers every SC."""

    calls = []

    def worker(role, root, packet, read_only):
        if base_role(role) != "qa":
            return _review_or_journeys(role, root)
        calls.append(role)
        text = _journeys(root, f"sc-packets-{role}.json", RESULT)
        if role == "qa-g2" and calls.count(role) == 1:
            sc = min(json.loads((root / packets.QA_LOCAL / f"sc-packets-{role}.json").read_bytes())["scenarios"],
                     key=lambda name: int(name.split("-")[1]))
            row = f"| {sc} | tests/qa/sc-{sc[3:]}.qa.ts | "
            text = text.replace(row + "pass |", row + "product_defect |").replace(
                "DONE", late.PRODUCT + "| U-1 | GET drafts | 400 instead of 200 |\nDONE")
        return text

    ctx, groups = _two_groups(workspace, worker)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    assert sorted(calls) == ["qa-g1", "qa-g2", "qa-g2"]
    repairs = [row for row in early.events(ctx) if row["type"] == "QaRepairStarted"]
    assert [(row["group"], row["feedback"]) for row in repairs] == [(groups[1], {"groups": [2]})]


@pytest.mark.parametrize("free, slots", [(3400, 2), (2600, 1)])
def test_measured_ram_sets_the_slots_and_a_waiting_group_takes_over_a_finished_groups_copy(workspace, free, slots):
    """Owner 2026-11-30: the slots come from what the machine measures: the copy cost (free RAM before and after
    qa-c1 starts), one browser run (a calibration visit of qa-c1) and the agent (`_AGENT_MB`):
    (free - reserve - browser) // (copy + agent). Copies start only for the slots; a group that waits takes over the
    copy of the group that finished. Here copy 400 + agent 150 = 550, browser 700, reserve 1500; free RAM after the
    copies stays under what one more group needs (2750), so nothing grows."""

    import threading
    import time

    memory, built, calls, running, peak = {"free": free}, [], [], set(), [0]
    lock, third = threading.Lock(), threading.Event()

    def worker(role, root, packet, read_only):
        if base_role(role) == "qa":
            with lock:
                running.add(role)
                peak[0] = max(peak[0], len(running))
            if role == "qa-g3":
                third.set()
            if role == "qa-g1" and slots > 1:
                assert third.wait(10)  # g1 holds its copy until g3 runs, so g3 must take over g2's
            time.sleep(0.05)
            with lock:
                running.discard(role)
        return _review_or_journeys(role, root)

    ctx, groups = _two_groups(workspace, worker, scs=7, qa_parallel=3, qa_group_session=_sized_copies(memory, built),
                              qa_calibrate=_calibrator(calls), ram_reserve_percent=15, ram_floor_percent=4,
                              memory_total=lambda: 10000, memory_probe=lambda: memory["free"], memory_interval=0.05)
    assert len(groups) == 3
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    rows = early.events(ctx)
    decided = [(row["groups"], row["free_mb"], row["reserve_mb"], row["copy_mb"], row["agent_mb"], row["browser_mb"],
                row["calibration"], row["slots"]) for row in rows if row["type"] == "QaSlots"]
    assert decided == [(3, free, 1500, 400, qa_stage._AGENT_MB, 700, "measured", slots)]
    assert calls == ["qa-c1"] and [row["browser_mb"] for row in rows if row["type"] == "QaCalibration"] == [700]
    assert peak[0] == slots and built == [f"qa-c{n}" for n in range(1, slots + 1)]
    envs = {role: env for role, env in ctx.worker.envs if base_role(role) == "qa"}
    if slots == 1:  # one slot still gets a copy (copies are made only while the main DB has no connection)
        assert {env["SDLC_QA_COPY"] for env in envs.values()} == {"qa-c1"}
    else:
        assert envs["qa-g1"]["SDLC_QA_COPY"] != envs["qa-g2"]["SDLC_QA_COPY"] == envs["qa-g3"]["SDLC_QA_COPY"]
    assert [row["status"] for row in rows if row["type"] == "QaTurnChecked"] == ["accepted"] * 3


def test_a_failed_calibration_starts_one_group_and_adds_no_copy(workspace):
    memory, built, calls = {"free": 9000}, [], []
    ctx, _ = _two_groups(workspace, lambda role, root, packet, read_only: _review_or_journeys(role, root),
                         qa_group_session=_sized_copies(memory, built),
                         qa_calibrate=_calibrator(calls, browser_mb=None, exit_code=1), ram_reserve_percent=15,
                         ram_floor_percent=4, memory_total=lambda: 10000, memory_probe=lambda: memory["free"],
                         memory_interval=0.05)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    rows = early.events(ctx)
    assert [(row["calibration"], row["slots"]) for row in rows if row["type"] == "QaSlots"] == [("failed", 1)]
    assert built == ["qa-c1"]


def test_copies_grow_one_at_a_time_while_groups_wait_and_ram_frees_up(workspace):
    """Owner 2026-11-30: a batch starts with what free RAM holds (here 1 slot); while groups wait, each time free RAM
    has held one more group (copy + agent + one browser run, measured) above the reserve for 6 samples (30 s), one
    more copy starts, up to the cap."""

    import threading

    memory, built, calls, together = {"free": 2600}, [], [], threading.Barrier(3, timeout=20)

    def worker(role, root, packet, read_only):
        if base_role(role) == "qa":
            memory["free"] = 9000  # RAM frees up once the first group runs
            together.wait()  # the three groups can only meet if two copies were added
        return _review_or_journeys(role, root)

    ctx, groups = _two_groups(workspace, worker, scs=7, qa_parallel=3, qa_group_session=_sized_copies(memory, built),
                              qa_calibrate=_calibrator(calls), ram_reserve_percent=15, ram_floor_percent=4,
                              memory_total=lambda: 10000, memory_probe=lambda: memory["free"], memory_interval=0.05)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    rows = early.events(ctx)
    assert [(row["reason"], row.get("copy"), row["slots"]) for row in rows if row["type"] == "QaSlots"] == [
        ("start", None, 1), ("grow", "qa-c2", 2), ("grow", "qa-c3", 3)]
    assert built == ["qa-c1", "qa-c2", "qa-c3"] and calls == ["qa-c1"]
    envs = {role: env for role, env in ctx.worker.envs if base_role(role) == "qa"}
    assert sorted(env["SDLC_QA_COPY"] for env in envs.values()) == ["qa-c1", "qa-c2", "qa-c3"]


def _paused_once(memory, recovered):
    """A QA worker whose qa-g1 turn drives free RAM under the floor, waits for the guard to pause it, then sets
    free RAM to `recovered` (None: it never comes back)."""

    import time

    calls = {}

    def worker(role, root, packet, read_only):
        kind = base_role(role)
        if kind == "reviewer-qa":
            facts = json.loads((root / packets.QA_LOCAL / f"review-scenarios-{role.rsplit('-', 1)[1]}.json").read_bytes())
            return REVIEW + "".join(f"| {sc} | AC-{sc[3:]} | satisfied | {sc}-T1-S1 | |\n" for sc in facts)
        if kind != "qa":
            return None
        calls[role] = calls.get(role, 0) + 1
        if role == "qa-g1" and calls[role] == 1:
            cancel, _ = worker.ctx.worker.machine[role]
            memory["free"] = 100  # below the 400 MB floor
            deadline = time.monotonic() + 10
            while not cancel.is_set() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert cancel.is_set(), "the guard did not pause the only running group"
            if recovered is not None:
                memory["free"] = recovered
            raise HarnessError("hoc_turn_paused", "paused")
        return _journeys(root, f"sc-packets-{role}.json", RESULT)

    return worker


def test_the_only_running_group_is_paused_too_and_resumes_once_ram_is_steady(workspace):
    """Owner 2026-11-30: a sequential batch is watched too; the only running group is paused under the floor and
    resumes in its session once free RAM held the resume level (here the reserve) for 3 samples."""

    memory = {"free": 9000}
    worker = _paused_once(memory, 9000)
    ctx, _ = _two_groups(workspace, worker, qa_parallel=1, ram_reserve_percent=15, ram_floor_percent=4,
                         memory_total=lambda: 10000, memory_probe=lambda: memory["free"], memory_interval=0.05)
    worker.ctx = ctx
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    rows = early.events(ctx)
    paused = [row for row in rows if row["type"] == "QaPaused"]
    assert [(row["role"], row["resume_mb"]) for row in paused] == [("qa-g1", 1500)] and paused[0]["waited_seconds"] > 0
    notes = [note for role, note in ctx.worker.continuations if role == "qa-g1" and note]
    assert notes and notes[-1].startswith("The Harness paused your previous turn")
    assert [row["status"] for row in rows if row["type"] == "QaTurnChecked"] == ["accepted", "accepted"]


def test_a_paused_turn_stops_the_run_when_free_ram_never_comes_back(workspace, monkeypatch):
    """Owner 2026-11-30: a paused turn waits at most `_MEMORY_WAIT_SAMPLES` samples (30 min), then the run stops for
    the owner (resume-execution once RAM is free) instead of running on a machine without memory."""

    monkeypatch.setattr(turns, "_MEMORY_WAIT_SAMPLES", 10)
    monkeypatch.setattr(qa_stage, "_MEMORY_WAIT_SAMPLES", 10)
    memory = {"free": 9000}
    worker = _paused_once(memory, None)
    ctx, _ = _two_groups(workspace, worker, qa_parallel=1, ram_reserve_percent=15, ram_floor_percent=4,
                         memory_total=lambda: 10000, memory_probe=lambda: memory["free"], memory_interval=0.05)
    worker.ctx = ctx
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done")
    result = flow.run_hoc_execution(ctx)
    assert result.status == "stopped" and "qa-g1 was paused for memory" in result.reason
    assert [row["waited_seconds"] for row in early.events(ctx) if row["type"] == "QaPaused"] == [None]


def test_memory_guard_grants_one_claim_per_window_of_steady_samples():
    from sdlc_harness.workflows.execution.qa import resources as hoc_resources

    values = iter([5000] * 6 + [100, 5000, 5000])
    guard = hoc_resources.MemoryGuard(reserve_mb=1000, floor_mb=200, probe=lambda: next(values))
    for _ in range(3):
        guard.sample()
    assert guard.claim(4000, 3) and not guard.claim(4000, 3)  # one claim per window
    for _ in range(3):
        guard.sample()
    assert not guard.claim(6000, 3) and guard.claim(4000, 3)
    for _ in range(3):
        guard.sample()
    assert not guard.claim(4000, 3)  # the window holds a sample under the level


def test_app_copy_ports_skip_used_ones_and_stay_per_run():
    from sdlc_harness.workflows.execution.qa import copies as copies

    taken = set()
    first = copies.pick_ports("run_a", 4, free=lambda port: port not in taken)
    taken.add(first[1])
    again = copies.pick_ports("run_a", 4, free=lambda port: port not in taken)
    assert len(set(first)) == 4 and first[1] not in again and again[0] == first[0]
    assert copies.pick_ports("run_b", 1)[0] != first[0] or copies.pick_ports("run_c", 1)[0] != first[0]


def test_calibration_measures_the_free_ram_drop_of_one_browser_visit_and_cleans_up(tmp_path, monkeypatch):
    """Owner 2026-11-30: the browser part of a QA group's RAM is measured by one short Playwright visit of a copy."""

    import time

    memory, seen = {"free": 5000}, {}

    def command(argv, *, cwd, timeout, env):
        local = tmp_path / packets.QA_LOCAL
        seen["files"] = sorted(path.name for path in local.iterdir())
        seen["argv"], seen["web"] = argv, env["SDLC_QA_WEB_URL"]
        for free in (4400, 4100, 4600):  # the browser starts, peaks, then settles
            memory["free"] = free
            time.sleep(0.1)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runtime, "_run_bounded", command)
    monkeypatch.setattr(runtime, "_npx", lambda _failure: "npx")
    (tmp_path / packets.QA_LOCAL).mkdir(parents=True)
    result = runtime.calibrate_browser(tmp_path, {"SDLC_QA_WEB_URL": "http://127.0.0.1:42001"},
                                       probe=lambda: memory["free"], interval=0.02)
    assert result["browser_mb"] == 900 and result["exit_code"] == 0 and result["free_before_mb"] == 5000
    assert seen["files"] == ["calibrate.harness.ts", "playwright.calibrate.config.ts"]
    assert "docs/sdlc-local/qa/playwright.calibrate.config.ts" in seen["argv"] and seen["web"] == "http://127.0.0.1:42001"
    assert not list((tmp_path / packets.QA_LOCAL).iterdir())  # nothing of the calibration stays in H


def test_qa_group_session_gives_each_copy_its_own_read_only_role(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from sdlc_harness.workflows.execution.qa import copies as copies_module

    calls = []

    @contextmanager
    def app_copies(root, roles, **_):
        def build(role):
            n = len(copies)
            return {"env": {"POSTGRES_PASSWORD": "secret", "PLAYWRIGHT_BROWSERS_PATH": "b"},
                    "admin_url": f"postgresql://admin:secret@127.0.0.1:5444/run_{role.replace('-', '_')}",
                    "api_url": f"http://127.0.0.1:{41000 + n}", "web_url": f"http://127.0.0.1:{42000 + n}"}

        copies = copies_module.Copies(build)
        for role in roles:
            copies.add(role)
        yield copies

    def command(argv, **kwargs):
        assert argv[-1] == "read"  # QA copies never get the seed tool's write grants
        calls.append((argv[3], kwargs["env"]["DATABASE_URL"].rsplit("/", 1)[1]))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(copies_module, "app_copies", app_copies)
    monkeypatch.setattr(runtime, "_node", lambda: "fake-node")
    monkeypatch.setattr(runtime, "_run_bounded", command)
    from sdlc_harness.workflows.execution.qa.resources import BrowserQueue

    with runtime.qa_group_session(tmp_path, ["qa-g1", "qa-g2"], store=None, run_id="run",
                                  verification_policy=None, browser_gate=BrowserQueue(probe=lambda: 9000)) as envs:
        assert (tmp_path / packets.QA_CONFIG).is_file() and (tmp_path / packets.QA_SELF_CHECK).is_file()
        assert (tmp_path / runtime.QA_BROWSER_SLOT).is_file()  # the QA config's globalSetup takes a browser slot
        assert all(env["SDLC_QA_BROWSER_QUEUE"] == "1" and env["SDLC_QA_CONTROL_URL"] for env in envs.values())
        assert envs["qa-g1"]["SDLC_QA_WEB_URL"] == "http://127.0.0.1:42000"
        assert envs["qa-g2"]["SDLC_QA_API_URL"] == "http://127.0.0.1:41001"
        assert all(env["DATABASE_URL"].startswith("postgresql://sdlc_qa_") and env["POSTGRES_PASSWORD"] == ""
                   for env in envs.values())
        assert envs["qa-g1"]["DATABASE_URL"].endswith("/run_qa_g1") and envs["qa-g2"]["DATABASE_URL"].endswith("/run_qa_g2")
        added = envs.add("qa-g3")  # a copy added later gets its read-only role and control server too
        assert added["DATABASE_URL"].endswith("/run_qa_g3") and added["SDLC_QA_API_URL"] == "http://127.0.0.1:41002"
    assert calls == [("create", "run_qa_g1"), ("create", "run_qa_g2"), ("create", "run_qa_g3"),
                     ("drop", "run_qa_g3"), ("drop", "run_qa_g2"), ("drop", "run_qa_g1")]
    assert not (tmp_path / packets.QA_CONFIG).exists()


def test_turn_alerts_flag_r4_epoch_3s_slow_groups_and_time_limits():
    """Owner 2026-11-29: a QA group running far longer than its peers (or a turn hitting the time limit) is logged as a
    TurnAlert, never blocking. Replays r4 epoch 3 (5 slots): g1 = 30 (limit) + 18 min, g5 = 30 (limit) + 11.5 + 12.9."""

    from datetime import datetime, timedelta

    events, alerts = [], []

    def append(actor, kind, **fields):
        row = {"type": kind, **fields}
        events.append(row)
        alerts.append(row) if kind == "TurnAlert" else None
        return row

    fake = SimpleNamespace(events=events, record={"qa_epoch": 3}, _append=append)
    begin = datetime(2026, 11, 29, 15, 39)
    for role, took, error in [("qa-g2", 18.7, None), ("qa-g4", 24.6, None), ("qa-g3", 28.9, None),
                              ("qa-g1", 30.0, "Codex qa-g1 turn could not complete (TimeoutExpired)."),
                              ("qa-g5", 30.0, "Codex qa-g5 turn could not complete (TimeoutExpired)."),
                              ("qa-g5", 11.5, "G15 ..."), ("qa-g1", 18.0, None), ("qa-g5", 12.9, None)]:
        start, end = begin.isoformat(), (begin + timedelta(minutes=took)).isoformat()
        events.append({"type": "TurnMeasured", "role": role, "started_at": start, "ended_at": end, "error": error,
                       "qa_epoch": 3})
        flow._Execution._turn_alert(fake, None, role, start, end, error)
    assert [(row["role"], row["minutes"], "limit" in row["reason"]) for row in alerts] == [
        ("qa-g1", 30.0, True), ("qa-g5", 30.0, True), ("qa-g1", 48.0, False), ("qa-g5", 54.4, False),
    ]


def test_browser_slots_follow_the_binomial_tail():
    """Owner 2026-11-30 (step5c model): B(n) = least k >= 1 with P(X > k) <= 5 %, X ~ Binomial(n, d)."""

    from sdlc_harness.workflows.execution.qa import resources as hoc_resources

    assert [hoc_resources.browser_slots(n, 0.08) for n in range(1, 6)] == [1, 1, 1, 1, 2]
    assert hoc_resources.browser_slots(4, 0.2) == 2 and hoc_resources.browser_slots(3, 0.2) == 2
    assert hoc_resources.browser_slots(5, 0.5) == 4


def test_browser_queue_lets_runs_wait_in_line_for_ram_and_frees_a_dead_holders_slot():
    """A run starts when none runs or free RAM minus one browser run stays above the line; the others wait in order;
    a holder whose turn ended gives its slot back; closing ends every slot and every wait."""

    import threading
    import time

    from sdlc_harness.workflows.execution.qa import resources as hoc_resources

    memory = {"free": 2000}
    queue = hoc_resources.BrowserQueue(probe=lambda: memory["free"], interval=0.01)
    queue.configure(browser_mb=500, line_mb=1200)
    first = queue.acquire("qa-c1")  # none runs: always allowed
    memory["free"] = 1500  # the first browser runs; 1500 - 500 < 1200: the next waits
    order, threads = [], []

    def ask(holder):
        lease = queue.acquire(holder, beat=0.05)
        order.append((holder, lease))

    for holder in ("qa-c2", "qa-c3"):
        threads.append(threading.Thread(target=ask, args=(holder,)))
        threads[-1].start()
        time.sleep(0.05)
    time.sleep(0.2)
    assert first and order == []  # both wait
    queue.release_holder("qa-c1")  # qa-c1's turn ended without the run saying so
    threads[0].join(2)
    assert [holder for holder, _ in order] == ["qa-c2"]  # first come, first served
    memory["free"] = 3000  # RAM for one more browser run
    threads[1].join(2)
    assert [holder for holder, lease in order if lease] == ["qa-c2", "qa-c3"]
    late = threading.Thread(target=ask, args=("qa-c4",))
    memory["free"] = 1000
    late.start()
    time.sleep(0.1)
    queue.close()
    late.join(2)
    assert order[-1] == ("qa-c4", None) and not queue._held
    assert [run["holder"] for run in queue.runs][:1] == ["qa-c1"] and len(queue.runs) == 3


def test_control_server_serves_browser_slots_behind_its_token(tmp_path):
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    from sdlc_harness.workflows.execution.qa import control as control
    from sdlc_harness.workflows.execution.qa import resources as hoc_resources

    queue = hoc_resources.BrowserQueue(probe=lambda: 9000, interval=0.01)
    with control.control_server(tmp_path, "postgresql://a@127.0.0.1:5444/db", env={}, argv=None,
                                browser_gate=queue, holder="qa-c2") as keys:
        assert keys["SDLC_QA_BROWSER_QUEUE"] == "1"
        url, token = keys["SDLC_QA_CONTROL_URL"], keys["SDLC_QA_CONTROL_TOKEN"]
        with pytest.raises(HTTPError) as refused:
            urlopen(Request(url + "/browser/acquire", data=b"{}", method="POST"), timeout=5)
        assert refused.value.code == 403
        with urlopen(Request(url + "/browser/acquire", data=b"{}", method="POST", headers={"X-SDLC-Token": token}),
                     timeout=5) as answer:
            lease = json.loads(answer.read())["lease"]
        assert lease.startswith("qa-c2#") and lease in queue._held
        body = json.dumps({"lease": lease}).encode()
        with urlopen(Request(url + "/browser/release", data=body, method="POST",
                             headers={"X-SDLC-Token": token, "Content-Type": "application/json"}), timeout=5):
            pass
        assert not queue._held and queue.runs[0]["holder"] == "qa-c2"


@pytest.mark.parametrize("mode, slots", [("safe", 2), ("risky", 3)])
def test_the_ram_mode_sets_the_line_the_slots_and_the_browser_queue_follow(workspace, mode, slots):
    """Owner 2026-11-30: `safe` keeps free RAM above the reserve (1500), `risky` above the floor plus one browser run
    (400 + 700 = 1100). Free 3500, copy 400 + agent 150 = 550, browser 700, d = 8 %: safe 2 groups (1800 <= 2000),
    risky 3 (2350 <= 2400). A browser slot a turn leaves behind ends with its turn and is reported."""

    memory, built, calls, gates = {"free": 3500}, [], [], []

    def worker(role, root, packet, read_only):
        if base_role(role) == "qa":
            env = next(env for who, env in reversed(ctx.worker.envs) if who == role)
            assert gates[0].acquire(env["SDLC_QA_COPY"])  # like a Playwright run killed before it said it ended
        return _review_or_journeys(role, root)

    ctx, groups = _two_groups(workspace, worker, scs=7, qa_parallel=3,
                              qa_group_session=_sized_copies(memory, built, gates=gates), qa_calibrate=_calibrator(calls),
                              qa_ram_mode=mode, ram_reserve_percent=15, ram_floor_percent=4, memory_total=lambda: 10000,
                              memory_probe=lambda: memory["free"], memory_interval=0.05)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    rows = early.events(ctx)
    start = next(row for row in rows if row["type"] == "QaSlots")
    assert (start["mode"], start["line_mb"], start["share"], start["slots"], start["browser_slots"]) == (
        mode, 1500 if mode == "safe" else 1100, qa_stage._DEFAULT_SHARE, slots, 1)
    report = next(row for row in rows if row["type"] == "QaBrowserQueue")
    assert report["runs"] == 3 and report["turn_seconds"] >= 0 and not gates[0]._held


def test_memory_guard_pauses_the_youngest_parallel_qa_turn_and_resumes_it(workspace):
    """Owner 2026-11-29: free RAM is watched in real time during a parallel QA batch; below the floor the youngest
    turn is paused and continues in its session once free RAM is steady again."""

    import threading
    import time

    memory = {"free": 9000}
    live, first, done, calls = threading.Event(), {}, threading.Event(), {}

    def worker(role, root, packet, read_only):
        kind = base_role(role)
        if kind == "qa":
            calls[role] = calls.get(role, 0) + 1
            if calls[role] == 1:
                first[role] = True
                if len(first) == 2:
                    live.set()
                live.wait(10)
                cancel, _ = ctx.worker.machine[role]
                memory["free"] = 100  # below the 400 MB floor
                deadline = time.monotonic() + 10
                while not cancel.is_set() and not done.is_set() and time.monotonic() < deadline:
                    time.sleep(0.05)
                if cancel.is_set():
                    memory["free"] = 9000
                    done.set()
                    raise HarnessError("hoc_turn_paused", "paused")
                done.wait(10)
        return _review_or_journeys(role, root)

    ctx, groups = _two_groups(workspace, worker, ram_reserve_percent=15, ram_floor_percent=4,
                              memory_total=lambda: 10000, memory_probe=lambda: memory["free"], memory_interval=0.05)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    rows = early.events(ctx)
    waits = [row for row in rows if row["type"] == "QaPaused"]
    assert len(waits) == 1 and waits[0]["reserve_mb"] == 1500
    resumed = [note for role, note in ctx.worker.continuations if role == waits[0]["role"] and note]
    assert resumed and resumed[-1].startswith("The Harness paused")
    resources = [row for row in rows if row["type"] == "QaResources"]
    assert resources[0]["floor_mb"] == 400 and resources[0]["min_free_mb"] <= 100
    assert [row["status"] for row in rows if row["type"] == "QaTurnChecked"] == ["accepted", "accepted"]


def test_trace_frames_cut_each_web_step_from_the_screencast(tmp_path):
    import zipfile
    trace = tmp_path / "t.zip"
    runner = [
        {"type": "before", "callId": "a", "method": "test.step", "title": "[AC-1] web · open editor", "startTime": 10.0},
        {"type": "after", "callId": "a", "endTime": 20.0},
        {"type": "before", "callId": "b", "method": "test.step", "title": "[AC-1] api · create", "startTime": 20.5},
        {"type": "after", "callId": "b", "endTime": 25.0},
        {"type": "before", "callId": "c", "method": "test.step", "title": "[AC-2] web · show error", "startTime": 25.5},
        {"type": "after", "callId": "c", "endTime": 60.0},
    ]
    frames = [{"type": "screencast-frame", "file": f"screencast/f{i}.jpeg", "timestamp": float(i)} for i in range(0, 61)]
    with zipfile.ZipFile(trace, "w") as archive:
        archive.writestr("test.trace", "\n".join(json.dumps(row) for row in runner))
        archive.writestr("0-trace.trace", "\n".join(json.dumps(row) for row in frames))
        for row in frames:
            archive.writestr(row["file"], f"jpeg {row['timestamp']}")
    steps = [("S1", "[AC-1] web · open editor", "web"), ("S2", "[AC-1] api · create", "api"),
             ("S3", "[AC-2] web · show error", "web")]
    out = tmp_path / "frames"
    out.mkdir()
    cut = qa.trace_frames(trace, steps, directory=out, relative=lambda p: p.name)
    assert set(cut) == {"S1", "S3"}
    assert cut["S1"][0] == "S1-frame-1.jpeg" and len(cut["S1"]) == qa.MAX_FRAMES
    assert (out / "S1-frame-1.jpeg").read_text() == "jpeg 10.0" and (out / cut["S1"][-1]).read_text() == "jpeg 20.0"
    assert (out / cut["S3"][-1]).read_text() == "jpeg 60.0"
    # A title mismatch or a broken archive yields no frames and never raises.
    assert qa.trace_frames(trace, [("S1", "[AC-9] web · other", "web")], directory=out, relative=str) == {}
    (tmp_path / "bad.zip").write_bytes(b"not a zip")
    assert qa.trace_frames(tmp_path / "bad.zip", steps, directory=out, relative=str) == {}


def test_qa_evidence_rejects_output_outside_h(tmp_path):
    with pytest.raises(ValueError, match="QA6 Playwright output must stay inside H"):
        qa.build_evidence({}, exit_code=0, head="head", packets={}, choices={}, root=tmp_path / "h",
                          output=tmp_path / "elsewhere", directory=tmp_path / "attachments", relative=str)


def test_observability_exemption_only_covers_named_layers(tmp_path):
    planned, _ = qa.build_scenarios(REQ, DESIGN, MARKDOWN)
    declared = RESULT + f"| SC-1 | {SPEC} | not_observable | api: no API observation |\nDONE"
    choices = packets.parse_qa_answer(declared, ["SC-1"], {"U-1"})["results"]
    result = {"config": {"rootDir": str(tmp_path / "tests/qa")}, "errors": [], "suites": []}
    proof = qa.build_evidence(result, exit_code=0, head="head", packets=planned, choices=choices,
                              root=tmp_path, output=tmp_path / runtime.OUTPUT, directory=tmp_path / "attachments",
                              relative=str)
    assert [issue["code"] for issue in proof["issues"]] == ["QA4", "QA5"]
    assert "web" in proof["issues"][0]["detail"]


def _installed_typescript_node_modules() -> Path | None:
    harness_root = Path(__file__).resolve().parents[1]
    candidates = [os.environ.get("SDLC_TEST_TYPESCRIPT_NODE_MODULES", "")] + [
        str(harness_root.parent / name / "node_modules") for name in ("SDLC_Target_Conduit", "SDLC_Target_TypeScript")
    ]
    for candidate in candidates:
        if candidate and (Path(candidate) / "typescript" / "package.json").is_file():
            return Path(candidate)
    return None


def test_source_checker_names_the_identifier_and_lines(tmp_path):
    """r4 SQ 2026-11-29: qa-g1 spent its whole fix chain on a local `const global`, told only "only the staged QA
    harness may load modules"."""

    import shutil

    node_modules = _installed_typescript_node_modules()
    if node_modules is None or shutil.which("node") is None:
        pytest.skip("needs node and an installed typescript package (SDLC_TEST_TYPESCRIPT_NODE_MODULES)")
    (tmp_path / "node_modules").mkdir()
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(node_modules / "typescript"), str(tmp_path / "node_modules" / "typescript"))
    else:
        (tmp_path / "node_modules" / "typescript").symlink_to(node_modules / "typescript")
    (tmp_path / "tests/qa").mkdir(parents=True)
    (tmp_path / "tests/qa/sc-3.qa.ts").write_text(
        'import { test, expect, qaStep } from "../../docs/sdlc-local/qa/harness";\n'
        'test("SC-3 · lists", async ({ api }) => {\n'
        '  await qaStep(["AC-1"], "api", "list", async () => {\n'
        '    const global = await api.get("/api/articles");\n'
        '    expect(global.status()).toBe(200);\n'
        '  });\n'
        '  expect(1).toBe(1);\n'
        '});\n', encoding="utf-8")
    issues = runtime.check_sources(tmp_path, ["tests/qa/sc-3.qa.ts"])["tests/qa/sc-3.qa.ts"]
    details = sorted(issue["detail"] for issue in issues)
    assert details == [
        "`global` is a Node.js global name and is forbidden anywhere in a journey, even as a local variable, property"
        " or key name; rename it (lines 4, 5)",
        "every expect call must be inside qaStep (line 7)",
    ]


def test_self_check_accepts_a_failing_journey_of_a_product_defect_sc(tmp_path, monkeypatch):
    """r4 SQ epoch 3: qa-g1 answered SC-1 product_defect (U-24 returned 400) and the tool still asked for a green run;
    the turn gate never runs journeys, so a product_defect SC's failing run is a note, not an issue."""

    from sdlc_harness.workflows.execution.qa import self_check as selfcheck

    planned, _ = qa.build_scenarios(REQ, DESIGN, MARKDOWN)
    local = tmp_path / packets.QA_LOCAL
    local.mkdir(parents=True)
    (local / "sc-packets-qa-g1.json").write_text(json.dumps({"scenarios": planned, "unit_ids": ["U-1", "U-2"]}))
    (tmp_path / "tests/qa").mkdir(parents=True)
    (tmp_path / SPEC).write_text("journey\n")
    draft = local / "answer-qa-g1.md"
    draft.write_text(answer("product_defect", late.PRODUCT + "| U-2 | GET drafts | 400 instead of 200 |\n"))
    omit = []

    def run(argv, *, cwd, timeout, env):
        body, code = report(tmp_path, failed=True, omit=tuple(omit))
        Path(env["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_text(json.dumps(body))
        return SimpleNamespace(returncode=code, stdout="", stderr="")

    monkeypatch.setattr(selfcheck, "_changed", lambda root: [SPEC])
    monkeypatch.setattr(selfcheck, "check_sources", lambda root, files: {file: [] for file in files})
    monkeypatch.setattr(selfcheck, "_run_bounded", run)
    monkeypatch.setattr(selfcheck, "_npx", lambda failure: "npx")
    notes = []
    assert selfcheck.check(tmp_path, "qa-g1", answer=draft, notes=notes) == []
    assert notes and "SC-1 is answered product_defect" in notes[0]
    # r4 epoch 4 (owner 2026-11-30): a step without its evidence stays an issue, even in a product_defect journey
    omit.append("response")
    assert selfcheck.check(tmp_path, "qa-g1", answer=draft) == ["QA6 SC-1: SC-1-T1-S2 lacks response"]
    omit.clear()
    draft.write_text(answer())  # the same failing run answered `pass` is still an issue
    assert any(line.startswith("QA3 SC-1") for line in selfcheck.check(tmp_path, "qa-g1", answer=draft))


@pytest.mark.parametrize("case", ["ok", "scope", "answer", "coverage", "static"])
def test_self_check_reports_exactly_the_gate_issues(tmp_path, monkeypatch, case):
    """The agent's self-check runs the gates' own code: QA1 scope, QA2/QA3 static, QA3-QA7 on a journey run, QA8."""

    from sdlc_harness.workflows.execution.qa import self_check as selfcheck

    planned, _ = qa.build_scenarios(REQ, DESIGN, MARKDOWN)
    local = tmp_path / packets.QA_LOCAL
    local.mkdir(parents=True)
    (local / "sc-packets-qa-g1.json").write_text(json.dumps({"scenarios": planned, "unit_ids": ["U-1", "U-2"]}))
    (tmp_path / "tests/qa").mkdir(parents=True)
    (tmp_path / SPEC).write_text("journey\n")
    draft = local / "answer-qa-g1.md"
    draft.write_text("no table\nDONE" if case == "answer" else answer())
    runs = []

    def run(argv, *, cwd, timeout, env):
        runs.append(argv)
        assert "--config" in argv and packets.QA_CONFIG in argv and any(a.startswith("--output=") for a in argv)
        body, code = report(tmp_path, omit=("api",) if case == "coverage" else ())
        Path(env["PLAYWRIGHT_JSON_OUTPUT_FILE"]).write_text(json.dumps(body))
        return SimpleNamespace(returncode=code, stdout="", stderr="")

    monkeypatch.setattr(selfcheck, "_changed", lambda root: [SPEC, "src/a.ts"] if case == "scope" else [SPEC])
    monkeypatch.setattr(selfcheck, "check_sources", lambda root, files: {
        file: [{"code": "QA2", "detail": "`global` is a Node.js global name (line 4)"}] if case == "static" else []
        for file in files})
    monkeypatch.setattr(selfcheck, "_run_bounded", run)
    monkeypatch.setattr(selfcheck, "_npx", lambda failure: "npx")
    issues = selfcheck.check(tmp_path, "qa-g1", answer=draft)
    expected = {"ok": [], "scope": ["QA1 src/a.ts"], "answer": ["QA8 answer"], "coverage": ["QA4 SC-1"],
                "static": ["QA2 tests/qa/sc-1.qa.ts"]}[case]
    assert [line.split(":")[0] for line in issues] == expected, issues
    assert bool(runs) == (case in {"ok", "coverage"})  # journeys run only once the static gates pass


def test_qa_prompt_names_the_gate_rules_and_the_self_check_tool():
    checker = (ASSETS / "hoc_qa_source.cjs").read_text(encoding="utf-8")
    deny = re.search(r"const deny = new Set\(\[(.*?)\]\)", checker).group(1)
    assert tuple(re.findall(r'"([^"]+)"', deny)) == packets.QA_DENIED_NAMES
    packet = packets.qa_packet(["SC-1"], "facts.json", "npx playwright test", role="qa-g2")
    assert f"python {packets.QA_SELF_CHECK} qa-g2 --answer {packets.answer_draft('qa-g2')}" in packet
    assert all(name in packet for name in packets.QA_DENIED_NAMES) and "test.step" in packet
    review = packets.review_packet(["SC-1"], "e.json", "f.json", [SPEC], [])
    assert packets.REQUIREMENT_FIRST in packet and packets.WEB_END_STATE in packet  # owner 2026-11-30
    # the reviewer gets its own words: the QA writers' statuses must not read as verdicts (r4 epoch 4)
    assert packets.REVIEW_REQUIREMENT_FIRST in review and "product_defect" not in review
    assert all(verdict in review for verdict in packets.QA_VERDICTS)
    # the self-check call in the form that passes G15 (r4 epoch 5: `python -c "import subprocess"` was stopped)
    assert "\n@'\n| SC | AC | Verdict | Steps | Problem |" in review
    assert f"\n'@ | python {packets.QA_SELF_CHECK} reviewer-qa --review -\n" in review
    shell = '"C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -Command '
    piped = (shell + f"\"@'\n| SC-1 | AC-1 | satisfied | SC-1-T1-S1 | |\n'@ | python {packets.QA_SELF_CHECK} "
             "reviewer-qa-g1 --review -\"")
    assert forbidden_command(piped) is None  # how Codex records a reviewer's command (sessions without qa)
    assert forbidden_command(shell + '"python -c \\"import subprocess; subprocess.run([\'python\'])\\""') is not None


@pytest.mark.parametrize("command,allowed", [
    (f"npx.cmd playwright test {SPEC} --config {packets.QA_CONFIG}", True),
    (f"npx.cmd playwright test {SPEC} --config {packets.QA_CONFIG} --list", False),
    (f"npx.cmd playwright test {SPEC} --config other.ts", False),
    (f"npx.cmd playwright test tests/e2e/other.spec.ts --config {packets.QA_CONFIG}", False),
    # each command of a chain on its own (owner 2026-11-29): the browser-test part exact, the rest meets the deny rules
    (f"npx.cmd playwright test {SPEC} --config {packets.QA_CONFIG} && echo later", True),
    ('"C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -Command "rtk proxy python -c \\"import re; '
     "print(1)\\\"; rtk proxy npx.cmd playwright test " + f'{SPEC} --config {packets.QA_CONFIG}"', True),
    (f"python -c \"print(1)\"; npx.cmd playwright test {SPEC} --config other.ts", False),
    (f"npx.cmd playwright test {SPEC} --config {packets.QA_CONFIG}; npx.cmd playwright test tests/e2e/a.spec.ts "
     f"--config {packets.QA_CONFIG}", False),
    (f"npx.cmd playwright test {SPEC} --config {packets.QA_CONFIG}; docker ps", False),
    # harmless flags (owner 2026-11-29: qa-g5's `--reporter=list` was blocked)
    (f"npx.cmd playwright test {SPEC} --config {packets.QA_CONFIG} --reporter=list", True),
    (f'npx.cmd playwright test {SPEC} --config={packets.QA_CONFIG} -g "drafts" -x --workers=1 --timeout 60000', True),
    (f"npx.cmd playwright test {SPEC} --config {packets.QA_CONFIG} --output=test-results/hoc-qa-qa-g1", True),
    (f"npx.cmd playwright test {SPEC} --config {packets.QA_CONFIG} --reporter=html", False),
    (f"npx.cmd playwright test {SPEC} --config {packets.QA_CONFIG} --ui", False),
    (f"npx.cmd playwright test {SPEC} --config {packets.QA_CONFIG} --debug", False),
    (f"npx.cmd playwright test {SPEC} --config {packets.QA_CONFIG} --workers=4", False),
    (f"npx.cmd playwright test {SPEC} --config {packets.QA_CONFIG} --output=elsewhere", False),
])
def test_qa_g15_command_is_exact(command, allowed):
    if os.name != "nt":
        command = command.replace("npx.cmd", "npx")
    assert (forbidden_command(command, e2e_config=packets.QA_CONFIG, qa=True) is None) == allowed


def test_qa_session_stages_readonly_fixture_and_drops_role(tmp_path, monkeypatch):
    calls = []

    @contextmanager
    def services(*_, **kwargs):
        assert kwargs["artifact_prefix"] == "hoc_qa"
        yield {"DATABASE_URL": "postgresql://admin:secret@127.0.0.1:5444/run", "POSTGRES_PASSWORD": "secret",
               "PLAYWRIGHT_BROWSERS_PATH": "fixture"}

    def command(argv, **kwargs):
        calls.append(argv[3])
        assert argv[-1] == "read"  # the QA session's role stays read-only
        assert "GRANT SELECT ON ALL TABLES" in argv[2] and "DROP OWNED BY" in argv[2]
        assert kwargs["env"]["DATABASE_URL"].startswith("postgresql://admin:secret")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(runtime, "integration_e2e_session", services)
    monkeypatch.setattr(runtime, "_node", lambda: "fake-node")
    monkeypatch.setattr(runtime, "_run_bounded", command)
    with runtime.qa_session(tmp_path, store=None, run_id="run", verification_policy=None) as env:
        contents = (tmp_path / packets.QA_LOCAL / "harness.ts").read_text(encoding="utf-8")
        assert 'pg.types.setTypeParser(1114, v => new Date(v.replace(" ", "T") + "Z"))' in contents
        assert '"BEGIN READ ONLY"' in contents and '"COMMIT"' in contents
        assert env["DATABASE_URL"] == env["SDLC_QA_DATABASE_URL"]
        assert env["DATABASE_URL"].startswith("postgresql://sdlc_qa_") and "secret" not in env.values()
        config = (tmp_path / packets.QA_CONFIG).read_text(encoding="utf-8")
        assert 'trace: "on"' in config and "webServer: undefined" in config
        tool = (tmp_path / packets.QA_SELF_CHECK).read_text(encoding="utf-8")  # the gates, as a tool in the session
        assert "from sdlc_harness.workflows.execution.qa.self_check import main" in tool
        assert repr(os.path.abspath(sys.executable)) in tool  # re-runs itself with the Harness's Python
    assert calls == ["create", "drop"]
    assert not list((tmp_path / packets.QA_LOCAL).iterdir())

    # A killed run left the Harness's own files: identical text is reused, edited text still stops the session.
    fixture = (ASSETS / "hoc_qa_fixture.ts.txt").read_text(encoding="utf-8")
    (tmp_path / packets.QA_LOCAL / "harness.ts").write_text(fixture, encoding="utf-8")
    with runtime.qa_session(tmp_path, store=None, run_id="run", verification_policy=None):
        pass
    assert not (tmp_path / packets.QA_LOCAL / "harness.ts").exists()
    (tmp_path / packets.QA_LOCAL / "harness.ts").write_text(fixture + "\n// planted\n", encoding="utf-8")
    with pytest.raises(HarnessError, match="Unexpected existing QA fixture or config"):
        with runtime.qa_session(tmp_path, store=None, run_id="run", verification_policy=None):
            pass


def base_role(role):
    """QA turns run as qa-g<n> / reviewer-qa-g<n> (one Codex session per group); the fakes script the base role."""
    return re.sub(r"-g[1-9][0-9]*$", "", role) if re.fullmatch(r"(reviewer-)?qa-g[1-9][0-9]*", role) else role


def synthetic_context(workspace, worker, runner=lambda root, **_: report(root), checker=None):
    context = late.make_context(workspace, override=lambda role, *rest: worker(base_role(role), *rest))
    return replace(context, qa_enabled=True, requirement_trace=REQ, design_trace=DESIGN, design_markdown=MARKDOWN,
                   qa_source_checker=checker or (lambda _, files: {file: [] for file in files}), qa_runner=runner)


@pytest.mark.parametrize("failure", ["QA1", "QA2", "QA3", "QA7", "QA8"])
def test_precommit_qa_gates_request_fix(workspace, failure):
    turns = []

    def worker(role, root, packet, read_only):
        if role == "reviewer-qa":
            return review()
        if role != "qa":
            return None
        turns.append(packet)
        if len(turns) == 1:
            if failure == "QA1":
                early.WRITE(root, "src/a.ts", "out of scope\n")
            if failure != "QA3":
                early.WRITE(root, SPEC, "bad import\n" if failure == "QA2" else "journey\n")
            if failure == "QA7":
                return answer().replace("SC-1", "SC-7")
            if failure == "QA8":
                return "DONE"
            return answer()
        if failure == "QA8" and packet.startswith("Format-only retry"):
            assert "could not read your answer" in packet
            return "Still no table.\nDONE"  # the free format-only retry also fails -> a QA8 gate issue
        assert failure in packet
        if failure == "QA1":
            assert early.GIT(root, "show", "HEAD:src/a.ts") == "a"
            early.WRITE(root, "src/a.ts", "a\n")
        early.WRITE(root, SPEC, "repaired journey\n")
        return answer()

    def checker(root, files):
        return {file: [{"code": "QA2", "detail": "unexpected import"}]
                if "bad import" in (root / file).read_text() else [] for file in files}

    ctx = synthetic_context(workspace, worker, checker=checker)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done")
    assert not (workspace[2] / SPEC).exists()
    late.advance(ctx, "execution_review_pending")
    rows = [row for row in early.events(ctx) if row["type"] == "QaTurnChecked"]
    assert len(rows) == 2 and rows[0]["issues"][0]["code"] == failure and not rows[0]["sha"] and rows[1]["sha"]
    repairs = [row for row in early.events(ctx) if row["type"] == "QaRepairStarted"]
    assert [row["scope"] for row in repairs] == ["turn"]  # own-gate issues never spend hoc_qa_repairs
    metrics = late.artifact(ctx, "hoc_execution_metrics_v1.json")["qa"]
    assert metrics["repair_rounds"] == 0 and metrics["turn_fixes"] == 1


@pytest.mark.parametrize("text", [
    # r4 SQ 2026-11-29: three correct answers were rejected; each is accepted now.
    "| SC | Spec | Status | Evidence |\n| --- | --- | --- | --- |\n"
    "| SC-1 | [sc-1.qa.ts](<D:/runs/H/tests/qa/sc-1.qa.ts>) | pass | e |\n\nRequested Playwright run: **3 passed**.\n\nDONE",
    "## QA result\n\n| SC | Spec | Status | Evidence |\n| --- | --- | --- | --- |\n| SC-1 | tests/qa/sc-1.qa.ts | pass | e |"
    "\n\nRequested Playwright run: **3 passed**.\n\nDONE",
    "Summary first.\n|SC|Spec|Status|Evidence|\n|---|---|---|---|\n|SC-1|`tests\\qa\\sc-1.qa.ts`|pass|e|\nDONE",
])
def test_qa_answer_frame_is_light_and_normalised(text):
    parsed = packets.parse_qa_answer(text, ["SC-1"], ["U-1"])
    assert parsed["results"]["SC-1"]["spec"] == SPEC and parsed["product_fixes"] == []


@pytest.mark.parametrize(("text", "code"), [
    ("No table at all.\nDONE", "QA8"),
    ("| SC | Spec | Status | Evidence |\n| SC-1 | x | pass | e |\nDONE", "QA8"),  # no separator row
    ("| SC | Spec | Status | Evidence |\n| --- | --- | --- | --- |\n| SC-1 | tests/qa/sc-1.qa.ts | pass |\nDONE", "QA8"),
    ("| SC | Spec | Status | Evidence |\n| --- | --- | --- | --- |\n| SC-1 | tests/qa/sc-2.qa.ts | pass | e |\nDONE", "QA3"),
])
def test_qa_answer_rows_stay_strict(text, code):
    with pytest.raises(packets.QaProtocolError) as error:
        packets.parse_qa_answer(text, ["SC-1"], ["U-1"])
    assert error.value.code == code


def test_qa_review_table_may_sit_among_other_lines():
    steps = {"SC-1": {"SC-1-T1-S1": "passed"}}
    text = "## Verdicts\n\n" + REVIEW + "| SC-1 | AC-1 | satisfied | SC-1-T1-S1 | |\n\nAll checked.\n"
    assert packets.parse_qa_review(text, {("SC-1", "AC-1")}, steps)[0]["verdict"] == "satisfied"


def test_qa_review_errors_name_the_row_and_the_allowed_verdicts():
    steps, pairs = {"SC-1": {"SC-1-T1-S1": "passed"}}, {("SC-1", "AC-1")}
    with pytest.raises(ValueError, match=re.escape(
            "SC-1 AC-1: Verdict 'product_defect' is not allowed; use exactly one of satisfied, not_satisfied, "
            "weak_evidence")):
        packets.parse_qa_review(REVIEW + "| SC-1 | AC-1 | product_defect | SC-1-T1-S1 | tags shown |\n", pairs, steps)
    with pytest.raises(ValueError, match="SC-1 AC-1: a weak_evidence row must state the problem"):
        packets.parse_qa_review(REVIEW + "| SC-1 | AC-1 | weak_evidence | SC-1-T1-S1 | |\n", pairs, steps)


def test_a_qa_reviewer_retry_names_what_was_unreadable(workspace, monkeypatch):
    """r4 epoch 4 (owner 2026-11-30): reviewers g1 and g2 wrote product_defect; the format-only retry told them nothing,
    they wrote it again and the run stopped."""

    from sdlc_harness.workflows.execution.qa import self_check as selfcheck

    reviews, labels = [], []
    monkeypatch.setattr(qa, "label_image", lambda path, label: labels.append((path.name, label)) or True)

    def worker(role, root, packet, read_only):
        if role == "qa":
            early.WRITE(root, SPEC, "journey\n")
            return answer()
        if role == "reviewer-qa":
            reviews.append(packet)
            # the reviewer's own self-check is staged for the batch and reads the table like the gate
            assert (root / packets.QA_SELF_CHECK).is_file()
            assert f"python {packets.QA_SELF_CHECK} reviewer-qa-g1 --review -" in packet
            assert selfcheck.check_review(root, "reviewer-qa-g1", review()) == []
            assert selfcheck.check_review(root, "reviewer-qa-g1", review("product_defect")) == [
                "review: SC-1 AC-1: Verdict 'product_defect' is not allowed; use exactly one of satisfied, "
                "not_satisfied, weak_evidence"]
            return review("product_defect") if len(reviews) == 1 else review()
        return None

    ctx = synthetic_context(workspace, worker)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    assert len(reviews) == 2 and reviews[1].startswith("Format-only retry")
    assert "The Harness could not read your answer: SC-1 AC-1: Verdict 'product_defect' is not allowed" in reviews[1]
    assert not (workspace[2] / packets.QA_SELF_CHECK).exists()  # gone with the batch
    # the reviewer's copy of each image carries its step (owner 2026-11-30: r4 epoch 4 reviewer g2 mixed up images)
    assert ("qa-0-initial-SC-1-T1-S1-screenshot.png", "SC-1-T1-S1 | screenshot at the end of the step") in labels


def test_a_second_review_of_a_group_says_the_evidence_changed(workspace):
    """r4 epoch 5 (owner 2026-11-30): after a repair the same reviewer session got the same packet and returned its
    earlier table word for word; the session stays, the packet now says the evidence is new and lists the earlier
    problems."""

    reviews = []

    def worker(role, root, packet, read_only):
        if role == "qa":
            early.WRITE(root, SPEC, f"journey {len(reviews)}\n")
            return answer()
        if role == "reviewer-qa":
            reviews.append(packet)
            return review("weak_evidence") if len(reviews) == 1 else review()
        return None

    ctx = synthetic_context(workspace, worker)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    assert len(reviews) == 2 and "Review again" not in reviews[0]
    assert "\n## Review again: qa-0-repair-1 at H " in reviews[1] and "Your earlier table does not carry over" in reviews[1]
    assert "\n- SC-1 AC-1 weak_evidence: Repair evidence\n" in reviews[1]


def test_label_image_prints_the_step_in_a_bar_above_the_image(tmp_path):
    image_module = pytest.importorskip("PIL.Image")

    def near(pixel, expected):
        return all(abs(a - b) <= 8 for a, b in zip(pixel, expected))

    for name, image_format in (("shot.png", "PNG"), ("frame.jpeg", "JPEG")):
        path = tmp_path / name
        image_module.new("RGB", (800, 450), (255, 255, 255)).save(path, format=image_format)
        assert qa.label_image(path, "SC-4-T1-S7 | frame 1 of 8 during the step")
        with image_module.open(path) as image:
            pixels = image.convert("RGB")
            assert image.format == image_format and image.width == 800 and image.height > 450
            assert near(pixels.getpixel((799, 1)), (24, 24, 24))  # the bar sits above the page
            assert near(pixels.getpixel((400, image.height - 2)), (255, 255, 255))  # the page itself is untouched
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"evidence")
    assert not qa.label_image(bad, "SC-1-T1-S1 | screenshot") and bad.read_bytes() == b"evidence"


def test_reviewer_self_check_reads_the_table_from_standard_input(tmp_path, monkeypatch, capsys):
    """A QA reviewer's sandbox is read-only: it pipes its table to `self_check.py reviewer-qa-g<n> --review -`."""

    import io
    from sdlc_harness.workflows.execution.qa import self_check as selfcheck

    local = tmp_path / packets.QA_LOCAL
    local.mkdir(parents=True)
    (local / packets.review_check_name("reviewer-qa-g2")).write_text(json.dumps(
        {"pairs": [["SC-1", "AC-1"]], "steps": {"SC-1": {"SC-1-T1-S1": "passed"}}, "exemptions": []}))
    monkeypatch.chdir(tmp_path)
    for table, code, said in [(review(), 0, "OK: the Harness gates pass for reviewer-qa-g2\n"),
                              (review("product_defect"), 1, "Verdict 'product_defect' is not allowed")]:
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(table.encode("utf-8"))))
        assert selfcheck.main(["reviewer-qa-g2", "--review", "-"]) == code
        assert said in capsys.readouterr().out
    assert selfcheck.main(["reviewer-qa-g2"]) == 2  # the table is required


@pytest.mark.parametrize("mode", ["--ux-review", "--ux-recheck"])
def test_ux_self_check_reviewer_reads_staged_facts_and_stdin(tmp_path, monkeypatch, capsys, mode):
    import io
    from sdlc_harness.agents.execution.ux_packets import UX_CHECK
    from sdlc_harness.workflows.execution.qa import self_check as selfcheck

    check = tmp_path / UX_CHECK
    check.parent.mkdir(parents=True)
    test_file = "apps/web/src/pages/ArticlePage.test.tsx"
    check.write_text(json.dumps({"pages": ["editor"], "steps": {"editor": ["SC-1-T1-S1"]},
                                 "ux_ids": ["UX-1"], "rows": [{"id": "UX-1", "status": "fixed"}],
                                 "test_files": [test_file]}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    if mode == "--ux-review":
        good = ("## UX findings\n| UX-n | Page | Step | Shot | Problem | Proposal |\n"
                "| --- | --- | --- | --- | --- | --- |\n"
                "| UX-1 | editor | SC-1-T1-S1 | phone | Label clips | Wrap the label |\n\n"
                "## Outside web\n| Page | Problem |\n| --- | --- |\n")
        bad, detail = good.replace("SC-1-T1-S1", "SC-2-T1-S1"), "not a visit"
    else:
        bad = "## UX recheck\n| UX-n | Verdict | Evidence |\n| --- | --- | --- |\n| UX-1 | resolved | |\n"
        good = bad + f"\n## Test changes\n| File | Verdict | Evidence |\n| --- | --- | --- |\n| {test_file} | kept | |\n"
        detail = "Test changes heading"
    for body, code, expected in ((good, 0, "OK: the Harness gates pass for reviewer-ux"), (bad, 1, detail)):
        monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(body.encode())))
        assert selfcheck.main(["reviewer-ux", mode, "-"]) == code
        assert expected in capsys.readouterr().out


def test_ux_self_check_fixes_reads_draft_and_runs_scope_gate_on_changed_files(tmp_path, monkeypatch, capsys):
    from sdlc_harness.agents.execution.ux_packets import UX_CHECK
    from sdlc_harness.workflows.execution.qa import self_check as selfcheck

    check = tmp_path / UX_CHECK
    check.parent.mkdir(parents=True)
    path = "apps/web/src/pages/ArticlePage.test.tsx"
    check.write_text(json.dumps({"ax_ids": [], "ux_ids": ["UX-1"], "web_package": "apps/web"}), encoding="utf-8")
    draft = check.with_name("answer-ux.md")
    draft.write_text(f"## UX fixes\n| ID | Status | Files | Evidence |\n| --- | --- | --- | --- |\n"
                     f"| UX-1 | fixed | {path} | |\n", encoding="utf-8")
    changed, seen = [path], []

    def git_status(root):
        seen.append(root)
        return changed

    monkeypatch.setattr(selfcheck, "_changed", git_status)
    monkeypatch.chdir(tmp_path)
    args = ["ux", "--ux-fixes", str(draft)]
    assert selfcheck.main(args) == 0 and "OK: the Harness gates pass for ux" in capsys.readouterr().out
    changed.append("apps/api/src/file.ts")
    assert selfcheck.main(args) == 1
    output = capsys.readouterr().out
    assert "UX1 apps/api/src/file.ts" in output and "UX3 apps/api/src/file.ts" in output
    assert seen == [tmp_path, tmp_path]


def test_an_unreadable_answer_gets_one_free_format_retry(workspace):
    packets_seen = []

    def worker(role, root, packet, read_only):
        if role == "reviewer-qa":
            return review()
        if role != "qa":
            return None
        packets_seen.append(packet)
        if len(packets_seen) == 1:
            early.WRITE(root, SPEC, "journey\n")
            return "I wrote the journey.\nDONE"
        assert packet.startswith("Format-only retry")
        return answer()

    ctx = synthetic_context(workspace, worker)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    checked = [row for row in early.events(ctx) if row["type"] == "QaTurnChecked"]
    assert [row["status"] for row in checked] == ["accepted"] and checked[0]["sha"]
    assert not [row for row in early.events(ctx) if row["type"] == "QaRepairStarted"]
    measured = [row for row in early.events(ctx) if row["type"] == "TurnMeasured" and base_role(row["role"]) == "qa"]
    assert [row["format_only"] for row in measured] == [False, True]


@pytest.mark.parametrize("verdict", ["satisfied", "not_satisfied", "weak_evidence", "failed_journey", "flaky"])
def test_sq_reviews_and_routes_product_fixes(workspace, verdict):
    counts = {"qa": 0, "reviewer-qa": 0}
    runs = []
    owners = []

    def worker(role, root, packet, read_only):
        if role == "qa":
            counts[role] += 1
            assert "\n## Product fixes\n" in packet
            facts = json.loads((root / packets.QA_LOCAL / "sc-packets-qa-g1.json").read_bytes())
            assert facts["scenarios"]["SC-1"]["data_units"] == ["U-1"]
            if verdict != "flaky" or counts[role] == 1:
                early.WRITE(root, SPEC, f"journey {counts[role]}\n")
            if counts[role] == 2 and verdict in {"not_satisfied", "failed_journey"}:
                return answer("product_defect", late.PRODUCT + "| U-1 | API | base evidence |\n| U-2 | Web | agent evidence |\n")
            return answer()
        if role == "reviewer-qa":
            assert read_only
            counts[role] += 1
            facts = json.loads((root / packets.QA_LOCAL / "review-scenarios-g1.json").read_bytes())
            assert facts["SC-1"]["data_units"] == ["U-1"]
            evidence = json.loads((root / packets.QA_LOCAL / "review-evidence-g1.json").read_bytes())
            image = evidence["SC-1"]["tests"][0]["steps"][0]["attachments"]["screenshot"]
            assert (root / image).is_file()
            first = {"flaky": "weak_evidence", "failed_journey": "satisfied"}.get(verdict, verdict)
            return review(first if counts[role] == 1 else "satisfied")
        if role in {"base", "agent-1"} and packet.startswith("# Fix"):
            owners.append(role)
            early.WRITE(root, "src/base.ts" if role == "base" else "src/a.ts", "product fix\n")
            return "DONE"
        return None

    def runner(root, **_):
        runs.append(root)
        failed = (verdict == "failed_journey" and len(runs) == 1) or (verdict == "flaky" and len(runs) == 2)
        return report(root, failed=failed)

    ctx = synthetic_context(workspace, worker, runner)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done", "execution_review_pending")
    evidence = late.artifact(ctx, "qa_evidence_v1.json")
    assert evidence["head"] == early.GIT(workspace[2], "rev-parse", "HEAD")
    assert evidence["verdicts"][0]["verdict"] == "satisfied"
    assert (early.record(ctx, "qa_evidence_v1.md")).is_file()
    metrics = late.artifact(ctx, "hoc_execution_metrics_v1.json")["qa"]
    rounds = int(verdict != "satisfied")
    flaky = int(verdict == "flaky")
    assert metrics["repair_rounds"] == rounds and metrics["evidence_runs"] == 1 + rounds + flaky
    assert metrics["flaky_reruns"] == flaky
    assert counts == {"qa": 1 + rounds, "reviewer-qa": 1 + rounds - int(verdict == "failed_journey")}
    assert set(owners) == ({"base", "agent-1"} if verdict in {"not_satisfied", "failed_journey"} else set())


def test_sq_budget_extension_keeps_journal_and_resumes(workspace):
    """The shared budget counts evidence/product/reviewer rounds only; here three failing evidence runs spend it."""

    attempts, runs = [], []

    def worker(role, root, packet, read_only):
        if role == "reviewer-qa":
            return review()
        if role != "qa":
            return None
        attempts.append(packet)
        early.WRITE(root, SPEC, f"journey {len(attempts)}\n")
        return answer()

    def runner(root, **_):
        runs.append(root)
        return report(root, failed=len(runs) <= 3)

    ctx = synthetic_context(workspace, worker, runner)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done")
    assert "QA repair budget exhausted" in late.advance(ctx, "stopped").reason
    event = journal.extend_integration_budget(ctx.store, ctx.run_id, budget="qa_repairs", limit=3, reason="allow SQ repair")
    assert event["previous"] == 2
    late.advance(ctx, "execution_review_pending")
    assert len(attempts) == 4 and len(runs) == 4
    assert late.artifact(ctx, "hoc_execution_metrics_v1.json")["qa"]["repair_rounds"] == 3


def test_a_non_budget_stop_resumes_in_place_and_the_reviewer_gets_a_readable_view(workspace):
    stopped = []

    def worker(role, root, packet, read_only):
        if role == "qa":
            early.WRITE(root, SPEC, "journey\n")
            return answer()
        if role == "reviewer-qa":
            readable = (root / packets.QA_LOCAL / "review-evidence-g1.md").read_text(encoding="utf-8")
            assert "## SC-1" in readable and "SC-1-T1-S1" in readable and "review-evidence-g1.md" in packet
            if len(stopped) < 3:  # G15 hands a turn back twice; the third block stops the run
                stopped.append(True)
                raise HarnessError("hoc_forbidden_command", "G15 forbidden command (inline script): node -e ...")
            return review()
        return None

    ctx = synthetic_context(workspace, worker)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done")
    assert "G15 forbidden command" in late.advance(ctx, "stopped").reason and len(stopped) == 3
    with pytest.raises(HarnessError) as error:
        journal.extend_integration_budget(ctx.store, ctx.run_id, budget="qa_repairs", limit=3, reason="not a budget stop")
    assert error.value.error_code == "budget_not_exhausted"
    event = journal.resume_after_stop(ctx.store, ctx.run_id, reason="G15 rule fixed")
    assert event["type"] == "ExecutionResumed" and "G15" in event["stopped_reason"]
    late.advance(ctx, "execution_review_pending")
    assert [base_role(role) for role, *_ in ctx.worker.calls].count("qa") == 1
    with pytest.raises(HarnessError) as error:
        journal.resume_after_stop(ctx.store, ctx.run_id, reason="again")
    assert error.value.error_code == "execution_not_stopped"


def test_resume_reads_a_stop_only_the_journal_holds(workspace):
    """r5 P43: the stop was journaled but its flow-record save failed; resume-execution must still accept it once."""

    ctx = synthetic_context(workspace, lambda *a, **kw: None)
    directory = ctx.store.run_dir(ctx.run_id) / "hoc_execution"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "flow_v1.json").write_text("{}", encoding="utf-8")
    (directory / "agent_events.jsonl").write_text(
        json.dumps({"type": "AgentStopped", "agent_id": "integration", "version": 1, "reason": "projection failed"})
        + "\n", encoding="utf-8")
    event = journal.resume_after_stop(ctx.store, ctx.run_id, reason="event registered")
    assert event["type"] == "ExecutionResumed" and event["stopped_reason"] == "projection failed"
    with pytest.raises(HarnessError) as error:
        journal.resume_after_stop(ctx.store, ctx.run_id, reason="again")
    assert error.value.error_code == "execution_not_stopped"


@pytest.mark.parametrize("blocks", [1, 2, 3])
def test_a_g15_block_hands_the_turn_back_to_the_agent_twice_then_stops(workspace, blocks):
    """Owner 2026-11-29: the worker kills a forbidden command as it starts; the same turn goes back to the agent in
    its session with the reason, at most twice, instead of stopping the whole run."""

    turns = []

    def worker(role, root, packet, read_only):
        if role == "reviewer-qa":
            return review()
        if role != "qa":
            return None
        turns.append(packet)
        early.WRITE(root, SPEC, "journey\n")
        if len(turns) <= blocks:
            raise HarnessError("hoc_forbidden_command", "G15 forbidden command (container): docker ps [leave Docker]")
        return answer()

    ctx = synthetic_context(workspace, worker)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done")
    if blocks == 3:
        assert "G15 forbidden command (container)" in late.advance(ctx, "stopped").reason
        return
    late.advance(ctx, "execution_review_pending")
    checked = [row for row in early.events(ctx) if row["type"] == "QaTurnChecked"]
    assert [row["status"] for row in checked] == ["accepted"]  # a G15 block is not a gate rejection
    assert all(packet.startswith("G15: the Harness stopped") and "leave Docker" in packet for packet in turns[1:])
    assert f"--output={packets.qa_output('qa-g1')}" in turns[0]  # each group runs into its own output directory
    sent = [note for role, note in ctx.worker.continuations if base_role(role) == "qa"]
    assert sent[0] is None and all(note.startswith("G15: the Harness stopped") for note in sent[1:])
    measured = [row for row in early.events(ctx) if row["type"] == "TurnMeasured" and base_role(row["role"]) == "qa"]
    assert [bool(row["error"]) for row in measured] == [True] * blocks + [False]


def test_an_owner_resume_gives_a_spent_turn_fix_chain_fresh_turns(workspace):
    """r4 SQ 2026-11-29: a Harness message defect made qa-g1 spend its two own-gate fixes; after the fix and an owner
    resume the chain gets new fixes instead of stopping at once on the old count."""

    turns = []

    def worker(role, root, packet, read_only):
        if role == "reviewer-qa":
            return review()
        if role != "qa":
            return None
        turns.append(packet)
        early.WRITE(root, SPEC, "bad import\n" if len(turns) <= 4 else "journey\n")
        return answer()

    def checker(root, files):
        return {file: [{"code": "QA2", "detail": "unexpected import"}]
                if "bad import" in (root / file).read_text() else [] for file in files}

    ctx = synthetic_context(workspace, worker, checker=checker)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done")
    assert "QA turn fix budget exhausted" in late.advance(ctx, "stopped").reason
    assert len(turns) == 3  # the turn and its two fixes
    journal.resume_after_stop(ctx.store, ctx.run_id, reason="QA2 message fixed")
    late.advance(ctx, "execution_review_pending")
    assert len(turns) == 5  # one more rejected fix, then an accepted one, both after the resume
    repairs = [row for row in early.events(ctx) if row["type"] == "QaRepairStarted"]
    assert [row["round"] for row in repairs] == [1, 2, 1, 2] and {row["scope"] for row in repairs} == {"turn"}


def test_a_budget_stop_is_not_resumed_without_a_larger_budget(workspace):
    def worker(role, root, packet, read_only):
        if role == "reviewer-qa":
            return review()
        if role != "qa":
            return None
        early.WRITE(root, SPEC, "journey\n")
        return answer()

    ctx = synthetic_context(workspace, worker, runner=lambda root, **_: report(root, failed=True))
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done")
    assert "QA repair budget exhausted" in late.advance(ctx, "stopped").reason
    with pytest.raises(HarnessError) as error:
        journal.resume_after_stop(ctx.store, ctx.run_id, reason="no")
    assert error.value.error_code == "execution_resume_budget"


def test_sq_resumes_review_without_repeating_qa_or_evidence(workspace):
    failed = []

    def worker(role, root, packet, read_only):
        if role == "qa":
            early.WRITE(root, SPEC, "journey\n")
            return answer()
        if role == "reviewer-qa":
            if not failed:
                failed.append(True)
                raise HarnessError("llm_transport_failed", "retry reviewer")
            assert "interrupted" in packet
            return review()
        return None

    ctx = synthetic_context(workspace, worker)
    late.advance(ctx, "base_done", "wave_done", "integration_done", "final_review_done")
    with pytest.raises(HarnessError, match="retry reviewer"):
        flow.run_hoc_execution(ctx)
    late.advance(ctx, "execution_review_pending")
    assert [base_role(role) for role, *_ in ctx.worker.calls].count("qa") == 1
    assert sum(row["type"] == "QaEvidenceRun" for row in early.events(ctx)) == 1
    resumed = [note for role, note in ctx.worker.continuations if base_role(role) == "reviewer-qa"][-1]
    assert resumed.startswith("Continue where you stopped") and "retry reviewer" in resumed
