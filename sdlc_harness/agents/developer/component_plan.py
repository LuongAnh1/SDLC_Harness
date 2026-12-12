"""Deterministic component-aware implementation plan contract for Phase 3."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from ...core import run_state
from ...core.errors import HarnessError
from ...profiles import (
    COMPONENT_AWARE_PROFILED_IMPLEMENTATION_PLAN_VERSION,
    DEVELOPER_INTENT_STAGE_OWNER,
    QA_INTENT_STAGE_OWNER,
    PlanningPathPolicy,
)
from ...profiles.runtime_config import runtime_config_impact_issues
from ...profiles.planning import DATABASE_SCHEMA_ROOT
from ..designer.graph import GRAPH_VERSION, validate_vertical_design_graph
from ..validator.vertical_trace import validate_vertical_trace_graph
from ...core.coerce import dict_items as _dicts, string_items as _strings


IMPLEMENTATION_PLAN_CONTRACT_STATE_KEY = run_state.IMPLEMENTATION_PLAN_CONTRACT_STATE_KEY
COMPONENT_AWARE_IMPLEMENTATION_PLAN_VERSION = (
    COMPONENT_AWARE_PROFILED_IMPLEMENTATION_PLAN_VERSION
)

_ACTIONABLE_DISPOSITIONS = {"add", "modify"}
_FORWARD_DEPENDENCY_KINDS = {"calls", "reads", "writes", "depends_on", "realized_by"}
_REVERSE_DEPENDENCY_KINDS = {"returns"}
_TYPESCRIPT_SHARED_CONTRACT_BARREL = "packages/contracts/src/index.ts"
_TYPESCRIPT_DATABASE_SOURCE_ROOT = "packages/db/src/"
_TYPESCRIPT_DATABASE_BARREL = "packages/db/src/index.ts"
_IMMUTABLE_UNIT_FIELDS = {
    "unit_id",
    "order",
    "scenario_id",
    "component_id",
    "surfaces",
    "design_node_ids",
    "design_edge_ids",
    "requirement_refs",
    "acceptance_refs",
    "depends_on",
    "runtime_bindings",
    "boundary_contracts",
    "surface_contracts",
    "code_entities",
    "ui_obligations",
}


def build_component_work_units(
    *,
    design_graph: dict[str, object],
    trace_graph: dict[str, object],
    repo_landscape: dict[str, object],
    planning_policy: PlanningPathPolicy,
) -> list[dict[str, object]]:
    """Build stable scenario/component units from approved Vertical Design nodes."""

    run_id = str(design_graph.get("run_id") or "")
    validate_vertical_design_graph(design_graph, expected_run_id=run_id)
    trace_binding = _dict(trace_graph.get("binding"))
    validate_vertical_trace_graph(
        trace_graph,
        expected_run_id=run_id,
        expected_requirement_digest=str(trace_binding.get("requirement_digest") or ""),
        expected_design_digest=str(design_graph.get("artifact_digest") or ""),
    )

    allowed_components = {str(item[0]) for item in planning_policy.component_roots}
    nodes = {str(item.get("id") or ""): item for item in _dicts(design_graph.get("nodes"))}
    grouped: dict[tuple[str, str], list[dict[str, object]]] = {}
    for node in nodes.values():
        if str(node.get("disposition") or "") not in _ACTIONABLE_DISPOSITIONS:
            continue
        scenario_id = str(node.get("scenario_id") or "").strip()
        component_id = str(node.get("component_id") or "").strip()
        if not scenario_id or component_id not in allowed_components:
            raise HarnessError(
                "implementation_plan_component_invalid",
                f"Actionable Design node {node.get('id')} has unsupported component `{component_id}`.",
                run_id=run_id,
            )
        grouped.setdefault((scenario_id, component_id), []).append(node)

    trace_nodes = {str(item.get("id") or ""): item for item in _dicts(trace_graph.get("nodes"))}
    acceptance_by_design: dict[str, set[str]] = {}
    for edge in _dicts(trace_graph.get("edges")):
        if str(edge.get("kind") or "") != "realizes":
            continue
        source = str(edge.get("from") or "")
        target = str(edge.get("to") or "")
        if str(_dict(trace_nodes.get(source)).get("kind") or "") == "acceptance_criterion" and target in nodes:
            acceptance_by_design.setdefault(target, set()).add(source)

    entity_graph = str(design_graph.get("schema_version") or "") == GRAPH_VERSION
    units: list[dict[str, object]] = []
    unit_by_node: dict[str, str] = {}
    for (scenario_id, component_id), group_nodes in sorted(grouped.items()):
        node_ids = sorted(str(item.get("id") or "") for item in group_nodes)
        unit_id = _unit_id(scenario_id=scenario_id, component_id=component_id, node_ids=node_ids)
        for node_id in node_ids:
            unit_by_node[node_id] = unit_id
        requirement_refs = sorted(
            {
                ref
                for node in group_nodes
                for ref in _strings(node.get("requirement_refs"))
            }
        )
        acceptance_refs = sorted(
            {
                ref
                for node_id in node_ids
                for ref in acceptance_by_design.get(node_id, set())
            }
        )
        evidence_refs = sorted(
            {
                ref
                for node in group_nodes
                for ref in [
                    *_strings(node.get("evidence_refs")),
                    *_strings(_dict(node.get("runtime_binding")).get("evidence_refs")),
                ]
            }
        )
        seeded_targets: list[dict[str, object]] = []
        seen_targets: set[tuple[str, str]] = set()
        runtime_bindings: list[dict[str, object]] = []
        for node in group_nodes:
            binding = _dict(node.get("runtime_binding"))
            if not binding:
                continue
            target = _dict(binding.get("target"))
            attachment = _dict(binding.get("attachment"))
            target_path = planning_policy.normalize_editable_path(target.get("path"))
            target_symbol = str(target.get("symbol") or "").strip()
            target_key = (target_path, target_symbol)
            if target_path and target_key not in seen_targets:
                seen_targets.add(target_key)
                seeded_targets.append(
                    {"path": target_path, "symbol": target_symbol, "action": "create_or_update"}
                )
            owner_path = str(attachment.get("owner_path") or "").strip()
            owner_symbol = str(attachment.get("owner_symbol") or "").strip()
            if owner_path:
                normalized_owner = planning_policy.normalize_editable_path(owner_path)
                owner_key = (normalized_owner, owner_symbol)
                if normalized_owner and owner_key not in seen_targets:
                    seen_targets.add(owner_key)
                    seeded_targets.append(
                        {"path": normalized_owner, "symbol": owner_symbol, "action": "create_or_update"}
                    )
            runtime_bindings.append(
                {
                    "design_node_id": str(node.get("id") or ""),
                    "runtime_kind": str(binding.get("runtime_kind") or ""),
                    "target": target,
                    "attachment": attachment,
                }
            )
        surfaces = sorted({str(item.get("surface") or "") for item in group_nodes if item.get("surface")})
        surface_contracts = [
            {
                "design_node_id": str(node.get("id") or ""),
                "surface": str(node.get("surface") or ""),
                "surface_contract": _dict(node.get("surface_contract")),
            }
            for node in group_nodes
        ]
        unit: dict[str, object] = {
            "unit_id": unit_id,
            "order": 0,
            "scenario_id": scenario_id,
            "component_id": component_id,
            "surfaces": surfaces,
            "title": f"Implement {component_id} changes for {scenario_id}",
            "objective": " ".join(str(item.get("contract") or "").strip() for item in group_nodes).strip(),
            "design_node_ids": node_ids,
            "design_edge_ids": [],
            "requirement_refs": requirement_refs,
            "acceptance_refs": acceptance_refs,
            "depends_on": [],
            "planned_code_targets": seeded_targets,
            "test_intents": [],
            "qa_test_intents": [],
            "repo_evidence_refs": evidence_refs,
            "runtime_bindings": runtime_bindings,
            "boundary_contracts": [],
            "surface_contracts": surface_contracts,
        }
        obligations = [row for node in group_nodes for row in _ui_obligations(node)] if entity_graph else []
        if obligations:
            unit["ui_obligations"] = obligations
        if "data" in surfaces:
            intents = sorted(
                {
                    str(_dict(item.get("surface_contract")).get("migration_intent") or "").strip()
                    for item in group_nodes
                    if str(item.get("surface") or "") == "data"
                    and str(_dict(item.get("surface_contract")).get("migration_intent") or "").strip()
                }
            )
            unit["migration_impact"] = {
                "status": "",
                "design_intent": "; ".join(intents),
                "reason": "",
                "targets": [],
            }
        units.append(unit)

    units_by_id = {str(item["unit_id"]): item for item in units}
    scenario_rank = _scenario_rank(trace_graph)
    scenario_kinds = {
        str(item.get("id") or ""): str(item.get("scenario_kind") or "")
        for item in _dicts(trace_graph.get("nodes"))
        if str(item.get("kind") or "") == "scenario"
    }
    for edge in _dicts(design_graph.get("edges")):
        source_node = str(edge.get("from") or "")
        target_node = str(edge.get("to") or "")
        source_unit = unit_by_node.get(source_node, "")
        target_unit = unit_by_node.get(target_node, "")
        edge_id = str(edge.get("id") or "")
        for unit_id in {source_unit, target_unit} - {""}:
            edge_ids = units_by_id[unit_id]["design_edge_ids"]
            if isinstance(edge_ids, list) and edge_id and edge_id not in edge_ids:
                edge_ids.append(edge_id)
            boundary = _dict(edge.get("boundary_contract"))
            if boundary:
                contracts = units_by_id[unit_id].get("boundary_contracts")
                if isinstance(contracts, list):
                    contracts.append(
                        {
                            "design_edge_id": edge_id,
                            "from": source_node,
                            "to": target_node,
                            **boundary,
                        }
                    )
        branch_scenario = str(_dict(nodes.get(source_node)).get("scenario_id") or "")
        main_scenario = str(_dict(nodes.get(target_node)).get("scenario_id") or "")
        if (
            str(edge.get("kind") or "") == "depends_on"
            and source_unit
            and not target_unit
            and branch_scenario != main_scenario
            and scenario_kinds.get(branch_scenario) in {"alternative", "exception"}
            and scenario_kinds.get(main_scenario) == "main"
        ):
            # The branch builds on main-scenario code it only reuses: no shared file links the two, so
            # the Harness still orders the branch after every work unit of its main scenario.
            refs = units_by_id[source_unit]["depends_on"]
            for candidate in units:
                candidate_id = str(candidate.get("unit_id") or "")
                if (
                    isinstance(refs, list)
                    and str(candidate.get("scenario_id") or "") == main_scenario
                    and candidate_id != source_unit
                    and candidate_id not in refs
                ):
                    refs.append(candidate_id)
        if not source_unit or not target_unit or source_unit == target_unit:
            continue
        kind = str(edge.get("kind") or "")
        dependency = ""
        dependent = ""
        if kind in _FORWARD_DEPENDENCY_KINDS:
            dependent, dependency = source_unit, target_unit
        elif kind in _REVERSE_DEPENDENCY_KINDS:
            dependent, dependency = target_unit, source_unit
        if dependent and dependency:
            refs = units_by_id[dependent]["depends_on"]
            if isinstance(refs, list) and dependency not in refs:
                refs.append(dependency)
        source_scenario = str(_dict(nodes.get(source_node)).get("scenario_id") or "")
        target_scenario = str(_dict(nodes.get(target_node)).get("scenario_id") or "")
        if (
            not entity_graph
            and kind == "depends_on"
            and source_scenario != target_scenario
            and scenario_kinds.get(source_scenario) in {"alternative", "exception"}
            and scenario_kinds.get(target_scenario) == "main"
        ):
            for branch_unit in units:
                if str(branch_unit.get("scenario_id") or "") != source_scenario:
                    continue
                refs = branch_unit.get("depends_on")
                branch_unit_id = str(branch_unit.get("unit_id") or "")
                if (
                    isinstance(refs, list)
                    and target_unit
                    and target_unit != branch_unit_id
                    and target_unit not in refs
                ):
                    refs.append(target_unit)

    if entity_graph:
        _bind_code_entities(
            units_by_id=units_by_id,
            nodes=nodes,
            unit_by_node=unit_by_node,
            scenario_rank=scenario_rank,
            planning_policy=planning_policy,
        )

    ordered_ids = _topological_order(units, scenario_rank=scenario_rank)
    order_by_id = {unit_id: index for index, unit_id in enumerate(ordered_ids, start=1)}
    for unit in units:
        unit["order"] = order_by_id[str(unit["unit_id"])]
        unit["depends_on"] = sorted(_strings(unit.get("depends_on")))
        unit["design_edge_ids"] = sorted(_strings(unit.get("design_edge_ids")))
        unit["boundary_contracts"] = sorted(
            _dicts(unit.get("boundary_contracts")),
            key=lambda item: str(item.get("design_edge_id") or ""),
        )
        unit["surface_contracts"] = sorted(
            _dicts(unit.get("surface_contracts")),
            key=lambda item: str(item.get("design_node_id") or ""),
        )
    return sorted(units, key=lambda item: int(item.get("order") or 0))


def _bind_code_entities(
    *,
    units_by_id: dict[str, dict[str, object]],
    nodes: dict[str, dict[str, object]],
    unit_by_node: dict[str, str],
    scenario_rank: dict[str, tuple[int, int]],
    planning_policy: PlanningPathPolicy,
) -> None:
    """Group actionable nodes by exact runtime target and order the units that share one."""

    entity_nodes: dict[str, list[str]] = {}
    for node_id in sorted(unit_by_node):
        target = _dict(_dict(nodes[node_id].get("runtime_binding")).get("target"))
        path = planning_policy.normalize_editable_path(target.get("path"))
        if path:
            entity = f"{path}#{str(target.get('symbol') or '').strip()}"
            entity_nodes.setdefault(entity, []).append(node_id)

    def owner_rank(unit_id: str) -> tuple[object, ...]:
        unit = units_by_id[unit_id]
        return (
            *scenario_rank.get(str(unit.get("scenario_id") or ""), (4, 10**9)),
            str(unit.get("component_id") or ""),
            unit_id,
        )

    for entity, node_ids in sorted(entity_nodes.items()):
        owners = sorted({unit_by_node[node_id] for node_id in node_ids}, key=owner_rank)
        # A later scenario extends the code an earlier scenario created, never the reverse.
        for earlier, later in zip(owners, owners[1:]):
            refs = units_by_id[later]["depends_on"]
            if isinstance(refs, list) and earlier not in refs:
                refs.append(earlier)
        record = {"entity": entity, "design_node_ids": node_ids, "unit_ids": owners}
        for unit_id in owners:
            units_by_id[unit_id].setdefault("code_entities", []).append(record)
        # The first unit that attaches this symbol to an owner wires it; later units reuse that wiring.
        wired: dict[tuple[str, str, str], str] = {}
        for unit_id in owners:
            for binding in _dicts(units_by_id[unit_id].get("runtime_bindings")):
                if str(binding.get("design_node_id") or "") not in node_ids:
                    continue
                attachment = _dict(binding.get("attachment"))
                key = (
                    str(attachment.get("relation") or "").strip(),
                    planning_policy.normalize_editable_path(attachment.get("owner_path")),
                    str(attachment.get("owner_symbol") or "").strip(),
                )
                if key[1] and wired.setdefault(key, unit_id) != unit_id:
                    binding["attachment_wired_by"] = wired[key]

    for unit in units_by_id.values():
        required = _wiring_endpoints(unit, planning_policy)
        unit["planned_code_targets"] = [
            target
            for target in _dicts(unit.get("planned_code_targets"))
            if (str(target.get("path") or ""), str(target.get("symbol") or "")) in required
        ]


def _wiring_endpoints(unit: dict[str, object], planning_policy: PlanningPathPolicy) -> set[tuple[str, str]]:
    """Runtime targets plus the attachment owners this unit must wire itself."""

    endpoints = set()
    for binding in _dicts(unit.get("runtime_bindings")):
        target = _dict(binding.get("target"))
        endpoints.add((target.get("path"), target.get("symbol")))
        if not binding.get("attachment_wired_by"):
            attachment = _dict(binding.get("attachment"))
            endpoints.add((attachment.get("owner_path"), attachment.get("owner_symbol")))
    return {
        (planning_policy.normalize_editable_path(path), str(symbol or "").strip())
        for path, symbol in endpoints
        if planning_policy.normalize_editable_path(path)
    }


def _ui_obligations(node: dict[str, object]) -> list[dict[str, str]]:
    """Enumerate UI behavior and externally supplied runtime inputs with stable ids."""

    return [{"id": row_id, "summary": summary} for row_id, summary, _contract in ui_obligation_rows(node)]


def ui_obligation_rows(node: dict[str, object]) -> list[tuple[str, str, dict[str, object]]]:
    """Each UI obligation as (stable id, summary, the approved item's fields the summary leaves out)."""

    if str(node.get("surface") or "") != "ui":
        return []
    contract = _dict(node.get("surface_contract"))
    experience = _dict(contract.get("experience_contract"))
    runtime_surface = _dict(contract.get("runtime_surface"))

    def rest(item: dict[str, object], *summarized: str) -> dict[str, object]:
        return {key: value for key, value in item.items() if key not in summarized}

    rows: list[tuple[str, str, str, dict[str, object]]] = []
    external_inputs = sorted(
        (
            item
            for item in _dicts(runtime_surface.get("required_inputs"))
            if str(item.get("source") or "") == "external_use_case"
        ),
        key=lambda item: str(item.get("name") or ""),
    )
    for item in external_inputs:
        name = str(item.get("name") or "")
        rows.append(
            (
                "runtime_input",
                name,
                f"{name}: external_use_case via {item.get('binding') or ''}; "
                f"provided by {item.get('provided_by') or ''}",
                {},
            )
        )
    for name, state in sorted(_dict(experience.get("runtime_states")).items()):
        if isinstance(state, dict) and not state.get("not_applicable"):
            rows.append(
                ("state", str(name), f"{name}: {state.get('trigger') or ''}".strip(), rest(state, "trigger", "not_applicable"))
            )
    for index, value in enumerate(_strings(contract.get("validations")), start=1):
        rows.append(("validation", str(index), value, {}))
    for index, item in enumerate(_dicts(contract.get("transitions")), start=1):
        rows.append(
            (
                "transition",
                str(index),
                f"{item.get('from') or ''} -> {item.get('to') or ''} on {item.get('action') or ''}",
                rest(item, "from", "to", "action"),
            )
        )
    for index, item in enumerate(_dicts(experience.get("feedback")), start=1):
        rows.append(("feedback", str(index), str(item.get("trigger") or ""), rest(item, "trigger")))
    for kind in ("accessibility", "focus_flow", "responsive"):
        for index, value in enumerate(_strings(experience.get(kind)), start=1):
            rows.append((kind, str(index), value, {}))
    for index, item in enumerate(_dicts(experience.get("focus_policies")), start=1):
        rows.append(("focus_policy", str(index), str(item.get("event") or ""), rest(item, "event")))
    node_id = str(node.get("id") or "")
    return [(f"{node_id}:{kind}.{key}", summary, detail) for kind, key, summary, detail in rows]


def unit_write_scope(unit: dict[str, object], planning_policy: PlanningPathPolicy) -> dict[str, object]:
    """Files a Design V2 unit may target, mirroring the runtime-wiring rule in component_plan_issues."""

    files = sorted(
        {
            normalized
            for binding in _dicts(unit.get("runtime_bindings"))
            for raw in (
                _dict(binding.get("target")).get("path"),
                _dict(binding.get("attachment")).get("owner_path"),
            )
            for normalized in [planning_policy.normalize_editable_path(raw)]
            if normalized
        }
    )
    if not files:
        return {}
    surfaces = _strings(unit.get("surfaces"))
    also = []
    # Same conditions as _target_allowed_for_unit plus the V2 boundary-contract rule.
    if _dicts(unit.get("boundary_contracts")) and str(unit.get("component_id") or "") == "api" and "api" in surfaces:
        also.append("shared contract files under the `contracts` component root")
    if "data" in surfaces:
        also.append("packages/db/prisma/schema.prisma and packages/db/prisma/migrations/<id>_<name>/migration.sql")
    if "ui" in surfaces:
        also.append("stylesheets under the planning policy's `ui_stylesheets` root")
    return {"files": files, "also_allowed": also}


def unit_existing_test_paths(
    unit: dict[str, object],
    repo_target_tests: object,
    planning_policy: PlanningPathPolicy,
) -> list[str]:
    """Existing repository tests that import a file of the unit's write scope (Harness-owned)."""

    files = set(_strings(unit_write_scope(unit, planning_policy).get("files")))
    return sorted(
        {
            normalized
            for row in _dicts(repo_target_tests)
            if str(row.get("path") or "") in files
            for raw in _strings(row.get("tests"))
            for normalized in [planning_policy.normalize_editable_path(raw)]
            if normalized and planning_policy.is_test_path(normalized)
        }
    )


def requirement_existing_coverage(
    requirement_id: str,
    *,
    design_graph: dict[str, object],
    trace_graph: dict[str, object],
) -> dict[str, object]:
    """Coverage of a requirement that no work unit changes, read mechanically from the graphs.

    Every realizing Design node reuses code -> `existing_code` with that code's runtime targets;
    a precondition no Design node realizes -> `precondition`; anything else -> {} (it needs work).
    """

    nodes = {str(item.get("id") or ""): item for item in _dicts(design_graph.get("nodes"))}
    realizing = sorted(
        {
            str(edge.get("to") or "")
            for edge in _dicts(trace_graph.get("edges"))
            if str(edge.get("kind") or "") == "realizes"
            and str(edge.get("from") or "") == requirement_id
            and str(edge.get("to") or "") in nodes
        }
    )
    if realizing:
        if any(str(nodes[node_id].get("disposition") or "") in _ACTIONABLE_DISPOSITIONS for node_id in realizing):
            return {}
        targets = sorted(
            {
                path + (f"#{symbol}" if symbol else "")
                for node_id in realizing
                for target in [_dict(_dict(nodes[node_id].get("runtime_binding")).get("target"))]
                for path, symbol in [
                    (str(target.get("path") or "").strip(), str(target.get("symbol") or "").strip())
                ]
                if path
            }
        )
        if not targets:
            return {}
        return {
            "coverage_kind": "existing_code",
            "existing_design_node_ids": realizing,
            "existing_code_targets": targets,
        }
    claim = next(
        (item for item in _dicts(trace_graph.get("nodes")) if str(item.get("id") or "") == requirement_id),
        {},
    )
    if str(claim.get("claim_type") or "") == "precondition":
        return {"coverage_kind": "precondition"}
    return {}


def mark_existing_code_coverage(
    coverage: list[dict[str, object]],
    *,
    design_graph: dict[str, object],
    trace_graph: dict[str, object],
) -> list[dict[str, object]]:
    """Label requirement rows without planned code as existing-code or precondition coverage."""

    result = []
    for row in coverage:
        item = dict(row)
        if not _strings(item.get("planned_code_targets")):
            item.update(
                requirement_existing_coverage(
                    str(item.get("requirement_id") or ""),
                    design_graph=design_graph,
                    trace_graph=trace_graph,
                )
            )
        result.append(item)
    return result


def attach_existing_test_paths(
    units: list[dict[str, object]],
    repo_target_tests: object,
    planning_policy: PlanningPathPolicy,
) -> list[dict[str, object]]:
    """Give each unit the existing tests of its files; its Developer may update them (Phase 4)."""

    result = []
    for unit in units:
        item = dict(unit)
        tests = unit_existing_test_paths(item, repo_target_tests, planning_policy)
        if tests:
            item["existing_test_paths"] = tests
        else:
            item.pop("existing_test_paths", None)
        result.append(item)
    return result


def merge_work_unit_updates(
    *,
    units: list[dict[str, object]],
    updates: object,
    planning_policy: PlanningPathPolicy,
) -> list[dict[str, object]]:
    """Merge only Planner-owned enrichment fields into deterministic unit skeletons."""

    patches = {str(item.get("unit_id") or ""): item for item in _dicts(updates)}
    result: list[dict[str, object]] = []
    for base in units:
        unit = json.loads(json.dumps(base, ensure_ascii=False))
        patch = patches.get(str(unit.get("unit_id") or ""), {})
        for key in ("title", "objective"):
            value = str(patch.get(key) or "").strip()
            if value:
                unit[key] = value
        component_id = str(unit.get("component_id") or "")
        targets = _canonical_targets(
            [*_dicts(unit.get("planned_code_targets")), *_dicts(patch.get("planned_code_targets"))],
            component_id=component_id,
            surfaces=_strings(unit.get("surfaces")),
            planning_policy=planning_policy,
        )
        removals = _target_removals(patch, unit=unit, planning_policy=planning_policy)
        if removals:
            targets = [
                target
                for target in targets
                if (str(target.get("path") or ""), str(target.get("symbol") or "")) not in removals
            ]
        if (
            planning_policy.project_profile_id == "typescript_fullstack_v1"
            and any(
                planning_policy.component_for_path(str(target.get("path") or "")) == "contracts"
                for target in targets
            )
        ):
            targets = _canonical_targets(
                [*targets, {"path": _TYPESCRIPT_SHARED_CONTRACT_BARREL}],
                component_id=component_id,
                surfaces=_strings(unit.get("surfaces")),
                planning_policy=planning_policy,
            )
        unit["planned_code_targets"] = targets
        # A patch adds tests and drops only the ids it names, so a repair never rewrites kept tests.
        dropped = set(_strings(patch.get("remove_test_intents")))
        unit["test_intents"] = _canonical_test_intents(
            [
                *(item for item in _dicts(unit.get("test_intents")) if test_intent_id(item) not in dropped),
                *_dicts(patch.get("test_intents")),
            ]
        )
        if "unverified_obligations" in patch:
            declared = {
                str(item.get("id") or "").strip(): str(item.get("reason") or "").strip()
                for item in [*_dicts(unit.get("unverified_obligations")), *_dicts(patch.get("unverified_obligations"))]
                if str(item.get("id") or "").strip()
            }
            unit["unverified_obligations"] = [{"id": key, "reason": declared[key]} for key in sorted(declared)]
        evidence_refs = _strings(patch.get("repo_evidence_refs"))
        if evidence_refs:
            unit["repo_evidence_refs"] = sorted(set(evidence_refs))
        if "migration_impact" in unit:
            current = _dict(unit.get("migration_impact"))
            proposed = _dict(patch.get("migration_impact"))
            status = str(proposed.get("status") or current.get("status") or "").strip()
            reason = str(proposed.get("reason") or current.get("reason") or "").strip()
            raw_targets = (
                _strings(proposed.get("targets")) or _strings(current.get("targets"))
                if status == "required"
                else []
            )
            migration_targets = [
                target
                for target in raw_targets
                if planning_policy.normalize_editable_path(target) == target
                and target.startswith("packages/db/prisma/")
            ]
            unit["migration_impact"] = {
                **current,
                "status": status,
                "reason": reason,
                "targets": sorted(set(migration_targets)),
            }
        result.append(unit)
    return _assign_typescript_database_barrel_owner(
        result,
        planning_policy=planning_policy,
    )


def _target_removals(
    patch: dict[str, object],
    *,
    unit: dict[str, object],
    planning_policy: PlanningPathPolicy,
) -> set[tuple[str, str]]:
    """Exact Planner removals, minus the runtime targets and owners seeded by Harness."""

    requested = {
        (
            planning_policy.normalize_editable_path(item.get("path")),
            str(item.get("symbol") or "").strip(),
        )
        for item in _dicts(patch.get("remove_planned_code_targets"))
    }
    return {item for item in requested - _wiring_endpoints(unit, planning_policy) if item[0]}


def _assign_typescript_database_barrel_owner(
    units: list[dict[str, object]],
    *,
    planning_policy: PlanningPathPolicy,
) -> list[dict[str, object]]:
    """Keep the fixed TypeScript DB entrypoint current in every ordered provider unit."""

    if planning_policy.project_profile_id != "typescript_fullstack_v1":
        return units
    providers = [
        unit
        for unit in units
        if "data" in _strings(unit.get("surfaces"))
        and any(
            str(target.get("path") or "").startswith(_TYPESCRIPT_DATABASE_SOURCE_ROOT)
            and str(target.get("path") or "") != _TYPESCRIPT_DATABASE_BARREL
            and not planning_policy.is_test_path(str(target.get("path") or ""))
            for target in _dicts(unit.get("planned_code_targets"))
        )
    ]
    if not providers:
        return units

    for unit in units:
        unit["planned_code_targets"] = [
            target
            for target in _dicts(unit.get("planned_code_targets"))
            if str(target.get("path") or "") != _TYPESCRIPT_DATABASE_BARREL
        ]
    for provider in providers:
        provider["planned_code_targets"] = _canonical_targets(
            [
                *_dicts(provider.get("planned_code_targets")),
                {"path": _TYPESCRIPT_DATABASE_BARREL, "action": "create_or_update"},
            ],
            component_id=str(provider.get("component_id") or ""),
            surfaces=_strings(provider.get("surfaces")),
            planning_policy=planning_policy,
        )
    return units


def canonicalize_work_unit_dependencies(
    units: list[dict[str, object]],
) -> list[dict[str, object]]:
    """Serialize units that mutate the same approved artifact, then recompute order."""

    result = json.loads(json.dumps(units, ensure_ascii=False))
    by_id = {str(item.get("unit_id") or ""): item for item in result}
    rank = {
        unit_id: (
            int(item.get("order") or 0),
            str(item.get("scenario_id") or ""),
            str(item.get("component_id") or ""),
            unit_id,
        )
        for unit_id, item in by_id.items()
    }
    owners: dict[str, list[str]] = {}
    for unit_id, unit in by_id.items():
        paths = {
            str(item.get("path") or "")
            for item in _dicts(unit.get("planned_code_targets"))
            if str(item.get("path") or "")
        }
        paths.update(_strings(_dict(unit.get("migration_impact")).get("targets")))
        paths.update(
            path
            for item in _dicts(unit.get("test_intents"))
            for path in _strings(item.get("target_paths"))
        )
        paths.update(
            path
            for item in _dicts(unit.get("qa_test_intents"))
            for path in _strings(item.get("target_paths"))
        )
        # The unit's Developer may update these tests, so units sharing one must run in order.
        paths.update(_strings(unit.get("existing_test_paths")))
        for path in paths:
            owners.setdefault(path, []).append(unit_id)

    for unit_ids in owners.values():
        ordered = sorted(set(unit_ids), key=rank.__getitem__)
        for dependency, dependent in zip(ordered, ordered[1:]):
            refs = set(_strings(by_id[dependent].get("depends_on")))
            refs.add(dependency)
            by_id[dependent]["depends_on"] = sorted(refs)

    ordered_ids = _topological_order(result)
    order_by_id = {unit_id: index for index, unit_id in enumerate(ordered_ids, start=1)}
    for unit in result:
        unit["order"] = order_by_id[str(unit.get("unit_id") or "")]
        unit["depends_on"] = sorted(_strings(unit.get("depends_on")))
    return sorted(result, key=lambda item: int(item.get("order") or 0))


def rebind_legacy_mappings_to_work_units(
    *,
    units: list[dict[str, object]],
    design_graph: dict[str, object],
    legacy_mappings: list[dict[str, object]],
    planning_policy: PlanningPathPolicy,
    signature_entries: object = None,
    symbol_kinds: dict[tuple[str, str], str] | None = None,
) -> list[dict[str, object]]:
    """Bind legacy Class/Sequence projections to canonical V5 code targets.

    `symbol_kinds` maps (path, symbol) to the kind the repository declares for it.
    """

    design_nodes = {
        str(item.get("id") or ""): item for item in _dicts(design_graph.get("nodes"))
    }
    targets_by_name: dict[str, tuple[str, list[dict[str, object]]]] = {}
    runtime_target_by_name: dict[str, dict[str, object]] = {}
    for unit in units:
        targets = _dicts(unit.get("planned_code_targets"))
        component_id = str(unit.get("component_id") or "")
        for node_id in _strings(unit.get("design_node_ids")):
            node = _dict(design_nodes.get(node_id))
            name = str(node.get("name") or "").strip()
            if name and targets:
                targets_by_name[name] = (component_id, targets)
            runtime = _dict(_dict(node.get("runtime_binding")).get("target"))
            runtime_key = (
                planning_policy.normalize_editable_path(runtime.get("path")),
                str(runtime.get("symbol") or "").strip(),
            )
            runtime_target = next(
                (
                    candidate
                    for candidate in targets
                    if (str(candidate.get("path") or ""), str(candidate.get("symbol") or "").strip())
                    == runtime_key
                ),
                None,
            )
            if name and runtime_target:
                runtime_target_by_name[name] = runtime_target
    signature_symbols = {
        str(item.get("design_element_id") or ""): str(item.get("qualified_name") or "").strip()
        for item in _dicts(signature_entries)
        if str(item.get("design_element_id") or "")
        and str(item.get("qualified_name") or "").strip()
    }
    unit_node_ids = {node_id for unit in units for node_id in _strings(unit.get("design_node_ids"))}
    unitless_names = {
        str(node.get("name") or "").strip()
        for node_id, node in design_nodes.items()
        if node_id not in unit_node_ids
    } - {""}
    # Legacy projections name their file after a Design node (`<root>/<node name>.<ext>`), and node
    # names may hold `/`, so the owner is the longest node name the extension-less path ends with.
    node_names = sorted(
        {str(node.get("name") or "").strip() for node in design_nodes.values()} - {""},
        key=len,
        reverse=True,
    )

    rebound: list[dict[str, object]] = []
    for mapping in legacy_mappings:
        item = dict(mapping)
        current = str(item.get("planned_code_target") or "").replace("\\", "/")
        current_path, _, current_symbol = current.partition("#")
        element_type = str(item.get("design_element_type") or "")
        design_element_id = str(item.get("design_element_id") or "")
        design_identity = design_element_id.partition(":")[2]
        design_owner = (
            design_identity.rpartition(".")[0]
            if element_type == "method" and "." in design_identity
            else design_identity
            if element_type == "class"
            else ""
        )
        path_stem = current_path.rsplit(".", 1)[0] if current_path else ""
        path_owner = next((name for name in node_names if path_stem.endswith(f"/{name}")), "")
        node_owner = design_owner or path_owner
        if node_owner in unitless_names and node_owner not in targets_by_name:
            # No work unit implements that Design node (it reuses existing code), so there is no new code
            # to trace; requirement coverage records the existing code instead.
            continue
        owner = (
            design_owner
            if design_owner in targets_by_name
            else path_owner
            if path_owner in targets_by_name
            else planning_policy.symbol_owner(current_path)
        )
        component_id, targets = targets_by_name.get(owner, ("", []))
        if not targets:
            rebound.append(item)
            continue
        primary_targets = [
            target
            for target in targets
            if planning_policy.component_for_path(
                str(target.get("path") or ""), mapping_only=True
            )
            == component_id
        ]
        targets = primary_targets or targets
        direct_symbol = element_type == "method" or (
            element_type == "sequence_message"
            and str(item.get("trace_policy") or "") == "direct_symbol"
        )
        signature_symbol = signature_symbols.get(design_element_id, "")
        target = next(
            (
                candidate
                for candidate in targets
                if signature_symbol
                and str(candidate.get("symbol") or "").strip() == signature_symbol
            ),
            None,
        )
        if target is None and direct_symbol and current_symbol:
            target = next(
                (
                    candidate
                    for candidate in targets
                    if str(candidate.get("symbol") or "").strip() == current_symbol
                    or str(candidate.get("symbol") or "").strip().endswith(
                        f".{current_symbol}"
                    )
                ),
                None,
            )
        if target is None:
            # The node's own runtime target outranks name similarity with Planner-added helpers.
            target = runtime_target_by_name.get(owner) or _best_named_target(name=owner, targets=targets)
        if not target:
            rebound.append(item)
            continue
        path = str(target.get("path") or "")
        symbol = str(target.get("symbol") or "").strip()
        path_stem = path.rsplit("/", 1)[-1].removesuffix(".ts")
        # A legacy operation becomes a method only of a class the repository declares; a function
        # named like its file (or a new file) is the callable itself, not an owner of fake methods.
        if (
            direct_symbol
            and current_symbol
            and path.endswith(".ts")
            and symbol.lower() == path_stem.lower()
            and (symbol_kinds or {}).get((path, symbol)) == "class"
        ):
            symbol = f"{symbol}.{current_symbol}"
        item["planned_code_target"] = path + (f"#{symbol}" if direct_symbol and symbol else "")
        item["component_id"] = planning_policy.component_for_path(path, mapping_only=True)
        rebound.append(item)
    return rebound


def _best_named_target(
    *,
    name: str,
    targets: list[dict[str, object]],
) -> dict[str, object] | None:
    if not targets:
        return None
    name_tokens = set(_identifier_tokens(name))

    def rank(target: dict[str, object]) -> tuple[int, int, int, str, str]:
        path = str(target.get("path") or "")
        symbol = str(target.get("symbol") or "")
        path_stem = path.rsplit("/", 1)[-1].split(".", 1)[0]
        target_tokens = set(_identifier_tokens(path_stem)) | set(_identifier_tokens(symbol))
        generic_penalty = 1 if path_stem.lower() in {"app", "index", "main", "server"} else 0
        fuzzy_overlap = sum(
            1
            for name_token in name_tokens
            if any(
                min(len(name_token), len(target_token)) >= 5
                and (
                    name_token.startswith(target_token)
                    or target_token.startswith(name_token)
                )
                for target_token in target_tokens
            )
        )
        return (
            len(name_tokens & target_tokens),
            fuzzy_overlap,
            -generic_penalty,
            path,
            symbol,
        )

    return max(targets, key=rank)


def _identifier_tokens(value: object) -> list[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", str(value or ""))
    return [item.lower() for item in re.findall(r"[A-Za-z0-9]+", text)]


def component_plan_projections(
    *,
    units: list[dict[str, object]],
    design_graph: dict[str, object],
    requirement_graph: dict[str, object],
    legacy_mappings: list[dict[str, object]],
    planning_policy: PlanningPathPolicy | None = None,
) -> dict[str, list[dict[str, object]]]:
    """Render legacy Phase 4 fields from V5 units; never create a second plan authority."""

    design_nodes = {str(item.get("id") or ""): item for item in _dicts(design_graph.get("nodes"))}
    steps: list[dict[str, object]] = []
    files: dict[str, dict[str, object]] = {}
    vdn_mappings: list[dict[str, object]] = []
    all_test_intents: list[dict[str, object]] = []
    all_qa_test_intents: list[dict[str, object]] = []
    for unit in units:
        unit_id = str(unit.get("unit_id") or "")
        targets = _dicts(unit.get("planned_code_targets"))
        paths = [str(item.get("path") or "") for item in targets if str(item.get("path") or "")]
        test_paths = [
            path
            for item in _dicts(unit.get("test_intents"))
            for path in _strings(item.get("target_paths"))
        ]
        paths.extend(path for path in test_paths if path not in paths)
        migration = _dict(unit.get("migration_impact"))
        paths.extend(path for path in _strings(migration.get("targets")) if path not in paths)
        paths.extend(path for path in _strings(unit.get("existing_test_paths")) if path not in paths)
        steps.append(
            {
                "order": int(unit.get("order") or 0),
                "unit_id": unit_id,
                "component_id": str(unit.get("component_id") or ""),
                "title": str(unit.get("title") or ""),
                "description": str(unit.get("objective") or ""),
                "files": paths,
                "design_refs": _strings(unit.get("design_node_ids")),
                "depends_on": _strings(unit.get("depends_on")),
            }
        )
        for path in paths:
            entry = files.setdefault(
                path,
                {
                    "path": path,
                    "action": "create_or_update",
                    "reason": f"Required by component-aware work unit {unit_id}.",
                    "component_id": (
                        planning_policy.component_for_path(path)
                        if planning_policy
                        else str(unit.get("component_id") or "")
                    ),
                    "related_design_elements": [],
                    "work_unit_ids": [],
                },
            )
            entry["related_design_elements"] = sorted(
                set(_strings(entry.get("related_design_elements"))) | set(_strings(unit.get("design_node_ids")))
            )
            entry["work_unit_ids"] = sorted(set(_strings(entry.get("work_unit_ids"))) | {unit_id})
        primary = next((item for item in targets if str(item.get("path") or "")), None)
        if primary:
            for node_id in _strings(unit.get("design_node_ids")):
                node = _dict(design_nodes.get(node_id))
                runtime_target = _dict(_dict(node.get("runtime_binding")).get("target"))
                target = str(runtime_target.get("path") or primary.get("path") or "")
                symbol = str(runtime_target.get("symbol") or primary.get("symbol") or "").strip()
                if symbol:
                    target += f"#{symbol}"
                vdn_mappings.append(
                    {
                        "design_element_id": node_id,
                        "design_element_type": str(node.get("kind") or "design_node"),
                        "design_element_name": str(node.get("name") or node_id),
                        "planned_code_target": target,
                        "component_id": str(unit.get("component_id") or ""),
                        "reason": f"Implemented by component-aware work unit {unit_id}.",
                        "test_intent": "; ".join(
                            str(item.get("intent") or "") for item in _dicts(unit.get("test_intents"))
                        ),
                        "work_unit_id": unit_id,
                    }
                )
        all_test_intents.extend(_dicts(unit.get("test_intents")))
        all_qa_test_intents.extend(_dicts(unit.get("qa_test_intents")))

    mappings = _dedupe_mappings([*legacy_mappings, *vdn_mappings])
    requirements = {str(item.get("id") or ""): item for item in _dicts(requirement_graph.get("requirements"))}
    coverage: list[dict[str, object]] = []
    refs = sorted({ref for unit in units for ref in _strings(unit.get("requirement_refs"))})
    for ref in refs:
        related = [unit for unit in units if ref in _strings(unit.get("requirement_refs"))]
        coverage.append(
            {
                "requirement_id": ref,
                "content": str(_dict(requirements.get(ref)).get("content") or ""),
                "design_targets": sorted({node for unit in related for node in _strings(unit.get("design_node_ids"))}),
                "design_element_ids": sorted({node for unit in related for node in _strings(unit.get("design_node_ids"))}),
                "work_unit_ids": [str(unit.get("unit_id") or "") for unit in related],
                "planned_code_targets": sorted(
                    {
                        str(target.get("path") or "")
                        + (f"#{target.get('symbol')}" if str(target.get("symbol") or "") else "")
                        for unit in related
                        for target in _dicts(unit.get("planned_code_targets"))
                        if str(target.get("path") or "")
                    }
                ),
                "test_intents": sorted(
                    {
                        str(item.get("intent") or "")
                        for unit in related
                        for item in _dicts(unit.get("test_intents"))
                        if str(item.get("intent") or "")
                    }
                ),
                "qa_test_intents": sorted(
                    {
                        str(item.get("intent") or "")
                        for unit in related
                        for item in _dicts(unit.get("qa_test_intents"))
                        if str(item.get("intent") or "")
                    }
                ),
            }
        )
    return {
        "implementation_steps": steps,
        "proposed_files": list(files.values()),
        "design_mappings": mappings,
        "requirement_coverage": coverage,
        "test_intents": _dedupe_test_intents(all_test_intents),
        "qa_test_intents": _dedupe_test_intents(all_qa_test_intents),
    }


def component_plan_issues(
    *,
    structured_plan: dict[str, object],
    expected_units: list[dict[str, object]],
    expected_inputs: dict[str, object],
    planning_policy: PlanningPathPolicy,
    verification_stage_ids: list[str],
    verification_stage_ownership: dict[str, str] | None = None,
    design_graph: dict[str, object] | None = None,
    trace_graph: dict[str, object] | None = None,
    repo_landscape: dict[str, object] | None = None,
) -> list[str]:
    """Return deterministic V5 contract violations."""

    issues: list[str] = []
    if structured_plan.get("version") != COMPONENT_AWARE_IMPLEMENTATION_PLAN_VERSION:
        issues.append(f"Plan version must be `{COMPONENT_AWARE_IMPLEMENTATION_PLAN_VERSION}`.")
    if _dict(structured_plan.get("inputs")) != expected_inputs:
        issues.append("Component-aware plan input binding is stale or incomplete.")
    if isinstance(expected_inputs.get("repo_runtime_config"), dict):
        issues.extend(
            runtime_config_impact_issues(
                structured_plan=structured_plan,
                repo_runtime_config=_dict(expected_inputs.get("repo_runtime_config")),
                planning_policy=planning_policy,
            )
        )
    units = _dicts(structured_plan.get("work_units"))
    actual_by_id = {str(item.get("unit_id") or ""): item for item in units}
    expected_with_targets: list[dict[str, object]] = []
    for base in expected_units:
        item = json.loads(json.dumps(base, ensure_ascii=False))
        actual = _dict(actual_by_id.get(str(item.get("unit_id") or "")))
        item["planned_code_targets"] = _dicts(actual.get("planned_code_targets"))
        item["test_intents"] = _dicts(actual.get("test_intents"))
        item["qa_test_intents"] = _dicts(actual.get("qa_test_intents"))
        existing_tests = unit_existing_test_paths(item, expected_inputs.get("repo_target_tests"), planning_policy)
        if existing_tests:
            item["existing_test_paths"] = existing_tests
        if "migration_impact" in item:
            item["migration_impact"] = _dict(actual.get("migration_impact"))
        expected_with_targets.append(item)
    expected_by_id = {
        str(item.get("unit_id") or ""): item
        for item in canonicalize_work_unit_dependencies(expected_with_targets)
    }
    if not units:
        issues.append("Component-aware plan has no work units.")
    if set(actual_by_id) != set(expected_by_id):
        issues.append("Component-aware plan work-unit identity does not match the approved Design graph.")
    allowed_stages = set(verification_stage_ids)
    stage_owners = dict(verification_stage_ownership or {})
    strict_runtime_targets = str(_dict(design_graph).get("schema_version") or "") == GRAPH_VERSION
    for unit_id, unit in actual_by_id.items():
        expected = expected_by_id.get(unit_id)
        if expected:
            for field in _IMMUTABLE_UNIT_FIELDS:
                if unit.get(field) != expected.get(field):
                    issues.append(f"Work unit {unit_id} changed immutable field `{field}`.")
            if _strings(unit.get("existing_test_paths")) != _strings(expected.get("existing_test_paths")):
                issues.append(
                    f"Work unit {unit_id} existing_test_paths do not match the repository tests of its files."
                )
        targets = _dicts(unit.get("planned_code_targets"))
        if not targets:
            issues.append(f"Work unit {unit_id} has no planned code target.")
        component_id = str(unit.get("component_id") or "")
        target_paths = {
            str(target.get("path") or "")
            for target in targets
            if str(target.get("path") or "")
        }
        for target in targets:
            path = str(target.get("path") or "")
            normalized = planning_policy.normalize_editable_path(path)
            target_component = planning_policy.component_for_path(path)
            if normalized != path or not _target_allowed_for_unit(
                path=path,
                target_component=target_component,
                component_id=component_id,
                surfaces=_strings(unit.get("surfaces")),
            ):
                issues.append(f"Work unit {unit_id} has invalid target path `{path}`.")
        if strict_runtime_targets and expected:
            allowed_targets = {
                (
                    str(_dict(binding.get("target")).get("path") or ""),
                    str(_dict(binding.get("target")).get("symbol") or ""),
                )
                for binding in _dicts(expected.get("runtime_bindings"))
            } | {
                (
                    str(_dict(binding.get("attachment")).get("owner_path") or ""),
                    str(_dict(binding.get("attachment")).get("owner_symbol") or ""),
                )
                for binding in _dicts(expected.get("runtime_bindings"))
            }
            allowed_targets.discard(("", ""))
            # Write scope is per file: a new exported symbol inside a runtime-wired file stays wired.
            allowed_paths = {path for path, _ in allowed_targets if path}
            has_boundary_contract = bool(_dicts(expected.get("boundary_contracts")))
            for target in targets:
                target_key = (
                    str(target.get("path") or ""),
                    str(target.get("symbol") or ""),
                )
                is_shared_contract = (
                    has_boundary_contract
                    and planning_policy.component_for_path(target_key[0]) == "contracts"
                )
                is_data_schema_artifact = "data" in _strings(unit.get("surfaces")) and (
                    target_key[0] == "packages/db/prisma/schema.prisma"
                    or (
                        target_key[0].startswith("packages/db/prisma/migrations/")
                        and target_key[0].endswith(".sql")
                    )
                )
                is_database_barrel = (
                    "data" in _strings(unit.get("surfaces"))
                    and target_key[0] == _TYPESCRIPT_DATABASE_BARREL
                    and not target_key[1]
                )
                is_ui_stylesheet = "ui" in _strings(unit.get("surfaces")) and planning_policy.is_stylesheet_path(
                    target_key[0]
                )
                if (
                    target_key[0] not in allowed_paths
                    and not is_shared_contract
                    and not is_data_schema_artifact
                    and not is_database_barrel
                    and not is_ui_stylesheet
                ):
                    issues.append(
                        f"Work unit {unit_id} has unapproved support target "
                        f"`{target_key[0]}#{target_key[1]}` outside runtime wiring."
                    )
        for required_path in sorted({path for path, _ in _wiring_endpoints(unit, planning_policy)}):
            if required_path not in target_paths:
                issues.append(
                    f"Work unit {unit_id} omits runtime wiring target `{required_path}`."
                )
        known_edge_ids = set(_strings(unit.get("design_edge_ids")))
        for boundary in _dicts(unit.get("boundary_contracts")):
            if str(boundary.get("design_edge_id") or "") not in known_edge_ids:
                issues.append(f"Work unit {unit_id} has an unbound runtime boundary contract.")
        tests = _dicts(unit.get("test_intents"))
        if not tests:
            issues.append(f"Work unit {unit_id} has no test intent.")
        if _dicts(unit.get("qa_test_intents")):
            issues.append(
                f"Work unit {unit_id} plans QA intents; Phase 4 Browser QA plans and runs the browser tests."
            )
        # Phase 4 Browser QA plans journeys for every UI obligation from the approved Design, so with it
        # active a unit's UI obligations and acceptance need no browser intents in the Plan.
        browser_qa = "browser_e2e" in allowed_stages and (
            not stage_owners or stage_owners.get("browser_e2e") == QA_INTENT_STAGE_OWNER
        )
        obligation_ids = {str(item.get("id") or "") for item in _dicts(_dict(expected).get("ui_obligations"))}
        tested = {ref for item in tests for ref in _strings(item.get("obligation_refs"))}
        declared = _dicts(unit.get("unverified_obligations"))
        unverified = {str(item.get("id") or "") for item in declared if str(item.get("reason") or "").strip()}
        unknown = (tested | {str(item.get("id") or "") for item in declared}) - obligation_ids
        if unknown:
            issues.append(f"Work unit {unit_id} references unknown UI obligations: {sorted(unknown)}")
        if browser_qa and unverified:
            issues.append(
                f"Work unit {unit_id} declares UI obligations unverified while browser QA is active: "
                f"{sorted(unverified)}"
            )
        unaccounted = set() if browser_qa else obligation_ids - tested - unverified
        if unaccounted:
            issues.append(
                f"Work unit {unit_id} leaves UI obligations neither tested nor declared unverified "
                f"with a reason: {sorted(unaccounted)}"
            )
        covered_acceptance = {ref for item in tests for ref in _strings(item.get("acceptance_refs"))}
        missing_acceptance = (
            set()
            if browser_qa and obligation_ids
            else set(_strings(unit.get("acceptance_refs"))) - covered_acceptance
        )
        if missing_acceptance:
            issues.append(f"Work unit {unit_id} omits acceptance test coverage: {sorted(missing_acceptance)}")
        for item in tests:
            stage_id = str(item.get("stage_id") or "")
            if stage_id not in allowed_stages:
                issues.append(f"Work unit {unit_id} references unsupported verification stage `{stage_id}`.")
            elif stage_owners and stage_owners.get(stage_id) != DEVELOPER_INTENT_STAGE_OWNER:
                issues.append(
                    f"Work unit {unit_id} developer test intent cannot claim stage `{stage_id}` "
                    f"owned by `{stage_owners.get(stage_id) or 'unknown'}`."
                )
            test_paths = _strings(item.get("target_paths"))
            if not test_paths:
                issues.append(f"Work unit {unit_id} test intent has no exact target path.")
            for path in test_paths:
                valid_path = planning_policy.normalize_editable_path(path) == path
                valid_stage_target = (
                    planning_policy.is_test_path(path)
                    if stage_id == "unit"
                    else path in target_paths
                    and not planning_policy.is_test_path(path)
                    and not planning_policy.is_stylesheet_path(path)
                    if stage_id == "typecheck"
                    else False
                )
                if not valid_path or not valid_stage_target:
                    issues.append(f"Work unit {unit_id} has invalid test target path `{path}`.")
                if stage_id == "unit":
                    source_path = planning_policy.source_path_for_test(path)
                    test_component = planning_policy.component_for_path(path)
                    additional_source_suffixes = (
                        tuple(
                            source_suffix
                            for source_suffix, _ in planning_policy.rule(
                                test_component
                            ).additional_suffix_pairs
                        )
                        if test_component and test_component != "e2e"
                        else ()
                    )
                    if (
                        source_path
                        and additional_source_suffixes
                        and source_path.endswith(additional_source_suffixes)
                        and source_path not in target_paths
                    ):
                        issues.append(
                            f"Work unit {unit_id} plans unit test `{path}` without matching "
                            f"source target `{source_path}`."
                        )
        if "data" in _strings(unit.get("surfaces")):
            migration = _dict(unit.get("migration_impact"))
            status = str(migration.get("status") or "")
            if status not in {"required", "not_required"}:
                issues.append(f"Work unit {unit_id} has no valid migration decision.")
            if not str(migration.get("reason") or "").strip():
                issues.append(f"Work unit {unit_id} has no migration decision reason.")
            if status == "required" and not _strings(migration.get("targets")):
                issues.append(f"Work unit {unit_id} requires migration but has no migration target.")
            if status == "required" and not any(
                path.startswith("packages/db/prisma/migrations/") and path.endswith(".sql")
                for path in _strings(migration.get("targets"))
            ):
                issues.append(
                    f"Work unit {unit_id} requires migration but has no concrete Prisma migration SQL target."
                )
    unit_ids = set(actual_by_id)
    for unit_id, unit in actual_by_id.items():
        for dependency in _strings(unit.get("depends_on")):
            if dependency not in unit_ids or dependency == unit_id:
                issues.append(f"Work unit {unit_id} has invalid dependency `{dependency}`.")
            elif int(_dict(actual_by_id.get(dependency)).get("order") or 0) >= int(unit.get("order") or 0):
                issues.append(f"Work unit {unit_id} is ordered before dependency `{dependency}`.")

    has_web_surface = any(
        str(unit.get("component_id") or "") == "web"
        and "ui" in _strings(unit.get("surfaces"))
        for unit in units
    )
    has_api_surface = any(
        str(unit.get("component_id") or "") == "api"
        and "api" in _strings(unit.get("surfaces"))
        for unit in units
    )
    profile_has_contracts = any(
        rule.component_id == "contracts" for rule in planning_policy.component_rules
    )
    has_contract_target = any(
        planning_policy.component_for_path(str(target.get("path") or "")) == "contracts"
        for unit in units
        for target in _dicts(unit.get("planned_code_targets"))
    )
    # Mechanical part only: a new endpoint the web calls needs a shared contract. Whether a changed
    # existing endpoint needs one depends on what changes, which the semantic review judges.
    graph_nodes = {str(item.get("id") or ""): item for item in _dicts(_dict(design_graph).get("nodes"))}
    adds_web_endpoint = any(
        str(_dict(graph_nodes.get(str(edge.get("from") or ""))).get("component_id") or "") == "web"
        and str(_dict(graph_nodes.get(str(edge.get("to") or ""))).get("surface") or "") == "api"
        and str(_dict(graph_nodes.get(str(edge.get("to") or ""))).get("disposition") or "") == "add"
        for edge in _dicts(_dict(design_graph).get("edges"))
    )
    if (
        has_web_surface
        and has_api_surface
        and adds_web_endpoint
        and profile_has_contracts
        and not has_contract_target
    ):
        issues.append(
            "Cross-boundary Web/API work requires an approved shared contract target from the repository profile."
        )
    contract_paths = {
        str(target.get("path") or "")
        for unit in units
        for target in _dicts(unit.get("planned_code_targets"))
        if planning_policy.component_for_path(str(target.get("path") or "")) == "contracts"
    }
    if (
        planning_policy.project_profile_id == "typescript_fullstack_v1"
        and contract_paths - {_TYPESCRIPT_SHARED_CONTRACT_BARREL}
        and _TYPESCRIPT_SHARED_CONTRACT_BARREL not in contract_paths
    ):
        issues.append(
            "TypeScript full-stack shared contract modules must update "
            f"`{_TYPESCRIPT_SHARED_CONTRACT_BARREL}`."
        )
    if planning_policy.project_profile_id == "typescript_fullstack_v1":
        database_providers = [
            unit
            for unit in units
            if "data" in _strings(unit.get("surfaces"))
            and any(
                str(target.get("path") or "").startswith(_TYPESCRIPT_DATABASE_SOURCE_ROOT)
                and str(target.get("path") or "") != _TYPESCRIPT_DATABASE_BARREL
                and not planning_policy.is_test_path(str(target.get("path") or ""))
                for target in _dicts(unit.get("planned_code_targets"))
            )
        ]
        database_barrel_owners = [
            unit
            for unit in units
            if any(
                str(target.get("path") or "") == _TYPESCRIPT_DATABASE_BARREL
                for target in _dicts(unit.get("planned_code_targets"))
            )
        ]
        provider_ids = {str(unit.get("unit_id") or "") for unit in database_providers}
        owner_ids = {str(unit.get("unit_id") or "") for unit in database_barrel_owners}
        if provider_ids - owner_ids:
            issues.append(
                "Every TypeScript database provider unit must update "
                f"`{_TYPESCRIPT_DATABASE_BARREL}`."
            )

    if strict_runtime_targets:
        issues.extend(
            _structural_plan_issues(
                units=units,
                design_graph=_dict(design_graph),
                trace_graph=_dict(trace_graph),
            )
        )

    step_ids = {str(item.get("unit_id") or "") for item in _dicts(structured_plan.get("implementation_steps"))}
    if step_ids != unit_ids:
        issues.append("Compatibility implementation steps do not match work units.")
    expected_paths = {
        str(target.get("path") or "")
        for unit in units
        for target in _dicts(unit.get("planned_code_targets"))
        if str(target.get("path") or "")
    } | {
        path
        for unit in units
        for path in _strings(_dict(unit.get("migration_impact")).get("targets"))
    } | {
        path
        for unit in units
        for item in _dicts(unit.get("test_intents"))
        for path in _strings(item.get("target_paths"))
    } | {path for unit in units for path in _strings(unit.get("existing_test_paths"))}
    proposed_paths ={str(item.get("path") or "") for item in _dicts(structured_plan.get("proposed_files"))}
    if expected_paths != proposed_paths:
        issues.append("Compatibility proposed files do not match work-unit targets.")
    mapped_vdns = {
        str(item.get("design_element_id") or "")
        for item in _dicts(structured_plan.get("design_mappings"))
        if str(item.get("design_element_id") or "").startswith("VDN-")
    }
    expected_vdns = {node for unit in units for node in _strings(unit.get("design_node_ids"))}
    if mapped_vdns != expected_vdns:
        issues.append("Compatibility design mappings do not cover the work-unit Design nodes.")
    planned_paths = {
        str(target.get("path") or "")
        for unit in units
        for target in _dicts(unit.get("planned_code_targets"))
        if str(target.get("path") or "")
    }
    for mapping in _dicts(structured_plan.get("design_mappings")):
        mapped_path = str(mapping.get("planned_code_target") or "").split("#", 1)[0]
        if mapped_path and mapped_path not in planned_paths:
            issues.append(
                "Compatibility design mapping points outside work-unit code targets: "
                f"{mapping.get('design_element_id')} -> {mapped_path}"
            )
    return issues


def _structural_plan_issues(
    *,
    units: list[dict[str, object]],
    design_graph: dict[str, object],
    trace_graph: dict[str, object],
) -> list[str]:
    issues: list[str] = []
    units_by_id = {str(item.get("unit_id") or ""): item for item in units}
    node_unit_counts: dict[str, int] = {}
    unit_by_node = {
        node_id: str(unit.get("unit_id") or "")
        for unit in units
        for node_id in _strings(unit.get("design_node_ids"))
    }
    for unit in units:
        for node_id in _strings(unit.get("design_node_ids")):
            node_unit_counts[node_id] = node_unit_counts.get(node_id, 0) + 1
    design_nodes = {
        str(item.get("id") or ""): item for item in _dicts(design_graph.get("nodes"))
    }
    actionable_nodes = {
        node_id
        for node_id, node in design_nodes.items()
        if str(node.get("disposition") or "") in _ACTIONABLE_DISPOSITIONS
    }
    if set(unit_by_node) != actionable_nodes or any(
        node_unit_counts.get(node_id) != 1 for node_id in actionable_nodes
    ):
        issues.append("Work units do not cover every actionable Vertical Design node exactly once.")

    scenario_kinds = {
        str(item.get("id") or ""): str(item.get("scenario_kind") or "")
        for item in _dicts(trace_graph.get("nodes"))
        if str(item.get("kind") or "") == "scenario"
    }
    dependencies = {
        unit_id: set(_strings(unit.get("depends_on")))
        for unit_id, unit in units_by_id.items()
    }

    def dependency_closure(unit_id: str) -> set[str]:
        found: set[str] = set()
        pending = list(dependencies.get(unit_id, set()))
        while pending:
            dependency = pending.pop()
            if dependency in found:
                continue
            found.add(dependency)
            pending.extend(dependencies.get(dependency, set()) - found)
        return found

    parent_scenarios: dict[str, set[str]] = {}
    branch_entry_units: dict[str, set[str]] = {}
    entity_graph = str(design_graph.get("schema_version") or "") == GRAPH_VERSION
    scenario_edges: dict[str, list[dict[str, object]]] = {}
    for edge in _dicts(design_graph.get("edges")):
        source_node = str(edge.get("from") or "")
        target_node = str(edge.get("to") or "")
        source = _dict(design_nodes.get(source_node))
        target = _dict(design_nodes.get(target_node))
        source_scenario = str(source.get("scenario_id") or "")
        target_scenario = str(target.get("scenario_id") or "")
        if source_scenario and source_scenario == target_scenario:
            scenario_edges.setdefault(source_scenario, []).append(edge)
        source_unit = unit_by_node.get(source_node, "")
        target_unit = unit_by_node.get(target_node, "")
        if source_unit and target_unit and source_unit != target_unit:
            kind = str(edge.get("kind") or "")
            dependent = source_unit if kind in _FORWARD_DEPENDENCY_KINDS else target_unit if kind in _REVERSE_DEPENDENCY_KINDS else ""
            dependency = target_unit if kind in _FORWARD_DEPENDENCY_KINDS else source_unit if kind in _REVERSE_DEPENDENCY_KINDS else ""
            if dependent and dependency and dependency not in dependency_closure(dependent):
                issues.append(
                    f"Work unit {dependent} does not preserve Design dependency on {dependency}."
                )
        if (
            str(edge.get("kind") or "") == "depends_on"
            and scenario_kinds.get(source_scenario) in {"alternative", "exception"}
            and scenario_kinds.get(target_scenario) == "main"
        ):
            parent_scenarios.setdefault(source_scenario, set()).add(target_scenario)
            if source_unit:
                branch_entry_units.setdefault(source_scenario, set()).add(source_unit)
        if not edge.get("boundary_contract"):
            continue
        edge_id = str(edge.get("id") or "")
        for endpoint_unit in {source_unit, target_unit} - {""}:
            covered_edges = {
                str(item.get("design_edge_id") or "")
                for item in _dicts(_dict(units_by_id.get(endpoint_unit)).get("boundary_contracts"))
            }
            if edge_id not in covered_edges:
                issues.append(
                    f"Runtime boundary {edge_id} is not bound to work unit {endpoint_unit}."
                )

    for unit_id, unit in units_by_id.items():
        scenario_id = str(unit.get("scenario_id") or "")
        if scenario_kinds.get(scenario_id) not in {"alternative", "exception"}:
            continue
        parents = parent_scenarios.get(scenario_id, set())
        # With code entities a branch unit only needs the path its entry unit opens to the parent.
        if entity_graph and parents and unit_id not in branch_entry_units.get(scenario_id, set()):
            continue
        parent_units = {
            candidate_id
            for candidate_id, candidate in units_by_id.items()
            if str(candidate.get("scenario_id") or "") in parents
        }
        # A main scenario that only reuses code has no work unit to come after.
        if parents and not parent_units:
            continue
        if not parents or not dependency_closure(unit_id).intersection(parent_units):
            issues.append(
                f"Branch work unit {unit_id} has no dependency path to its parent main scenario."
            )

    actionable_surfaces = {
        (str(node.get("scenario_id") or ""), str(node.get("surface") or ""))
        for node in design_nodes.values()
        if str(node.get("disposition") or "") in _ACTIONABLE_DISPOSITIONS
    }
    planned_surfaces = {
        (str(unit.get("scenario_id") or ""), surface)
        for unit in units
        for surface in _strings(unit.get("surfaces"))
    }
    missing_surfaces = sorted(actionable_surfaces - planned_surfaces)
    if missing_surfaces:
        issues.append(f"Work units omit actionable scenario surfaces: {missing_surfaces}")

    # Same rule as the Design gate: a surface declared not exercised has no node to reach.
    not_exercised = {
        (str(item.get("scenario_id") or ""), str(item.get("surface") or ""))
        for item in _dicts(design_graph.get("surface_not_exercised"))
    }
    required_surfaces: dict[str, set[str]] = {}
    for node in _dicts(trace_graph.get("nodes")):
        if str(node.get("kind") or "") != "surface_requirement" or str(node.get("status") or "") != "required":
            continue
        scenario_id = str(node.get("scenario_id") or "")
        surface = str(node.get("surface") or "")
        if (scenario_id, surface) not in not_exercised:
            required_surfaces.setdefault(scenario_id, set()).add(surface)
    for scenario_id, surfaces in required_surfaces.items():
        scenario_nodes = [
            node for node in design_nodes.values() if str(node.get("scenario_id") or "") == scenario_id
        ]
        if not scenario_nodes:
            continue
        starts = [
            node
            for node in scenario_nodes
            if str(_dict(node.get("runtime_binding")).get("runtime_kind") or "")
            in (
                {"entrypoint", "ui_component"}
                if "ui" in surfaces
                else {"entrypoint", "api_route"}
                if "api" in surfaces
                else {"entrypoint", "service", "persistence_adapter", "data_model"}
            )
        ]
        adjacency: dict[str, set[str]] = {}
        for edge in scenario_edges.get(scenario_id, []):
            adjacency.setdefault(str(edge.get("from") or ""), set()).add(str(edge.get("to") or ""))
        reachable = {str(node.get("id") or "") for node in starts}
        pending = list(reachable)
        while pending:
            source = pending.pop()
            for target in adjacency.get(source, set()):
                if target not in reachable:
                    reachable.add(target)
                    pending.append(target)
        uncovered = sorted(
            surface
            for surface in surfaces
            if not any(
                str(node.get("surface") or "") == surface
                and str(node.get("id") or "") in reachable
                for node in scenario_nodes
            )
        )
        has_terminal = any(
            bool(edge.get("terminal")) and str(edge.get("to") or "") in reachable
            for edge in scenario_edges.get(scenario_id, [])
        )
        if not starts or uncovered or (len(surfaces) > 1 and not has_terminal):
            issues.append(
                f"Scenario {scenario_id} has no connected runtime work-unit path; "
                f"uncovered surfaces: {uncovered or ['observable outcome']}."
            )
    return issues


def _unit_id(*, scenario_id: str, component_id: str, node_ids: list[str]) -> str:
    payload = json.dumps([scenario_id, component_id, node_ids], ensure_ascii=False, separators=(",", ":"))
    return "WU-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12].upper()


def _scenario_rank(trace_graph: dict[str, object]) -> dict[str, tuple[int, int]]:
    scenarios = [
        item
        for item in _dicts(trace_graph.get("nodes"))
        if str(item.get("kind") or "") == "scenario"
    ]
    primary_main = next(
        (
            str(item.get("id") or "")
            for item in scenarios
            if str(item.get("scenario_kind") or "") == "main"
        ),
        "",
    )
    kind_rank = {"main": 1, "alternative": 2, "exception": 3}
    return {
        str(item.get("id") or ""): (
            0
            if str(item.get("id") or "") == primary_main
            else kind_rank.get(str(item.get("scenario_kind") or ""), 4),
            index,
        )
        for index, item in enumerate(scenarios)
        if str(item.get("id") or "")
    }


def _topological_order(
    units: list[dict[str, object]],
    *,
    scenario_rank: dict[str, tuple[int, int]] | None = None,
) -> list[str]:
    by_id = {str(item.get("unit_id") or ""): item for item in units}
    remaining = {unit_id: set(_strings(item.get("depends_on"))) for unit_id, item in by_id.items()}
    ranks = scenario_rank or {}
    ordered: list[str] = []
    while remaining:
        ready = sorted(
            (unit_id for unit_id, dependencies in remaining.items() if not dependencies),
            key=lambda unit_id: (
                *ranks.get(str(by_id[unit_id].get("scenario_id") or ""), (4, 10**9)),
                int(by_id[unit_id].get("order") or 10**9),
                str(by_id[unit_id].get("scenario_id") or ""),
                str(by_id[unit_id].get("component_id") or ""),
                unit_id,
            ),
        )
        if not ready:
            cycles = _dependency_cycles(remaining)
            raise HarnessError(
                "implementation_plan_dependency_cycle",
                "Component-aware work units contain a dependency cycle: "
                f"{cycles or sorted(remaining)}",
            )
        # One unit at a time: the highest-ranked scenario slice finishes before a later one starts.
        unit_id = ready[0]
        ordered.append(unit_id)
        remaining.pop(unit_id)
        for dependencies in remaining.values():
            dependencies.discard(unit_id)
    return ordered


def _dependency_cycles(remaining: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan SCC over unresolved units: return only the components that really loop."""

    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    cycles: list[list[str]] = []

    def visit(unit_id: str) -> None:
        index[unit_id] = low[unit_id] = len(index)
        stack.append(unit_id)
        on_stack.add(unit_id)
        for dependency in sorted(remaining.get(unit_id, set())):
            if dependency not in remaining:
                continue
            if dependency not in index:
                visit(dependency)
                low[unit_id] = min(low[unit_id], low[dependency])
            elif dependency in on_stack:
                low[unit_id] = min(low[unit_id], index[dependency])
        if low[unit_id] == index[unit_id]:
            component: list[str] = []
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.append(member)
                if member == unit_id:
                    break
            if len(component) > 1 or unit_id in remaining.get(unit_id, set()):
                cycles.append(sorted(component))

    for unit_id in sorted(remaining):
        if unit_id not in index:
            visit(unit_id)
    return sorted(cycles)


def _canonical_targets(
    targets: list[dict[str, object]],
    *,
    component_id: str,
    surfaces: list[str],
    planning_policy: PlanningPathPolicy,
) -> list[dict[str, object]]:
    result: dict[tuple[str, str], dict[str, object]] = {}
    for target in targets:
        path = planning_policy.normalize_editable_path(target.get("path"))
        if not path:
            continue
        owner = planning_policy.component_for_path(path)
        if not _target_allowed_for_unit(
            path=path,
            target_component=owner,
            component_id=component_id,
            surfaces=surfaces,
        ):
            continue
        symbol = str(target.get("symbol") or "").strip()
        result[(path, symbol)] = {
            "path": path,
            "symbol": symbol,
            "action": "create_or_update",
        }
    return [result[key] for key in sorted(result)]


def _target_allowed_for_unit(
    *,
    path: str,
    target_component: str,
    component_id: str,
    surfaces: list[str],
) -> bool:
    if target_component == component_id or path.startswith(f"{DATABASE_SCHEMA_ROOT}/"):
        return True
    return target_component == "contracts" and component_id == "api" and "api" in surfaces


def _canonical_test_intents(value: object) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    seen: set[
        tuple[str, str, tuple[str, ...], tuple[str, ...], tuple[str, ...], str]
    ] = set()
    for item in _dicts(value):
        stage_id = str(item.get("stage_id") or "").strip()
        intent = str(item.get("intent") or "").strip()
        acceptance_refs = tuple(sorted(set(_strings(item.get("acceptance_refs")))))
        target_paths = tuple(sorted(set(_safe_relative_paths(item.get("target_paths")))))
        obligation_refs = tuple(sorted(set(_strings(item.get("obligation_refs")))))
        raw_setup = _dict(item.get("data_setup"))
        data_setup = (
            {
                "mode": str(raw_setup.get("mode") or "").strip(),
                "reason": str(raw_setup.get("reason") or "").strip(),
                "requirements": sorted(set(_strings(raw_setup.get("requirements")))),
            }
            if raw_setup
            else {}
        )
        setup_key = json.dumps(data_setup, ensure_ascii=False, sort_keys=True)
        key = (stage_id, intent, acceptance_refs, target_paths, obligation_refs, setup_key)
        if stage_id and intent and key not in seen:
            seen.add(key)
            result.append(
                {
                    "stage_id": stage_id,
                    "intent": intent,
                    "acceptance_refs": list(acceptance_refs),
                    "target_paths": list(target_paths),
                    **({"obligation_refs": list(obligation_refs)} if obligation_refs else {}),
                    **({"data_setup": data_setup} if data_setup else {}),
                }
            )
    return result


def test_intent_id(item: dict[str, object]) -> str:
    """Content id of a test intent, so a repair can drop one without resending the others."""

    canonical = _canonical_test_intents([item])
    payload = json.dumps(canonical[0] if canonical else {}, ensure_ascii=False, sort_keys=True)
    return "TI-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:10]


def _dedupe_test_intents(items: list[dict[str, object]]) -> list[dict[str, object]]:
    return _canonical_test_intents(items)


def _dedupe_mappings(items: list[dict[str, object]]) -> list[dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    for item in items:
        design_id = str(item.get("design_element_id") or "")
        if design_id:
            result[design_id] = item
    return list(result.values())


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _safe_relative_paths(value: object) -> list[str]:
    result: list[str] = []
    for raw in _strings(value):
        path = raw.replace("\\", "/")
        if (
            path.startswith("/")
            or path == ".."
            or path.startswith("../")
            or "/../" in path
            or ":" in path.split("/", 1)[0]
        ):
            continue
        result.append(path)
    return result
