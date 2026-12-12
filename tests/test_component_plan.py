"""Focused contract tests for component-aware Phase 3 plans."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

from sdlc_harness.agents.designer.graph import (
    DELTA_VERSION,
    GRAPH_VERSION,
    RUNTIME_BINDING_VERSION,
    apply_designer_delta,
    new_vertical_design_graph,
)
from sdlc_harness.agents.developer.component_plan import _topological_order
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.agents.developer.component_plan import (
    COMPONENT_AWARE_IMPLEMENTATION_PLAN_VERSION,
    build_component_work_units,
    canonicalize_work_unit_dependencies,
    component_plan_issues,
    component_plan_projections,
    merge_work_unit_updates,
    rebind_legacy_mappings_to_work_units,
)
from sdlc_harness.agents.developer.planner import (
    _markdown_plan,
    _parse_component_plan_payload,
    _scenario_plan_slices,
)
from sdlc_harness.agents.requirements.model_v2 import RequirementModelV2
from sdlc_harness.agents.validator.traceability import build_requirement_graph_v2
from sdlc_harness.agents.validator.vertical_trace import build_vertical_trace_graph
from sdlc_harness.profiles import (
    build_planning_path_policy,
    build_verification_stage_policy,
    get_language_profile,
    get_project_profile,
)


def _fixture() -> tuple[RequirementModelV2, dict[str, object], dict[str, object]]:
    payload = json.loads(
        (Path(__file__).parent / "fixtures" / "requirement_v2" / "uc2.json").read_text(
            encoding="utf-8"
        )
    )
    model = RequirementModelV2.from_dict(payload)
    graph = new_vertical_design_graph(
        run_id=model.run_id,
        snapshot_binding={
            "requirement_digest": "sha256:req",
            "repo_landscape_digest": "sha256:repo",
            "workspace_ref": "run_workspace_v1",
            "base_sha": "abc123",
        },
    )
    scenario = model.scenario_contract["scenarios"][0]
    components = {"ui": "web", "api": "api", "business_rule": "api", "data": "database"}
    kinds = {
        "ui": "ui_interaction",
        "api": "api_contract",
        "business_rule": "business_rule",
        "data": "data_operation",
    }
    for surface, contract in scenario["surfaces"].items():
        if contract["status"] != "required":
            continue
        graph, _ = apply_designer_delta(
            graph,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {
                    "use_case_id": str(model.use_case["id"]),
                    "scenario_id": str(scenario["id"]),
                    "component_id": components[surface],
                },
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {surface: "covered"}},
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": f"tmp:{surface}",
                            "semantic_key": f"SC-1:{surface}",
                            "name": f"SC-1 {surface}",
                            "kind": kinds[surface],
                            "surface": surface,
                            "disposition": "add",
                            "requirement_refs": list(contract["requirement_refs"]),
                            "evidence_refs": [],
                            "evidence_reason": "Required behavior is new.",
                            "contract": f"Realize {surface} for SC-1.",
                        },
                    },
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs=set(),
        )
    return model, graph, build_vertical_trace_graph(requirement_model=model, design_graph=graph)


def _policy():
    project = get_project_profile("typescript_fullstack_v1")
    return (
        build_planning_path_policy(
            project=project,
            language=get_language_profile(project.language_profile_id),
        ),
        build_verification_stage_policy(project=project),
    )


def test_work_units_are_stable_grouped_and_validator_owned_fields_are_immutable() -> None:
    model, design, trace = _fixture()
    planning, verification = _policy()
    first = build_component_work_units(
        design_graph=design,
        trace_graph=trace,
        repo_landscape={"anchors": []},
        planning_policy=planning,
    )
    second = build_component_work_units(
        design_graph=deepcopy(design),
        trace_graph=deepcopy(trace),
        repo_landscape={"anchors": []},
        planning_policy=planning,
    )
    assert first == second
    assert len(first) == 3
    assert len({(item["scenario_id"], item["component_id"]) for item in first}) == 3
    main_web = next(
        item
        for item in first
        if item["scenario_id"] == "SC-1" and item["component_id"] == "web"
    )
    assert main_web["acceptance_refs"] == ["AC-2"]

    rules = {item.component_id: item for item in planning.component_rules}
    updates = []
    for unit in first:
        rule = rules[str(unit["component_id"])]
        update: dict[str, object] = {
            "unit_id": unit["unit_id"],
            "planned_code_targets": [
                {
                    "path": f"{rule.source_root}/Planned{str(unit['component_id']).title()}{rule.source_suffix}",
                    "symbol": "plannedChange",
                }
            ],
            "test_intents": [
                {
                    "stage_id": "unit",
                    "intent": "Verify the approved component behavior.",
                    "acceptance_refs": unit["acceptance_refs"],
                    "target_paths": [
                        f"{rule.source_root}/Planned{str(unit['component_id']).title()}{rule.test_suffix}"
                    ],
                },
                {
                    "stage_id": "typecheck",
                    "intent": "Typecheck the approved component source.",
                    "acceptance_refs": unit["acceptance_refs"],
                    "target_paths": [
                        f"{rule.source_root}/Planned{str(unit['component_id']).title()}{rule.source_suffix}"
                    ],
                },
            ],
        }
        if unit["component_id"] == "api" and "api" in unit["surfaces"]:
            update["planned_code_targets"].append(
                {
                    "path": "packages/contracts/src/sc1.ts",
                    "symbol": "Sc1Contract",
                }
            )
        if "data" in unit["surfaces"]:
            update["migration_impact"] = {
                "status": "not_required",
                "reason": "The approved contract does not alter schema.",
                "targets": [],
            }
        updates.append(update)
    units = merge_work_unit_updates(units=first, updates=updates, planning_policy=planning)
    api_unit = next(item for item in units if item["component_id"] == "api")
    contract_paths = {
        str(item.get("path") or "") for item in api_unit["planned_code_targets"]
    }
    assert "packages/contracts/src/sc1.ts" in contract_paths
    assert "packages/contracts/src/index.ts" in contract_paths
    requirement_graph = build_requirement_graph_v2(model)
    projections = component_plan_projections(
        units=units,
        design_graph=design,
        requirement_graph=requirement_graph,
        legacy_mappings=[],
        planning_policy=planning,
    )
    contract_file = next(
        item for item in projections["proposed_files"]
        if item["path"] == "packages/contracts/src/sc1.ts"
    )
    assert contract_file["component_id"] == "contracts"
    inputs = {"vertical_design_digest": design["artifact_digest"]}
    structured = {
        "version": COMPONENT_AWARE_IMPLEMENTATION_PLAN_VERSION,
        "inputs": inputs,
        "work_units": units,
        "verification_stage_ids": list(verification.stage_ids),
        **projections,
    }
    assert component_plan_issues(
        structured_plan=structured,
        expected_units=first,
        expected_inputs=inputs,
        planning_policy=planning,
        verification_stage_ids=list(verification.stage_ids),
    ) == []

    # Phase 4 Browser QA plans the browser tests, so a Plan that carries a QA intent is rejected.
    with_qa_intent = deepcopy(structured)
    qa_unit = next(
        unit for unit in with_qa_intent["work_units"] if unit["component_id"] == "web"
    )
    qa_unit["qa_test_intents"] = [
        {
            "stage_id": "browser_e2e",
            "intent": "Verify the approved browser behavior.",
            "acceptance_refs": qa_unit["acceptance_refs"],
            "target_paths": ["tests/e2e/sc-1.spec.ts"],
        }
    ]
    with_qa_intent.update(
        component_plan_projections(
            units=with_qa_intent["work_units"],
            design_graph=design,
            requirement_graph=requirement_graph,
            legacy_mappings=[],
            planning_policy=planning,
        )
    )
    issues = component_plan_issues(
        structured_plan=with_qa_intent,
        expected_units=first,
        expected_inputs=inputs,
        planning_policy=planning,
        verification_stage_ids=list(verification.stage_ids),
    )
    assert any("plans QA intents; Phase 4 Browser QA plans" in issue for issue in issues)

    missing_test_source = deepcopy(structured)
    web_unit = next(
        unit for unit in missing_test_source["work_units"] if unit["component_id"] == "web"
    )
    web_unit["test_intents"][0]["target_paths"] = [
        "apps/web/src/unplanned-client.test.ts"
    ]
    missing_test_source.update(
        component_plan_projections(
            units=missing_test_source["work_units"],
            design_graph=design,
            requirement_graph=requirement_graph,
            legacy_mappings=[],
            planning_policy=planning,
        )
    )
    issues = component_plan_issues(
        structured_plan=missing_test_source,
        expected_units=first,
        expected_inputs=inputs,
        planning_policy=planning,
        verification_stage_ids=list(verification.stage_ids),
    )
    assert any(
        "without matching source target `apps/web/src/unplanned-client.ts`" in issue
        for issue in issues
    )

    missing_contract = deepcopy(structured)
    for unit in missing_contract["work_units"]:
        unit["planned_code_targets"] = [
            target
            for target in unit["planned_code_targets"]
            if not str(target.get("path") or "").startswith("packages/contracts/")
        ]
    missing_contract["work_units"] = canonicalize_work_unit_dependencies(
        missing_contract["work_units"]
    )
    missing_contract.update(
        component_plan_projections(
            units=missing_contract["work_units"],
            design_graph=design,
            requirement_graph=requirement_graph,
            legacy_mappings=[],
            planning_policy=planning,
        )
    )
    issues = component_plan_issues(
        structured_plan=missing_contract,
        expected_units=first,
        expected_inputs=inputs,
        planning_policy=planning,
        verification_stage_ids=list(verification.stage_ids),
        # The rule reads from the Design that the web calls a new endpoint.
        design_graph={
            **design,
            "edges": [
                {
                    "from": next(n["id"] for n in design["nodes"] if n["surface"] == "ui"),
                    "to": next(n["id"] for n in design["nodes"] if n["surface"] == "api"),
                    "kind": "calls",
                }
            ],
        },
    )
    assert any("shared contract target" in issue for issue in issues)

    missing_contract_barrel = deepcopy(structured)
    for unit in missing_contract_barrel["work_units"]:
        unit["planned_code_targets"] = [
            target
            for target in unit["planned_code_targets"]
            if str(target.get("path") or "") != "packages/contracts/src/index.ts"
        ]
    missing_contract_barrel["work_units"] = canonicalize_work_unit_dependencies(
        missing_contract_barrel["work_units"]
    )
    missing_contract_barrel.update(
        component_plan_projections(
            units=missing_contract_barrel["work_units"],
            design_graph=design,
            requirement_graph=requirement_graph,
            legacy_mappings=[],
            planning_policy=planning,
        )
    )
    issues = component_plan_issues(
        structured_plan=missing_contract_barrel,
        expected_units=first,
        expected_inputs=inputs,
        planning_policy=planning,
        verification_stage_ids=list(verification.stage_ids),
    )
    assert any(
        "shared contract modules must update `packages/contracts/src/index.ts`" in issue
        for issue in issues
    )

    tampered = deepcopy(structured)
    tampered["work_units"][0]["component_id"] = "database"
    issues = component_plan_issues(
        structured_plan=tampered,
        expected_units=first,
        expected_inputs=inputs,
        planning_policy=planning,
        verification_stage_ids=list(verification.stage_ids),
    )
    assert any("immutable field `component_id`" in issue for issue in issues)

    invalid_typecheck = deepcopy(structured)
    invalid_typecheck["work_units"][0]["test_intents"][1]["target_paths"] = [
        invalid_typecheck["work_units"][0]["test_intents"][0]["target_paths"][0]
    ]
    issues = component_plan_issues(
        structured_plan=invalid_typecheck,
        expected_units=first,
        expected_inputs=inputs,
        planning_policy=planning,
        verification_stage_ids=list(verification.stage_ids),
    )
    assert any("invalid test target path" in issue for issue in issues)

    stale_projection = deepcopy(structured)
    stale_projection["design_mappings"].append(
        {
            "design_element_id": "class:LegacyPlaceholder",
            "planned_code_target": "apps/api/src/Legacy Placeholder.ts",
        }
    )
    issues = component_plan_issues(
        structured_plan=stale_projection,
        expected_units=first,
        expected_inputs=inputs,
        planning_policy=planning,
        verification_stage_ids=list(verification.stage_ids),
    )
    assert any("outside work-unit code targets" in issue for issue in issues)


def test_branch_units_depend_on_and_follow_primary_main_units() -> None:
    payload = json.loads(
        (Path(__file__).parent / "fixtures" / "requirement_v2" / "uc2.json").read_text(
            encoding="utf-8"
        )
    )
    model = RequirementModelV2.from_dict(payload)
    planning, _ = _policy()
    graph = new_vertical_design_graph(
        run_id=model.run_id,
        snapshot_binding={
            "requirement_digest": "sha256:req",
            "repo_landscape_digest": "sha256:repo",
            "workspace_ref": "run_workspace_v1",
            "base_sha": "abc123",
        },
    )
    main_scenario = next(item for item in model.scenario_contract["scenarios"] if item["id"] == "SC-1")
    branch_scenario = next(item for item in model.scenario_contract["scenarios"] if item["id"] == "SC-2")
    graph, main_refs = apply_designer_delta(
        graph,
        {
            "schema_version": DELTA_VERSION,
            "base_graph_digest": graph["artifact_digest"],
            "partition": {"use_case_id": model.use_case["id"], "scenario_id": "SC-1", "component_id": "web"},
            "operations": [
                {"op": "set_partition_coverage", "coverage": {"ui": "covered"}},
                {
                    "op": "add_node",
                    "node": {
                        "temp_ref": "tmp:main-ui",
                        "semantic_key": "SC-1:web:ui",
                        "name": "Main UI",
                        "kind": "ui_interaction",
                        "surface": "ui",
                        "disposition": "add",
                        "requirement_refs": main_scenario["surfaces"]["ui"]["requirement_refs"],
                        "evidence_refs": [],
                        "evidence_reason": "Main UI is new.",
                        "contract": "Render the main flow.",
                    },
                },
            ],
            "completion_claims": [],
            "unresolved_items": [],
        },
        valid_evidence_refs=set(),
    )
    graph, _ = apply_designer_delta(
        graph,
        {
            "schema_version": DELTA_VERSION,
            "base_graph_digest": graph["artifact_digest"],
            "partition": {"use_case_id": model.use_case["id"], "scenario_id": "SC-2", "component_id": "web"},
            "operations": [
                {"op": "set_partition_coverage", "coverage": {"ui": "covered"}},
                {
                    "op": "add_node",
                    "node": {
                        "temp_ref": "tmp:branch-ui",
                        "semantic_key": "SC-2:web:ui",
                        "name": "Cancel UI",
                        "kind": "ui_interaction",
                        "surface": "ui",
                        "disposition": "add",
                        "requirement_refs": branch_scenario["surfaces"]["ui"]["requirement_refs"],
                        "evidence_refs": [],
                        "evidence_reason": "Cancellation UI is new.",
                        "contract": "Cancel the main flow.",
                    },
                },
                {
                    "op": "add_edge",
                    "edge": {
                        "from": "tmp:branch-ui",
                        "to": main_refs["tmp:main-ui"],
                        "kind": "depends_on",
                        "label": "Cancellation depends on the main delete flow",
                        "scenario_id": "SC-2",
                        "branch_group": "",
                        "guard": "",
                        "terminal": False,
                    },
                },
            ],
            "completion_claims": [],
            "unresolved_items": [],
        },
        valid_evidence_refs=set(),
    )
    trace = build_vertical_trace_graph(requirement_model=model, design_graph=graph)
    units = build_component_work_units(
        design_graph=graph,
        trace_graph=trace,
        repo_landscape={"anchors": []},
        planning_policy=planning,
    )

    main_unit = next(item for item in units if item["scenario_id"] == "SC-1")
    branch_unit = next(item for item in units if item["scenario_id"] == "SC-2")
    assert branch_unit["depends_on"] == [main_unit["unit_id"]]
    assert main_unit["order"] < branch_unit["order"]


def test_branch_built_on_reused_main_code_still_follows_the_main_units() -> None:
    payload = json.loads(
        (Path(__file__).parent / "fixtures" / "requirement_v2" / "uc2.json").read_text(
            encoding="utf-8"
        )
    )
    model = RequirementModelV2.from_dict(payload)
    planning, _ = _policy()
    graph = new_vertical_design_graph(
        run_id=model.run_id,
        snapshot_binding={
            "requirement_digest": "sha256:req",
            "repo_landscape_digest": "sha256:repo",
            "workspace_ref": "run_workspace_v1",
            "base_sha": "abc123",
        },
    )
    main_scenario = next(item for item in model.scenario_contract["scenarios"] if item["id"] == "SC-1")
    branch_scenario = next(item for item in model.scenario_contract["scenarios"] if item["id"] == "SC-2")
    evidence = "repo:apps/web/src/MainScreen.tsx#L1@sha256:" + "0" * 64

    def node(temp_ref: str, key: str, name: str, refs: list[str], disposition: str) -> dict[str, object]:
        return {
            "op": "add_node",
            "node": {
                "temp_ref": temp_ref,
                "semantic_key": key,
                "name": name,
                "kind": "ui_interaction",
                "surface": "ui",
                "disposition": disposition,
                "requirement_refs": refs,
                "evidence_refs": [evidence] if disposition == "reuse" else [],
                "evidence_reason": "" if disposition == "reuse" else f"{name} is new.",
                "contract": f"Render {name}.",
            },
        }

    def delta(scenario_id: str, operations: list[dict[str, object]]) -> dict[str, object]:
        return {
            "schema_version": DELTA_VERSION,
            "base_graph_digest": graph["artifact_digest"],
            "partition": {"use_case_id": model.use_case["id"], "scenario_id": scenario_id, "component_id": "web"},
            "operations": [{"op": "set_partition_coverage", "coverage": {"ui": "covered"}}, *operations],
            "completion_claims": [],
            "unresolved_items": [],
        }

    main_refs_ui = main_scenario["surfaces"]["ui"]["requirement_refs"]
    graph, main_refs = apply_designer_delta(
        graph,
        delta(
            "SC-1",
            [
                node("tmp:main-ui", "SC-1:web:ui", "Main UI", main_refs_ui, "reuse"),
                node("tmp:main-new", "SC-1:web:ui-new", "Main notice", main_refs_ui, "add"),
            ],
        ),
        valid_evidence_refs={evidence},
    )
    graph, _ = apply_designer_delta(
        graph,
        delta(
            "SC-2",
            [
                node("tmp:branch-ui", "SC-2:web:ui", "Cancel UI", branch_scenario["surfaces"]["ui"]["requirement_refs"], "add"),
                {
                    "op": "add_edge",
                    "edge": {
                        "from": "tmp:branch-ui",
                        "to": main_refs["tmp:main-ui"],
                        "kind": "depends_on",
                        "label": "Cancellation builds on the reused main screen",
                        "scenario_id": "SC-2",
                        "branch_group": "",
                        "guard": "",
                        "terminal": False,
                    },
                },
            ],
        ),
        valid_evidence_refs={evidence},
    )
    trace = build_vertical_trace_graph(requirement_model=model, design_graph=graph)
    units = build_component_work_units(
        design_graph=graph,
        trace_graph=trace,
        repo_landscape={"anchors": []},
        planning_policy=planning,
    )

    # The reused main node has no unit; the branch still follows the main scenario's own work.
    main_units = [item for item in units if item["scenario_id"] == "SC-1"]
    branch_unit = next(item for item in units if item["scenario_id"] == "SC-2")
    assert main_units and set(branch_unit["depends_on"]) == {item["unit_id"] for item in main_units}
    assert all(item["order"] < branch_unit["order"] for item in main_units)


def test_runtime_binding_seeds_target_and_composition_owner_into_phase3_unit() -> None:
    model, design, _ = _fixture()
    planning, verification = _policy()
    ui_node = next(item for item in design["nodes"] if item["surface"] == "ui")
    partition = next(
        item
        for item in design["partitions"]
        if item["scenario_id"] == ui_node["scenario_id"]
        and item["component_id"] == ui_node["component_id"]
    )
    design, _ = apply_designer_delta(
        design,
        {
            "schema_version": DELTA_VERSION,
            "base_graph_digest": design["artifact_digest"],
            "partition": {
                "use_case_id": partition["use_case_id"],
                "scenario_id": partition["scenario_id"],
                "component_id": partition["component_id"],
                "source_observation_refs": ["repo:apps/web/src/AppShell.tsx#L1@sha256:source"],
            },
            "operations": [
                {
                    "op": "update_node",
                    "node_id": ui_node["id"],
                    "changes": {
                        "evidence_refs": ["RLA-app-shell", "RLA-main-entry"],
                        "runtime_binding": {
                            "schema_version": RUNTIME_BINDING_VERSION,
                            "runtime_kind": "ui_component",
                            "target": {
                                "component_id": "web",
                                "path": "apps/web/src/CulturalHeritageDeleteScreen.tsx",
                                "symbol": "CulturalHeritageDeleteScreen",
                            },
                            "attachment": {
                                "relation": "rendered_by",
                                "owner_ref": "RLA-app-shell",
                                "owner_path": "apps/web/src/AppShell.tsx",
                                "owner_symbol": "AppShell",
                            },
                            "evidence_refs": ["RLA-app-shell"],
                        }
                    },
                }
            ],
            "completion_claims": [],
            "unresolved_items": [],
        },
        valid_evidence_refs={"RLA-app-shell", "RLA-main-entry"},
    )
    trace = build_vertical_trace_graph(requirement_model=model, design_graph=design)
    units = build_component_work_units(
        design_graph=design,
        trace_graph=trace,
        repo_landscape={
            "anchors": [
                {
                    "anchor_id": "RLA-app-shell",
                    "component_id": "web",
                    "path": "apps/web/src/AppShell.tsx",
                    "symbol": "AppShell",
                },
                {
                    "anchor_id": "RLA-main-entry",
                    "component_id": "web",
                    "path": "apps/web/src/main.tsx",
                    "symbol": "main",
                },
            ]
        },
        planning_policy=planning,
    )
    web_unit = next(item for item in units if item["component_id"] == "web")
    targets = {
        (str(item.get("path") or ""), str(item.get("symbol") or ""))
        for item in web_unit["planned_code_targets"]
    }
    assert ("apps/web/src/CulturalHeritageDeleteScreen.tsx", "CulturalHeritageDeleteScreen") in targets
    assert ("apps/web/src/AppShell.tsx", "AppShell") in targets
    assert ("apps/web/src/main.tsx", "main") not in targets
    assert web_unit["repo_evidence_refs"] == ["RLA-app-shell", "RLA-main-entry"]
    assert web_unit["runtime_bindings"][0]["attachment"]["owner_symbol"] == "AppShell"

    mappings = component_plan_projections(
        units=units,
        design_graph=design,
        requirement_graph=build_requirement_graph_v2(model),
        legacy_mappings=[],
        planning_policy=planning,
    )["design_mappings"]
    ui_mapping = next(item for item in mappings if item["design_element_id"] == ui_node["id"])
    assert ui_mapping["planned_code_target"] == (
        "apps/web/src/CulturalHeritageDeleteScreen.tsx#CulturalHeritageDeleteScreen"
    )

    polluted_units = deepcopy(units)
    polluted_web = next(item for item in polluted_units if item["component_id"] == "web")
    polluted_web["planned_code_targets"].append(
        {"path": "apps/web/src/main.tsx", "symbol": "main", "action": "create_or_update"}
    )
    polluted_web["planned_code_targets"].append(
        {"path": "apps/web/src/CulturalHeritageDeleteScreen.css", "symbol": "", "action": "create_or_update"}
    )
    polluted_web["planned_code_targets"].append(
        {
            "path": "apps/web/src/CulturalHeritageDeleteScreen.tsx",
            "symbol": "getDeleteScreenViewState",
            "action": "create_or_update",
        }
    )
    polluted_units = canonicalize_work_unit_dependencies(polluted_units)
    projections = component_plan_projections(
        units=polluted_units,
        design_graph=design,
        requirement_graph=build_requirement_graph_v2(model),
        legacy_mappings=[],
        planning_policy=planning,
    )
    issues = component_plan_issues(
        structured_plan={
            "version": COMPONENT_AWARE_IMPLEMENTATION_PLAN_VERSION,
            "inputs": {},
            "work_units": polluted_units,
            **projections,
        },
        expected_units=units,
        expected_inputs={},
        planning_policy=planning,
        verification_stage_ids=list(verification.stage_ids),
        design_graph=design,
        trace_graph=trace,
        repo_landscape={
            "anchors": [
                {
                    "anchor_id": "RLA-main-entry",
                    "component_id": "web",
                    "path": "apps/web/src/main.tsx",
                    "symbol": "main",
                }
            ]
        },
    )
    assert any("main.tsx#main` outside runtime wiring" in issue for issue in issues)
    assert not any("CulturalHeritageDeleteScreen.css" in issue for issue in issues)
    assert not any("getDeleteScreenViewState" in issue for issue in issues)
    assert any("no connected runtime work-unit path" in issue for issue in issues)


def test_legacy_projection_rebinds_to_real_work_unit_targets() -> None:
    _, design, trace = _fixture()
    planning, _ = _policy()
    skeleton = build_component_work_units(
        design_graph=design,
        trace_graph=trace,
        repo_landscape={"anchors": []},
        planning_policy=planning,
    )
    api_unit = next(item for item in skeleton if item["component_id"] == "api")
    units = merge_work_unit_updates(
        units=skeleton,
        updates=[
            {
                "unit_id": api_unit["unit_id"],
                "planned_code_targets": [
                    {"path": "apps/api/src/app.ts", "symbol": "createApp"},
                    {"path": "apps/api/src/sc1-api.ts", "symbol": "handleSc1Api"},
                ],
            }
        ],
        planning_policy=planning,
    )
    mappings = rebind_legacy_mappings_to_work_units(
        units=units,
        design_graph=design,
        legacy_mappings=[
            {
                "design_element_id": "class:SC-1 api",
                "design_element_type": "class",
                "planned_code_target": "apps/api/src/SC-1 api.ts",
                "component_id": "api",
            },
            {
                "design_element_id": "method:SC-1 api.execute",
                "design_element_type": "method",
                "planned_code_target": "apps/api/src/SC-1 api.ts#execute",
                "component_id": "api",
            },
            {
                "design_element_id": "sequence:SC-1:1",
                "design_element_type": "sequence_message",
                "planned_code_target": "apps/api/src/SC-1 api.ts#execute",
                "component_id": "api",
                "trace_policy": "direct_symbol",
            },
            {
                "design_element_id": "sequence:SC-1:2",
                "design_element_type": "sequence_message",
                "planned_code_target": "apps/api/src/SC-1 api.ts",
                "component_id": "api",
                "trace_policy": "return_behavior",
            },
        ],
        planning_policy=planning,
    )

    by_id = {item["design_element_id"]: item for item in mappings}
    assert by_id["class:SC-1 api"]["planned_code_target"] == "apps/api/src/sc1-api.ts"
    assert (
        by_id["method:SC-1 api.execute"]["planned_code_target"]
        == "apps/api/src/sc1-api.ts#handleSc1Api"
    )
    assert (
        by_id["sequence:SC-1:1"]["planned_code_target"]
        == "apps/api/src/sc1-api.ts#handleSc1Api"
    )
    assert by_id["sequence:SC-1:2"]["planned_code_target"] == "apps/api/src/sc1-api.ts"


def test_legacy_mappings_of_reused_design_nodes_are_dropped() -> None:
    _, base_design, trace = _fixture()
    planning, _ = _policy()
    skeleton = build_component_work_units(
        design_graph=base_design, trace_graph=trace, repo_landscape={"anchors": []}, planning_policy=planning
    )
    api_unit = next(item for item in skeleton if item["component_id"] == "api")
    units = merge_work_unit_updates(
        units=skeleton,
        updates=[
            {
                "unit_id": api_unit["unit_id"],
                "planned_code_targets": [{"path": "apps/api/src/sc1-api.ts", "symbol": "handleSc1Api"}],
            }
        ],
        planning_policy=planning,
    )
    design = deepcopy(base_design)
    api_node = next(node for node in design["nodes"] if node["surface"] == "api")
    # Node names may hold `/`, as Conduit's endpoint names do.
    api_node["name"] = "Update endpoint (PUT /api/articles/:slug)"
    design["nodes"].append(
        {
            "id": "VDN-reused",
            "name": "Reused screen",
            "kind": "ui_interaction",
            "scenario_id": "SC-1",
            "component_id": "web",
            "surface": "ui",
            "disposition": "reuse",
            "requirement_refs": [],
            "contract": "Show the existing screen.",
            "evidence_refs": ["repo:apps/web/src/Screen.tsx#L1@sha256:" + "0" * 64],
            "runtime_binding": {"target": {"path": "apps/web/src/Screen.tsx", "symbol": "Screen"}},
        }
    )
    reused_file = "apps/web/src/Reused screen.tsx"
    mappings = rebind_legacy_mappings_to_work_units(
        units=units,
        design_graph=design,
        legacy_mappings=[
            {"design_element_id": "class:Reused screen", "design_element_type": "class", "planned_code_target": reused_file},
            {
                "design_element_id": "method:Reused screen.execute",
                "design_element_type": "method",
                "planned_code_target": f"{reused_file}#execute",
            },
            {
                "design_element_id": "sequence:sc_1:1",
                "design_element_type": "sequence_message",
                "design_element_name": f"{api_node['id']}->VDN-reused: show()",
                "planned_code_target": f"{reused_file}#show",
                "trace_policy": "direct_symbol",
            },
            {
                # A return message is projected onto the file of the node that returns it.
                "design_element_id": "sequence:sc_1:2",
                "design_element_type": "sequence_message",
                "design_element_name": f"VDN-reused->{api_node['id']}: shown()",
                "planned_code_target": f"{reused_file}#shown",
                "trace_policy": "return_behavior",
            },
            {
                "design_element_id": "sequence:sc_1:3",
                "design_element_type": "sequence_message",
                "design_element_name": f"VDN-reused->{api_node['id']}: save()",
                "planned_code_target": f"apps/api/src/{api_node['name']}.ts#save",
                "trace_policy": "direct_symbol",
            },
            {
                "design_element_id": f"class:{api_node['name']}",
                "design_element_type": "class",
                "planned_code_target": f"apps/api/src/{api_node['name']}.ts",
            },
        ],
        planning_policy=planning,
    )

    # The reused node has no work unit, so its legacy class, method and messages are not traced; the
    # unit's node keeps both mappings, rebound to the unit's real target despite the `/` in its name.
    by_id = {item["design_element_id"]: item for item in mappings}
    assert set(by_id) == {"sequence:sc_1:3", f"class:{api_node['name']}"}
    unit_paths = {target["path"] for unit in units for target in unit["planned_code_targets"]}
    assert all(item["planned_code_target"].split("#")[0] in unit_paths for item in mappings)


def test_requirement_coverage_of_reused_code_and_preconditions_is_read_from_the_graphs() -> None:
    from sdlc_harness.agents.developer.component_plan import (
        mark_existing_code_coverage,
        requirement_existing_coverage,
    )
    from sdlc_harness.agents.validator.plan_review import _component_requirement_coverage_issues

    design = {
        "nodes": [
            {
                "id": "VDN-r",
                "disposition": "reuse",
                "runtime_binding": {"target": {"path": "apps/web/src/Screen.tsx", "symbol": "Screen"}},
            },
            {"id": "VDN-a", "disposition": "add"},
        ]
    }
    trace = {
        "nodes": [
            {"id": "PRE-1", "claim_type": "precondition"},
            {"id": "MF-9", "claim_type": "main_flow"},
        ],
        "edges": [
            {"from": "AC-1", "to": "VDN-r", "kind": "realizes"},
            {"from": "AC-2", "to": "VDN-r", "kind": "realizes"},
            {"from": "AC-2", "to": "VDN-a", "kind": "realizes"},
        ],
    }
    reused = {
        "coverage_kind": "existing_code",
        "existing_design_node_ids": ["VDN-r"],
        "existing_code_targets": ["apps/web/src/Screen.tsx#Screen"],
    }
    assert requirement_existing_coverage("AC-1", design_graph=design, trace_graph=trace) == reused
    assert requirement_existing_coverage("AC-2", design_graph=design, trace_graph=trace) == {}
    assert requirement_existing_coverage("PRE-1", design_graph=design, trace_graph=trace) == {
        "coverage_kind": "precondition"
    }
    assert requirement_existing_coverage("MF-9", design_graph=design, trace_graph=trace) == {}

    rows = [
        {"requirement_id": "AC-1", "content": "a", "planned_code_targets": []},
        {"requirement_id": "AC-2", "content": "b", "planned_code_targets": ["apps/api/src/x.ts#x"]},
    ]
    marked = mark_existing_code_coverage(rows, design_graph=design, trace_graph=trace)
    assert marked[0] == {**rows[0], **reused} and marked[1] == rows[1]

    def issues(coverage: list[dict[str, object]]) -> list[str]:
        return _component_requirement_coverage_issues(
            structured_plan={"requirement_coverage": coverage, "design_mappings": []},
            requirement_graph={"requirements": [{"id": "AC-1", "content": "a"}]},
            design_graph=design,
            trace_graph=trace,
        )

    assert not any("AC-1" in issue for issue in issues([marked[0]]))
    tampered = {**marked[0], "existing_code_targets": ["apps/web/src/Other.tsx#Other"]}
    assert "Requirement AC-1 existing-code coverage does not match the approved Design." in issues([tampered])


def test_legacy_method_keeps_method_symbol_when_target_is_a_typescript_class() -> None:
    _, design, trace = _fixture()
    planning, _ = _policy()
    skeleton = build_component_work_units(
        design_graph=design,
        trace_graph=trace,
        repo_landscape={"anchors": []},
        planning_policy=planning,
    )
    api_unit = next(item for item in skeleton if item["component_id"] == "api")
    units = merge_work_unit_updates(
        units=skeleton,
        updates=[
            {
                "unit_id": api_unit["unit_id"],
                "planned_code_targets": [
                    {
                        "path": "apps/api/src/CulturalHeritage.ts",
                        "symbol": "CulturalHeritage",
                    }
                ],
            }
        ],
        planning_policy=planning,
    )
    mappings = rebind_legacy_mappings_to_work_units(
        units=units,
        design_graph=design,
        legacy_mappings=[
            {
                "design_element_id": "method:SC-1 api.execute",
                "design_element_type": "method",
                "planned_code_target": "apps/api/src/SC-1 api.ts#execute",
                "component_id": "api",
            }
        ],
        planning_policy=planning,
        symbol_kinds={("apps/api/src/CulturalHeritage.ts", "CulturalHeritage"): "class"},
    )

    assert (
        mappings[0]["planned_code_target"]
        == "apps/api/src/CulturalHeritage.ts#CulturalHeritage.execute"
    )


def test_legacy_method_binds_to_a_function_named_like_its_file() -> None:
    _, design, trace = _fixture()
    planning, _ = _policy()
    skeleton = build_component_work_units(
        design_graph=design,
        trace_graph=trace,
        repo_landscape={"anchors": []},
        planning_policy=planning,
    )
    api_unit = next(item for item in skeleton if item["component_id"] == "api")
    units = merge_work_unit_updates(
        units=skeleton,
        updates=[
            {
                "unit_id": api_unit["unit_id"],
                "planned_code_targets": [
                    {"path": "apps/api/src/articlesUpdate.ts", "symbol": "articlesUpdate"}
                ],
            }
        ],
        planning_policy=planning,
    )
    legacy = [
        {
            "design_element_id": "method:SC-1 api.execute",
            "design_element_type": "method",
            "planned_code_target": "apps/api/src/SC-1 api.ts#execute",
            "component_id": "api",
        },
        {
            "design_element_id": "method:SC-1 api.authorPublishesTheEditedArticle",
            "design_element_type": "method",
            "planned_code_target": "apps/api/src/SC-1 api.ts#authorPublishesTheEditedArticle",
            "component_id": "api",
        },
    ]

    for symbol_kinds in (
        {("apps/api/src/articlesUpdate.ts", "articlesUpdate"): "function"},
        None,  # a new file has no repository declaration yet
    ):
        mappings = rebind_legacy_mappings_to_work_units(
            units=units,
            design_graph=design,
            legacy_mappings=legacy,
            planning_policy=planning,
            symbol_kinds=symbol_kinds,
        )
        assert {item["planned_code_target"] for item in mappings} == {
            "apps/api/src/articlesUpdate.ts#articlesUpdate"
        }


def test_legacy_methods_bind_to_their_matching_concrete_targets() -> None:
    _, design, trace = _fixture()
    planning, _ = _policy()
    skeleton = build_component_work_units(
        design_graph=design,
        trace_graph=trace,
        repo_landscape={"anchors": []},
        planning_policy=planning,
    )
    api_unit = next(item for item in skeleton if item["component_id"] == "api")
    units = merge_work_unit_updates(
        units=skeleton,
        updates=[
            {
                "unit_id": api_unit["unit_id"],
                "planned_code_targets": [
                    {
                        "path": "apps/api/src/cultural-heritage.ts",
                        "symbol": "CulturalHeritageEndpoint.submitData",
                    },
                    {
                        "path": "apps/api/src/cultural-heritage.ts",
                        "symbol": "CulturalHeritageEndpoint.confirmOperation",
                    },
                ],
            }
        ],
        planning_policy=planning,
    )
    mappings = rebind_legacy_mappings_to_work_units(
        units=units,
        design_graph=design,
        legacy_mappings=[
            {
                "design_element_id": "method:SC-1 api.submitData",
                "design_element_type": "method",
                "planned_code_target": "apps/api/src/SC-1 api.ts#submitData",
                "component_id": "api",
            },
            {
                "design_element_id": "method:SC-1 api.confirmOperation",
                "design_element_type": "method",
                "planned_code_target": "apps/api/src/SC-1 api.ts#confirmOperation",
                "component_id": "api",
            },
        ],
        planning_policy=planning,
    )

    by_id = {item["design_element_id"]: item for item in mappings}
    assert by_id["method:SC-1 api.submitData"]["planned_code_target"].endswith(
        "#CulturalHeritageEndpoint.submitData"
    )
    assert by_id["method:SC-1 api.confirmOperation"]["planned_code_target"].endswith(
        "#CulturalHeritageEndpoint.confirmOperation"
    )


def test_legacy_rebind_prefers_primary_behavior_targets_over_supporting_targets() -> None:
    planning, _ = _policy()
    mappings = rebind_legacy_mappings_to_work_units(
        units=[
            {
                "unit_id": "WU-WEB",
                "component_id": "web",
                "design_node_ids": ["VDN-WEB"],
                "planned_code_targets": [
                    {
                        "path": "apps/web/src/CulturalHeritageDuplicateNotice.tsx",
                        "symbol": "CulturalHeritageDuplicateNotice",
                    },
                    {
                        "path": "apps/web/src/CulturalHeritageInsertionForm.tsx",
                        "symbol": "CulturalHeritageInsertionForm",
                    },
                ],
            },
            {
                "unit_id": "WU-API",
                "component_id": "api",
                "design_node_ids": ["VDN-API"],
                "planned_code_targets": [
                    {
                        "path": "apps/api/src/cultural-heritage-duplicate-rule.ts",
                        "symbol": "detectCulturalHeritageDuplicate",
                    },
                    {
                        "path": "apps/api/src/cultural-heritage-duplicate.ts",
                        "symbol": "rejectDuplicateCulturalHeritage",
                    },
                    {
                        "path": "packages/contracts/src/cultural-heritage.ts",
                        "symbol": "CulturalHeritageDuplicateCheckResult",
                    },
                ],
            },
        ],
        design_graph={
            "nodes": [
                {
                    "id": "VDN-WEB",
                    "name": "Cultural Heritage Duplicate Rejection Notice",
                },
                {
                    "id": "VDN-API",
                    "name": "Cultural Heritage Duplicate Rejection Endpoint",
                },
            ]
        },
        legacy_mappings=[
            {
                "design_element_id": "method:Cultural Heritage Duplicate Rejection Notice.execute",
                "design_element_type": "method",
                "planned_code_target": (
                    "apps/web/src/Cultural Heritage Duplicate Rejection Notice.tsx#execute"
                ),
                "component_id": "web",
            },
            {
                "design_element_id": "method:Cultural Heritage Duplicate Rejection Endpoint.execute",
                "design_element_type": "method",
                "planned_code_target": (
                    "apps/api/src/Cultural Heritage Duplicate Rejection Endpoint.ts#execute"
                ),
                "component_id": "api",
            },
        ],
        planning_policy=planning,
    )

    by_id = {item["design_element_id"]: item for item in mappings}
    assert by_id[
        "method:Cultural Heritage Duplicate Rejection Notice.execute"
    ]["planned_code_target"] == (
        "apps/web/src/CulturalHeritageDuplicateNotice.tsx#CulturalHeritageDuplicateNotice"
    )
    assert by_id[
        "method:Cultural Heritage Duplicate Rejection Endpoint.execute"
    ]["planned_code_target"] == (
        "apps/api/src/cultural-heritage-duplicate.ts#rejectDuplicateCulturalHeritage"
    )


def test_legacy_rebind_uses_signature_symbol_only_when_work_unit_owns_it() -> None:
    planning, _ = _policy()
    mappings = rebind_legacy_mappings_to_work_units(
        units=[
            {
                "unit_id": "WU-API",
                "component_id": "api",
                "design_node_ids": ["VDN-API"],
                "planned_code_targets": [
                    {
                        "path": "apps/api/src/cultural-heritage.ts",
                        "symbol": "submitCulturalHeritage",
                    },
                    {
                        "path": "apps/api/src/cultural-heritage.ts",
                        "symbol": "confirmCulturalHeritageInsertion",
                    },
                ],
            }
        ],
        design_graph={
            "nodes": [
                {
                    "id": "VDN-API",
                    "name": "Cultural Heritage Insertion Endpoint",
                }
            ]
        },
        legacy_mappings=[
            {
                "design_element_id": (
                    "method:Cultural Heritage Insertion Endpoint."
                    "insertionFormSubmitsCulturalHeritageDataToInsertionEndpoint"
                ),
                "design_element_type": "method",
                "planned_code_target": (
                    "apps/api/src/Cultural Heritage Insertion Endpoint.ts#execute"
                ),
                "component_id": "api",
            },
            {
                "design_element_id": (
                    "method:Cultural Heritage Insertion Endpoint."
                    "operatorConfirmsTheOperationFromTheInsertionForm"
                ),
                "design_element_type": "method",
                "planned_code_target": (
                    "apps/api/src/Cultural Heritage Insertion Endpoint.ts#execute"
                ),
                "component_id": "api",
            },
        ],
        planning_policy=planning,
        signature_entries=[
            {
                "design_element_id": (
                    "method:Cultural Heritage Insertion Endpoint."
                    "insertionFormSubmitsCulturalHeritageDataToInsertionEndpoint"
                ),
                "qualified_name": "submitCulturalHeritage",
            },
            {
                "design_element_id": (
                    "method:Cultural Heritage Insertion Endpoint."
                    "operatorConfirmsTheOperationFromTheInsertionForm"
                ),
                "qualified_name": "confirmCulturalHeritageInsertion",
            },
        ],
    )

    targets = {
        item["design_element_id"]: item["planned_code_target"] for item in mappings
    }
    assert targets[
        "method:Cultural Heritage Insertion Endpoint."
        "insertionFormSubmitsCulturalHeritageDataToInsertionEndpoint"
    ].endswith("#submitCulturalHeritage")
    assert targets[
        "method:Cultural Heritage Insertion Endpoint."
        "operatorConfirmsTheOperationFromTheInsertionForm"
    ].endswith("#confirmCulturalHeritageInsertion")


def test_repair_patch_preserves_required_migration_target_when_omitted() -> None:
    _, design, trace = _fixture()
    planning, _ = _policy()
    skeleton = build_component_work_units(
        design_graph=design,
        trace_graph=trace,
        repo_landscape={"anchors": []},
        planning_policy=planning,
    )
    data_unit = next(item for item in skeleton if item["component_id"] == "database")
    enriched = merge_work_unit_updates(
        units=skeleton,
        updates=[
            {
                "unit_id": data_unit["unit_id"],
                "migration_impact": {
                    "status": "required",
                    "reason": "The approved data model requires a schema change.",
                    "targets": [
                        "packages/db/prisma/migrations/20261027000100_change/migration.sql"
                    ],
                },
            }
        ],
        planning_policy=planning,
    )
    repaired = merge_work_unit_updates(
        units=enriched,
        updates=[
            {
                "unit_id": data_unit["unit_id"],
                "migration_impact": {
                    "status": "required",
                    "reason": "Keep the approved schema change.",
                },
            }
        ],
        planning_policy=planning,
    )

    current = next(item for item in repaired if item["unit_id"] == data_unit["unit_id"])
    assert current["migration_impact"]["targets"] == [
        "packages/db/prisma/migrations/20261027000100_change/migration.sql"
    ]


def test_shared_artifacts_add_harness_owned_serial_dependencies() -> None:
    units = [
        {
            "unit_id": "WU-A",
            "order": 1,
            "scenario_id": "SC-1",
            "component_id": "api",
            "depends_on": [],
            "planned_code_targets": [{"path": "apps/api/src/app.ts"}],
            "test_intents": [],
        },
        {
            "unit_id": "WU-B",
            "order": 2,
            "scenario_id": "SC-2",
            "component_id": "api",
            "depends_on": [],
            "planned_code_targets": [{"path": "apps/api/src/app.ts"}],
            "test_intents": [],
        },
        {
            "unit_id": "WU-C",
            "order": 3,
            "scenario_id": "SC-3",
            "component_id": "web",
            "depends_on": [],
            "planned_code_targets": [{"path": "apps/web/src/Form.tsx"}],
            "test_intents": [
                {"target_paths": ["apps/api/src/app.ts"]},
            ],
        },
    ]

    canonical = canonicalize_work_unit_dependencies(units)
    by_id = {item["unit_id"]: item for item in canonical}

    assert by_id["WU-B"]["depends_on"] == ["WU-A"]
    assert by_id["WU-C"]["depends_on"] == ["WU-B"]
    assert [item["order"] for item in canonical] == [1, 2, 3]


def test_database_barrel_is_updated_by_each_ordered_provider() -> None:
    planning, _ = _policy()
    units = merge_work_unit_updates(
        units=[
            {
                "unit_id": "WU-DATA-1",
                "order": 1,
                "scenario_id": "SC-1",
                "component_id": "database",
                "surfaces": ["data"],
                "depends_on": [],
                "planned_code_targets": [],
                "test_intents": [],
            },
            {
                "unit_id": "WU-DATA-2",
                "order": 2,
                "scenario_id": "SC-2",
                "component_id": "database",
                "surfaces": ["data"],
                "depends_on": ["WU-DATA-1"],
                "planned_code_targets": [],
                "test_intents": [],
            },
        ],
        updates=[
            {
                "unit_id": "WU-DATA-1",
                "planned_code_targets": [
                    {"path": "packages/db/src/cultural-heritage.ts"},
                    {"path": "packages/db/src/index.ts"},
                ],
            },
            {
                "unit_id": "WU-DATA-2",
                "planned_code_targets": [
                    {"path": "packages/db/src/cultural-heritage.ts"},
                    {"path": "packages/db/src/index.ts"},
                ],
            },
        ],
        planning_policy=planning,
    )

    owners = [
        unit["unit_id"]
        for unit in units
        if any(
            target.get("path") == "packages/db/src/index.ts"
            for target in unit["planned_code_targets"]
        )
    ]

    assert owners == ["WU-DATA-1", "WU-DATA-2"]

    canonical = canonicalize_work_unit_dependencies(units)
    by_id = {unit["unit_id"]: unit for unit in canonical}
    assert "WU-DATA-1" in by_id["WU-DATA-2"]["depends_on"]


def test_required_migration_needs_concrete_sql_artifact() -> None:
    model, design, trace = _fixture()
    planning, verification = _policy()
    skeleton = build_component_work_units(
        design_graph=design,
        trace_graph=trace,
        repo_landscape={"anchors": []},
        planning_policy=planning,
    )
    data_unit = next(item for item in skeleton if item["component_id"] == "database")
    units = merge_work_unit_updates(
        units=skeleton,
        updates=[
            {
                "unit_id": data_unit["unit_id"],
                "planned_code_targets": [
                    {"path": "packages/db/prisma/schema.prisma", "symbol": "Heritage"}
                ],
                "test_intents": [
                    {
                        "stage_id": "unit",
                        "intent": "Verify persistence.",
                        "acceptance_refs": data_unit["acceptance_refs"],
                        "target_paths": ["packages/db/src/heritage.test.ts"],
                    }
                ],
                "migration_impact": {
                    "status": "required",
                    "reason": "The approved data model changes.",
                    "targets": ["packages/db/prisma/schema.prisma"],
                },
            }
        ],
        planning_policy=planning,
    )
    structured = {
        "version": COMPONENT_AWARE_IMPLEMENTATION_PLAN_VERSION,
        "inputs": {},
        "work_units": canonicalize_work_unit_dependencies(units),
        "implementation_steps": [],
        "proposed_files": [],
        "design_mappings": [],
        "test_intents": [],
    }
    issues = component_plan_issues(
        structured_plan=structured,
        expected_units=skeleton,
        expected_inputs={},
        planning_policy=planning,
        verification_stage_ids=list(verification.stage_ids),
        design_graph=design,
        trace_graph=trace,
    )

    assert any("no concrete Prisma migration SQL target" in issue for issue in issues)
    assert not any("schema.prisma#Heritage` outside runtime wiring" in issue for issue in issues)


def test_markdown_verification_plan_renders_exact_targets() -> None:
    markdown = _markdown_plan(
        structured={
            "version": COMPONENT_AWARE_IMPLEMENTATION_PLAN_VERSION,
            "verification_stage_ids": ["unit"],
            "test_intents": [
                {
                    "stage_id": "unit",
                    "intent": "Verify the approved behavior.",
                    "target_paths": ["apps/api/src/heritage.test.ts"],
                }
            ],
        },
        requirement_packet="",
        design_artifact="",
    )

    assert "- `apps/api/src/heritage.test.ts`: Verify the approved behavior." in markdown
    assert "- None:" not in markdown


def _graph_with_main_and_branch(contract_version: str) -> tuple[dict[str, object], dict[str, object]]:
    """Main SC-1 UI, an exception SC-3 UI that depends on it, and a SC-3 API node with no edge."""

    payload = json.loads(
        (Path(__file__).parent / "fixtures" / "requirement_v2" / "uc2.json").read_text(encoding="utf-8")
    )
    model = RequirementModelV2.from_dict(payload)
    graph = new_vertical_design_graph(
        run_id=model.run_id,
        snapshot_binding={
            "requirement_digest": "sha256:req",
            "repo_landscape_digest": "sha256:repo",
            "workspace_ref": "run_workspace_v1",
            "base_sha": "abc123",
        },
        contract_version=contract_version,
    )
    scenarios = {item["id"]: item for item in model.scenario_contract["scenarios"]}

    def add(graph, scenario_id, component_id, surface, kind, temp_ref, edges=()):
        contract = scenarios[scenario_id]["surfaces"][surface]
        return apply_designer_delta(
            graph,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {
                    "use_case_id": model.use_case["id"],
                    "scenario_id": scenario_id,
                    "component_id": component_id,
                },
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {surface: "covered"}},
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": temp_ref,
                            "semantic_key": f"{scenario_id}:{component_id}:{surface}",
                            "name": f"{scenario_id} {surface}",
                            "kind": kind,
                            "surface": surface,
                            "disposition": "add",
                            "requirement_refs": contract["requirement_refs"],
                            "evidence_refs": [],
                            "evidence_reason": "New behavior.",
                            "contract": f"Realize {surface} for {scenario_id}.",
                        },
                    },
                    *[{"op": "add_edge", "edge": edge} for edge in edges],
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs=set(),
        )

    graph, main_refs = add(graph, "SC-1", "web", "ui", "ui_interaction", "tmp:main-ui")
    graph, _ = add(
        graph,
        "SC-3",
        "web",
        "ui",
        "ui_interaction",
        "tmp:branch-ui",
        edges=[
            {
                "from": "tmp:branch-ui",
                "to": main_refs["tmp:main-ui"],
                "kind": "depends_on",
                "label": "Branch starts from the main screen",
                "scenario_id": "SC-3",
                "branch_group": "",
                "guard": "",
                "terminal": False,
            }
        ],
    )
    graph, _ = add(graph, "SC-3", "api", "api", "api_contract", "tmp:branch-api")
    return graph, build_vertical_trace_graph(requirement_model=model, design_graph=graph)


def test_branch_units_depend_only_on_their_own_main_surface() -> None:
    planning, _ = _policy()
    graph, trace = _graph_with_main_and_branch(GRAPH_VERSION)
    units = build_component_work_units(
        design_graph=graph,
        trace_graph=trace,
        repo_landscape={"anchors": []},
        planning_policy=planning,
    )
    main_ui = next(u for u in units if u["scenario_id"] == "SC-1")
    branch_ui = next(u for u in units if u["scenario_id"] == "SC-3" and u["component_id"] == "web")
    branch_api = next(u for u in units if u["scenario_id"] == "SC-3" and u["component_id"] == "api")
    assert branch_ui["depends_on"] == [main_ui["unit_id"]]
    assert main_ui["unit_id"] not in branch_api["depends_on"]


def _r9_units() -> tuple[list[dict[str, object]], dict[str, str]]:
    root = Path(__file__).parent / "fixtures" / "plan_v4_design_v2_r9"
    planning, _ = _policy()
    units = build_component_work_units(
        design_graph=json.loads((root / "vertical_design_graph.json").read_text(encoding="utf-8")),
        trace_graph=json.loads((root / "vertical_trace_graph.json").read_text(encoding="utf-8")),
        repo_landscape=json.loads((root / "repo_landscape.json").read_text(encoding="utf-8")),
        planning_policy=planning,
    )
    return units, {u["unit_id"]: f"{u['scenario_id']}/{u['component_id']}" for u in units}


def test_r9_design_v2_units_depend_on_shared_code_entities() -> None:
    units, name = _r9_units()
    deps = {name[u["unit_id"]]: sorted(name[d] for d in u["depends_on"]) for u in units}

    assert deps == {
        "SC-1/database": [],
        "SC-1/api": ["SC-1/database"],
        "SC-1/web": ["SC-1/api"],
        "SC-2/web": ["SC-1/web"],
        "SC-3/database": ["SC-1/database"],
        "SC-3/api": ["SC-1/api", "SC-3/database"],
        "SC-3/web": ["SC-1/web", "SC-2/web", "SC-3/api"],
    }
    assert [name[u["unit_id"]] for u in units] == [
        "SC-1/database",
        "SC-1/api",
        "SC-1/web",
        "SC-2/web",
        "SC-3/database",
        "SC-3/api",
        "SC-3/web",
    ]
    sc3_web = next(u for u in units if name[u["unit_id"]] == "SC-3/web")
    screen = next(
        item
        for item in sc3_web["code_entities"]
        if item["entity"] == "apps/web/src/CulturalHeritageScreen.tsx#CulturalHeritageScreen"
    )
    assert [name[unit_id] for unit_id in screen["unit_ids"]] == ["SC-1/web", "SC-2/web", "SC-3/web"]
    assert len(screen["design_node_ids"]) == 3
    assert canonicalize_work_unit_dependencies(units) == units


def test_r9_planner_slices_follow_vertical_scenario_order() -> None:
    units, name = _r9_units()

    slices, fallback_reason = _scenario_plan_slices(units)

    assert fallback_reason == ""
    assert [scenario_id for scenario_id, _ in slices] == ["SC-1", "SC-2", "SC-3"]
    assert [[name[unit["unit_id"]] for unit in group] for _, group in slices] == [
        ["SC-1/database", "SC-1/api", "SC-1/web"],
        ["SC-2/web"],
        ["SC-3/database", "SC-3/api", "SC-3/web"],
    ]


def test_planner_falls_back_when_scenarios_must_interleave() -> None:
    slices, fallback_reason = _scenario_plan_slices(
        [
            {"unit_id": "A-1", "scenario_id": "SC-A", "order": 1, "depends_on": []},
            {"unit_id": "B-1", "scenario_id": "SC-B", "order": 2, "depends_on": ["A-1"]},
            {"unit_id": "A-2", "scenario_id": "SC-A", "order": 3, "depends_on": ["B-1"]},
        ]
    )

    assert slices == []
    assert "requires interleaved planning" in fallback_reason


def test_r9_planner_calls_one_construction_prompt_per_scenario() -> None:
    from sdlc_harness.agents.developer.planner import DeveloperPlanAgent
    from sdlc_harness.llm.fake import fake_component_aware_implementation_plan

    root = Path(__file__).parent / "fixtures" / "plan_v4_design_v2_r9"
    load = lambda name: json.loads((root / f"{name}.json").read_text(encoding="utf-8"))  # noqa: E731
    planning, verification = _policy()

    class StubClient:
        settings = None

        def __init__(self) -> None:
            self.prompts: list[str] = []

        def complete(self, *, system: str, prompt: str, **_: object) -> str:
            self.prompts.append(prompt)
            return fake_component_aware_implementation_plan(prompt)

    client = StubClient()
    draft = DeveloperPlanAgent(client).plan(
        run_id="run_20261102_100240_755e94d0",
        source_ref="dataset_use_case:eTour:UC1",
        issue_key="UC1",
        requirement_packet="Approved requirement.",
        design_artifact="Approved design.",
        requirement_design_trace={},
        class_graph=load("class_diagram_graph"),
        sequence_graph=load("sequence_diagram_graph"),
        target_repo_path="target",
        target_repo_remote="origin",
        target_base_branch="main",
        planned_branch="feature/test",
        target_files=[],
        requirement_graph={},
        planning_policy=planning,
        verification_policy=verification,
        vertical_design_graph=load("vertical_design_graph"),
        vertical_trace_graph=load("vertical_trace_graph"),
        repo_landscape=load("repo_landscape"),
        component_plan_inputs={},
    )

    assert len(client.prompts) == 3
    assert [
        next(
            scenario
            for scenario in ("SC-1", "SC-2", "SC-3")
            if f"This call plans exactly scenario `{scenario}`" in prompt
        )
        for prompt in client.prompts
    ] == ["SC-1", "SC-2", "SC-3"]
    # Phase 4 Browser QA owns browser tests and their data, so the Plan prompt offers neither.
    assert "qa_test_intents" not in client.prompts[0]
    assert "data_setup" not in client.prompts[0]
    assert "Do not plan browser tests or their test data here" in client.prompts[0]
    assert draft.structured["planning_mode"] == "llm_component_aware_scenario_sliced_v1"
    assert len(draft.structured["work_units"]) == 7


def test_planner_payload_rejects_scalar_test_target_paths_before_canonicalization() -> None:
    raw = json.dumps(
        {
            "scenario_id": "SC-2",
            "summary": "Plan SC-2.",
            "work_unit_updates": [
                {
                    "unit_id": "WU-2",
                    "test_intents": [
                        {
                            "stage_id": "unit",
                            "intent": "Verify cancellation.",
                            "acceptance_refs": ["AC-2"],
                            "target_paths": "apps/web/src/Screen.test.tsx",
                        }
                    ],
                }
            ],
        }
    )

    with pytest.raises(HarnessError) as error:
        _parse_component_plan_payload(
            raw,
            scenario_id="SC-2",
            allowed_unit_ids={"WU-2"},
            required_unit_ids={"WU-2"},
        )

    assert error.value.error_code == "implementation_plan_developer_contract_invalid"
    assert "$.work_unit_updates[0].test_intents[0].target_paths" in error.value.message


def test_planner_payload_rejects_qa_intents_that_phase4_browser_qa_owns() -> None:
    for field, value in (
        (
            "qa_test_intents",
            [
                {
                    "stage_id": "browser_e2e",
                    "intent": "Verify the approved browser flow.",
                    "acceptance_refs": ["AC-1"],
                    "target_paths": ["tests/e2e/sc-1.spec.ts"],
                }
            ],
        ),
        ("remove_qa_test_intents", ["QA-1"]),
    ):
        payload = {
            "scenario_id": "SC-1",
            "summary": "Plan SC-1.",
            "work_unit_updates": [{"unit_id": "WU-1", field: value}],
        }

        with pytest.raises(HarnessError) as error:
            _parse_component_plan_payload(
                json.dumps(payload),
                scenario_id="SC-1",
                allowed_unit_ids={"WU-1"},
                required_unit_ids={"WU-1"},
            )

        assert error.value.error_code == "implementation_plan_developer_contract_invalid"
        assert f"$.work_unit_updates[0].{field} is not part of the Plan" in error.value.message


def test_planner_retries_one_contract_invalid_scenario_output_with_exact_error() -> None:
    from sdlc_harness.agents.developer.planner import DeveloperPlanAgent

    planning, verification = _policy()

    class StubClient:
        settings = None

        def __init__(self) -> None:
            self.prompts: list[str] = []

        def complete(self, *, system: str, prompt: str, **_: object) -> str:
            self.prompts.append(prompt)
            target_paths: object = (
                "apps/web/src/Screen.test.tsx"
                if len(self.prompts) == 1
                else ["apps/web/src/Screen.test.tsx"]
            )
            return json.dumps(
                {
                    "scenario_id": "SC-2",
                    "summary": "Plan SC-2.",
                    "work_unit_updates": [
                        {
                            "unit_id": "WU-2",
                            "test_intents": [
                                {
                                    "stage_id": "unit",
                                    "intent": "Verify cancellation.",
                                    "acceptance_refs": ["AC-2"],
                                    "target_paths": target_paths,
                                }
                            ],
                        }
                    ],
                }
            )

    client = StubClient()
    payload = DeveloperPlanAgent(client)._component_plan_llm(
        run_id="run-test",
        requirement_packet="requirement",
        design_artifact="design",
        units=[
            {
                "unit_id": "WU-2",
                "scenario_id": "SC-2",
                "component_id": "web",
                "design_node_ids": [],
                "requirement_refs": [],
                "acceptance_refs": [],
                "planned_code_targets": [],
                "runtime_bindings": [],
            }
        ],
        vertical_design_graph={},
        vertical_trace_graph={},
        repo_context={},
        planning_policy=planning,
        prompt_directive=None,
        verification_policy=verification,
        signature_targets=[],
        repair_feedback="",
        previous_review={},
        scenario_id="SC-2",
        allowed_unit_ids={"WU-2"},
        required_unit_ids={"WU-2"},
    )

    assert payload["scenario_id"] == "SC-2"
    assert len(client.prompts) == 2
    assert "$.work_unit_updates[0].test_intents[0].target_paths" in client.prompts[1]


def test_qa_test_path_serializes_scenario_units_that_share_browser_spec() -> None:
    units = [
        {
            "unit_id": "WU-1",
            "order": 1,
            "scenario_id": "SC-1",
            "component_id": "web",
            "depends_on": [],
            "planned_code_targets": [],
            "test_intents": [],
            "qa_test_intents": [
                {"target_paths": ["tests/e2e/cultural-heritage.spec.ts"]}
            ],
        },
        {
            "unit_id": "WU-2",
            "order": 2,
            "scenario_id": "SC-2",
            "component_id": "web",
            "depends_on": [],
            "planned_code_targets": [],
            "test_intents": [],
            "qa_test_intents": [
                {"target_paths": ["tests/e2e/cultural-heritage.spec.ts"]}
            ],
        },
    ]

    ordered = canonicalize_work_unit_dependencies(units)

    assert ordered[1]["depends_on"] == ["WU-1"]


def test_r9_code_entities_and_dependencies_are_immutable_for_the_planner() -> None:
    units, _ = _r9_units()
    planning, _ = _policy()
    unit = units[-1]
    merged = merge_work_unit_updates(
        units=units,
        updates=[{"unit_id": unit["unit_id"], "code_entities": [], "depends_on": []}],
        planning_policy=planning,
    )
    current = next(u for u in merged if u["unit_id"] == unit["unit_id"])
    assert current["code_entities"] == unit["code_entities"]
    assert current["depends_on"] == unit["depends_on"]


def test_planner_helpers_do_not_steal_legacy_bindings_from_runtime_targets() -> None:
    from sdlc_harness.agents.developer.planner import _design_mappings

    root = Path(__file__).parent / "fixtures" / "plan_v4_design_v2_r9"
    load = lambda name: json.loads((root / f"{name}.json").read_text(encoding="utf-8"))  # noqa: E731
    units, name = _r9_units()
    planning, _ = _policy()
    with_helpers = deepcopy(units)
    helpers = {
        "SC-1/web": ("apps/web/src/CulturalHeritageScreen.tsx", "getCulturalHeritageDeletionViewState"),
        "SC-2/web": ("apps/web/src/CulturalHeritageScreen.tsx", "getCulturalHeritageCancellationViewState"),
        "SC-3/api": ("apps/api/src/cultural-heritage.ts", "getCulturalHeritageDeletionKey"),
    }
    for unit in with_helpers:
        if name[unit["unit_id"]] in helpers:
            path, symbol = helpers[name[unit["unit_id"]]]
            unit["planned_code_targets"].append({"path": path, "symbol": symbol, "action": "create_or_update"})
    base = _design_mappings(
        class_graph=load("class_diagram_graph"),
        sequence_graph=load("sequence_diagram_graph"),
        target_files=[],
        target_repo_path="target",
        requirement_design_trace={},
        planning_policy=planning,
    )

    def bound(candidate_units: list[dict[str, object]]) -> dict[str, str]:
        return {
            str(item.get("design_element_id")): str(item.get("planned_code_target"))
            for item in rebind_legacy_mappings_to_work_units(
                units=candidate_units,
                design_graph=load("vertical_design_graph"),
                legacy_mappings=base,
                planning_policy=planning,
            )
        }

    assert bound(with_helpers) == bound(units)
    assert not any("ViewState" in target or "DeletionKey" in target for target in bound(with_helpers).values())


def test_repair_that_removes_a_target_rebinds_legacy_mappings_to_final_units() -> None:
    from sdlc_harness.agents.developer.planner import DeveloperPlanAgent
    from sdlc_harness.agents.developer.planner import ImplementationPlanDraft

    root = Path(__file__).parent / "fixtures" / "plan_v4_design_v2_r9"
    load = lambda name: json.loads((root / f"{name}.json").read_text(encoding="utf-8"))  # noqa: E731
    units, name = _r9_units()
    planning, verification = _policy()
    sc3_api = next(u for u in units if name[u["unit_id"]] == "SC-3/api")
    extra = {"path": "apps/api/src/etour-client.ts", "symbol": "deleteCulturalHeritage", "action": "create_or_update"}
    previous_units = deepcopy(units)
    next(u for u in previous_units if u["unit_id"] == sc3_api["unit_id"])["planned_code_targets"].append(extra)

    class StubClient:
        settings = None

        def __init__(self) -> None:
            self.prompts: list[str] = []

        def complete(self, *, system: str, prompt: str, **_: object) -> str:
            self.prompts.append(prompt)
            return json.dumps(
                {
                    "summary": "Remove the unapproved client file.",
                    "repo_evidence": ["NEW_REPAIR_EVIDENCE"],
                    "work_unit_updates": [
                        {
                            "unit_id": sc3_api["unit_id"],
                            "remove_planned_code_targets": [
                                {"path": extra["path"], "symbol": extra["symbol"]}
                            ],
                        }
                    ],
                }
            )

    client = StubClient()
    draft = DeveloperPlanAgent(client).repair_plan(
        previous_draft=ImplementationPlanDraft(
            markdown="",
            structured={
                "work_units": previous_units,
                "implementation_signature_contract": {},
                "repo_evidence": ["PRESERVED_PLAN_EVIDENCE"],
            },
        ),
        review_report={"ok": False, "affected_unit_ids": [sc3_api["unit_id"]]},
        developer_feedback="Remove the unapproved support target.",
        iteration=1,
        run_id="run_20261102_100240_755e94d0",
        source_ref="dataset_use_case:eTour:UC1",
        issue_key="UC1",
        requirement_packet="Approved requirement.",
        design_artifact="Approved design.",
        requirement_design_trace={},
        class_graph=load("class_diagram_graph"),
        sequence_graph=load("sequence_diagram_graph"),
        target_repo_path="target",
        target_repo_remote="origin",
        target_base_branch="main",
        planned_branch="feature/test",
        target_files=[],
        requirement_graph={},
        planning_policy=planning,
        verification_policy=verification,
        vertical_design_graph=load("vertical_design_graph"),
        vertical_trace_graph=load("vertical_trace_graph"),
        repo_landscape=load("repo_landscape"),
        component_plan_inputs={},
    )

    repaired = next(u for u in draft.structured["work_units"] if u["unit_id"] == sc3_api["unit_id"])
    prompt_units = json.loads(
        client.prompts[0]
        .split("Harness-owned work units:\n", 1)[1]
        .split("\nPrior scenario plan context", 1)[0]
    )
    assert [unit["unit_id"] for unit in prompt_units] == [sc3_api["unit_id"]]
    assert draft.structured["repo_evidence"] == [
        "PRESERVED_PLAN_EVIDENCE",
        "NEW_REPAIR_EVIDENCE",
    ]
    assert extra["path"] not in {t["path"] for t in repaired["planned_code_targets"]}
    assert not any(
        extra["path"] in str(item.get("planned_code_target") or "")
        for item in draft.structured["design_mappings"]
    )


def test_planner_removes_its_own_targets_but_not_runtime_targets() -> None:
    planning, _ = _policy()
    unit = {
        "unit_id": "WU-A",
        "order": 1,
        "scenario_id": "SC-1",
        "component_id": "web",
        "surfaces": ["ui"],
        "depends_on": [],
        "planned_code_targets": [
            {"path": "apps/web/src/Screen.tsx", "symbol": "Screen"},
            {"path": "apps/web/src/AppShell.tsx", "symbol": "AppShell"},
            {"path": "apps/web/src/main.tsx", "symbol": "main"},
        ],
        "runtime_bindings": [
            {
                "target": {"path": "apps/web/src/Screen.tsx", "symbol": "Screen"},
                "attachment": {"owner_path": "apps/web/src/AppShell.tsx", "owner_symbol": "AppShell"},
            }
        ],
        "test_intents": [],
    }
    merged = merge_work_unit_updates(
        units=[unit],
        updates=[
            {
                "unit_id": "WU-A",
                "remove_planned_code_targets": [
                    {"path": "apps/web/src/main.tsx", "symbol": "main"},
                    {"path": "apps/web/src/Screen.tsx", "symbol": "Screen"},
                    {"path": "apps/web/src/AppShell.tsx", "symbol": "AppShell"},
                ],
            }
        ],
        planning_policy=planning,
    )
    assert {(t["path"], t["symbol"]) for t in merged[0]["planned_code_targets"]} == {
        ("apps/web/src/Screen.tsx", "Screen"),
        ("apps/web/src/AppShell.tsx", "AppShell"),
    }


def test_dependency_cycle_reports_only_the_looping_units() -> None:
    units = [
        {"unit_id": "WU-A", "depends_on": ["WU-B"]},
        {"unit_id": "WU-B", "depends_on": ["WU-A"]},
        {"unit_id": "WU-C", "depends_on": ["WU-A"]},
        {"unit_id": "WU-D", "depends_on": []},
    ]
    with pytest.raises(HarnessError) as error:
        _topological_order(units)
    assert error.value.error_code == "implementation_plan_dependency_cycle"
    assert "[['WU-A', 'WU-B']]" in error.value.message


def test_r9_write_scope_lists_runtime_wired_files_for_the_prompt() -> None:
    from sdlc_harness.agents.developer.component_plan import unit_write_scope
    from sdlc_harness.agents.developer.planner import _units_for_prompt

    units, name = _r9_units()
    planning, _ = _policy()
    by_name = {name[u["unit_id"]]: u for u in units}

    api = unit_write_scope(by_name["SC-3/api"], planning)
    assert api["files"] == [
        "apps/api/src/app.ts",
        "apps/api/src/cultural-heritage-routes.ts",
        "apps/api/src/cultural-heritage.ts",
    ]
    assert any("contracts" in item for item in api["also_allowed"])
    web = unit_write_scope(by_name["SC-1/web"], planning)["also_allowed"]
    assert any("stylesheets" in item for item in web)
    assert not any("contracts" in item for item in web)
    assert any("prisma" in item for item in unit_write_scope(by_name["SC-1/database"], planning)["also_allowed"])
    prompt_units = _units_for_prompt(units, planning)
    assert all("write_scope" in item and "surface_contracts" not in item for item in prompt_units)


def _r9_rule_issues(
    units: list[dict[str, object]],
    expected: list[dict[str, object]],
    *,
    without_browser: bool = False,
    inputs: dict[str, object] | None = None,
    design: dict[str, object] | None = None,
) -> list[str]:
    root = Path(__file__).parent / "fixtures" / "plan_v4_design_v2_r9"
    design = design or json.loads((root / "vertical_design_graph.json").read_text(encoding="utf-8"))
    trace = json.loads((root / "vertical_trace_graph.json").read_text(encoding="utf-8"))
    planning, verification = _policy()
    projections = component_plan_projections(
        units=units, design_graph=design, requirement_graph={}, legacy_mappings=[], planning_policy=planning
    )
    return component_plan_issues(
        structured_plan={
            "version": COMPONENT_AWARE_IMPLEMENTATION_PLAN_VERSION,
            "inputs": inputs or {},
            "work_units": units,
            **projections,
        },
        expected_units=expected,
        expected_inputs=inputs or {},
        planning_policy=planning,
        verification_stage_ids=[
            stage for stage in verification.stage_ids if not (without_browser and stage == "browser_e2e")
        ],
        design_graph=design,
        trace_graph=trace,
    )


def test_r9_shared_contract_is_required_only_for_a_new_endpoint_the_web_calls() -> None:
    units, _ = _r9_units()
    message = "Cross-boundary Web/API work requires an approved shared contract target from the repository profile."
    # eTour adds the endpoint its screen calls, so the Plan must add a shared contract.
    assert message in _r9_rule_issues(units, units)
    root = Path(__file__).parent / "fixtures" / "plan_v4_design_v2_r9"
    design = json.loads((root / "vertical_design_graph.json").read_text(encoding="utf-8"))
    for node in design["nodes"]:
        if node.get("surface") == "api":
            node["disposition"] = "modify"
    # Changing an existing endpoint may reuse its contract; the semantic review judges that case.
    assert message not in _r9_rule_issues(units, units, design=design)


def test_scenario_path_check_skips_a_surface_the_design_declares_not_exercised() -> None:
    from sdlc_harness.agents.developer.component_plan import _structural_plan_issues

    design = {
        "nodes": [
            {
                "id": "VDN-api",
                "scenario_id": "SC-6",
                "surface": "api",
                "disposition": "reuse",
                "runtime_binding": {"runtime_kind": "api_route"},
            }
        ],
        "edges": [],
    }
    trace = {
        "nodes": [
            {"kind": "surface_requirement", "status": "required", "scenario_id": "SC-6", "surface": surface}
            for surface in ("api", "data")
        ]
    }
    message = "Scenario SC-6 has no connected runtime work-unit path; uncovered surfaces: ['data']."
    assert message in _structural_plan_issues(units=[], design_graph=design, trace_graph=trace)
    design["surface_not_exercised"] = [{"scenario_id": "SC-6", "surface": "data"}]
    assert _structural_plan_issues(units=[], design_graph=design, trace_graph=trace) == []


def test_r9_existing_tests_of_unit_files_are_harness_owned_writable_and_ordered() -> None:
    from sdlc_harness.agents.developer.component_plan import (
        attach_existing_test_paths,
        canonicalize_work_unit_dependencies,
        unit_write_scope,
    )

    units, name = _r9_units()
    planning, _ = _policy()
    by_name = {name[u["unit_id"]]: u for u in units}
    web_file = unit_write_scope(by_name["SC-1/web"], planning)["files"][0]
    test_path = web_file.rsplit(".", 1)[0] + ".test.tsx"
    facts = [{"path": web_file, "tests": [test_path, "apps/api/src/not-a-test.ts"]}]
    inputs = {"repo_target_tests": facts}

    attached = attach_existing_test_paths(units, facts, planning)
    owners = [u for u in attached if web_file in unit_write_scope(u, planning).get("files", [])]
    assert owners and all(u["existing_test_paths"] == [test_path] for u in owners)
    assert all("existing_test_paths" not in u for u in attached if u not in owners)
    projections = component_plan_projections(
        units=attached, design_graph={"nodes": []}, requirement_graph={}, legacy_mappings=[], planning_policy=planning
    )
    assert test_path in {item["path"] for item in projections["proposed_files"]}
    # Units sharing an existing test run in order, so their Developers never write it concurrently.
    ordered = canonicalize_work_unit_dependencies(attached)
    owner_ids = [u["unit_id"] for u in sorted(owners, key=lambda u: u["order"])]
    by_id = {u["unit_id"]: u for u in ordered}
    for earlier, later in zip(owner_ids, owner_ids[1:]):
        assert earlier in by_id[later]["depends_on"]

    # The rule review recomputes the Harness-owned list from the plan inputs.
    issues = _r9_rule_issues(ordered, units, inputs=inputs)
    assert not any("existing_test_paths" in issue for issue in issues)
    assert "Compatibility proposed files do not match work-unit targets." not in issues
    owner_set = {u["unit_id"] for u in owners}
    tampered = [
        {key: value for key, value in u.items() if key != "existing_test_paths"} if u["unit_id"] in owner_set else u
        for u in ordered
    ]
    assert any(
        "existing_test_paths do not match the repository tests of its files" in issue
        for issue in _r9_rule_issues(tampered, units, inputs=inputs)
    )


def test_r9_later_units_reuse_the_attachment_an_earlier_unit_wired() -> None:
    from sdlc_harness.agents.developer.component_plan import unit_write_scope

    units, name = _r9_units()
    planning, _ = _policy()
    by_name = {name[u["unit_id"]]: u for u in units}
    paths = {key: {t["path"] for t in unit["planned_code_targets"]} for key, unit in by_name.items()}

    assert "apps/web/src/AppShell.tsx" in paths["SC-1/web"]
    # SC-2 attaches a new symbol (cancel-deletion) to AppShell, so it still wires AppShell itself.
    assert "apps/web/src/AppShell.tsx" in paths["SC-2/web"]
    assert "apps/web/src/AppShell.tsx" not in paths["SC-3/web"]
    assert "apps/api/src/app.ts" not in paths["SC-3/api"]
    assert "packages/db/src/client.ts" not in paths["SC-3/database"]
    screen = next(
        b for b in by_name["SC-3/web"]["runtime_bindings"] if b["target"]["symbol"] == "CulturalHeritageScreen"
    )
    assert screen["attachment_wired_by"] == by_name["SC-1/web"]["unit_id"]
    assert "apps/web/src/AppShell.tsx" in unit_write_scope(by_name["SC-3/web"], planning)["files"]

    sc3_web = by_name["SC-3/web"]["unit_id"]
    shell = {"path": "apps/web/src/AppShell.tsx", "symbol": "AppShell"}
    added = merge_work_unit_updates(
        units=units, updates=[{"unit_id": sc3_web, "planned_code_targets": [shell]}], planning_policy=planning
    )
    assert shell["path"] in {t["path"] for t in next(u for u in added if u["unit_id"] == sc3_web)["planned_code_targets"]}
    removed = merge_work_unit_updates(
        units=added, updates=[{"unit_id": sc3_web, "remove_planned_code_targets": [shell]}], planning_policy=planning
    )
    assert shell["path"] not in {
        t["path"] for t in next(u for u in removed if u["unit_id"] == sc3_web)["planned_code_targets"]
    }
    assert not any("omits runtime wiring target" in issue for issue in _r9_rule_issues(removed, units))


def test_r9_ui_obligations_belong_to_browser_qa_or_must_be_tested_or_declared_unverified() -> None:
    units, name = _r9_units()
    planning, _ = _policy()
    by_name = {name[u["unit_id"]]: u for u in units}
    obligations = {key: [item["id"] for item in unit.get("ui_obligations", [])] for key, unit in by_name.items()}

    assert not obligations["SC-1/api"] and not obligations["SC-1/database"]
    sc1 = obligations["SC-1/web"]
    assert "VDN-e05e8071615706e0:validation.1" in sc1
    assert "VDN-e05e8071615706e0:state.loading" in sc1
    assert "VDN-e05e8071615706e0:runtime_input.culturalHeritageRecords" in sc1
    assert "VDN-e05e8071615706e0:runtime_input.agencyOperatorSession" in sc1
    # States another scenario owns (not_applicable) are not obligations of this unit.
    assert not any(":state." in item for item in obligations["SC-2/web"])
    for kind in ("accessibility.1", "focus_flow.1", "focus_policy.1", "responsive.1"):
        assert f"VDN-e05e8071615706e0:{kind}" in sc1

    unit_id = by_name["SC-1/web"]["unit_id"]
    test = {
        "stage_id": "unit",
        "intent": "Pure helpers decide the screen states.",
        "acceptance_refs": by_name["SC-1/web"]["acceptance_refs"],
        "target_paths": ["apps/web/src/CulturalHeritageScreen.test.ts"],
        "obligation_refs": sc1[:-1],
    }
    partial = merge_work_unit_updates(
        units=units, updates=[{"unit_id": unit_id, "test_intents": [test]}], planning_policy=planning
    )
    # Phase 4 Browser QA covers every UI obligation, so a unit test may observe only part of them.
    issues = _r9_rule_issues(partial, units)
    assert not any(f"{unit_id} leaves UI obligations" in issue for issue in issues)
    assert not any(f"{unit_id} omits acceptance test coverage" in issue for issue in issues)
    # Without a browser stage every obligation must be tested or declared unverified.
    issues = _r9_rule_issues(partial, units, without_browser=True)
    assert any(f"{unit_id} leaves UI obligations" in issue and sc1[-1] in issue for issue in issues)

    complete = merge_work_unit_updates(
        units=partial,
        updates=[
            {
                "unit_id": unit_id,
                "unverified_obligations": [
                    {"id": sc1[-1], "reason": "Needs a DOM; no active stage renders it."},
                    {"id": "VDN-unknown:state.ready", "reason": "typo"},
                ],
            }
        ],
        planning_policy=planning,
    )
    issues = _r9_rule_issues(complete, units, without_browser=True)
    assert not any(f"{unit_id} leaves UI obligations neither tested" in issue for issue in issues)
    assert any(f"{unit_id} references unknown UI obligations" in issue for issue in issues)
    issues = _r9_rule_issues(complete, units)
    assert any(f"{unit_id} references unknown UI obligations" in issue for issue in issues)
    # The active suite has browser_e2e: an obligation may not be declared unverified.
    assert any(f"{unit_id} declares UI obligations unverified while browser QA is active" in issue for issue in issues)
    merged = next(u for u in complete if u["unit_id"] == unit_id)
    assert merged["test_intents"][0]["obligation_refs"] == sorted(sc1[:-1])
    assert merged["ui_obligations"] == by_name["SC-1/web"]["ui_obligations"]


def test_repair_re_signs_only_targets_of_the_cited_units() -> None:
    from sdlc_harness.agents.developer.planner import DeveloperPlanAgent
    from sdlc_harness.agents.developer.planner import ImplementationPlanDraft

    root = Path(__file__).parent / "fixtures" / "plan_v4_design_v2_r9"
    load = lambda name: json.loads((root / f"{name}.json").read_text(encoding="utf-8"))  # noqa: E731
    units, name = _r9_units()
    planning, verification = _policy()
    sc3_api = next(u for u in units if name[u["unit_id"]] == "SC-3/api")

    class StubClient:
        settings = None

        def complete(self, *, system: str, prompt: str, **_: object) -> str:
            section = prompt.split("Harness-owned signature targets:\n", 1)[1].split("\nHarness-owned work units:", 1)[0]
            entries = [
                {**target, "parameters": [], "type_parameters": [], "return_type": "void"}
                for target in json.loads(section)
            ]
            return json.dumps(
                {
                    "summary": "Re-sign everything.",
                    "work_unit_updates": [{"unit_id": sc3_api["unit_id"]}],
                    "implementation_signature_contract": {"entries": entries},
                }
            )

    draft = DeveloperPlanAgent(StubClient()).repair_plan(
        previous_draft=ImplementationPlanDraft(
            markdown="",
            structured={"work_units": deepcopy(units), "implementation_signature_contract": {}},
        ),
        review_report={"ok": False, "affected_unit_ids": [sc3_api["unit_id"]]},
        developer_feedback="Fix the implementation signature of the SC-3 API unit.",
        iteration=1,
        run_id="run_20261102_100240_755e94d0",
        source_ref="dataset_use_case:eTour:UC1",
        issue_key="UC1",
        requirement_packet="Approved requirement.",
        design_artifact="Approved design.",
        requirement_design_trace={},
        class_graph=load("class_diagram_graph"),
        sequence_graph=load("sequence_diagram_graph"),
        target_repo_path="target",
        target_repo_remote="origin",
        target_base_branch="main",
        planned_branch="feature/test",
        target_files=[],
        requirement_graph={},
        planning_policy=planning,
        verification_policy=verification,
        vertical_design_graph=load("vertical_design_graph"),
        vertical_trace_graph=load("vertical_trace_graph"),
        repo_landscape=load("repo_landscape"),
        component_plan_inputs={},
    )

    signed = {entry["source_path"] for entry in draft.structured["implementation_signature_contract"]["entries"]}
    assert signed
    assert signed <= {target["path"] for target in sc3_api["planned_code_targets"]}


def test_repair_patch_adds_tests_and_drops_only_named_ids() -> None:
    from sdlc_harness.agents.developer.component_plan import test_intent_id
    from sdlc_harness.agents.developer.planner import _units_for_prompt

    units, name = _r9_units()
    planning, _ = _policy()
    unit_id = next(u["unit_id"] for u in units if name[u["unit_id"]] == "SC-1/api")
    first = {"stage_id": "unit", "intent": "Route returns 204.", "acceptance_refs": ["AC-1"], "target_paths": ["apps/api/src/cultural-heritage-routes.test.ts"]}
    second = {**first, "intent": "Route returns 409 without confirmation."}
    drafted = merge_work_unit_updates(
        units=units,
        updates=[{"unit_id": unit_id, "test_intents": [first, second], "unverified_obligations": [{"id": "X:focus_flow.1", "reason": "needs a DOM"}]}],
        planning_policy=planning,
    )
    shown = next(u for u in _units_for_prompt(drafted, planning) if u["unit_id"] == unit_id)["test_intents"]
    assert [item["id"] for item in shown] == [test_intent_id(first), test_intent_id(second)]

    third = {**first, "intent": "Route returns 401 without a session."}
    repaired = merge_work_unit_updates(
        units=drafted,
        updates=[
            {
                "unit_id": unit_id,
                "test_intents": [third],
                "remove_test_intents": [test_intent_id(second)],
                "unverified_obligations": [{"id": "X:responsive.1", "reason": "needs a viewport"}],
            }
        ],
        planning_policy=planning,
    )
    unit = next(u for u in repaired if u["unit_id"] == unit_id)
    assert [item["intent"] for item in unit["test_intents"]] == [first["intent"], third["intent"]]
    assert [item["id"] for item in unit["unverified_obligations"]] == ["X:focus_flow.1", "X:responsive.1"]
