"""Contract, security, and workflow coverage for the L3 repo-aware Designer."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from sdlc_harness.agents.designer.uiux import RUNTIME_SURFACE_BINDING_VERSION
from sdlc_harness.agents.designer.graph import (
    BOUNDARY_CONTRACT_VERSION,
    DELTA_VERSION,
    DESIGN_BUNDLE_STATE_KEY,
    DESIGN_BUNDLE_VERSION,
    GRAPH_VERSION,
    RUNTIME_BINDING_VERSION,
    SURFACE_CONTRACT_VERSION,
    apply_designer_delta,
    completion_findings,
    design_bundle_findings,
    new_vertical_design_graph,
    validate_vertical_design_graph,
)
from sdlc_harness.agents.designer.execution import (
    DesignerExecutionError,
    DesignerToolLoopExecutor,
)
from sdlc_harness.agents.designer.tools import DesignerToolRegistry
from sdlc_harness.agents.designer.execution import (
    REPAIR_OBSERVATION_ACTION_LIMIT,
    _activate_action_budget_scope,
    _activate_repair_target,
    _active_partition,
    _accepts_shared_edge_no_change,
    _active_repair_task,
    _action_budget_exhausted_message,
    _applicable_repair_feedback,
    _composition_owner_candidates,
    _composition_repair_findings,
    _consume_action,
    _delta_invalid_message,
    _designer_action_budget_policy,
    _designer_prompt,
    _observation_allowance,
    _is_exact_deterministic_repair_delta,
    _materialize_branch_parent,
    _repair_task_has_mutation_path,
    _reject_discontinuous_completed_scenario,
    _reject_new_node_binding_findings,
    _reject_stranded_scenario_nodes,
    _reject_unserved_repeat_requests,
    _requested_read_paths,
    _route_registration_modules,
    _uiux_call_allowed,
    _uiux_guidance_status,
    _unread_existing_targets,
    _mark_repair_targets_completed,
    _new_action_budgets,
    _other_scenario_projections,
    _parse_designer_tool_action,
    _prompt_observations,
    _reconcile_stale_placeholder_partitions,
    _repair_target_present,
    _runtime_binding_scaffold,
    _scoped_review_feedback,
    _ui_chain_refs,
    _validate_repair_delta_scope,
)
from sdlc_harness.agents.designer.prompting import (
    _construction_graph_view,
    _construction_next_actions,
    _ui_runtime_prompt_context,
    designer_prompt_payload,
)
from sdlc_harness.agents.designer.graph import (
    _boundary_contract_diagnostics,
    _copy_paired_input_mappings,
    _delta_written_names,
    _merge_surface_contract,
    _sequence_behavior_findings,
    _validate_surface_contract,
    graph_digest,
)
from sdlc_harness.agents.designer.projections import render_design_projections
from sdlc_harness.agents.validator.vertical_trace import (
    VERTICAL_TRACE_GRAPH_VERSION,
    VERTICAL_TRACE_MODE_STATE_KEY,
    VERTICAL_TRACE_STATE_KEY,
)
from sdlc_harness.core.config import load_settings
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.llm.client import LlmCompletion
from sdlc_harness.storage.runtime import RuntimeStore
from sdlc_harness.sync.atlassian_rendering import _confluence_design_storage_body
from sdlc_harness.workflows.phase1 import PhaseOneWorkflow
from sdlc_harness.workflows.phase2 import PhaseTwoWorkflow
from sdlc_harness.workflows.phase3 import PhaseThreeWorkflow
from tests._support import GitRepositoryTemplate, populate_typescript_target
from sdlc_harness.agents.designer.uiux import UiUxGuidanceProvider as _UiUxProvider

# The UI/UX skill is an external tool; Designer loop tests use its fake provider.
_FAKE_UIUX = _UiUxProvider(skill_root=None, fake_mode=True)


class VerticalDesignGraphTest(unittest.TestCase):
    def setUp(self) -> None:
        self.binding = {
            "requirement_digest": "sha256:req",
            "repo_landscape_digest": "sha256:repo",
            "workspace_ref": "run_workspace_v1",
            "base_sha": "abc123",
        }

    def test_typed_api_access_contract_requires_authorization_decision(self) -> None:
        contract = {
            "schema_version": SURFACE_CONTRACT_VERSION,
            "surface": "api",
            "operation_id": "deleteItem",
            "method": "DELETE",
            "path": "/items/{id}",
            "request_fields": [],
            "responses": [{"status": "204", "outcome": "deleted"}],
            "authentication": "authenticated caller",
            "authentication_required": True,
            "authentication_source": "external_dependency",
            "authentication_requirement_refs": ["PRE-1"],
            "authentication_evidence_refs": [],
            "authorization": "no role restriction",
        }

        with self.assertRaisesRegex(HarnessError, "authorization_required must be boolean"):
            _validate_surface_contract(contract, surface="api", node_id="VDN-api", run_id="run-test")

        _validate_surface_contract(
            {**contract, "authorization_required": False},
            surface="api",
            node_id="VDN-api",
            run_id="run-test",
        )
        # Conduit UC4 H-r1: optional authentication (visitors served, a present token identifies the caller).
        _validate_surface_contract(
            {**contract, "authorization_required": False, "authentication_required": False},
            surface="api",
            node_id="VDN-api",
            run_id="run-test",
        )
        with self.assertRaisesRegex(HarnessError, "requires authentication but declares no authentication source"):
            _validate_surface_contract(
                {**contract, "authorization_required": False, "authentication_source": "none"},
                surface="api",
                node_id="VDN-api",
                run_id="run-test",
            )

    def test_data_relations_must_be_strings_and_the_error_says_so(self) -> None:
        contract = {
            "schema_version": SURFACE_CONTRACT_VERSION,
            "surface": "data",
            "entity": "Article",
            "operation": "write the article",
            "fields": [{"name": "title", "type": "string"}],
            "constraints": [],
            # Conduit UC4 H-r1: DeepSeek wrote relations as objects, like `fields`.
            "relations": [{"from": "Article.authorUsername", "to": "User.username", "type": "many-to-one"}],
            "migration_intent": "alter: add a column",
        }

        with self.assertRaisesRegex(HarnessError, "invalid relations: it must be an array of non-empty strings"):
            _validate_surface_contract(contract, surface="data", node_id="VDN-data", run_id="run-test")
        with self.assertRaisesRegex(HarnessError, "invalid fields: it must be an array of objects, each with non-empty name, type"):
            _validate_surface_contract({**contract, "fields": ["title"]}, surface="data", node_id="VDN-data", run_id="run-test")

        _validate_surface_contract(
            {**contract, "relations": ["Article.authorUsername -> User.username (many-to-one)"]},
            surface="data",
            node_id="VDN-data",
            run_id="run-test",
        )

    def test_ui_transitions_must_reference_declared_states(self) -> None:
        contract = {
            "schema_version": SURFACE_CONTRACT_VERSION,
            "surface": "ui",
            "entrypoint": "DeletePanel",
            "states": ["deleting", "retrying"],
            "transitions": [
                {"from": "deleting", "action": "retry", "to": "retrying", "outcome": "retried"},
                {"from": "retrying", "action": "finish", "to": "success", "outcome": "deleted"},
            ],
            "validations": [],
            "outcomes": ["deleted"],
        }

        with self.assertRaisesRegex(
            HarnessError,
            "UI transitions reference undeclared states: success.*Declare them in states or change",
        ):
            _validate_surface_contract(contract, surface="ui", node_id="VDN-ui", run_id="run-test")

    def test_update_node_keeps_surface_contract_fields_it_leaves_out(self) -> None:
        # design_v26 designer-0002 retyped a whole UI contract to change one sentence and dropped states,
        # transitions and outcomes; a partial update now keeps them.
        old = {"states": ["ready"], "outcomes": ["deleted"], "experience_contract": {"screen": "s", "feedback": ["f"]}}
        self.assertEqual(
            _merge_surface_contract(old, {"outcomes": ["removed"], "experience_contract": {"feedback": ["g"]}}),
            {"states": ["ready"], "outcomes": ["removed"], "experience_contract": {"screen": "s", "feedback": ["g"]}},
        )
        self.assertEqual(old["experience_contract"]["feedback"], ["f"])
        self.assertEqual(_merge_surface_contract(None, {"states": []}), {"states": []})

        graph = new_vertical_design_graph(run_id="run-1", snapshot_binding=self.binding)
        partition = {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "database"}
        contract = {
            "schema_version": SURFACE_CONTRACT_VERSION, "surface": "data", "entity": "Article",
            "operation": "write the article", "fields": [{"name": "title", "type": "string"}], "constraints": [],
            "relations": [], "migration_intent": "none",
        }
        node = {
            "temp_ref": "tmp:data", "semantic_key": "SC-1:data", "name": "Article store", "kind": "data_entity",
            "surface": "data", "disposition": "reuse", "requirement_refs": ["REQ-1"],
            "evidence_refs": ["RLA-0000000000000001"], "evidence_reason": "", "contract": "Store the article.",
            "surface_contract": contract,
        }

        def apply(operation: dict[str, object], base: dict[str, object]) -> dict[str, object]:
            return apply_designer_delta(
                base,
                {"schema_version": DELTA_VERSION, "base_graph_digest": base["artifact_digest"], "partition": partition,
                 "operations": [operation], "completion_claims": [], "unresolved_items": []},
                valid_evidence_refs={"RLA-0000000000000001"},
            )

        graph, refs = apply({"op": "set_partition_coverage", "coverage": {"data": "covered"}}, graph)
        graph, refs = apply({"op": "add_node", "node": node}, graph)
        updated, _ = apply(
            {"op": "update_node", "node_id": refs["tmp:data"], "changes": {"surface_contract": {"constraints": ["title unique"]}}},
            graph,
        )
        self.assertEqual(updated["nodes"][0]["surface_contract"], {**contract, "constraints": ["title unique"]})

    def test_delta_is_deterministic_and_allocates_stable_ids(self) -> None:
        graph = new_vertical_design_graph(run_id="run-1", snapshot_binding=self.binding)
        delta = {
            "schema_version": DELTA_VERSION,
            "base_graph_digest": graph["artifact_digest"],
            "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
            "operations": [
                {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                {
                    "op": "add_node",
                    "node": {
                        "temp_ref": "tmp:api",
                        "semantic_key": "SC-1:api",
                        "name": "Delete route",
                        "kind": "api_contract",
                        "surface": "api",
                        "disposition": "reuse",
                        "requirement_refs": ["REQ-1"],
                        "evidence_refs": ["RLA-0000000000000001"],
                        "evidence_reason": "",
                        "contract": "Validate and delete the selected record.",
                    },
                },
            ],
            "completion_claims": [],
            "unresolved_items": [],
        }

        first, first_refs = apply_designer_delta(graph, delta, valid_evidence_refs={"RLA-0000000000000001"})
        second, second_refs = apply_designer_delta(graph, delta, valid_evidence_refs={"RLA-0000000000000001"})

        self.assertEqual(first, second)
        self.assertEqual(first_refs, second_refs)
        self.assertEqual(first["revision"], 1)
        self.assertEqual(first["nodes"][0]["id"], first_refs["tmp:api"])
        validate_vertical_design_graph(first, expected_run_id="run-1", expected_binding=self.binding)

        # A node that swallowed the next operation (missing closer before {"op": "add_edge"}) is rejected, not applied
        # with the edge silently lost.
        misnested = json.loads(json.dumps(delta))
        misnested["operations"][1]["node"].update(
            {"op": "add_edge", "edge": {"from": "tmp:api", "to": "tmp:api", "kind": "calls"}}
        )
        with self.assertRaisesRegex(
            HarnessError,
            "add_node.node has fields outside the Design node contract: edge, op. The next operation was written",
        ):
            apply_designer_delta(graph, misnested, valid_evidence_refs={"RLA-0000000000000001"})

        # A ref whose #L line the model rewrote is named, so the next call can copy the returned one instead.
        observed = "repo:apps/api/src/app.ts#L1@sha256:abc"
        invented = "repo:apps/api/src/app.ts#L36@sha256:abc"
        relined = json.loads(json.dumps(delta))
        relined["operations"][1]["node"]["evidence_refs"] = [observed, invented]
        with self.assertRaises(HarnessError) as unknown:
            apply_designer_delta(graph, relined, valid_evidence_refs={observed})
        self.assertIn(f"Design node evidence_refs contain refs no Designer tool returned: {invented}.", unknown.exception.message)
        self.assertNotIn(observed + ",", unknown.exception.message)
        self.assertIn("the #L line is part of the ref", unknown.exception.message)

    def test_delta_rejects_repository_reuse_of_a_target_that_is_only_planned(self) -> None:
        graph = new_vertical_design_graph(run_id="run-planned-target", snapshot_binding=self.binding)
        shared_binding = {
            "schema_version": RUNTIME_BINDING_VERSION,
            "runtime_kind": "api_route",
            "target": {
                "component_id": "api",
                "path": "apps/api/src/cultural-heritage.ts",
                "symbol": "deleteCulturalHeritageRecord",
            },
            "attachment": {
                "relation": "registered_by",
                "owner_ref": "RLA-api-app",
                "owner_path": "apps/api/src/app.ts",
                "owner_symbol": "createApp",
            },
            "evidence_refs": ["RLA-api-app"],
        }
        graph, _ = apply_designer_delta(
            graph,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {
                    "use_case_id": "UC1",
                    "scenario_id": "SC-1",
                    "component_id": "api",
                    "source_observation_refs": ["RLA-api-app"],
                },
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": "tmp:planned",
                            "semantic_key": "SC-1:api",
                            "name": "Planned delete route",
                            "kind": "api_contract",
                            "surface": "api",
                            "disposition": "add",
                            "requirement_refs": ["SC-1"],
                            "evidence_refs": [],
                            "evidence_reason": "The route does not exist in the frozen repository.",
                            "contract": "Delete a cultural heritage record.",
                            "runtime_binding": shared_binding,
                        },
                    },
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs={"RLA-api-app"},
        )

        with self.assertRaises(HarnessError) as caught:
            apply_designer_delta(
                graph,
                {
                    "schema_version": DELTA_VERSION,
                    "base_graph_digest": graph["artifact_digest"],
                    "partition": {
                        "use_case_id": "UC1",
                        "scenario_id": "SC-3",
                        "component_id": "api",
                        "source_observation_refs": ["RLA-api-app"],
                    },
                    "operations": [
                        {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                        {
                            "op": "add_node",
                            "node": {
                                "temp_ref": "tmp:reused",
                                "semantic_key": "SC-3:api",
                                "name": "Retry delete route",
                                "kind": "api_contract",
                                "surface": "api",
                                "disposition": "reuse",
                                "requirement_refs": ["SC-3"],
                                "evidence_refs": ["RLA-api-app"],
                                "evidence_reason": "",
                                "contract": "Retry deletion through the shared route.",
                                "runtime_binding": shared_binding,
                            },
                        },
                    ],
                    "completion_claims": [],
                    "unresolved_items": [],
                },
                valid_evidence_refs={"RLA-api-app"},
            )

        self.assertEqual(caught.exception.error_code, "designer_delta_invalid")
        self.assertIn("only planned", caught.exception.message)
        self.assertIn("keep disposition=add", caught.exception.message)

    def test_v2_delta_rejects_a_second_cross_scenario_parent(self) -> None:
        graph = new_vertical_design_graph(run_id="run-parent-duplicate", snapshot_binding=self.binding)
        graph["partitions"] = [
            {
                "use_case_id": "UC1",
                "scenario_id": scenario_id,
                "component_id": component_id,
                "coverage": {"ui": "covered"},
                "source_observation_refs": [],
            }
            for scenario_id, component_id in (("SC-1", "web"), ("SC-2", "web"), ("SC-2", "api"))
        ]
        graph["nodes"] = [
            {
                "id": node_id,
                "use_case_id": "UC1",
                "scenario_id": scenario_id,
                "component_id": component_id,
                "semantic_key": node_id,
                "name": node_id,
                "kind": "ui_interaction",
                "surface": "ui",
                "disposition": "add",
                "requirement_refs": [scenario_id],
                "evidence_refs": [],
                "evidence_reason": "Required test node.",
                "contract": "Exercise branch-parent validation.",
            }
            for node_id, scenario_id, component_id in (
                ("VDN-main", "SC-1", "web"),
                ("VDN-branch-ui", "SC-2", "web"),
                ("VDN-branch-api", "SC-2", "api"),
            )
        ]
        graph["edges"] = [
            {
                "id": "VDE-parent",
                "from": "VDN-branch-ui",
                "to": "VDN-main",
                "kind": "depends_on",
                "label": "SC-2 depends on SC-1",
                "scenario_id": "SC-2",
                "order": 1,
            }
        ]
        graph["artifact_digest"] = graph_digest(graph)
        validate_vertical_design_graph(graph, expected_run_id="run-parent-duplicate")

        with self.assertRaises(HarnessError) as caught:
            apply_designer_delta(
                graph,
                {
                    "schema_version": DELTA_VERSION,
                    "base_graph_digest": graph["artifact_digest"],
                    "partition": {"use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "api"},
                    "operations": [
                        {
                            "op": "add_edge",
                            "edge": {
                                "from": "VDN-branch-api",
                                "to": "VDN-main",
                                "kind": "depends_on",
                                "label": "SC-2 depends on SC-1",
                                "scenario_id": "SC-2",
                            },
                        }
                    ],
                    "completion_claims": [],
                    "unresolved_items": [],
                },
                valid_evidence_refs=set(),
            )

        self.assertEqual(caught.exception.error_code, "designer_delta_invalid")
        self.assertIn("already has one cross-scenario parent", caught.exception.message)

    def _layered_sequence_graph(self) -> dict[str, object]:
        """SC-1 designed layer by layer: each request's inner hop is ordered after the replies (design_v19 0009)."""

        graph = new_vertical_design_graph(run_id="run-order", snapshot_binding=self.binding)
        graph["partitions"] = [
            {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "web", "coverage": {"ui": "covered"},
             "source_observation_refs": []}
        ]
        graph["nodes"] = [
            {"id": node_id, "use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "web", "semantic_key": node_id,
             "name": node_id, "kind": "ui_interaction", "surface": "ui", "disposition": "add",
             "requirement_refs": ["SC-1"], "evidence_refs": [], "evidence_reason": "Required test node.",
             "contract": "Exercise edge order."}
            for node_id in ("VDN-a", "VDN-b", "VDN-c")
        ]
        graph["edges"] = [
            {"id": edge_id, "from": source, "to": target, "kind": kind, "label": edge_id, "scenario_id": "SC-1",
             "order": order, "terminal": False}
            for edge_id, source, target, kind, order in (
                ("VDE-ab", "VDN-a", "VDN-b", "calls", 1),
                ("VDE-ba", "VDN-b", "VDN-a", "returns", 2),
                ("VDE-bc", "VDN-b", "VDN-c", "calls", 3),
                ("VDE-cb", "VDN-c", "VDN-b", "returns", 4),
                ("VDE-dep", "VDN-c", "VDN-a", "depends_on", 5),
            )
        ]
        graph["artifact_digest"] = graph_digest(graph)
        validate_vertical_design_graph(graph, expected_run_id="run-order")
        return graph

    def _order_delta(self, graph: dict[str, object], *operations: dict[str, object]) -> dict[str, object]:
        return {
            "schema_version": DELTA_VERSION,
            "base_graph_digest": graph["artifact_digest"],
            "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "web"},
            "operations": list(operations),
            "completion_claims": [],
            "unresolved_items": [],
        }

    def test_update_edge_replaces_contract_and_label_in_place(self) -> None:
        graph = self._layered_sequence_graph()
        edge = graph["edges"][0]
        contract = {
            "schema_version": BOUNDARY_CONTRACT_VERSION,
            "consumer_operation": "submit form", "provider_operation": "save form",
            "input_mapping": [], "auth_mapping": [], "response_mapping": [], "error_mapping": [],
        }
        edge["boundary_contract"] = {**contract, "provider_operation": "old operation", "previous_field": "remove me"}
        graph["artifact_digest"] = graph_digest(graph)
        operation = {"op": "update_edge", "edge_id": edge["id"], "changes": {"boundary_contract": contract, "label": "save"}}

        candidate, _ = apply_designer_delta(graph, self._order_delta(graph, operation), valid_evidence_refs=set())

        self.assertEqual(candidate["edges"], [{**edge, "label": "save", "boundary_contract": contract}, *graph["edges"][1:]])
        self.assertEqual(edge["label"], "VDE-ab")
        with self.assertRaises(HarnessError) as caught:
            apply_designer_delta(candidate, self._order_delta(candidate, operation), valid_evidence_refs=set())
        self.assertEqual(caught.exception.error_code, "designer_delta_no_effect")

    def test_update_edge_rejects_invalid_changes_and_targets(self) -> None:
        graph = self._layered_sequence_graph()
        update = {"op": "update_edge", "edge_id": "VDE-ab", "changes": {"label": "save"}}
        remove = {"op": "remove_edge", "edge_id": "VDE-ab"}
        for key in ("id", "from", "to", "kind", "scenario_id", "order", "terminal", "branch_group", "guard", "temp_ref"):
            with self.subTest(key=key):
                with self.assertRaises(HarnessError) as caught:
                    delta = self._order_delta(graph, {**update, "changes": {key: None}})
                    apply_designer_delta(graph, delta, valid_evidence_refs=set())
                self.assertEqual(caught.exception.error_code, "designer_delta_invalid")
                self.assertIn("Use order_edges to move an edge or change the terminal marker", caught.exception.message)
                self.assertIn("remove_edge + add_edge to change endpoints, kind or branch", caught.exception.message)

        for operations, expected in (
            (({**update, "edge_id": "VDE-missing"},), "existing Design edge"),
            (({**update, "changes": {}},), "non-empty object"),
            (({**update, "changes": []},), "non-empty object"),
            (({**update, "changes": {"label": " "}},), "non-empty string"),
            (({**update, "changes": {"label": 1}},), "non-empty string"),
            (({**update, "changes": {"boundary_contract": []}},), "boundary_contract must be an object"),
            ((update, update), "at most once"),
            ((update, remove), "cannot also remove"),
            ((remove, update), "cannot also remove"),
            ((update, {"op": "remove_node", "node_id": "VDN-a"}), "cannot also remove"),
        ):
            with self.subTest(operations=operations):
                with self.assertRaises(HarnessError) as caught:
                    apply_designer_delta(graph, self._order_delta(graph, *operations), valid_evidence_refs=set())
                self.assertEqual(caught.exception.error_code, "designer_delta_invalid")
                self.assertIn(expected, caught.exception.message)

        delta = self._order_delta(graph, update)
        delta["partition"]["scenario_id"] = "SC-2"
        with self.assertRaises(HarnessError) as caught:
            apply_designer_delta(graph, delta, valid_evidence_refs=set())
        self.assertEqual(caught.exception.error_code, "designer_delta_invalid")
        self.assertIn("cannot update an edge outside its scenario partition", caught.exception.message)

    def test_update_edge_copies_paired_request_inputs_only_for_replaced_contracts(self) -> None:
        graph = self._layered_sequence_graph()
        forward_mapping = [{"from": "selectedId", "to": "id", "required": True}]
        contract = {
            "schema_version": BOUNDARY_CONTRACT_VERSION,
            "consumer_operation": "select an item", "provider_operation": "load an item",
            "input_mapping": [], "auth_mapping": [], "response_mapping": [], "error_mapping": [],
        }
        for edge in graph["edges"][:4]:
            edge["boundary_contract"] = {**contract, "input_mapping": forward_mapping if edge["kind"] == "calls" else []}
        graph["artifact_digest"] = graph_digest(graph)
        response_mapping = [{"from": "item", "to": "loadedItem", "required": True}]
        delta = self._order_delta(
            graph,
            {"op": "update_edge", "edge_id": "VDE-ba", "changes": {"boundary_contract": {**contract, "response_mapping": response_mapping}}},
            {"op": "update_edge", "edge_id": "VDE-cb", "changes": {"label": "return item"}},
        )

        candidate, _ = apply_designer_delta(graph, delta, valid_evidence_refs=set())

        by_id = {edge["id"]: edge for edge in candidate["edges"]}
        self.assertEqual(by_id["VDE-ba"]["boundary_contract"]["input_mapping"], forward_mapping)
        self.assertEqual(by_id["VDE-ba"]["boundary_contract"]["response_mapping"], response_mapping)
        self.assertEqual(by_id["VDE-cb"]["boundary_contract"]["input_mapping"], [])
        self.assertEqual(delta["operations"][0]["changes"]["boundary_contract"]["input_mapping"], [])

    def test_order_edges_renumbers_behavior_edges_and_moves_the_terminal_marker(self) -> None:
        graph = self._layered_sequence_graph()
        self.assertEqual(
            [item["category"] for item in _sequence_behavior_findings(nodes=graph["nodes"], edges=graph["edges"])],
            ["sequence_terminal_invalid", "sequence_order_disconnected"],
        )
        new_edge = {"op": "add_edge", "edge": {"temp_ref": "tmp:e-ca", "from": "VDN-a", "to": "VDN-c", "kind": "calls",
                                               "label": "the user opens the third screen", "scenario_id": "SC-1"}}
        candidate, _ = apply_designer_delta(
            graph,
            self._order_delta(
                graph,
                new_edge,
                {"op": "order_edges", "scenario_id": "SC-1",
                 "edges": ["VDE-ab", "VDE-bc", "VDE-cb", "VDE-ba", "tmp:e-ca"], "terminal": "tmp:e-ca"},
            ),
            valid_evidence_refs=set(),
        )
        by_id = {item["id"]: item for item in candidate["edges"]}
        added = next(item for item in candidate["edges"] if item["id"] not in {"VDE-ab", "VDE-ba", "VDE-bc", "VDE-cb", "VDE-dep"})
        self.assertNotIn("temp_ref", added)
        self.assertEqual(
            [(by_id[edge_id]["order"], by_id[edge_id]["terminal"]) for edge_id in ("VDE-ab", "VDE-bc", "VDE-cb", "VDE-ba")],
            [(1, False), (2, False), (3, False), (4, False)],
        )
        self.assertEqual((added["order"], added["terminal"]), (5, True))
        self.assertEqual(by_id["VDE-dep"]["order"], 6)  # structural edges follow the behavior edges
        self.assertEqual(_sequence_behavior_findings(nodes=candidate["nodes"], edges=candidate["edges"]), [])

        for operation, expected in (
            ({"op": "order_edges", "edges": ["VDE-ab", "VDE-bc", "VDE-cb"]}, "missing: VDE-ba"),
            ({"op": "order_edges", "edges": ["VDE-ab", "VDE-ab", "VDE-bc", "VDE-cb", "VDE-ba"]}, "listed more than once"),
            ({"op": "order_edges", "edges": ["VDE-ab", "VDE-bc", "VDE-cb", "VDE-ba", "VDE-dep"]}, "not a calls/returns"),
            ({"op": "order_edges", "edges": ["VDE-ab", "VDE-bc", "VDE-cb", "VDE-ba"], "terminal": "VDE-ab"},
             "terminal must name the last edge"),
            ({"op": "order_edges", "scenario_id": "SC-2", "edges": ["VDE-ab"]}, "scenario of the delta partition"),
            ({"op": "order_edges", "edges": ["VDE-ab", "VDE-bc", "VDE-cb", "VDE-ba"], "after": "VDE-ab"},
             "accepts only scenario_id, edges and terminal"),
        ):
            with self.subTest(expected=expected):
                with self.assertRaises(HarnessError) as caught:
                    apply_designer_delta(graph, self._order_delta(graph, operation), valid_evidence_refs=set())
                self.assertIn(expected, caught.exception.message)
        twice = {"op": "order_edges", "edges": ["VDE-ab", "VDE-bc", "VDE-cb", "VDE-ba"]}
        with self.assertRaises(HarnessError) as repeated:
            apply_designer_delta(graph, self._order_delta(graph, twice, twice), valid_evidence_refs=set())
        self.assertIn("at most one order_edges", repeated.exception.message)

    def _repeat_request_graph(self) -> dict[str, object]:
        """Home and Profile request the same list node; only the Profile request runs its policy (UC4 design_v23 SC-2)."""

        graph = self._layered_sequence_graph()
        graph["nodes"] = [
            {**graph["nodes"][0], "id": node_id, "semantic_key": node_id, "name": name}
            for node_id, name in (("VDN-home", "Home"), ("VDN-list", "articlesList"), ("VDN-rule", "policy"),
                                  ("VDN-profile", "Profile"))
        ]
        graph["edges"] = [
            {"id": edge_id, "from": source, "to": target, "kind": kind, "label": edge_id, "scenario_id": "SC-1",
             "order": order, "terminal": order == 7}
            for edge_id, source, target, kind, order in (
                ("VDE-home-call", "VDN-home", "VDN-list", "calls", 1),
                ("VDE-home-return", "VDN-list", "VDN-home", "returns", 2),
                ("VDE-nav", "VDN-home", "VDN-profile", "calls", 3),
                ("VDE-profile-call", "VDN-profile", "VDN-list", "calls", 4),
                ("VDE-rule-call", "VDN-list", "VDN-rule", "calls", 5),
                ("VDE-rule-return", "VDN-rule", "VDN-list", "returns", 6),
                ("VDE-profile-return", "VDN-list", "VDN-profile", "returns", 7),
            )
        ]
        graph["artifact_digest"] = graph_digest(graph)
        validate_vertical_design_graph(graph, expected_run_id="run-order")
        return graph

    def test_a_repeated_request_needs_its_own_provider_messages(self) -> None:
        graph = self._repeat_request_graph()
        found = [
            item for item in _sequence_behavior_findings(nodes=graph["nodes"], edges=graph["edges"])
            if item["code"] == "sequence_request_unserved"
        ]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["subject_ref"], "SC-1:VDN-list")
        self.assertEqual(found[0]["partition"], {"scenario_id": "SC-1", "component_id": "web"})
        self.assertIn("the request VDE-home-call at order 1 from VDN-home (Home) is answered by VDE-home-return", found[0]["message"])
        self.assertIn("calls VDE-rule-call to VDN-rule (policy)", found[0]["message"])
        self.assertIn("allowed when its label differs", found[0]["expected_change"])
        # The delta that completes the scenario in construction is rejected with the same fact.
        registry = SimpleNamespace(graph=graph, valid_evidence_refs=set(), valid_guidance_refs=set())
        relabel = self._order_delta(graph, {"op": "update_edge", "edge_id": "VDE-nav", "changes": {"label": "open"}})
        with patch("sdlc_harness.agents.designer.execution._active_partition", return_value=None):
            with self.assertRaises(HarnessError) as caught:
                _reject_discontinuous_completed_scenario(
                    {"delta": relabel}, registry=registry, requirement_model={}, landscape={}, run_id="run-order"
                )
        self.assertIn("answers a request without any message of its own", caught.exception.message)
        self.assertNotIn("do not form one continuous path", caught.exception.message)

        # A refusal branch may answer before any provider runs; both requests served is fine.
        for edge in graph["edges"][:2]:
            edge.update(branch_group="refused", guard="the list is refused")
        self.assertFalse([
            item for item in _sequence_behavior_findings(nodes=graph["nodes"], edges=graph["edges"])
            if item["code"] == "sequence_request_unserved"
        ])

    def test_repair_may_not_leave_a_writable_node_answering_a_request_empty_handed(self) -> None:
        graph = self._repeat_request_graph()
        registry = SimpleNamespace(graph=graph, valid_evidence_refs=set(), valid_guidance_refs=set())
        task = {"write_scope": {"scenario_id": "SC-1", "writable_node_ids": ["VDN-list"]}, "delta_scaffold": {}}
        # design_v23 designer-0026: move the only policy pair to the Home request; Profile now returns unserved.
        reorder = self._order_delta(graph, {"op": "order_edges", "edges": [
            "VDE-home-call", "VDE-rule-call", "VDE-rule-return", "VDE-home-return", "VDE-nav", "VDE-profile-call",
            "VDE-profile-return"], "terminal": "VDE-profile-return"})
        with self.assertRaises(HarnessError) as caught:
            _reject_unserved_repeat_requests({"delta": reorder}, repair_task=task, registry=registry, run_id="run-order")
        self.assertEqual(caught.exception.error_code, "designer_delta_invalid")
        self.assertIn("the request VDE-profile-call at order 6", caught.exception.message)
        self.assertIn("Current order: 1. VDE-home-call calls", caught.exception.message)
        # The other component's side is not this target's to fix; a Harness exact scaffold is exempt.
        _reject_unserved_repeat_requests(
            {"delta": reorder}, repair_task={**task, "write_scope": {"scenario_id": "SC-1", "writable_node_ids": []}},
            registry=registry, run_id="run-order",
        )
        _reject_unserved_repeat_requests(
            {"delta": reorder}, repair_task={**task, "delta_scaffold": reorder}, registry=registry, run_id="run-order"
        )
        # A second pair with its own labels serves the Home request.
        fixed = self._order_delta(
            graph,
            {"op": "add_edge", "edge": {"from": "VDN-list", "to": "VDN-rule", "kind": "calls", "label": "home list check",
                                        "scenario_id": "SC-1", "temp_ref": "tmp:home-rule"}},
            {"op": "add_edge", "edge": {"from": "VDN-rule", "to": "VDN-list", "kind": "returns",
                                        "label": "home list answer", "scenario_id": "SC-1", "temp_ref": "tmp:home-back"}},
            {"op": "order_edges", "edges": [
                "VDE-home-call", "tmp:home-rule", "tmp:home-back", "VDE-home-return", "VDE-nav", "VDE-profile-call",
                "VDE-rule-call", "VDE-rule-return", "VDE-profile-return"], "terminal": "VDE-profile-return"},
        )
        _reject_unserved_repeat_requests({"delta": fixed}, repair_task=task, registry=registry, run_id="run-order")

    def test_repair_task_shows_other_scenarios_projections_of_its_targets(self) -> None:
        """design_v25 designer-0005 repaired SC-1's articleCreatePrisma without SC-9's projection of the same adapter."""

        def node(node_id: str, scenario: str, path: str, **extra: object) -> dict[str, object]:
            return {"id": node_id, "scenario_id": scenario, "component_id": "database", "name": node_id,
                    "contract": f"{node_id} contract", "runtime_binding": {"target": {"path": path, "symbol": "op"}},
                    "surface_contract": {"surface": "data", "experience_contract": {"x": 1}}, **extra}

        target = node("VDN-sc1", "SC-1", "create.ts")
        nodes = [
            target,
            node("VDN-sc1-other", "SC-1", "create.ts"),
            node("VDN-sc9", "SC-9", "create.ts"),
            node("VDN-cited", "SC-4", "list.ts"),
            node("VDN-evidence", "SC-5", "tags.ts"),
            node("VDN-unrelated", "SC-6", "update.ts"),
        ]
        findings = [{"subject_ref": "VDN-cited", "evidence": [{"source": "design", "ref": "VDN-evidence"},
                                                               {"source": "requirement", "ref": "VDN-unrelated"}]}]
        rows = _other_scenario_projections(target_nodes=[target], findings=findings, nodes=nodes, scenario_id="SC-1")
        self.assertEqual([row["id"] for row in rows], ["VDN-cited", "VDN-evidence", "VDN-sc9"])
        sc9 = rows[-1]
        self.assertEqual(sc9["runtime_target"], "create.ts#op")
        self.assertEqual(sc9["contract"], "VDN-sc9 contract")
        self.assertNotIn("experience_contract", sc9["surface_contract"])
        self.assertEqual(
            _other_scenario_projections(target_nodes=[target], findings=[], nodes=[target], scenario_id="SC-1"), []
        )

    def test_repair_may_not_add_a_node_binding_defect(self) -> None:
        """design_v23 designer-0042 attached a new persistence_adapter called_by its caller and was accepted."""

        graph = self._layered_sequence_graph()
        registry = SimpleNamespace(graph=graph, valid_evidence_refs=set(), valid_guidance_refs=set())
        candidate = {**graph, "nodes": [*graph["nodes"], {"id": "VDN-new", "name": "title read",
                     "runtime_binding": {"runtime_kind": "persistence_adapter"}}]}
        add = self._order_delta(graph, {"op": "add_node", "node": {"temp_ref": "tmp:new"}})
        task = {"delta_scaffold": {}}

        def finding(subject: str, code: str = "runtime_attachment_missing") -> dict[str, object]:
            return {"id": f"COMP-{subject}", "code": code, "subject_ref": subject,
                    "message": f"{subject} attachment is wrong.", "expected_change": "Fix the attachment."}

        def run(delta: dict[str, object], before: list, after: list, repair_task: dict = task) -> None:
            with patch("sdlc_harness.agents.designer.execution.apply_designer_delta",
                       return_value=(candidate, {"tmp:new": "VDN-new"})),                  patch("sdlc_harness.agents.designer.execution._composition_repair_findings",
                       side_effect=[before, after]):
                _reject_new_node_binding_findings({"delta": delta}, repair_task=repair_task, registry=registry,
                                                  requirement_model={}, landscape={}, run_id="run-order")

        with self.assertRaises(HarnessError) as caught:
            run(add, [], [finding("VDN-new")])
        self.assertEqual(caught.exception.error_code, "designer_delta_invalid")
        self.assertIn("attachment is wrong", caught.exception.message)
        self.assertIn("Allowed attachment relations for persistence_adapter: implemented_by, injected_by.",
                      caught.exception.message)
        # An untouched node's defect, an older defect, another finding kind and the Harness scaffold all pass.
        run(add, [], [finding("VDN-a")])
        run(add, [finding("VDN-new")], [finding("VDN-new")])
        run(add, [], [finding("VDN-new", code="boundary_contract_mismatch")])
        with patch("sdlc_harness.agents.designer.execution.apply_designer_delta") as applied:
            _reject_new_node_binding_findings({"delta": add}, repair_task={"delta_scaffold": add}, registry=registry,
                                              requirement_model={}, landscape={}, run_id="run-order")
        applied.assert_not_called()
        # update_node counts as touching that node.
        with self.assertRaises(HarnessError):
            run(self._order_delta(graph, {"op": "update_node", "node_id": "VDN-a", "changes": {}}), [],
                [finding("VDN-a")])

    def test_delta_completing_a_scenario_must_leave_one_continuous_path(self) -> None:
        graph = self._layered_sequence_graph()
        registry = SimpleNamespace(graph=graph, valid_evidence_refs=set(), valid_guidance_refs=set())
        appended = self._order_delta(
            graph,
            {"op": "add_edge", "edge": {"from": "VDN-b", "to": "VDN-a", "kind": "returns", "label": "final reply",
                                        "scenario_id": "SC-1", "terminal": True}},
        )
        context = {"requirement_model": {}, "landscape": {}, "run_id": "run-order"}
        execution = "sdlc_harness.agents.designer.execution._active_partition"
        with patch(execution, return_value={"partition": {"scenario_id": "SC-1", "component_id": "api"}}):
            # SC-1 still has a partition to design: its path may stay incomplete.
            _reject_discontinuous_completed_scenario({"delta": appended}, registry=registry, **context)
        with patch(execution, return_value=None):
            with self.assertRaises(HarnessError) as caught:
                _reject_discontinuous_completed_scenario({"delta": appended}, registry=registry, **context)
            message = caught.exception.message
            self.assertIn("This delta completes scenario SC-1", message)
            self.assertIn("jumps between unrelated participants at orders 2 and 3", message)
            self.assertIn("1. VDE-ab calls: VDN-a (VDN-a) -> VDN-b (VDN-b)", message)
            self.assertIn("6. new edge returns", message)
            self.assertIn("one order_edges operation", message)
            fixed = self._order_delta(
                graph,
                {"op": "order_edges", "edges": ["VDE-ab", "VDE-bc", "VDE-cb", "VDE-ba"], "terminal": "VDE-ba"},
            )
            _reject_discontinuous_completed_scenario({"delta": fixed}, registry=registry, **context)

    def test_v2_sequence_guard_blocks_missing_behavior_and_broken_order(self) -> None:
        nodes = [
            {
                "id": "VDN-ui",
                "scenario_id": "SC-2",
                "component_id": "web",
                "surface": "ui",
                "requirement_refs": ["SC-2"],
            }
        ]
        missing = _sequence_behavior_findings(
            nodes=nodes,
            edges=[
                {
                    "scenario_id": "SC-2",
                    "kind": "depends_on",
                    "order": 1,
                    "from": "VDN-ui",
                    "to": "VDN-main",
                    "terminal": False,
                }
            ],
        )
        self.assertEqual([item["category"] for item in missing], ["sequence_behavior_missing"])

        broken = _sequence_behavior_findings(
            nodes=nodes,
            edges=[
                {
                    "scenario_id": "SC-2",
                    "kind": "calls",
                    "order": 2,
                    "from": "VDN-api",
                    "to": "VDN-rule",
                    "terminal": True,
                },
                {
                    "scenario_id": "SC-2",
                    "kind": "returns",
                    "order": 3,
                    "from": "VDN-ui",
                    "to": "VDN-api",
                    "terminal": True,
                },
            ],
        )
        self.assertEqual(
            {item["category"] for item in broken},
            {"sequence_terminal_invalid", "sequence_order_disconnected"},
        )

        confirmation_nodes = [
            {
                **nodes[0],
                "scenario_id": "SC-1",
                "surface_contract": {
                    "transitions": [
                        {
                            "from": "confirmation_prompted",
                            "action": "operator confirms",
                            "to": "confirmed",
                            "outcome": "operation confirmed",
                        }
                    ]
                },
            }
        ]
        local_ui_confirmation = _sequence_behavior_findings(
            nodes=confirmation_nodes,
            edges=[
                {"scenario_id": "SC-1", "kind": "calls", "order": 1, "from": "VDN-ui", "to": "VDN-api", "terminal": False},
                {"scenario_id": "SC-1", "kind": "writes", "order": 2, "from": "VDN-api", "to": "VDN-db", "terminal": False},
                {"scenario_id": "SC-1", "kind": "returns", "order": 3, "from": "VDN-db", "to": "VDN-ui", "terminal": True},
            ],
        )
        self.assertNotIn(
            "confirmation_interaction_missing",
            {item["category"] for item in local_ui_confirmation},
        )

    def test_designer_action_budget_is_derived_from_configured_workload_policy(self) -> None:
        policy = _designer_action_budget_policy(
            settings=SimpleNamespace(
                designer_partition_action_budget=7,
                designer_scenario_repair_action_budget=3,
                designer_finalization_action_budget=2,
                designer_global_action_hard_cap=30,
            ),
            requirement_model={
                "use_case_id": "UC1",
                "scenario_contract": {
                    "scenarios": [{"id": "SC-1", "surfaces": {"api": {"status": "required"}}}]
                },
            },
            landscape={
                "components": [{"component_id": "api", "roots": ["."]}],
                "anchors": [],
                "scenario_matches": [],
            },
        )

        self.assertEqual(policy["partition_count"], 1)
        self.assertEqual(policy["scenario_count"], 1)
        self.assertEqual(policy["calculated_global_limit"], 12)

    def test_partition_action_budget_resets_for_each_partition(self) -> None:
        budgets = _new_action_budgets(
            {
                "partition_limit": 2,
                "scenario_repair_limit": 1,
                "finalization_limit": 1,
                "calculated_global_limit": 6,
            }
        )
        session = {
            "budgets": budgets,
            "active_action_budget_scope": {"kind": "partition", "key": "SC-1|web"},
        }

        _consume_action(session)
        _consume_action(session)
        self.assertIn("SC-1|web", _action_budget_exhausted_message(session))
        session["active_action_budget_scope"] = {"kind": "partition", "key": "SC-2|web"}
        self.assertEqual(_action_budget_exhausted_message(session), "")
        _consume_action(session)

        used = session["budgets"]["partition_action"]["used_by_key"]
        self.assertEqual(used, {"SC-1|web": 2, "SC-2|web": 1})
        self.assertEqual(session["budgets"]["action"]["used"], 3)

    def test_observation_allowance_keeps_one_action_of_the_real_budget_for_the_delta(self) -> None:
        self.assertEqual(_observation_allowance(6, actions_remaining=4), 3)
        self.assertEqual(_observation_allowance(6, actions_remaining=12), 6)
        self.assertEqual(_observation_allowance(6, actions_remaining=1), 0)
        self.assertEqual(_observation_allowance(6, actions_remaining=0), 0)

    def test_repair_action_budget_is_per_repair_target_not_per_scenario(self) -> None:
        budgets = _new_action_budgets(
            {"partition_limit": 2, "scenario_repair_limit": 2, "finalization_limit": 1, "calculated_global_limit": 20}
        )
        session = {"budgets": budgets}

        _activate_action_budget_scope(session, active_partition_key="SC-3|api", repair_task={"target_id": "SC-3@api"})
        _consume_action(session)
        _consume_action(session)
        self.assertIn("SC-3@api", _action_budget_exhausted_message(session))
        _activate_action_budget_scope(session, active_partition_key="SC-3|web", repair_task={"target_id": "SC-3@web"})
        self.assertEqual(_action_budget_exhausted_message(session), "")
        _consume_action(session)

        self.assertEqual(
            session["budgets"]["scenario_repair_action"]["used_by_key"], {"SC-3@api": 2, "SC-3@web": 1}
        )

    def test_invalid_evidence_and_stale_precondition_are_rejected(self) -> None:
        graph = new_vertical_design_graph(run_id="run-1", snapshot_binding=self.binding)
        delta = {
            "schema_version": DELTA_VERSION,
            "base_graph_digest": "sha256:stale",
            "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
            "operations": [{"op": "set_partition_coverage", "coverage": {"api": "covered"}}],
            "completion_claims": [],
            "unresolved_items": [],
        }
        with self.assertRaises(HarnessError) as caught:
            apply_designer_delta(graph, delta, valid_evidence_refs=set())
        self.assertEqual(caught.exception.error_code, "designer_delta_precondition_failed")
        self.assertEqual(graph["revision"], 0)

    def test_existing_authentication_claim_rejects_unknown_repository_evidence(self) -> None:
        graph = new_vertical_design_graph(run_id="run-auth-evidence", snapshot_binding=self.binding)
        contract = self._api_contract()
        contract["authentication_source"] = "existing_runtime"
        contract["authentication_evidence_refs"] = ["repo:unknown-auth#L1@sha256:missing"]
        delta = {
            "schema_version": DELTA_VERSION,
            "base_graph_digest": graph["artifact_digest"],
            "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
            "operations": [
                {
                    "op": "add_node",
                    "node": {
                        "temp_ref": "tmp:api",
                        "semantic_key": "SC-1:api",
                        "name": "Delete route",
                        "kind": "api_contract",
                        "surface": "api",
                        "disposition": "add",
                        "requirement_refs": ["REQ-1"],
                        "evidence_refs": [],
                        "evidence_reason": "The endpoint is new.",
                        "contract": "Delete the selected record.",
                        "surface_contract": contract,
                    },
                }
            ],
            "completion_claims": [],
            "unresolved_items": [],
        }

        with self.assertRaisesRegex(HarnessError, "API authentication_evidence_refs contain refs no Designer tool returned"):
            apply_designer_delta(graph, delta, valid_evidence_refs=set())

    def test_semantic_no_effect_delta_is_rejected(self) -> None:
        graph = new_vertical_design_graph(run_id="run-no-effect", snapshot_binding=self.binding)
        first, _ = apply_designer_delta(
            graph,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "web"},
                "operations": [{"op": "set_partition_coverage", "coverage": {"ui": "covered"}}],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs=set(),
        )

        with self.assertRaises(HarnessError) as caught:
            apply_designer_delta(
                first,
                {
                    "schema_version": DELTA_VERSION,
                    "base_graph_digest": first["artifact_digest"],
                    "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "web"},
                    "operations": [{"op": "set_partition_coverage", "coverage": {"ui": "covered"}}],
                    "completion_claims": [],
                    "unresolved_items": [],
                },
                valid_evidence_refs=set(),
            )

        self.assertEqual(caught.exception.error_code, "designer_delta_no_effect")

    def test_v2_rejects_v1_delta_contract(self) -> None:
        graph = new_vertical_design_graph(run_id="run-v2", snapshot_binding=self.binding)
        with self.assertRaises(HarnessError) as caught:
            apply_designer_delta(
                graph,
                {
                    "schema_version": "designer_delta_v1",
                    "base_graph_digest": graph["artifact_digest"],
                    "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                    "operations": [{"op": "set_partition_coverage", "coverage": {"api": "covered"}}],
                    "completion_claims": [],
                    "unresolved_items": [],
                },
                valid_evidence_refs=set(),
            )
        self.assertEqual(caught.exception.error_code, "designer_delta_invalid")

    def test_v2_bundle_requires_investigation_and_runtime_binding(self) -> None:
        graph = new_vertical_design_graph(run_id="run-v2-missing", snapshot_binding=self.binding)
        designed, _ = apply_designer_delta(
            graph,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": "tmp:api",
                            "semantic_key": "SC-1:api",
                            "name": "Delete route",
                            "kind": "api_contract",
                            "surface": "api",
                            "disposition": "add",
                            "requirement_refs": ["REQ-1"],
                            "evidence_refs": [],
                            "evidence_reason": "The approved endpoint is new.",
                            "contract": "Delete the selected record.",
                            "surface_contract": self._api_contract(),
                        },
                    },
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs=set(),
        )
        categories = {str(item["category"]) for item in design_bundle_findings(designed)}
        self.assertIn("design_investigation_missing", categories)
        self.assertIn("runtime_binding_missing", categories)

    def test_v2_bundle_ignores_unmaterialized_placeholder_partition(self) -> None:
        graph = new_vertical_design_graph(run_id="run-v2-placeholder", snapshot_binding=self.binding)
        graph["partitions"] = [
            {
                "use_case_id": "UC1",
                "scenario_id": "SC-2",
                "component_id": "api",
                "coverage": {"business_rule": "missing"},
                "source_observation_refs": [],
            }
        ]
        graph["artifact_digest"] = graph_digest(graph)

        categories = {str(item["category"]) for item in design_bundle_findings(graph)}

        self.assertNotIn("design_investigation_missing", categories)

    def test_v2_runtime_binding_is_evidence_backed_and_relation_checked(self) -> None:
        graph = new_vertical_design_graph(run_id="run-v2-valid", snapshot_binding=self.binding)
        source_ref = "repo:apps/api/src/routes.ts#L1@sha256:source"
        designed, _ = apply_designer_delta(
            graph,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {
                    "use_case_id": "UC1",
                    "scenario_id": "SC-1",
                    "component_id": "api",
                    "source_observation_refs": [source_ref],
                },
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": "tmp:api",
                            "semantic_key": "SC-1:api",
                            "name": "Delete route",
                            "kind": "api_contract",
                            "surface": "api",
                            "disposition": "modify",
                            "requirement_refs": ["REQ-1"],
                            "evidence_refs": ["RLA-route"],
                            "evidence_reason": "",
                            "contract": "Delete the selected record.",
                            "surface_contract": self._api_contract(),
                            "runtime_binding": {
                                "schema_version": RUNTIME_BINDING_VERSION,
                                "runtime_kind": "api_route",
                                "target": {
                                    "component_id": "api",
                                    "path": "apps/api/src/delete-route.ts",
                                    "symbol": "deleteRoute",
                                },
                                "attachment": {
                                    "relation": "registered_by",
                                    "owner_ref": "RLA-app",
                                    "owner_path": "apps/api/src/app.ts",
                                    "owner_symbol": "createApp",
                                },
                                "evidence_refs": [source_ref, "RLA-app"],
                            },
                        },
                    },
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs={"RLA-route", "RLA-app", source_ref},
        )
        landscape = {
            "components": [{"component_id": "api", "roots": ["apps/api/src"]}],
            "anchors": [
                {"anchor_id": "RLA-route", "component_id": "api", "path": "apps/api/src/delete-route.ts", "symbol": "deleteRoute"},
                {"anchor_id": "RLA-app", "component_id": "api", "path": "apps/api/src/app.ts", "symbol": "createApp"},
            ],
        }
        self.assertEqual(design_bundle_findings(designed, landscape=landscape), [])

        invalid = json.loads(json.dumps(designed))
        invalid["nodes"][0]["runtime_binding"]["attachment"]["relation"] = "rendered_by"
        invalid["artifact_digest"] = graph_digest(invalid)
        categories = {str(item["category"]) for item in design_bundle_findings(invalid, landscape=landscape)}
        self.assertIn("runtime_attachment_missing", categories)

        outside_root = json.loads(json.dumps(designed))
        outside_root["nodes"][0]["runtime_binding"]["target"]["path"] = "apps/web/src/wrong-owner.ts"
        outside_root["artifact_digest"] = graph_digest(outside_root)
        categories = {str(item["category"]) for item in design_bundle_findings(outside_root, landscape=landscape)}
        self.assertIn("component_ownership_invalid", categories)

        wrong_surface_owner = json.loads(json.dumps(designed))
        wrong_surface_owner["partitions"][0]["component_id"] = "contracts"
        wrong_surface_owner["nodes"][0]["component_id"] = "contracts"
        wrong_surface_owner["nodes"][0]["runtime_binding"]["target"]["component_id"] = "contracts"
        wrong_surface_owner["nodes"][0]["runtime_binding"]["target"]["path"] = "packages/contracts/src/delete.ts"
        wrong_surface_owner["nodes"][0]["runtime_binding"]["attachment"] = {
            "relation": "registered_by",
            "owner_ref": "RLA-contracts",
            "owner_path": "packages/contracts/src/index.ts",
            "owner_symbol": "contracts",
        }
        wrong_surface_owner["artifact_digest"] = graph_digest(wrong_surface_owner)
        wrong_landscape = {
            "components": [
                *landscape["components"],
                {"component_id": "contracts", "roots": ["packages/contracts/src"]},
            ],
            "anchors": [
                *landscape["anchors"],
                {
                    "anchor_id": "RLA-contracts",
                    "component_id": "contracts",
                    "path": "packages/contracts/src/index.ts",
                    "symbol": "contracts",
                },
            ],
        }
        categories = {
            str(item["category"])
            for item in design_bundle_findings(wrong_surface_owner, landscape=wrong_landscape)
        }
        self.assertNotIn("surface_component_mismatch", categories)

        node = designed["nodes"][0]
        invented_binding = json.loads(json.dumps(node["runtime_binding"]))
        invented_binding["evidence_refs"] = ["RLA-invented"]
        with self.assertRaises(HarnessError) as invented:
            apply_designer_delta(
                designed,
                {
                    "schema_version": DELTA_VERSION,
                    "base_graph_digest": designed["artifact_digest"],
                    "partition": {
                        "use_case_id": "UC1",
                        "scenario_id": "SC-1",
                        "component_id": "api",
                        "source_observation_refs": [source_ref],
                    },
                    "operations": [
                        {"op": "update_node", "node_id": node["id"], "changes": {"runtime_binding": invented_binding}}
                    ],
                    "completion_claims": [],
                    "unresolved_items": [],
                },
                valid_evidence_refs={"RLA-route", "RLA-app", source_ref},
            )
        self.assertEqual(invented.exception.error_code, "designer_delta_invalid")

    def test_v2_blocks_duplicate_http_operation_with_different_runtime_targets(self) -> None:
        graph = new_vertical_design_graph(run_id="run-v2-duplicate-operation", snapshot_binding=self.binding)
        source_ref = "repo:apps/api/src/app.ts#L1@sha256:source"
        valid_refs = {"RLA-route", "RLA-app", source_ref}
        for scenario_id, target_path, target_symbol in (
            ("SC-1", "apps/api/src/delete-route.ts", "deleteRoute"),
            ("SC-3", "apps/api/src/delete-retry-route.ts", "deleteRetryRoute"),
        ):
            graph, _ = apply_designer_delta(
                graph,
                {
                    "schema_version": DELTA_VERSION,
                    "base_graph_digest": graph["artifact_digest"],
                    "partition": {
                        "use_case_id": "UC1",
                        "scenario_id": scenario_id,
                        "component_id": "api",
                        "source_observation_refs": [source_ref],
                    },
                    "operations": [
                        {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                        {
                            "op": "add_node",
                            "node": {
                                "temp_ref": f"tmp:{scenario_id}:api",
                                "semantic_key": f"{scenario_id}:api",
                                "name": f"{scenario_id} delete route",
                                "kind": "api_contract",
                                "surface": "api",
                                "disposition": "modify",
                                "requirement_refs": [scenario_id],
                                "evidence_refs": ["RLA-route"],
                                "evidence_reason": "",
                                "contract": "Delete the selected record.",
                                "surface_contract": self._api_contract(),
                                "runtime_binding": {
                                    "schema_version": RUNTIME_BINDING_VERSION,
                                    "runtime_kind": "api_route",
                                    "target": {
                                        "component_id": "api",
                                        "path": target_path,
                                        "symbol": target_symbol,
                                    },
                                    "attachment": {
                                        "relation": "registered_by",
                                        "owner_ref": "RLA-app",
                                        "owner_path": "apps/api/src/app.ts",
                                        "owner_symbol": "createApp",
                                    },
                                    "evidence_refs": [source_ref, "RLA-app"],
                                },
                            },
                        },
                    ],
                    "completion_claims": [],
                    "unresolved_items": [],
                },
                valid_evidence_refs=valid_refs,
            )
        landscape = {
            "components": [{"component_id": "api", "roots": ["apps/api/src"]}],
            "anchors": [
                {
                    "anchor_id": "RLA-route",
                    "component_id": "api",
                    "path": "apps/api/src/delete-route.ts",
                    "symbol": "deleteRoute",
                },
                {
                    "anchor_id": "RLA-app",
                    "component_id": "api",
                    "path": "apps/api/src/app.ts",
                    "symbol": "createApp",
                },
            ],
        }
        categories = {
            str(item["category"])
            for item in design_bundle_findings(graph, landscape=landscape)
        }
        self.assertIn("duplicate_runtime_api_operation", categories)

        shared = json.loads(json.dumps(graph))
        shared["nodes"][1]["runtime_binding"]["target"] = dict(
            shared["nodes"][0]["runtime_binding"]["target"]
        )
        shared["artifact_digest"] = graph_digest(shared)
        shared_categories = {
            str(item["category"])
            for item in design_bundle_findings(shared, landscape=landscape)
        }
        self.assertNotIn("duplicate_runtime_api_operation", shared_categories)

    def test_v2_http_boundary_requires_authorization_mapping(self) -> None:
        graph = new_vertical_design_graph(run_id="run-v2-boundary", snapshot_binding=self.binding)
        source_ref = "repo:apps/web/src/AppShell.tsx#L1@sha256:source"
        graph, ui_refs = apply_designer_delta(
            graph,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {
                    "use_case_id": "UC1",
                    "scenario_id": "SC-1",
                    "component_id": "web",
                    "source_observation_refs": [source_ref],
                },
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"ui": "covered"}},
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": "tmp:ui",
                            "semantic_key": "SC-1:ui",
                            "name": "Delete screen",
                            "kind": "ui_interaction",
                            "surface": "ui",
                            "disposition": "add",
                            "requirement_refs": ["REQ-1"],
                            "evidence_refs": [],
                            "evidence_reason": "The screen is new.",
                            "contract": "Request deletion and render its outcome.",
                            "surface_contract": self._ui_contract(),
                            "runtime_binding": {
                                "schema_version": RUNTIME_BINDING_VERSION,
                                "runtime_kind": "ui_component",
                                "target": {"component_id": "web", "path": "apps/web/src/DeleteScreen.tsx", "symbol": "DeleteScreen"},
                                "attachment": {
                                    "relation": "rendered_by",
                                    "owner_ref": "RLA-web-app",
                                    "owner_path": "apps/web/src/AppShell.tsx",
                                    "owner_symbol": "AppShell",
                                },
                                "evidence_refs": ["RLA-web-app"],
                            },
                        },
                    },
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs={"RLA-web-app", source_ref},
        )
        api_source = "repo:apps/api/src/app.ts#L1@sha256:source"
        graph, api_refs = apply_designer_delta(
            graph,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {
                    "use_case_id": "UC1",
                    "scenario_id": "SC-1",
                    "component_id": "api",
                    "source_observation_refs": [api_source],
                },
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": "tmp:api",
                            "semantic_key": "SC-1:api",
                            "name": "Delete route",
                            "kind": "api_contract",
                            "surface": "api",
                            "disposition": "add",
                            "requirement_refs": ["REQ-1"],
                            "evidence_refs": [],
                            "evidence_reason": "The endpoint is new.",
                            "contract": "Authorize and delete the selected record.",
                            "surface_contract": self._api_contract(),
                            "runtime_binding": {
                                "schema_version": RUNTIME_BINDING_VERSION,
                                "runtime_kind": "api_route",
                                "target": {"component_id": "api", "path": "apps/api/src/delete-route.ts", "symbol": "deleteRoute"},
                                "attachment": {
                                    "relation": "registered_by",
                                    "owner_ref": "RLA-api-app",
                                    "owner_path": "apps/api/src/app.ts",
                                    "owner_symbol": "createApp",
                                },
                                "evidence_refs": ["RLA-api-app"],
                            },
                        },
                    },
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs={"RLA-api-app", api_source},
        )
        graph, _ = apply_designer_delta(
            graph,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {
                    "use_case_id": "UC1",
                    "scenario_id": "SC-1",
                    "component_id": "web",
                    "source_observation_refs": [source_ref],
                },
                "operations": [
                    {
                        "op": "add_edge",
                        "edge": {
                            "from": ui_refs["tmp:ui"],
                            "to": api_refs["tmp:api"],
                            "kind": "calls",
                            "label": "DELETE cultural heritage",
                            "scenario_id": "SC-1",
                            "terminal": True,
                            "boundary_contract": {
                                "schema_version": BOUNDARY_CONTRACT_VERSION,
                                "consumer_operation": "deleteHeritage(id)",
                                "provider_operation": "DELETE /cultural-heritage/{id}",
                                "input_mapping": [{"from": "selectedId", "to": "id", "required": True}],
                                "auth_mapping": [
                                    {
                                        "from": "The upstream gateway authenticates the operator.",
                                        "to": "The upstream gateway authenticates the operator.",
                                        "required": True,
                                    }
                                ],
                                "response_mapping": [{"from": "204", "to": "deleted", "required": True}],
                                "error_mapping": [{"from": "404", "to": "not_found", "required": True}],
                            },
                        },
                    }
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs={"RLA-web-app", source_ref},
        )
        misnamed = json.loads(json.dumps(graph))
        misnamed_edge = misnamed["edges"][0]
        misnamed_edge[BOUNDARY_CONTRACT_VERSION] = misnamed_edge.pop("boundary_contract")
        misnamed["artifact_digest"] = graph_digest(misnamed)
        with self.assertRaises(HarnessError) as caught:
            validate_vertical_design_graph(misnamed, expected_run_id="run-v2-boundary")
        self.assertIn("use boundary_contract instead", caught.exception.message)
        landscape = {
            "components": [
                {"component_id": "web", "roots": ["apps/web/src"]},
                {"component_id": "api", "roots": ["apps/api/src"]},
            ],
            "anchors": [
                {"anchor_id": "RLA-web-app", "component_id": "web", "path": "apps/web/src/AppShell.tsx", "symbol": "AppShell"},
                {"anchor_id": "RLA-api-app", "component_id": "api", "path": "apps/api/src/app.ts", "symbol": "createApp"},
            ],
        }
        legacy_invalid_graph = json.loads(json.dumps(graph))
        legacy_invalid_graph["edges"][0]["boundary_contract"]["auth_mapping"] = []
        legacy_invalid_graph["artifact_digest"] = graph_digest(legacy_invalid_graph)
        findings = design_bundle_findings(legacy_invalid_graph, landscape=landscape)
        categories = {str(item["category"]) for item in findings}
        self.assertIn("boundary_contract_mismatch", categories)
        self.assertNotIn("runtime_boundary_unreachable", categories)
        boundary_finding = next(item for item in findings if item["category"] == "boundary_contract_mismatch")
        diagnostics = boundary_finding["contract_diagnostics"]
        self.assertEqual(diagnostics["expected_provider_operation"], "DELETE /cultural-heritage/{id}")
        self.assertEqual(diagnostics["missing_input_targets"], [])
        self.assertTrue(diagnostics["auth_mapping_missing"])
        self.assertEqual(
            diagnostics["mismatches"],
            ["add auth_mapping for The upstream gateway authenticates the operator."],
        )

        repair_task = _active_repair_task(
            repair_feedback=[boundary_finding, boundary_finding],
            graph=legacy_invalid_graph,
            completed_targets=[],
            landscape=landscape,
            source="inline_composition",
        )
        coverage, update = repair_task["delta_scaffold"]["operations"]
        self.assertEqual(coverage["op"], "set_partition_coverage")
        repaired_contract = update["changes"]["boundary_contract"]
        self.assertEqual(update, {
            "op": "update_edge", "edge_id": legacy_invalid_graph["edges"][0]["id"],
            "changes": {"boundary_contract": repaired_contract},
        })
        self.assertEqual(repaired_contract["provider_operation"], "DELETE /cultural-heritage/{id}")
        self.assertEqual(repaired_contract["input_mapping"], [{"from": "selectedId", "to": "id", "required": True}])
        self.assertEqual(
            repaired_contract["auth_mapping"],
            [
                {
                    "from": "The upstream gateway authenticates the operator.",
                    "to": "The upstream gateway authenticates the operator.",
                    "required": True,
                }
            ],
        )
        self.assertTrue(repaired_contract["response_mapping"])
        self.assertTrue(repaired_contract["error_mapping"])
        conflicting = json.loads(json.dumps(graph))
        ui_node = next(item for item in conflicting["nodes"] if item["component_id"] == "web")
        ui_node["runtime_binding"]["target"] = {
            "component_id": "web",
            "path": "apps/web/src/AppShell.tsx",
            "symbol": "AppShell",
        }
        conflicting["artifact_digest"] = graph_digest(conflicting)
        conflict_categories = {
            str(item["category"])
            for item in design_bundle_findings(conflicting, landscape=landscape)
        }
        self.assertIn("planned_target_conflicts_as_is", conflict_categories)

    def test_service_boundary_operation_must_match_runtime_callable(self) -> None:
        graph = new_vertical_design_graph(run_id="run-operation-binding", snapshot_binding=self.binding)
        graph["partitions"] = [
            {
                "use_case_id": "UC1",
                "scenario_id": "SC-1",
                "component_id": component_id,
                "coverage": {surface: "covered"},
                "source_observation_refs": [f"repo:{component_id}:source"],
            }
            for component_id, surface in (("api", "business_rule"), ("database", "data"))
        ]
        graph["nodes"] = [
            {
                "id": "VDN-service",
                "use_case_id": "UC1",
                "scenario_id": "SC-1",
                "component_id": "api",
                "semantic_key": "SC-1:service",
                "name": "Duplicate check service",
                "kind": "business_rule",
                "surface": "business_rule",
                "disposition": "add",
                "requirement_refs": ["REQ-1"],
                "evidence_refs": [],
                "evidence_reason": "Required behavior is new.",
                "contract": "Check whether a matching identity already exists.",
                "runtime_binding": {
                    "schema_version": RUNTIME_BINDING_VERSION,
                    "runtime_kind": "service",
                    "target": {
                        "component_id": "api",
                        "path": "apps/api/src/cultural-heritage.ts",
                        "symbol": "checkDuplicateCulturalHeritage",
                    },
                    "attachment": {
                        "relation": "called_by",
                        "owner_ref": "RLA-api-owner",
                        "owner_path": "apps/api/src/app.ts",
                        "owner_symbol": "createApp",
                    },
                    "evidence_refs": ["RLA-api-owner"],
                },
            },
            {
                "id": "VDN-database",
                "use_case_id": "UC1",
                "scenario_id": "SC-1",
                "component_id": "database",
                "semantic_key": "SC-1:data-query",
                "name": "Duplicate identity lookup",
                "kind": "data_operation",
                "surface": "data",
                "disposition": "add",
                "requirement_refs": ["REQ-1"],
                "evidence_refs": [],
                "evidence_reason": "Required behavior is new.",
                "contract": "Query an existing record by name and origin.",
                "runtime_binding": {
                    "schema_version": RUNTIME_BINDING_VERSION,
                    "runtime_kind": "persistence_adapter",
                    "target": {
                        "component_id": "database",
                        "path": "packages/db/src/cultural-heritage.ts",
                        "symbol": "createCulturalHeritage",
                    },
                    "attachment": {
                        "relation": "implemented_by",
                        "owner_ref": "RLA-db-owner",
                        "owner_path": "packages/db/src/client.ts",
                        "owner_symbol": "getDatabaseClient",
                    },
                    "evidence_refs": ["RLA-db-owner"],
                },
            },
        ]
        graph["edges"] = [
            {
                "id": "VDE-query",
                "from": "VDN-service",
                "to": "VDN-database",
                "kind": "reads",
                "label": "look up duplicate identity",
                "scenario_id": "SC-1",
                "order": 1,
                "terminal": True,
                "boundary_contract": {
                    "schema_version": BOUNDARY_CONTRACT_VERSION,
                    "consumer_operation": "checkDuplicateCulturalHeritage",
                    "provider_operation": "queryCulturalHeritageByIdentity",
                    "input_mapping": [{"from": "identity", "to": "identity", "required": True}],
                    "auth_mapping": [],
                    "response_mapping": [{"from": "record", "to": "duplicate", "required": True}],
                    "error_mapping": [],
                },
            }
        ]
        graph["artifact_digest"] = graph_digest(graph)
        landscape = {
            "components": [
                {"component_id": "api", "roots": ["apps/api/src"]},
                {"component_id": "database", "roots": ["packages/db/src"]},
            ],
            "anchors": [],
        }

        findings = design_bundle_findings(graph, landscape=landscape)
        self.assertNotIn(
            "runtime_boundary_unreachable",
            {str(item["category"]) for item in findings},
        )
        mismatch = next(
            item for item in findings if item["category"] == "runtime_operation_binding_mismatch"
        )
        self.assertEqual(mismatch["subject_ref"], "VDN-database")
        self.assertEqual(
            mismatch["contract_diagnostics"]["expected_provider_operation"],
            "queryCulturalHeritageByIdentity",
        )
        repair_task = _active_repair_task(
            repair_feedback=[mismatch],
            graph=graph,
            completed_targets=[],
            landscape=landscape,
            source="inline_composition",
        )
        operation = next(
            item
            for item in repair_task["delta_scaffold"]["operations"]
            if item["op"] == "update_node"
        )
        self.assertEqual(operation["op"], "update_node")
        self.assertEqual(
            operation["changes"]["runtime_binding"]["target"]["symbol"],
            "queryCulturalHeritageByIdentity",
        )

        repaired = json.loads(json.dumps(graph))
        repaired["nodes"][1]["runtime_binding"]["target"]["symbol"] = (
            "CulturalHeritageRepository.queryCulturalHeritageByIdentity"
        )
        repaired["artifact_digest"] = graph_digest(repaired)
        repaired_categories = {
            str(item["category"])
            for item in design_bundle_findings(repaired, landscape=landscape)
        }
        self.assertNotIn("runtime_operation_binding_mismatch", repaired_categories)

    def test_returns_edge_must_repeat_paired_write_input_mapping(self) -> None:
        graph = new_vertical_design_graph(run_id="run-paired-returns", snapshot_binding=self.binding)
        graph["partitions"] = [
            {
                "use_case_id": "UC1",
                "scenario_id": "SC-1",
                "component_id": component_id,
                "coverage": {surface: "covered"},
                "source_observation_refs": [f"repo:{component_id}:source"],
            }
            for component_id, surface in (("api", "business_rule"), ("database", "data"))
        ]

        def node(node_id: str, component_id: str, surface: str, kind: str, path: str, symbol: str) -> dict[str, object]:
            return {
                "id": node_id,
                "use_case_id": "UC1",
                "scenario_id": "SC-1",
                "component_id": component_id,
                "semantic_key": f"SC-1:{node_id}",
                "name": symbol,
                "kind": kind,
                "surface": surface,
                "disposition": "add",
                "requirement_refs": ["REQ-1"],
                "evidence_refs": [],
                "evidence_reason": "Required behavior is new.",
                "contract": f"{symbol} behavior.",
                "runtime_binding": {
                    "schema_version": RUNTIME_BINDING_VERSION,
                    "runtime_kind": "service" if surface == "business_rule" else "persistence_adapter",
                    "target": {"component_id": component_id, "path": path, "symbol": symbol},
                    "attachment": {
                        "relation": "called_by",
                        "owner_ref": f"RLA-{component_id}-owner",
                        "owner_path": path,
                        "owner_symbol": symbol,
                    },
                    "evidence_refs": [f"RLA-{component_id}-owner"],
                },
            }

        graph["nodes"] = [
            node("VDN-service", "api", "business_rule", "business_rule", "apps/api/src/heritage.ts", "deleteHeritage"),
            node("VDN-database", "database", "data", "data_operation", "packages/db/src/heritage.ts", "deleteHeritageRecord"),
        ]

        def contract(input_mapping: list[dict[str, object]]) -> dict[str, object]:
            return {
                "schema_version": BOUNDARY_CONTRACT_VERSION,
                "consumer_operation": "deleteHeritage",
                "provider_operation": "deleteHeritageRecord",
                "input_mapping": input_mapping,
                "auth_mapping": [],
                "response_mapping": [{"from": "deleted record", "to": "deletion succeeded", "required": True}],
                "error_mapping": [],
            }

        forward = [{"from": "selectedHeritageId", "to": "id", "required": True}]
        graph["edges"] = [
            {
                "id": "VDE-write",
                "from": "VDN-service",
                "to": "VDN-database",
                "kind": "writes",
                "label": "delete the selected record",
                "scenario_id": "SC-1",
                "order": 1,
                "boundary_contract": contract(forward),
            },
            {
                "id": "VDE-return",
                "from": "VDN-database",
                "to": "VDN-service",
                "kind": "returns",
                "label": "return the deleted record",
                "scenario_id": "SC-1",
                "order": 2,
                "terminal": True,
                "boundary_contract": contract([{"from": "deleted id", "to": "selectedHeritageId", "required": True}]),
            },
        ]
        graph["artifact_digest"] = graph_digest(graph)
        landscape = {
            "components": [
                {"component_id": "api", "roots": ["apps/api/src"]},
                {"component_id": "database", "roots": ["packages/db/src"]},
            ],
            "anchors": [],
        }

        mismatches = [
            item
            for item in design_bundle_findings(graph, landscape=landscape)
            if item["category"] == "boundary_contract_mismatch"
        ]
        self.assertEqual([item["subject_ref"] for item in mismatches], ["VDE-return"])
        self.assertEqual(mismatches[0]["contract_diagnostics"]["paired_edge_id"], "VDE-write")
        repair_task = _active_repair_task(
            repair_feedback=mismatches,
            graph=graph,
            completed_targets=[],
            landscape=landscape,
            source="inline_composition",
        )
        scaffold = repair_task["delta_scaffold"]
        self.assertEqual(
            scaffold["operations"][1:],
            [{"op": "update_edge", "edge_id": "VDE-return", "changes": {"boundary_contract": contract(forward)}}],
        )
        _validate_repair_delta_scope(arguments={"delta": scaffold}, repair_task=repair_task, graph=graph, run_id=graph["run_id"])
        candidate, _ = apply_designer_delta(graph, scaffold, valid_evidence_refs=set())
        self.assertEqual(candidate["edges"], [graph["edges"][0], {**graph["edges"][1], "boundary_contract": contract(forward)}])
        self.assertNotIn(
            "boundary_contract_mismatch",
            {str(item["category"]) for item in design_bundle_findings(candidate, landscape=landscape)},
        )

    def test_new_returns_edge_gets_the_paired_input_mapping(self) -> None:
        forward = [{"from": "selectedId", "to": "id", "required": True}]

        def edge(edge_id: str, kind: str, source: str, target: str, order: int, mapping: list[object]) -> dict[str, object]:
            return {
                "id": edge_id, "from": source, "to": target, "kind": kind, "scenario_id": "SC-1", "order": order,
                "boundary_contract": {"provider_operation": "op", "input_mapping": mapping},
            }

        before = {"edges": [edge("VDE-old-calls", "calls", "VDN-a", "VDN-b", 1, forward),
                            edge("VDE-old-returns", "returns", "VDN-b", "VDN-a", 2, [])]}
        candidate = json.loads(json.dumps(before))
        # Conduit UC4 H-r1: the Designer wrote the response fields into the new returns edge's input_mapping.
        candidate["edges"].append(edge("VDE-new-returns", "returns", "VDN-b", "VDN-a", 3, [{"from": "x", "to": "y"}]))

        _copy_paired_input_mappings(candidate, before=before)

        self.assertEqual(candidate["edges"][2]["boundary_contract"]["input_mapping"], forward)
        # An edge that was already in the graph is never rewritten.
        self.assertEqual(candidate["edges"][1]["boundary_contract"]["input_mapping"], [])

    @staticmethod
    def _api_contract() -> dict[str, object]:
        return {
            "schema_version": SURFACE_CONTRACT_VERSION,
            "surface": "api",
            "operation_id": "deleteHeritage",
            "method": "DELETE",
            "path": "/cultural-heritage/{id}",
            "request_fields": [{"name": "id", "type": "string", "location": "path"}],
            "responses": [
                {"status": "204", "outcome": "record deleted"},
                {"status": "404", "outcome": "record not found"},
            ],
            "authentication": "The upstream gateway authenticates the operator.",
            "authentication_required": True,
            "authentication_source": "external_dependency",
            "authentication_requirement_refs": [],
            "authentication_evidence_refs": [],
            "authorization": "authenticated operator",
            "authorization_required": True,
        }

    @staticmethod
    def _ui_contract() -> dict[str, object]:
        return {
            "schema_version": SURFACE_CONTRACT_VERSION,
            "surface": "ui",
            "entrypoint": "delete control",
            "states": ["ready", "deleted", "error"],
            "transitions": [
                {"from": "ready", "action": "confirm delete", "to": "deleted", "outcome": "record deleted"}
            ],
            "validations": ["A record is selected."],
            "outcomes": ["record deleted", "error shown"],
            "runtime_surface": {
                "schema_version": RUNTIME_SURFACE_BINDING_VERSION,
                "screen_id": "delete-screen",
                "entrypoint": "apps/web/src/AppShell.tsx#AppShell",
                "composition_path": ["apps/web/src/AppShell.tsx#AppShell", "apps/web/src/DeleteScreen.tsx#DeleteScreen"],
                "required_inputs": [],
                "runnable_status": "bound",
                "evidence_refs": [],
            },
        }

    def test_bundle_contract_is_additive_but_required_for_bundle_readiness(self) -> None:
        graph = new_vertical_design_graph(
            run_id="run-bundle",
            snapshot_binding=self.binding,
        )
        designed, refs = apply_designer_delta(
            graph,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": "tmp:api",
                            "semantic_key": "SC-1:api",
                            "name": "Create heritage endpoint",
                            "kind": "api_contract",
                            "surface": "api",
                            "disposition": "add",
                            "requirement_refs": ["REQ-1"],
                            "evidence_refs": [],
                            "evidence_reason": "No matching route exists in the frozen landscape.",
                            "contract": "Create a cultural heritage record.",
                        },
                    },
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs=set(),
        )
        self.assertEqual(design_bundle_findings(designed)[0]["category"], "surface_contract_missing")
        enriched, _ = apply_designer_delta(
            designed,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": designed["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [
                    {
                        "op": "update_node",
                        "node_id": refs["tmp:api"],
                        "changes": {
                            "surface_contract": {
                                "schema_version": SURFACE_CONTRACT_VERSION,
                                "surface": "api",
                                "operation_id": "createHeritage",
                                "method": "POST",
                                "path": "/cultural-heritage",
                                "request_fields": [{"name": "name", "type": "string", "location": "body"}],
                                "responses": [{"status": "201", "outcome": "record created"}],
                                "authorization": "authenticated agency operator",
                            }
                        },
                    }
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs=set(),
        )
        self.assertNotIn("surface_contract_missing", {item["category"] for item in design_bundle_findings(enriched)})
        self.assertEqual(render_design_projections(enriched)["surface_view"]["schema_version"], "design_surface_view_v2")

    def test_delta_cannot_mutate_a_node_from_another_partition(self) -> None:
        graph = new_vertical_design_graph(run_id="run-1", snapshot_binding=self.binding)
        created, refs = apply_designer_delta(
            graph,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": "tmp:api",
                            "semantic_key": "SC-1:api",
                            "name": "Route",
                            "kind": "api_contract",
                            "surface": "api",
                            "disposition": "reuse",
                            "requirement_refs": ["REQ-1"],
                            "evidence_refs": ["RLA-0000000000000001"],
                            "evidence_reason": "",
                            "contract": "Handle request.",
                        },
                    },
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs={"RLA-0000000000000001"},
        )
        with self.assertRaises(HarnessError) as caught:
            apply_designer_delta(
                created,
                {
                    "schema_version": DELTA_VERSION,
                    "base_graph_digest": created["artifact_digest"],
                    "partition": {"use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "api"},
                    "operations": [{"op": "update_node", "node_id": refs["tmp:api"], "changes": {"contract": "Wrong partition."}}],
                    "completion_claims": [],
                    "unresolved_items": [],
                },
                valid_evidence_refs={"RLA-0000000000000001"},
            )
        self.assertEqual(caught.exception.error_code, "designer_delta_invalid")

    def test_distinct_labeled_interactions_share_endpoints_and_project_as_typed_operations(self) -> None:
        graph = new_vertical_design_graph(run_id="run-edges", snapshot_binding=self.binding)
        designed, _ = apply_designer_delta(
            graph,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"api": "covered", "business_rule": "covered"}},
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": "tmp:source",
                            "semantic_key": "SC-1:api",
                            "name": "Insertion Endpoint",
                            "kind": "api_contract",
                            "surface": "api",
                            "disposition": "add",
                            "requirement_refs": ["REQ-1"],
                            "evidence_refs": [],
                            "evidence_reason": "The feature endpoint is new planned work.",
                            "contract": "Accept and confirm insertion requests.",
                        },
                    },
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": "tmp:target",
                            "semantic_key": "SC-1:rule",
                            "name": "Insertion Rule",
                            "kind": "business_rule",
                            "surface": "business_rule",
                            "disposition": "add",
                            "requirement_refs": ["REQ-1"],
                            "evidence_refs": [],
                            "evidence_reason": "The feature rule is new planned work.",
                            "contract": "Validate and confirm insertion data.",
                        },
                    },
                    {"op": "add_edge", "edge": {"from": "tmp:source", "to": "tmp:target", "kind": "calls", "label": "validate submitted data", "scenario_id": "SC-1"}},
                    {"op": "add_edge", "edge": {"from": "tmp:source", "to": "tmp:target", "kind": "calls", "label": "confirm operation", "scenario_id": "SC-1", "branch_group": "confirmed", "guard": "operator confirms", "terminal": True}},
                    {"op": "add_edge", "edge": {"from": "tmp:source", "to": "tmp:target", "kind": "depends_on", "label": "guarded branch contract", "scenario_id": "SC-1"}},
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs=set(),
        )

        self.assertEqual(len(designed["edges"]), 3)
        self.assertEqual(len({item["id"] for item in designed["edges"]}), 3)
        projections = render_design_projections(designed)
        sequence = projections["sequence_graph"]["sequenceDiagrams"][0]
        messages = sequence["messages"]
        self.assertEqual([item["message"] for item in messages], ["validateSubmittedData()", "confirmOperation()"])
        self.assertEqual(sequence["controlFlows"][0]["type"], "opt")
        self.assertEqual(sequence["controlFlows"][0]["condition"], "operator confirms")
        self.assertTrue(messages[1]["controlPath"])
        self.assertTrue(messages[1]["terminal"])
        self.assertIn("opt operator confirms", projections["design_markdown"])
        receiver = next(item for item in projections["class_graph"]["nodes"] if item["className"] == "Insertion Rule")
        self.assertEqual({item["name"] for item in receiver["methods"]}, {"confirmOperation", "validateSubmittedData"})

        by_label = {item["label"]: item for item in designed["edges"]}
        reordered, _ = apply_designer_delta(
            designed,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": designed["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [
                    {"op": "remove_edge", "edge_id": by_label["validate submitted data"]["id"]},
                    {"op": "remove_edge", "edge_id": by_label["confirm operation"]["id"]},
                    {"op": "add_edge", "edge": {"from": designed["nodes"][0]["id"], "to": designed["nodes"][1]["id"], "kind": "calls", "label": "confirm operation", "scenario_id": "SC-1"}},
                    {"op": "add_edge", "edge": {"from": designed["nodes"][0]["id"], "to": designed["nodes"][1]["id"], "kind": "calls", "label": "validate submitted data", "scenario_id": "SC-1"}},
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs=set(),
        )
        reordered_messages = render_design_projections(reordered)["sequence_graph"]["sequenceDiagrams"][0]["messages"]
        self.assertEqual([item["message"] for item in reordered_messages], ["confirmOperation()", "validateSubmittedData()"])

        validate_edge = by_label["validate submitted data"]
        replaced, _ = apply_designer_delta(
            designed,
            {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": designed["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [
                    {"op": "remove_edge", "edge_id": validate_edge["id"]},
                    {
                        "op": "add_edge",
                        "edge": {
                            "from": validate_edge["from"],
                            "to": validate_edge["to"],
                            "kind": validate_edge["kind"],
                            "label": validate_edge["label"],
                            "scenario_id": "SC-1",
                            "terminal": True,
                        },
                    },
                ],
                "completion_claims": [],
                "unresolved_items": [],
            },
            valid_evidence_refs=set(),
        )
        replaced_validate = next(item for item in replaced["edges"] if item["id"] == validate_edge["id"])
        self.assertEqual(replaced_validate["order"], validate_edge["order"])
        self.assertTrue(replaced_validate["terminal"])
        with self.assertRaises(HarnessError) as missing_edge:
            apply_designer_delta(
                reordered,
                {
                    "schema_version": DELTA_VERSION,
                    "base_graph_digest": reordered["artifact_digest"],
                    "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                    "operations": [{"op": "remove_edge", "edge_id": "VDE-missing"}],
                    "completion_claims": [],
                    "unresolved_items": [],
                },
                valid_evidence_refs=set(),
            )
        self.assertIn("existing Design edge", missing_edge.exception.message)


class DesignerToolSecurityTest(unittest.TestCase):
    def test_repo_read_rejects_traversal_and_allows_profile_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "apps" / "api" / "src" / "route.ts"
            source.parent.mkdir(parents=True)
            source.write_text("export const route = '/health';\n", encoding="utf-8")
            landscape = {
                "components": [{"component_id": "api", "roots": ["apps/api"], "file_refs": ["apps/api/src/route.ts"]}],
                "anchors": [
                    {
                        "anchor_id": "RLA-0000000000000001",
                        "kind": "source_file",
                        "component_id": "api",
                        "path": "apps/api/src/route.ts",
                        "symbol": "",
                        "evidence_source": "test",
                    }
                ],
                "scenario_matches": [
                    {
                        "scenario_id": "SC-1",
                        "surface": "api",
                        "candidate_anchor_refs": ["RLA-0000000000000001"],
                    }
                ],
                "snapshot": {},
            }
            graph = new_vertical_design_graph(run_id="run-1", snapshot_binding=self._binding())
            registry = DesignerToolRegistry(
                run_id="run-1",
                target_path=root,
                landscape=landscape,
                graph=graph,
                fake_mode=True,
            )

            output, refs = registry.execute("repo.read", {"path": "apps/api/src/route.ts", "start_line": 1})
            self.assertIn("export const route", output["content"])
            self.assertTrue(refs[0].startswith("repo:apps/api/src/route.ts#L1@sha256:"))
            surface_matches, surface_refs = registry.execute(
                "landscape.search",
                {"scenario_id": "SC-1", "surface": "api"},
            )
            self.assertEqual(surface_matches["count"], 1)
            self.assertEqual(surface_refs, ["RLA-0000000000000001"])
            with self.assertRaises(HarnessError) as caught:
                registry.execute("repo.read", {"path": "../secret.txt"})
            self.assertEqual(caught.exception.error_code, "designer_repo_path_unsafe")
            # repo.read_batch: a wrong path is reported per file and does not waste the other reads of the call.
            batch, batch_refs = registry.execute(
                "repo.read_batch",
                {"requests": [{"path": "apps/api/src/route.ts"}, {"path": "apps/api/src/missing.ts"}, {"path": "../secret.txt"}]},
            )
            self.assertEqual(
                [(item["request_index"], item.get("error", "")) for item in batch["results"]],
                [(0, ""), (1, "designer_evidence_not_found"), (2, "designer_repo_path_unsafe")],
            )
            self.assertIn("export const route", batch["results"][0]["content"])
            self.assertEqual(batch_refs, [batch["results"][0]["evidence_ref"]])
            for invalid in (
                {"requests": []},
                {"requests": [{"path": "apps/api/src/route.ts"}] * 9},
                {"requests": [{"start_line": 1}]},
                {"path": "apps/api/src/route.ts"},
            ):
                with self.assertRaises(HarnessError) as bad_batch:
                    registry.execute("repo.read_batch", invalid)
                self.assertEqual(bad_batch.exception.error_code, "designer_tool_input_invalid")
            with self.assertRaises(HarnessError) as nothing_read:
                registry.execute("repo.read_batch", {"requests": [{"path": "apps/api/src/missing.ts"}]})
            self.assertEqual(nothing_read.exception.error_code, "designer_evidence_not_found")
            with self.assertRaises(HarnessError) as missing_anchor:
                registry.execute("landscape.get_anchor", {"anchor_id": "RLA-missing"})
            self.assertEqual(missing_anchor.exception.error_code, "designer_evidence_not_found")
            missing_index, _ = registry.execute("codegraph.query", {"query": "route"})
            self.assertEqual(missing_index["status"], "unavailable")
            self.assertEqual(missing_index["uncertainty"], "target_repo_codegraph_missing")
            self.assertFalse((root / ".codegraph").exists())

            source.write_text("".join(f"line {index}\n" for index in range(1, 151)), encoding="utf-8")
            whole, _ = registry.execute("repo.read", {"path": "apps/api/src/route.ts"})
            self.assertEqual((whole["end_line"], whole["truncated"]), (150, False))  # no 80-line default cut
            source.write_text("x" * 20_000, encoding="utf-8")
            bounded, _ = registry.execute("repo.read", {"path": "apps/api/src/route.ts", "start_line": 1})
            self.assertLessEqual(len(bounded["content"]), 8_000)
            self.assertTrue(bounded["truncated"])

            link = root / "apps" / "api" / "src" / "route-link.ts"
            try:
                link.symlink_to(source)
            except OSError:
                pass
            else:
                landscape["components"][0]["file_refs"].append("apps/api/src/route-link.ts")
                with self.assertRaises(HarnessError) as symlink:
                    registry.execute("repo.read", {"path": "apps/api/src/route-link.ts"})
                self.assertEqual(symlink.exception.error_code, "designer_repo_path_unsafe")

    @staticmethod
    def _binding() -> dict[str, object]:
        return {"requirement_digest": "req", "repo_landscape_digest": "repo", "workspace_ref": "run_workspace_v1", "base_sha": "abc"}


class _FailingDesignerClient:
    def complete_messages(self, **_: object) -> LlmCompletion:
        raise HarnessError("llm_transport_failed", "Temporary Designer transport failure.")


class _ScriptedDesignerClient:
    def __init__(self, actions: list[dict[str, object] | str]):
        self.actions = list(actions)
        self.prompts: list[str] = []

    def complete_messages(self, **_: object) -> LlmCompletion:
        action = self.actions.pop(0)
        return LlmCompletion(content=action if isinstance(action, str) else json.dumps(action))

    def complete_with_metadata(self, *, prompt: str, **_: object) -> LlmCompletion:
        self.prompts.append(prompt)
        return self.complete_messages()


class DesignerResumeTest(unittest.TestCase):
    def test_evidence_blocker_requires_investigation_and_stops_without_a_delta(self) -> None:
        blocker = {"action": "design.report_blocker", "arguments": {
            "target_ref": "src/handler.ts#handler", "missing_facts": ["provider binding"],
            "reason": "The inspected source imports a provider whose definition is unavailable.",
        }}
        for first_attempt in ("read", "missing_read", "symbols", "premature"):
            with self.subTest(first_attempt=first_attempt), tempfile.TemporaryDirectory() as temp:
                root = Path(temp); target = root / "target"; (target / "src").mkdir(parents=True)
                (target / "src/handler.ts").write_text("export function handler() {}", encoding="utf-8")
                store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
                settings = SimpleNamespace(llm_mode="deepseek", design_llm_call_budget=8, llm_structured_max_tokens=1000)
                requirement = {"use_case_id": "UC-general", "scenario_contract": {"scenarios": [
                    {"id": "SC-1", "kind": "main", "surfaces": {"api": {"status": "required"}}}]}}
                landscape = {"artifact_digest": "sha256:repo", "components": [{"component_id": "api", "roots": ["src"]}],
                             "anchors": [], "scenario_matches": []}
                binding = {"requirement_digest": "sha256:req", "repo_landscape_digest": "sha256:repo",
                           "workspace_ref": "run_workspace_v1", "base_sha": "abc123"}
                actions = ([blocker] * 4 if first_attempt == "premature" else [
                    ({"action": "codegraph.query", "arguments": {"operation": "symbols", "query": "handler"}} if first_attempt == "symbols" else
                     {"action": "repo.read", "arguments": {"path": "src/handler.ts" if first_attempt == "read" else "src/missing.ts"}}), blocker])
                with patch("sdlc_harness.agents.designer.tools.DesignerToolRegistry._codegraph_query", return_value=(
                    {"status": "available", "operation": "symbols", "evidence": "handler", "evidence_scope": "navigation_only"}, ["codegraph:sha256:navigation"]
                )), self.assertRaises(DesignerExecutionError) as caught:
                    DesignerToolLoopExecutor(uiux_provider=_FAKE_UIUX, settings=settings, store=store,
                        llm_client=_ScriptedDesignerClient(actions)).execute(run_id="run-evidence-blocker",
                            requirement_model=requirement, landscape=landscape, target_path=target, snapshot_binding=binding)
                session = json.loads((root / caught.exception.session_path).read_text(encoding="utf-8"))
                self.assertEqual(session["graph"]["revision"], 0)
                self.assertFalse(session.get("delta_paths"))
                if first_attempt == "premature":
                    self.assertEqual(caught.exception.error_code, "designer_invalid_action_exhausted")
                    self.assertNotIn("evidence_blocker", session)
                else:
                    self.assertEqual(caught.exception.error_code, "design_evidence_insufficient")
                    self.assertEqual(session["evidence_blocker"]["missing_facts"], ["provider binding"])
                    self.assertEqual(session["observations"][-1]["tool_id"], "design.report_blocker")
                    self.assertGreater(session["budgets"]["action"]["used"], 0)
                    if first_attempt == "symbols":
                        self.assertFalse(session.get("source_observations"))

    def test_complete_is_rejected_while_a_partition_is_active(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target"
            target.mkdir()
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            settings = SimpleNamespace(
                llm_mode="deepseek",
                design_llm_call_budget=8,
                llm_structured_max_tokens=1000,
            )
            requirement = {
                "use_case_id": "UC-general",
                "scenario_contract": {
                    "scenarios": [
                        {"id": "SC-pending", "kind": "main", "surfaces": {"api": {"status": "required"}}}
                    ]
                },
            }
            landscape = {
                "artifact_digest": "sha256:repo",
                "components": [{"component_id": "api", "roots": ["."]}],
                "anchors": [],
                "scenario_matches": [],
            }
            binding = {
                "requirement_digest": "sha256:req",
                "repo_landscape_digest": "sha256:repo",
                "workspace_ref": "run_workspace_v1",
                "base_sha": "abc123",
            }
            client = _ScriptedDesignerClient(
                [{"action": "complete", "arguments": {}} for _ in range(4)]
            )

            with patch(
                "sdlc_harness.agents.designer.execution.completion_findings",
                return_value=[],
            ), self.assertRaises(DesignerExecutionError) as caught:
                DesignerToolLoopExecutor(uiux_provider=_FAKE_UIUX, settings=settings, store=store, llm_client=client).execute(
                    run_id="run-pending-complete",
                    requirement_model=requirement,
                    landscape=landscape,
                    target_path=target,
                    snapshot_binding=binding,
                )

            self.assertEqual(caught.exception.error_code, "designer_invalid_action_exhausted")
            self.assertEqual(caught.exception.progress["invalid_action_budget"]["used"], 4)
            session = json.loads((root / caught.exception.session_path).read_text(encoding="utf-8"))
            self.assertEqual(
                [item.get("code") for item in session["observations"]],
                ["active_work_pending"] * 4,
            )
            self.assertIn("active_partition SC-pending|api", session["last_invalid_action"])

    def test_setup_harness_error_uses_designer_execution_contract_and_pauses_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target"
            target.mkdir()
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            settings = SimpleNamespace(llm_mode="deepseek")
            requirement = {
                "use_case_id": "UC-general",
                "scenario_contract": {
                    "scenarios": [
                        {"id": "SC-1", "kind": "main", "surfaces": {"api": {"status": "required"}}}
                    ]
                },
            }
            landscape = {
                "artifact_digest": "sha256:repo",
                "components": [{"component_id": "api", "roots": ["."]}],
                "anchors": [],
                "scenario_matches": [],
            }
            binding = {
                "requirement_digest": "sha256:req",
                "repo_landscape_digest": "sha256:repo",
                "workspace_ref": "run_workspace_v1",
                "base_sha": "abc123",
            }

            with patch(
                "sdlc_harness.agents.designer.execution.DesignerToolRegistry",
                side_effect=HarnessError(
                    "target_repo_codegraph_failed",
                    "CodeGraph setup failed.",
                ),
            ), self.assertRaises(DesignerExecutionError) as caught:
                DesignerToolLoopExecutor(
                    uiux_provider=_FAKE_UIUX,
                    settings=settings,
                    store=store,
                    llm_client=_ScriptedDesignerClient([]),
                ).execute(
                    run_id="run-setup-error",
                    requirement_model=requirement,
                    landscape=landscape,
                    target_path=target,
                    snapshot_binding=binding,
                )

            self.assertEqual(caught.exception.error_code, "target_repo_codegraph_failed")
            self.assertTrue(caught.exception.retriable)
            session = json.loads((root / caught.exception.session_path).read_text(encoding="utf-8"))
            self.assertEqual(session["status"], "paused")
            self.assertEqual(session["last_error"]["error_code"], "target_repo_codegraph_failed")

    def test_designer_action_normalizes_only_schema_valid_extra_closing_brace(self) -> None:
        payload = {
            "action": "design.propose_delta",
            "arguments": {
                "delta": {
                    "schema_version": "designer_delta_v2",
                    "base_graph_digest": "sha256:graph",
                    "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "database"},
                    "operations": [
                        {"op": "set_partition_coverage", "coverage": {"data": "covered"}},
                        {
                            "op": "add_node",
                            "node": {
                                "temp_ref": "tmp:SC-1:data",
                                "surface_contract": {
                                    "schema_version": "design_surface_contract_v1",
                                    "surface": "data",
                                },
                                "runtime_binding": {
                                    "schema_version": "runtime_binding_v1",
                                    "runtime_kind": "persistence_adapter",
                                    "target": {
                                        "component_id": "database",
                                        "path": "packages/db/src/items.ts",
                                        "symbol": "insertItem",
                                    },
                                    "attachment": {
                                        "relation": "injected_by",
                                        "owner_ref": "RLA-db",
                                        "owner_path": "packages/db/src/client.ts",
                                        "owner_symbol": "getDatabaseClient",
                                    },
                                    "evidence_refs": ["RLA-db"],
                                },
                            },
                        },
                    ],
                    "completion_claims": [{"scenario_id": "SC-1", "surfaces": ["data"]}],
                    "unresolved_items": [],
                }
            },
        }
        valid = json.dumps(payload, separators=(",", ":"))
        marker = '}}}],"completion_claims"'
        self.assertIn(marker, valid)
        malformed = valid.replace(marker, '}}}}],"completion_claims"', 1)

        parsed, normalization = _parse_designer_tool_action(
            malformed,
            require_runtime_binding=True,
        )

        self.assertEqual(parsed, payload)
        self.assertEqual(normalization["kind"], "removed_single_extra_closing_brace")

    def test_harness_sets_the_delta_digest_to_the_prompt_graph(self) -> None:
        # design_v20 designer-0031 and 0058 mistyped the 71-character digest by hand.
        from sdlc_harness.agents.designer.execution import _apply_prompt_graph_digest

        arguments = {"delta": {"base_graph_digest": "sha256:abc", "operations": []}}
        fixed, note = _apply_prompt_graph_digest(arguments, prompt_digest="sha256:abcd")
        self.assertEqual(fixed["delta"]["base_graph_digest"], "sha256:abcd")
        self.assertEqual(note, {"written": "sha256:abc", "applied": "sha256:abcd"})
        self.assertEqual(arguments["delta"]["base_graph_digest"], "sha256:abc")
        same, none = _apply_prompt_graph_digest(fixed, prompt_digest="sha256:abcd")
        self.assertIs(same, fixed)
        self.assertIsNone(none)
        # Without a recorded prompt digest nothing is replaced.
        self.assertEqual(_apply_prompt_graph_digest(arguments, prompt_digest=""), (arguments, None))

    def test_text_after_the_action_object_fails_closed_and_argument_summary_moves_up(self) -> None:
        # design_v20 designer-0031 ("Wait ... producing the full correct delta now" after a stub) and 0049 (an extra
        # closer ended the object before its summary) were accepted with the rest silently dropped.
        from sdlc_harness.agents.designer.execution import _json_structure_hint

        read = {"action": "repo.read_batch", "arguments": {"requests": [{"path": "a.ts"}]}, "summary": "read a"}
        text = json.dumps(read, separators=(",", ":"))
        trailing = text + "\n\nWait - I must re-check this. Producing the full action now."
        with self.assertRaisesRegex(json.JSONDecodeError, "Extra data after the action object"):
            _parse_designer_tool_action(trailing, require_runtime_binding=True, repair_closers=True)
        self.assertIn("The action object ended at character", _json_structure_hint(trailing))
        # Tool-call markup after the object (design_v20 0011) is still ignored.
        parsed, normalization = _parse_designer_tool_action(
            text + "</｜｜DSML｜｜ invoke>", require_runtime_binding=True, repair_closers=True
        )
        self.assertEqual(parsed, read)
        self.assertEqual(normalization, {})
        self.assertEqual(_json_structure_hint(text + "</｜｜DSML｜｜ invoke>"), "")

        # An extra closer that cut off only the top-level summary (design_v20 0049, 0065) is rejoined.
        bare = {"action": "repo.read_batch", "arguments": {"requests": [{"path": "a.ts"}]}}
        cut = json.dumps(bare, separators=(",", ":")) + ',"summary":"read a"}'
        parsed, normalization = _parse_designer_tool_action(cut, require_runtime_binding=True, repair_closers=True)
        self.assertEqual(parsed, read)
        self.assertEqual(normalization["kind"], "rejoined_cut_summary")
        # Anything else cut off still fails closed.
        with self.assertRaises(json.JSONDecodeError):
            _parse_designer_tool_action(
                json.dumps(bare, separators=(",", ":")) + ',"summary":"read a","extra":1}',
                require_runtime_binding=True,
                repair_closers=True,
            )

        # A summary written inside arguments becomes the action summary.
        nested = {"action": "repo.read_batch", "arguments": {"requests": [{"path": "a.ts"}], "summary": "read a"}}
        parsed, normalization = _parse_designer_tool_action(
            json.dumps(nested), require_runtime_binding=True, repair_closers=True
        )
        self.assertEqual(parsed, read)
        self.assertEqual(normalization["kind"], "relocated_summary")

    def test_designer_prompt_prioritizes_last_rejected_action(self) -> None:
        message = "Design edge already exists: VDE-duplicate."

        prompt = _designer_prompt(
            requirement_model={},
            landscape={},
            graph={"schema_version": GRAPH_VERSION, "nodes": [], "edges": [], "partitions": []},
            observations=[],
            repair_feedback=[],
            active_partition=None,
            repair_task=None,
            observations_since_delta=0,
            last_invalid_action=message,
        )

        # The rejection changes between calls, so it closes the prompt; a fixed pointer at the top announces it.
        self.assertIn("any rejection of your previous action (fix it before doing anything else)", prompt.split("\n\n", 1)[0])
        self.assertTrue(prompt.rstrip().endswith("Do not resend the rejected delta unchanged."))
        self.assertIn(message, prompt)
        self.assertIn("Do not resend the rejected delta unchanged.", prompt)
        self.assertIn("completion_claims must be objects shaped exactly", prompt)
        self.assertIn("a returns edge must not map only the response", prompt)
        self.assertIn("represent that confirmation in the UI surface contract", prompt)
        self.assertIn("Do not invent a preliminary backend verification round trip", prompt)
        self.assertNotIn("separate outgoing confirmation interaction", prompt)
        self.assertIn("never bind a query operation to a create/update/delete callable", prompt)
        # Conduit UC4 H-r1: SC-3/SC-4 named several requests but the Designer kept one api node and dropped the rest.
        self.assertIn("own api_contract node (one method and path each)", prompt)
        self.assertIn("Never leave out an operation the scenario names.", prompt)
        # Same run: the prompt said "component/runtime boundaries" while the gate checks only different components.
        self.assertIn("an edge between two nodes of the same component needs none", prompt)
        self.assertIn(
            "onto each new returns edge and each returns edge whose boundary_contract you replace with update_edge",
            prompt,
        )
        self.assertIn("a source other than none means optional authentication", prompt)

    def test_designer_prompt_has_unambiguous_flow_and_tool_contracts(self) -> None:
        prompt = _designer_prompt(
            requirement_model={},
            landscape={},
            graph={"schema_version": GRAPH_VERSION, "nodes": [], "edges": [], "partitions": []},
            observations=[],
            repair_feedback=[],
            active_partition=None,
            repair_task=None,
            observations_since_delta=0,
            last_invalid_action="",
        )

        self.assertNotIn("For an alternative or Every scenario", prompt)
        self.assertIn("design.propose_delta(delta); complete()", prompt)
        self.assertIn(
            'completion_claims must be objects shaped exactly like {"scenario_id":"SC-1","surfaces":["ui","api"]}',
            prompt,
        )
        self.assertNotIn('"surfaces":["ui|api|business_rule|data|interaction"]', prompt)
        self.assertIn("schema_version exactly design_surface_contract_v1", prompt)
        self.assertIn("A UI transition outcome is the observable postcondition", prompt)
        self.assertIn("it is not a separately ordered runtime event or mechanism", prompt)
        self.assertIn("never put Requirement provenance E-*", prompt)
        self.assertIn("For disposition=add, leave node.evidence_refs empty", prompt)
        self.assertNotIn("active_repair_task write_scope", prompt)
        self.assertNotIn("active_partition.branch_parent_requirement", prompt)
        self.assertNotIn("Start from delta_scaffold", prompt)

    def test_designer_prompt_isolates_active_scenario_requirement_behavior(self) -> None:
        requirement = {
            "schema_version": "requirement_model_v2",
            "revision": 4,
            "run_id": "run-1",
            "use_case": {"id": "UC-1", "name": "Delete cultural heritage"},
            "scenario_contract": {
                "scenarios": [
                    {
                        "id": "SC-1",
                        "kind": "main",
                        "name": "Delete after confirmation",
                        "actor_refs": ["ACT-1"],
                        "surfaces": {
                            "api": {
                                "status": "required",
                                "requirement_refs": ["MF-4", "BR-1", "AC-1"],
                            }
                        },
                    },
                    {
                        "id": "SC-3",
                        "kind": "exception",
                        "name": "Connection interruption",
                        "surfaces": {
                            "api": {
                                "status": "required",
                                "requirement_refs": ["EF-1", "AC-3"],
                            }
                        },
                    },
                ]
            },
            "flows": {
                "main": [{"id": "MF-4", "action": "Delete the selected item."}],
                "alternatives": [],
                "exceptions": [{"id": "EF-1", "outcome": "Roll back after connection interruption."}],
            },
            "business_rules": [{"id": "BR-1", "text": "Delete only after confirmation."}],
            "acceptance_criteria": [
                {"id": "AC-1", "text": "The confirmed item is deleted."},
                {"id": "AC-3", "text": "The interrupted operation is rolled back."},
            ],
        }
        active_partition = {
            "partition": {"use_case_id": "UC-1", "scenario_id": "SC-1", "component_id": "api"},
            "missing_surfaces": ["api"],
            "surface_work": [
                {
                    "surface": "api",
                    "requirement_refs": ["MF-4", "BR-1", "AC-1"],
                    "contract": {
                        "status": "required",
                        "requirement_refs": ["MF-4", "BR-1", "AC-1"],
                    },
                }
            ],
        }

        prompt = _designer_prompt(
            requirement_model=requirement,
            landscape={},
            graph={"schema_version": GRAPH_VERSION, "nodes": [], "edges": [], "partitions": []},
            observations=[],
            repair_feedback=[],
            active_partition=active_partition,
            repair_task=None,
            observations_since_delta=0,
            last_invalid_action="",
            last_review_feedback="SC-3 rollback behavior belongs to the exception scenario.",
        )

        payload = designer_prompt_payload(prompt)
        active_slice = payload["active_requirement_slice"]
        self.assertNotIn("requirement", payload)
        self.assertEqual(
            active_slice["allowed_requirement_refs"],
            ["MF-4", "BR-1", "AC-1"],
        )
        self.assertEqual(
            {item["id"] for item in active_slice["requirements"]},
            {"MF-4", "BR-1", "AC-1"},
        )
        self.assertEqual(
            payload["requirement_context"]["scenario_index"],
            [
                {"id": "SC-1", "kind": "main", "required_surfaces": ["api"]},
                {"id": "SC-3", "kind": "exception", "required_surfaces": ["api"]},
            ],
        )
        self.assertNotIn("roll back", prompt.casefold())
        self.assertNotIn("rollback", prompt.casefold())
        self.assertIn("navigation-only", prompt)
        self.assertIn("may only implement IDs listed in allowed_requirement_refs", prompt)
        # Conduit UC4 H-r1: the one-node-per-surface scaffold made the Designer drop the scenario's other requests.
        self.assertIn("not a predetermined architecture or node count", prompt)
        self.assertIn("mixed sibling-scenario behavior into SC-1", payload["last_review_feedback"])

    def test_construction_prompt_separates_partial_and_complete_graph_obligations(self) -> None:
        prompt = _designer_prompt(
            requirement_model={}, landscape={},
            graph={"schema_version": GRAPH_VERSION, "nodes": [], "edges": [], "partitions": []},
            observations=[], repair_feedback=[],
            active_partition={
                "partition": {"use_case_id": "UC-example", "scenario_id": "SC-example", "component_id": "client"},
                "missing_surfaces": ["ui"], "surface_work": [{"surface": "ui", "requirement_refs": []}],
                "later_partitions": [{"component_id": "server", "surfaces": ["api"]}],
            },
            repair_task=None, observations_since_delta=3, last_invalid_action="", source_inspected=True,
        )
        self.assertIn("not a predetermined architecture or node count", prompt)
        self.assertIn("A partition delta may have no behavior edges when their counterpart endpoints", prompt)
        self.assertIn("completed-scenario invariants, after all of its required partitions", prompt)
        self.assertIn("A new behavior in an existing target does not require disposition=add", prompt)
        self.assertIn("source_removed=true; otherwise they may be omitted", prompt)
        self.assertIn("focus_policies may be []", prompt)
        self.assertIn("does not by itself turn store-read or self-fetched data into a passed input", prompt)
        # design_v11 designer-0006: "handed to the screen" let NewArticle's own onSubmit count as no input.
        self.assertIn("a required prop is a required input even when the parent hop that passes it creates", prompt)
        self.assertNotIn("handed to the screen", prompt)
        self.assertNotIn("not a quota", prompt)
        self.assertIn("repo.read, repo.read_batch or codegraph.query counts as one, any other tool is not", prompt)
        self.assertIn("in one repo.read_batch instead of one repo.read per call", prompt)
        self.assertNotIn("ready_to_propose", prompt)
        self.assertIn("When two screens render the same AS-IS component", prompt)
        # design_v20 designer-0019 kept only ProfilePage for SC-2: "one ui node per screen" read as acting, not observing.
        self.assertIn("the same list rule seen on two pages", prompt)
        self.assertIn("still gets its node, with disposition reuse", prompt)
        self.assertIn("structural edges such as depends_on are not listed", prompt)
        self.assertIn("the Harness sets it to the digest of the graph this prompt", prompt)
        # design_v20 designer-0034 believed five branch paths could never pass the continuity check.
        self.assertIn("The continuity check skips a pair of consecutive edges when either carries a", prompt)
        # design_v20 designer-0029 left five SC-3 operation paths without branch_group "to keep it simple".
        self.assertIn("Give branch_group and guard when you add an edge: a later partition cannot change them", prompt)
        self.assertIn("feature_ux_decisions does not name gets a new screen_id", prompt)
        self.assertIn("a node cites only the ids its own behavior implements", prompt)
        self.assertIn("read its runtime_binding.target.path yourself in this scenario", prompt)
        self.assertIn("Each scenario starts without the files earlier scenarios read", prompt)
        self.assertIn("listed in ui_runtime_context (its evidence_ref values are valid as they are)", prompt)
        # design_v17 designer-0001: singular "that read" / "another source" wording kept the one-file-per-call habit.
        self.assertIn("issue the reads/searches they need now (the files you can name together in one", prompt)
        self.assertIn("Read more source when concrete unresolved claims need it", prompt)
        self.assertNotIn("that read/search", prompt)
        self.assertNotIn("Read another source", prompt)
        self.assertIn("Earlier private reasoning is not replayed to the next call", prompt)
        self.assertIn("Close the node and its operation object", prompt)
        self.assertNotIn("supplied by node_scaffolds", prompt)
        self.assertNotIn("one node per surface", prompt)

    def test_rejected_action_prompt_preserves_unrelated_design_choices(self) -> None:
        prompt = _designer_prompt(
            requirement_model={}, landscape={},
            graph={"schema_version": GRAPH_VERSION, "nodes": [], "edges": [], "partitions": []},
            observations=[{"tool_id": "design.propose_delta", "status": "rejected"}],
            repair_feedback=[], active_partition=None, repair_task=None, observations_since_delta=0,
            last_invalid_action="A node has an undeclared field.",
        )
        self.assertIn("When recent_observations contains the rejected action", prompt)
        self.assertIn("change only the fields or operations needed to fix that rejection", prompt)
        self.assertIn("A JSON parse failure may supply only a diagnostic, not the decoded action", prompt)
        self.assertNotIn("The rejected action is in recent_observations.", prompt)
        self.assertIn("preserve unrelated nodes, edges, mappings and design decisions", prompt)
        self.assertIn("Return the complete corrected action, not a partial patch", prompt)
        self.assertIn("do not add undeclared node keys, even with null values", prompt)

    def test_designer_prompt_shows_the_operator_rejected_delta(self) -> None:
        # run_20261102_061023 designer-0007: a "keep the rest" note was unanswerable without the rejected delta.
        rejected = {"operations": [{"op": "add_edge", "edge": {"from": "VDN-ui", "to": "tmp:SC-1:api", "kind": "calls"}}]}
        common = dict(
            requirement_model={"scenarios": []},
            landscape={},
            graph={"schema_version": GRAPH_VERSION, "nodes": [], "edges": [], "partitions": []},
            observations=[],
            repair_feedback=[],
            active_partition=None,
            repair_task=None,
            observations_since_delta=0,
            last_invalid_action="",
        )
        prompt = _designer_prompt(**common, last_review_feedback="Drop the confirmation input.", last_rejected_delta=rejected)
        self.assertIn("Drop the confirmation input. Your rejected delta follows", prompt)
        self.assertIn('"to": "tmp:SC-1:api"', prompt)
        # Without a review note (for example after approval), the old delta is not repeated.
        self.assertNotIn("Your rejected delta", _designer_prompt(**common, last_rejected_delta=rejected))

    def test_designer_prompt_scopes_uiux_instructions_to_active_ui_work(self) -> None:
        graph = {
            "schema_version": GRAPH_VERSION,
            "snapshot_binding": {"designer_uiux_mode": "enforce"},
            "nodes": [],
            "edges": [],
            "partitions": [],
        }
        backend_prompt = _designer_prompt(
            requirement_model={},
            landscape={},
            graph=graph,
            observations=[],
            repair_feedback=[],
            active_partition={"missing_surfaces": ["api"], "surface_work": [{"surface": "api"}]},
            repair_task=None,
            observations_since_delta=0,
            last_invalid_action="",
        )
        ui_prompt = _designer_prompt(
            requirement_model={},
            landscape={},
            graph=graph,
            observations=[],
            repair_feedback=[],
            active_partition={"missing_surfaces": ["ui"], "surface_work": [{"surface": "ui"}]},
            repair_task=None,
            observations_since_delta=0,
            last_invalid_action="",
        )

        self.assertNotIn("uiux.search_guidance", backend_prompt)
        self.assertIn("uiux.search_guidance(query,mode=domain,domain=ux|icons|react)", ui_prompt)
        self.assertIn("uiux.search_guidance(query,mode=stack,stack=react)", ui_prompt)
        self.assertIn("one dominant intent in 2-5 meaningful generic ASCII terms", ui_prompt)
        self.assertIn("never targeting the removed element", ui_prompt)
        # Conduit UC4 H-r1 Design v3: the owner candidates stop at 3 chain hops, so the Designer hunted an RLA for a page.
        self.assertIn("its ref (<repo path>#<symbol>) is a valid owner_ref, so no RLA lookup is needed", ui_prompt)
        self.assertIn("layout as {region,layer,content} items", ui_prompt)
        self.assertIn("Never add cancel/close behavior from another scenario", ui_prompt)
        self.assertIn("For an alternative or exception scenario", ui_prompt)
        self.assertIn("active_partition.branch_parent_requirement", ui_prompt)
        self.assertIn("Start from delta_scaffold", ui_prompt)
        self.assertIn("Graph projection identity and runtime target identity are separate", ui_prompt)
        # design_v20 0028/0030: "only create a new target when the candidate cannot host it" pushed SC-2/SC-3 to argue
        # for folding unrelated decisions into SC-1's planned save/publish rule.
        self.assertIn("a different decision gets its own target", ui_prompt)
        self.assertNotIn("cannot host it", ui_prompt)
        self.assertIn("confirm and cancel in one dialog", ui_prompt)
        self.assertIn("even when its contract only describes the main outcome", ui_prompt)
        self.assertIn("Sharing a runtime target does not choose node.disposition", ui_prompt)
        self.assertIn("When target_origin=planned", ui_prompt)
        self.assertIn("sharing a runtime target never copies sibling requirement refs", ui_prompt)
        self.assertNotIn("planned_reuse_candidates", ui_prompt)
        self.assertNotIn("already implements the branch outcome", ui_prompt)
        # The prompt matches the gate that rejects target-owned state as a required input (graph.py).
        self.assertIn("Data the target component obtains by itself", ui_prompt)
        self.assertIn("is not a required input: leave it out of required_inputs", ui_prompt)
        self.assertIn("keep every edge of this delta terminal=false", ui_prompt)
        # outcome_context is not declared to be the final result: an AC owned elsewhere can be an in-progress state.
        self.assertIn("acceptance criteria that the Requirement assigns to other surfaces", ui_prompt)
        self.assertNotIn("is this scenario's final user-observable result", ui_prompt)
        # Roles come from list membership, not from overlapping text (no "final result" example to collide with).
        self.assertIn("This surface's own work is set by allowed_requirement_refs.", ui_prompt)
        self.assertNotIn("for example the final result", ui_prompt)
        # A session is an input only when it is handed in; one the target reads from a store is not (one direction only).
        self.assertNotIn("session/auth", ui_prompt)
        self.assertIn("a session or auth value passed in", ui_prompt)
        self.assertIn("for example an authenticated session passed in", ui_prompt)
        self.assertIn("with no required_inputs it adds nothing", ui_prompt)
        # An AS-IS target that already meets the slice is reused; guidance never adds unrequested behavior.
        for prompt in (ui_prompt, backend_prompt):
            self.assertIn("A GAP is only behavior that active_requirement_slice.allowed_requirement_refs needs", prompt)
        self.assertIn("it never adds behavior the Requirement does not ask for", ui_prompt)
        for prompt in (ui_prompt, backend_prompt):
            self.assertIn("copied exactly: the #L line is part of the ref", prompt)
        self.assertIn("graph.index lists every other designed node as one row", backend_prompt)
        self.assertIn("design.inspect_partition(scenario_id?,component_id?,node_ids?)", backend_prompt)
        # Construction mode places new edges among existing ones with order_edges (design_v19 designer-0009 had to
        # remove and re-add an edge with its whole boundary contract only to move it).
        self.assertIn('{"op":"order_edges","scenario_id":"SC-*","edges":[...],"terminal":"..."}', backend_prompt)
        self.assertIn("Never remove and re-add an edge only to move it", backend_prompt)
        # design_v20 designer-0008: "an inspected existing composition owner" pointed at the router the Designer read,
        # while the only offered owner was the app root.
        self.assertNotIn("inspected existing composition owner", backend_prompt)
        self.assertIn("owner_ref, owner_path and owner_symbol all come from that same owner", backend_prompt)
        self.assertIn("surface_work.route_registration_modules entry whose routes it joins", backend_prompt)
        self.assertIn("a calls edge from the ui node the user leaves to the ui node the user opens", backend_prompt)
        self.assertIn("active_partition.later_partitions lists this scenario's surfaces that later partitions design", backend_prompt)
        # r7 designer-0038: the business rule goes where its decision runs instead of an invented call.
        self.assertIn("A scenario's business_rule belongs to the component whose code makes that decision", backend_prompt)
        self.assertIn('add {"op":"place_surface","surface":"business_rule"', backend_prompt)
        # r7 designer-0040: the server clause is scenario-local (a request the server accepts or rejects), so a read
        # scenario is not pulled back to the server by a write rule of another scenario.
        self.assertIn("When this scenario sends any request the server must accept or reject", backend_prompt)
        self.assertIn("Only when this scenario sends no such request and another component decides what to show",
                      backend_prompt)
        # design_v10 designer-0006: a save/publish scenario placed its rule in the UI because the UI chooses lists.
        self.assertIn("never by itself a reason to place the business_rule in the UI", backend_prompt)
        self.assertNotIn("default component", backend_prompt)
        self.assertIn("add_edge, update_edge, remove_edge, order_edges, place_surface, and not_exercised", backend_prompt)
        # r7 designer-0066: SC-6 data behind a 401 had to be invented as a node for code that never runs.
        self.assertIn('add {"op":"not_exercised","surface":"<surface>"', backend_prompt)
        self.assertIn("A surface the scenario reads, writes or decides on is designed as a node", backend_prompt)

    def test_construction_prompt_sends_only_the_active_scenario_missing_surface_matches(self) -> None:
        matches = [
            {"scenario_id": scenario, "surface": surface, "status": "candidate", "candidate_anchor_refs": ["RLA-1"]}
            for scenario in ("SC-1", "SC-2")
            for surface in ("ui", "api")
        ]
        prompt = _designer_prompt(
            requirement_model={},
            landscape={"scenario_matches": matches},
            graph={"schema_version": GRAPH_VERSION, "nodes": [], "edges": [], "partitions": []},
            observations=[],
            repair_feedback=[],
            active_partition={
                "partition": {"scenario_id": "SC-1", "component_id": "api"},
                "missing_surfaces": ["api"],
                "surface_work": [{"surface": "api"}],
            },
            repair_task=None,
            observations_since_delta=0,
            last_invalid_action="",
        )

        context = designer_prompt_payload(prompt)
        self.assertEqual(
            [(item["scenario_id"], item["surface"]) for item in context["scenario_matches"]],
            [("SC-1", "api")],
        )

    def test_ui_scaffold_prefers_mounted_components_and_leaves_the_owner_to_the_designer(self) -> None:
        graph = {
            "snapshot_binding": {
                "ui_repo_context": {
                    "entrypoint": {"ref": "src/App.tsx#App"},
                    "composition_chain": [{"ref": "src/App.tsx#App"}, {"ref": "src/pages/Article.tsx#ArticlePage"}],
                }
            }
        }
        anchors = [
            {"anchor_id": "RLA-0", "component_id": "web", "kind": "ui_entrypoint", "path": "src/main.tsx", "symbol": "main"},
            {"anchor_id": "RLA-1", "component_id": "web", "kind": "ui_component", "path": "src/Form.tsx", "symbol": "onKeyDown"},
            {"anchor_id": "RLA-2", "component_id": "web", "kind": "ui_component", "path": "src/pages/Article.tsx", "symbol": "ArticlePage"},
            {"anchor_id": "RLA-3", "component_id": "web", "kind": "ui_component", "path": "src/App.tsx", "symbol": "App"},
        ]
        chain = _ui_chain_refs(graph)

        owners = _composition_owner_candidates(
            surface="ui", component_id="web", landscape={"anchors": anchors}, chain_refs=chain
        )
        binding = _runtime_binding_scaffold(
            surface="ui", component={"component_id": "web"}, candidate_anchors=anchors, owner_anchors=owners
        )

        self.assertEqual(chain, ["src/App.tsx#App", "src/pages/Article.tsx#ArticlePage"])
        self.assertEqual([item["anchor_id"] for item in owners[:2]], ["RLA-3", "RLA-2"])
        self.assertTrue(binding["attachment"]["owner_path"].startswith("<"))
        self.assertTrue(binding["attachment"]["owner_ref"].startswith("<"))
        self.assertTrue(all(ref.startswith("<") for ref in binding["evidence_refs"]))
        api_binding = _runtime_binding_scaffold(
            surface="api", component={"component_id": "api"}, candidate_anchors=[], owner_anchors=owners
        )
        self.assertEqual(api_binding["attachment"]["owner_ref"], "RLA-3")

    def test_api_partition_offers_route_registration_files_as_whole_file_owners(self) -> None:
        # design_v20 designer-0008: the only offered api owner was the app root, so the new publish route mixed that
        # root's anchor with the router path it had read.
        from sdlc_harness.agents.designer.graph import _runtime_composition_findings, _validate_runtime_binding

        router = "apps/api/src/routes/api/articles.ts"
        landscape = {
            "anchors": [
                {"anchor_id": "RLA-file", "component_id": "api", "kind": "source_file", "path": router, "symbol": ""},
                {"anchor_id": "RLA-post", "component_id": "api", "kind": "api_route", "path": router, "symbol": 'POST "/api/articles"'},
                {"anchor_id": "RLA-get", "component_id": "api", "kind": "api_route", "path": router, "symbol": 'GET "/api/articles"'},
                # A route file without a file anchor offers no owner_ref; another component's routes are not listed.
                {"anchor_id": "RLA-tags", "component_id": "api", "kind": "api_route", "path": "apps/api/src/routes/api/tags.ts", "symbol": 'GET "/api/tags"'},
                {"anchor_id": "RLA-web", "component_id": "web", "kind": "source_file", "path": "apps/web/src/App.tsx", "symbol": ""},
                {"anchor_id": "RLA-app", "component_id": "api", "kind": "service_symbol", "path": "apps/api/src/app.ts", "symbol": "createApp"},
            ],
            "components": [{"component_id": "api", "roots": ["apps/api"]}],
        }
        self.assertEqual(
            _route_registration_modules(component_id="api", landscape=landscape),
            [{"anchor_id": "RLA-file", "path": router, "routes": ['GET "/api/articles"', 'POST "/api/articles"']}],
        )
        # The api scaffold prefills that router file (empty symbol), not the app root offered as composition owner.
        app_owner = [{"anchor_id": "RLA-app", "path": "apps/api/src/app.ts", "symbol": "createApp"}]
        modules = _route_registration_modules(component_id="api", landscape=landscape)
        scaffold = _runtime_binding_scaffold(
            surface="api", component={"component_id": "api"}, candidate_anchors=[], owner_anchors=app_owner, route_modules=modules
        )
        self.assertEqual(
            scaffold["attachment"],
            {"relation": "registered_by", "owner_ref": "RLA-file", "owner_path": router, "owner_symbol": ""},
        )
        self.assertEqual(scaffold["evidence_refs"], ["RLA-file"])
        two = _runtime_binding_scaffold(
            surface="api",
            component={"component_id": "api"},
            candidate_anchors=[],
            owner_anchors=app_owner,
            route_modules=[*modules, {"anchor_id": "RLA-other", "path": "apps/api/src/routes/api/tags.ts", "routes": []}],
        )
        self.assertTrue(str(two["attachment"]["owner_ref"]).startswith("<"))
        self.assertEqual(two["attachment"]["owner_symbol"], "")
        self.assertEqual(two["evidence_refs"], ["<repo:* or codegraph:* evidence ref>"])
        # Without route modules the old composition-owner prefill stays.
        fallback = _runtime_binding_scaffold(
            surface="api", component={"component_id": "api"}, candidate_anchors=[], owner_anchors=app_owner
        )
        self.assertEqual(fallback["attachment"]["owner_symbol"], "createApp")

        def node(owner_ref: str, owner_path: str, owner_symbol: str) -> dict[str, object]:
            return {
                "id": "VDN-publish",
                "scenario_id": "SC-1",
                "component_id": "api",
                "surface": "api",
                "runtime_binding": {
                    "schema_version": RUNTIME_BINDING_VERSION,
                    "runtime_kind": "api_route",
                    "target": {"component_id": "api", "path": "apps/api/src/controllers/articlesPublish.ts", "symbol": "articlesPublish"},
                    "attachment": {"relation": "registered_by", "owner_ref": owner_ref, "owner_path": owner_path, "owner_symbol": owner_symbol},
                    "evidence_refs": [owner_ref],
                },
            }

        def attachment_findings(item: dict[str, object]) -> list[str]:
            return [
                str(finding.get("category"))
                for finding in _runtime_composition_findings(
                    {"run_id": "run-owner", "nodes": [item], "edges": [], "partitions": []},
                    required_surfaces=None,
                    landscape=landscape,
                )
                if finding.get("category") == "runtime_attachment_missing"
            ]

        whole_file = node("RLA-file", router, "")
        _validate_runtime_binding(whole_file["runtime_binding"], node=whole_file, run_id="run-owner")
        self.assertEqual(attachment_findings(whole_file), [])
        # One owner per attachment: the app root's anchor with the router's path is still no valid owner.
        self.assertEqual(attachment_findings(node("RLA-app", router, "createApp")), ["runtime_attachment_missing"])
        # Only an RLA file anchor may leave owner_symbol empty.
        not_an_anchor = node("VDN-other", router, "")
        with self.assertRaises(HarnessError):
            _validate_runtime_binding(not_an_anchor["runtime_binding"], node=not_an_anchor, run_id="run-owner")

    def test_ui_runtime_context_offers_rendering_hops_as_owner_refs(self) -> None:
        graph = {
            "snapshot_binding": {
                "ui_repo_context": {
                    "composition_chain": [
                        {"ref": "src/App.tsx#App", "renders": ["src/pages/NewArticle.tsx#NewArticle"]},
                        {"ref": "src/pages/NewArticle.tsx#NewArticle", "renders": ["src/Editor.tsx#Editor"]},
                        {"ref": "src/Editor.tsx#Editor", "renders": []},
                    ]
                }
            }
        }

        chain = _ui_runtime_prompt_context(graph)["composition_chain"]

        # Conduit UC4 H-r1: the Designer hunted an RLA id for NewArticle; the gate accepts its chain ref.
        self.assertEqual([item.get("owner_ref") for item in chain], ["src/App.tsx#App", "src/pages/NewArticle.tsx#NewArticle", None])

    def test_ui_runtime_context_gives_accepted_decisions_their_answer_text(self) -> None:
        graph = {
            "snapshot_binding": {
                "requirement_reference_ids": ["D-1", "PRE-1"],
                "approved_decision_ids": ["D-1"],
            }
        }
        model = {
            "preconditions": [{"id": "PRE-1", "text": "The article exists."}],
            "decisions": [{"id": "D-1", "answer": "Delete the favorites with the article.", "status": "accepted"}],
        }

        context = _ui_runtime_prompt_context(graph, requirement_model=model)

        self.assertEqual(
            context["dependency_refs"],
            [
                {"id": "D-1", "text": "Delete the favorites with the article."},
                {"id": "PRE-1", "text": "The article exists."},
            ],
        )

    def test_uiux_guidance_status_requires_stack_after_domain_retry(self) -> None:
        guidance = [
            {
                "mode": "domain",
                "selector": "ux",
                "count": 3,
                "evidence_refs": [f"uiux:sha256:{index}"],
            }
            for index in range(2)
        ]

        status = _uiux_guidance_status(guidance, source_inspected=True)

        self.assertEqual(status["domain"]["attempts"], 2)
        self.assertEqual(status["domain"]["retry_remaining"], 0)
        self.assertEqual(
            status["required_next_action"],
            {
                "action": "uiux.search_guidance",
                "arguments": {"mode": "stack", "stack": "react"},
            },
        )

    def test_completed_uiux_guidance_still_allows_reading_source_until_delta_is_required(self) -> None:
        guidance = [
            {"mode": "domain", "selector": "ux", "count": 3, "evidence_refs": ["uiux:sha256:domain"]},
            *(
                {"mode": "stack", "selector": "react", "count": count, "evidence_refs": refs}
                for count, refs in ((0, []), (3, ["uiux:sha256:stack"]))
            ),
        ]

        status = _uiux_guidance_status(guidance, source_inspected=True)

        self.assertIsNone(status["required_next_action"])
        self.assertEqual(
            [item["action"] for item in status["allowed_next_actions"]],
            ["repo.read_batch", "repo.read", "codegraph.query", "design.propose_delta"],
        )
        # Guidance is complete, so another search of either mode is rejected.
        self.assertFalse(_uiux_call_allowed(status, mode="domain", selector="ux"))
        self.assertFalse(_uiux_call_allowed(status, mode="stack", selector="react"))
        forced = _uiux_guidance_status(guidance, source_inspected=True, delta_required=True)
        self.assertEqual(forced["required_next_action"], {"action": "design.propose_delta", "arguments": {}})
        one_stack = _uiux_guidance_status(guidance[::2], source_inspected=True)
        self.assertTrue(_uiux_call_allowed(one_stack, mode="stack", selector="react"))
        self.assertIn({"action": "repo.read"}, one_stack["allowed_next_actions"])

    def test_consecutive_prompts_of_a_partition_share_the_prefix_up_to_the_old_observations(self) -> None:
        # DeepSeek caches by prompt prefix: what changes between two calls of one partition (counters, UI/UX state,
        # a rejection notice, a new observation) must come after everything the previous call already sent.
        graph = {
            "schema_version": GRAPH_VERSION,
            "snapshot_binding": {"designer_uiux_mode": "enforce"},
            "nodes": [],
            "edges": [],
            "partitions": [],
        }
        first_observation = {"tool_id": "repo.read", "status": "succeeded", "output": "first-observation-marker"}
        common = dict(
            requirement_model={},
            landscape={},
            graph=graph,
            repair_feedback=[],
            active_partition={"missing_surfaces": ["ui"], "surface_work": [{"surface": "ui"}]},
            repair_task=None,
            source_inspected=True,
        )
        before = _designer_prompt(**common, observations=[first_observation], observations_since_delta=1, last_invalid_action="")
        after = _designer_prompt(
            **common,
            observations=[first_observation, {"tool_id": "uiux.search_guidance", "status": "succeeded", "output": "second"}],
            observations_since_delta=2,
            last_invalid_action="Design node evidence_refs contain refs no Designer tool returned: repo:x#L9@sha256:0.",
            active_guidance=[{"mode": "domain", "selector": "ux", "count": 3, "evidence_refs": ["uiux:sha256:0"]}],
        )
        shared = os.path.commonprefix([before, after])
        self.assertIn("first-observation-marker", shared)
        self.assertIn("OBSERVATIONS_JSON:", shared)
        self.assertNotIn("CURRENT_STATE_JSON:", shared)
        self.assertTrue(after.rstrip().endswith("Do not resend the rejected delta unchanged."))
        self.assertEqual(designer_prompt_payload(after)["observation_policy"]["used_since_delta"], 2)

    def test_construction_graph_holds_the_active_scenario_and_indexes_the_rest(self) -> None:
        def node(node_id: str, scenario_id: str, surface: str, path: str, owner: str = "RLA-app") -> dict[str, object]:
            return {
                "id": node_id,
                "scenario_id": scenario_id,
                "component_id": "web" if surface == "ui" else "api",
                "surface": surface,
                "kind": "api_contract",
                "disposition": "modify",
                "name": f"{scenario_id} {surface}",
                "contract": "large contract text " * 20,
                "surface_contract": {"surface": surface, "experience_contract": {"wireframe": "large"}},
                "runtime_binding": {
                    "target": {"path": path, "symbol": "handler"},
                    "attachment": {"owner_ref": owner},
                },
            }

        rule = node("VDN-rule", "SC-1", "business_rule", "apps/api/src/guard.ts")
        graph = {
            "schema_version": GRAPH_VERSION,
            "nodes": [
                node("VDN-ui1", "SC-1", "ui", "apps/web/src/Edit.tsx"),
                node("VDN-api1", "SC-1", "api", "apps/api/src/update.ts"),
                rule,
                # SC-2's API is attached to SC-1's rule node, so that node is part of SC-2's runtime path.
                node("VDN-api2", "SC-2", "api", "apps/api/src/delete.ts", owner="VDN-rule"),
            ],
            "edges": [
                {"id": "VDE-1", "scenario_id": "SC-1", "from": "VDN-ui1", "to": "VDN-api1"},
                {"id": "VDE-2", "scenario_id": "SC-1", "from": "VDN-api1", "to": "VDN-ui1"},
                {"id": "VDE-3", "scenario_id": "SC-2", "from": "VDN-api2", "to": "VDN-rule"},
            ],
            "partitions": [{"scenario_id": "SC-1", "component_id": "web"}, {"scenario_id": "SC-2", "component_id": "api"}],
        }

        view = _construction_graph_view(
            graph, active_partition={"partition": {"scenario_id": "SC-2"}, "surface_work": [{"surface": "api"}]}
        )

        self.assertEqual(sorted(item["id"] for item in view["nodes"]), ["VDN-api2", "VDN-rule"])
        self.assertEqual([edge["id"] for edge in view["edges"]], ["VDE-3"])
        self.assertEqual(view["partitions"], [{"scenario_id": "SC-2", "component_id": "api"}])
        self.assertEqual(
            view["index"],
            [
                {"id": "VDN-ui1", "scenario_id": "SC-1", "component_id": "web", "surface": "ui", "kind": "api_contract",
                 "disposition": "modify", "name": "SC-1 ui", "target": "apps/web/src/Edit.tsx#handler"},
                {"id": "VDN-api1", "scenario_id": "SC-1", "component_id": "api", "surface": "api", "kind": "api_contract",
                 "disposition": "modify", "name": "SC-1 api", "target": "apps/api/src/update.ts#handler"},
            ],
        )
        self.assertEqual(view["index_edge_counts"], {"SC-1": 2})
        # Without an active scenario the whole graph is kept (e.g. finalization).
        self.assertEqual(len(_construction_graph_view(graph, active_partition={"surface_work": [{"surface": "ui"}]})["nodes"]), 4)

        # An index row is fetched in full through the existing tool.
        inspected, _ = DesignerToolRegistry._inspect_partition(SimpleNamespace(graph=graph), {"node_ids": ["VDN-ui1"]})
        self.assertEqual([item["id"] for item in inspected["nodes"]], ["VDN-ui1"])
        self.assertEqual(sorted(edge["id"] for edge in inspected["edges"]), ["VDE-1", "VDE-2"])
        by_scenario, _ = DesignerToolRegistry._inspect_partition(SimpleNamespace(graph=graph), {"scenario_id": "SC-1"})
        self.assertEqual(len(by_scenario["nodes"]), 3)
        nothing, _ = DesignerToolRegistry._inspect_partition(SimpleNamespace(graph=graph), {})
        self.assertEqual(nothing["nodes"], [])

    def test_uiux_prompt_keeps_current_tool_state_in_the_volatile_tail(self) -> None:
        guidance = [
            {
                "mode": "domain",
                "selector": "ux",
                "count": 3,
                "evidence_refs": [f"uiux:sha256:{index}"],
            }
            for index in range(2)
        ]
        prompt = _designer_prompt(
            requirement_model={},
            landscape={},
            graph={
                "schema_version": GRAPH_VERSION,
                "snapshot_binding": {"designer_uiux_mode": "enforce"},
                "nodes": [],
                "edges": [],
                "partitions": [],
            },
            observations=[],
            repair_feedback=[],
            active_partition={"missing_surfaces": ["ui"], "surface_work": [{"surface": "ui"}]},
            repair_task=None,
            observations_since_delta=2,
            last_invalid_action="",
            active_guidance=guidance,
            source_inspected=True,
        )

        # The UI/UX state changes between calls, so it is the volatile tail (a fixed pointer leads the prompt).
        self.assertTrue(prompt.startswith("The volatile state comes last in this prompt"))
        state_block = prompt.index("CURRENT UI/UX TOOL STATE (authoritative; it overrides")
        self.assertLess(prompt.index("Investigate frozen AS-IS evidence"), state_block)
        self.assertLess(prompt.index("CURRENT_STATE_JSON:"), state_block)
        self.assertIn('"mode":"stack","stack":"react"', prompt)

    def test_repair_prompt_uses_graph_summary_and_six_read_actions(self) -> None:
        active_finding = {
            "id": "SC-1:SEM-001",
            "message": "Repair the active web partition.",
            "remediation_reason": "VDN-web can receive the event through the existing VDE-web edge.",
        }
        unrelated_finding = {"id": "SC-2:SEM-001", "message": "Repair a later API partition."}
        repair_task = {
            "target_id": "SC-1@web",
            "partition": {"scenario_id": "SC-1", "component_id": "web"},
            "findings": [active_finding],
            "read_scope": {"component_ids": ["web", "api"]},
            "write_scope": {"writable_node_ids": ["VDN-web"]},
            "graph_context": {
                "writable_nodes": [{"id": "VDN-web"}],
                "read_only_nodes": [{"id": "VDN-api"}],
                "edges_in_current_order": [],
            },
        }

        prompt = _designer_prompt(
            requirement_model={"use_case_id": "UC1"},
            landscape={"scenario_matches": [{"scenario_id": "SC-1"}, {"scenario_id": "SC-2"}]},
            graph={
                "schema_version": GRAPH_VERSION,
                "revision": 7,
                "artifact_digest": "sha256:graph",
                "nodes": [{"id": "VDN-web"}, {"id": "VDN-api"}],
                "edges": [],
                "partitions": [{"scenario_id": "SC-1", "component_id": "web"}],
            },
            observations=[],
            repair_feedback=[active_finding, unrelated_finding],
            active_partition=None,
            repair_task=repair_task,
            observations_since_delta=2,
            last_invalid_action="",
            observation_limit=REPAIR_OBSERVATION_ACTION_LIMIT,
            source_inspected=True,
        )

        payload = designer_prompt_payload(prompt)
        self.assertEqual(payload["observation_policy"]["limit_before_delta"], 6)
        self.assertEqual(set(payload["graph"]), {"schema_version", "revision", "artifact_digest", "summary"})
        self.assertEqual(payload["scenario_matches"], [{"scenario_id": "SC-1"}])
        self.assertEqual(payload["active_repair_task"]["findings"], [active_finding])
        self.assertEqual(payload["repair_feedback_delivery"], "full_exact")
        self.assertEqual(payload["repair_feedback"], [])
        self.assertNotIn(unrelated_finding["id"], prompt)
        self.assertIn("read_scope is not", prompt)
        # expected_change / remediation_reason are a minimum and a hint, never a limit (UC4 H-r1 design_v23 SC-2, SC-3).
        self.assertIn("minimum postcondition and a hint about how to reach it, not a limit on the repair", prompt)
        self.assertIn("repair that too in the same delta", prompt)
        self.assertNotIn("exact routing witness", prompt)
        self.assertNotIn("add or update a node for every listed surface", prompt)
        # design_v23 0017/0021/0026/0027 cited these to follow the hint over the gap they had found, and doubted add_edge.
        for removed in (
            "Do not rewrite an entire scenario edge chain",
            "use their named existing nodes and edges",
            "otherwise change only the nodes and edges the findings need",
            "submit exactly the delta_scaffold",
            "Do not add or reorder edges in this repair",
        ):
            self.assertNotIn(removed, prompt)
        self.assertIn("add edges whose endpoints are in write_scope.allowed_edge_endpoint_ids", prompt)
        self.assertIn("a new edge may join the same two nodes as an existing edge when its label differs", prompt)
        self.assertIn("Preserve required_coverage; add a node only for a required surface the scenario lacks.", prompt)

    def test_repair_prompt_states_real_budget_and_source_first_order(self) -> None:
        prompt = _designer_prompt(
            requirement_model={"use_case_id": "UC1"},
            landscape={"scenario_matches": []},
            graph={"schema_version": GRAPH_VERSION, "revision": 1, "artifact_digest": "sha256:g", "nodes": [], "edges": [], "partitions": []},
            observations=[],
            repair_feedback=[],
            active_partition=None,
            repair_task={
                "target_id": "SC-3@api",
                "partition": {"scenario_id": "SC-3", "component_id": "api"},
                "findings": [{"message": "full feedback must wait until after source inspection"}],
                "graph_context": {
                    "writable_nodes": [
                        {
                            "disposition": "add",
                            "runtime_binding": {
                                "target": {"path": "apps/api/src/new-route.ts"},
                                "attachment": {"owner_path": "apps/api/src/app.ts"},
                            },
                        }
                    ]
                },
                "read_scope": {"profile_roots": {"api": ["apps/api/src"]}},
            },
            observations_since_delta=0,
            last_invalid_action="",
            observation_limit=_observation_allowance(REPAIR_OBSERVATION_ACTION_LIMIT, actions_remaining=4),
            source_inspected=False,
            actions_remaining=4,
        )

        payload = json.loads(prompt.rsplit("\n\n", 1)[-1])
        self.assertEqual(payload["mode"], "repair_source_inspection_only")
        self.assertEqual(payload["repair_target"]["suggested_source_paths"], ["apps/api/src/app.ts"])
        self.assertEqual(payload["next_context_after_source"], "full_exact_repair_feedback")
        self.assertNotIn("full feedback must wait", prompt)
        self.assertEqual(
            payload["observation_policy"],
            {
                "limit_before_delta": 3,
                "used_since_delta": 0,
                "must_propose_delta_now": False,
                "source_inspected": False,
                "actions_remaining_including_delta": 4,
            },
        )
        self.assertIn("SOURCE INSPECTION ONLY", prompt)
        self.assertIn("repo.read_batch action reading the existing suggested_source_paths (at most 8", prompt)
        self.assertIn('{"action":"repo.read_batch","arguments":{"requests":[', prompt)
        self.assertIn("the Harness will provide the complete unsummarized Validator findings", prompt)
        self.assertIn(
            '{"action":"repo.read","arguments":{"path":"<exact existing suggested_source_path>"}}',
            prompt,
        )
        self.assertIn("with no type/json_object wrapper", prompt)

    def test_repair_observations_remain_exact_and_invalid_budget_is_per_target(self) -> None:
        session = {
            "active_repair_target_id": "SC-1@web",
            "observations": [],
            "repair_observations": {},
            "observation_actions_since_delta": 3,
            "invalid_actions_by_target": {"SC-1@web": 3, "SC-2@api": 1},
            "budgets": {"invalid_action": {"limit": 3, "used": 3}},
        }
        exact_source = "1: export function submit() {\n2:   return api.insert();\n3: }"
        DesignerToolLoopExecutor._record_observation(
            session,
            {
                "tool_id": "repo.read",
                "status": "succeeded",
                "output": {"path": "App.tsx", "content": exact_source},
            },
        )

        observations = _prompt_observations(
            session,
            repair_task={"target_id": "SC-1@web"},
        )
        self.assertEqual(observations[0]["output"]["content"], exact_source)

        _activate_repair_target(session, "SC-2@api")
        self.assertEqual(session["budgets"]["invalid_action"]["used"], 1)
        self.assertEqual(session["observation_actions_since_delta"], 0)

    def test_scenario_repair_sees_its_scenario_reads_on_every_component_only(self) -> None:
        def read(partition_key: str, ref: str, status: str = "succeeded") -> dict[str, object]:
            return {
                "tool_id": "repo.read_batch",
                "status": status,
                "partition_key": partition_key,
                "evidence_refs": [ref],
            }

        own_web = read("SC-3|web", "repo:apps/web/src/A.tsx#L1@sha256:a")
        own_api = read("SC-3|api", "repo:apps/api/src/b.ts#L1@sha256:b")
        own_db = read("SC-3|database", "repo:packages/db/src/c.ts#L1@sha256:c")
        other_web = read("SC-1|web", "repo:apps/web/src/D.tsx#L1@sha256:d")
        rejected = read("SC-3|api", "repo:apps/api/src/e.ts#L1@sha256:e", status="operator_rejected")
        repair_read = read("SC-3@web", "repo:apps/api/src/f.ts#L1@sha256:f")
        session = {
            "observations": [other_web, own_web, own_api, rejected, own_db, repair_read],
            "source_observations": {"web": [own_web["evidence_refs"][0], other_web["evidence_refs"][0]]},
            "repair_observations": {"SC-3@web": [repair_read]},
        }

        observations = _prompt_observations(
            session,
            repair_task={"target_id": "SC-3@web", "partition": {"scenario_id": "SC-3", "component_id": "web"}},
            active_component_id="web",
        )
        self.assertEqual(observations, [own_web, own_api, own_db, repair_read])

        # A repair without a scenario keeps pinning the component's reads.
        global_observations = _prompt_observations(
            session,
            repair_task={"target_id": "global"},
            active_component_id="web",
        )
        self.assertEqual(global_observations, [other_web, own_web])

    def test_prompt_observations_pin_exact_source_for_active_component(self) -> None:
        source_ref = "repo:apps/api/src/app.ts#L1@sha256:api"
        source_observation = {
            "tool_id": "repo.read",
            "status": "succeeded",
            "output": {"path": "apps/api/src/app.ts", "content": "1: export function createApp() {}"},
            "evidence_refs": [source_ref],
        }
        session = {
            "observations": [source_observation, *[{"tool_id": f"later-{index}"} for index in range(10)]],
            "source_observations": {"api": [source_ref]},
            "repair_observations": {},
        }

        observations = _prompt_observations(
            session,
            repair_task=None,
            active_component_id="api",
        )

        self.assertEqual(observations[0], source_observation)
        # Construction memory is chronological and append-only: nothing drops off the front between calls.
        self.assertEqual([item["tool_id"] for item in observations[1:]], [f"later-{index}" for index in range(10)])

    def test_prompt_observations_only_grow_at_the_end_within_a_partition(self) -> None:
        old_ref = "repo:apps/web/src/Old.tsx#L1@sha256:old"
        new_ref = "repo:apps/web/src/New.tsx#L1@sha256:new"
        # A read of another partition of the same scenario is carried (it touched a web file).
        earlier = {"tool_id": "repo.read", "status": "succeeded", "partition_key": "SC-2|api", "evidence_refs": [old_ref]}
        session = {
            "active_partition_key": "SC-2|web",
            "observations": [
                earlier,
                *[{"tool_id": "repo.search", "status": "succeeded", "partition_key": "SC-2|web", "n": index} for index in range(9)],
            ],
            "source_observations": {"web": [old_ref]},
            "repair_observations": {},
        }
        before = _prompt_observations(session, repair_task=None, active_component_id="web")
        # A new source read in the partition becomes pinned too, but it stays at the end instead of jumping first.
        session["observations"].append(
            {"tool_id": "repo.read", "status": "succeeded", "partition_key": "SC-2|web", "evidence_refs": [new_ref]}
        )
        session["source_observations"]["web"].append(new_ref)
        after = _prompt_observations(session, repair_task=None, active_component_id="web")

        self.assertEqual(after[: len(before)], before)
        self.assertEqual(after[-1]["evidence_refs"], [new_ref])
        self.assertEqual(before[0], earlier)
        self.assertEqual(len(before), 10)

    def test_experience_list_error_says_what_is_required_and_where_it_was_found(self) -> None:
        # design_v20 designer-0038/0039: refs nested under visual_contract got only "invalid guidance_refs", and the
        # retry emptied them.
        from sdlc_harness.agents.designer.graph import UI_EXPERIENCE_CONTRACT_V2, _validate_ui_experience_contract

        contract = {
            "schema_version": UI_EXPERIENCE_CONTRACT_V2,
            "component_structure": ["List"],
            "accessibility": ["Announce status"],
            "responsive": ["No overflow"],
            "focus_flow": ["Keep focus"],
            "visual_contract": {"hierarchy": ["List"], "guidance_refs": ["uiux:sha256:a"]},
        }
        with self.assertRaisesRegex(
            HarnessError,
            r"experience_contract\.guidance_refs must be a non-empty array of non-empty strings\. "
            r"It was found under experience_contract\.visual_contract; move it up",
        ):
            _validate_ui_experience_contract(contract, node_id="tmp:ui", run_id="run")
        contract["guidance_refs"] = []
        del contract["visual_contract"]["guidance_refs"]
        with self.assertRaises(HarnessError) as raised:
            _validate_ui_experience_contract(contract, node_id="tmp:ui", run_id="run")
        self.assertIn("must be a non-empty array", raised.exception.message)
        self.assertNotIn("was found under", raised.exception.message)

    def test_a_new_scenario_starts_without_earlier_scenario_reads(self) -> None:
        # design_v20 SC-2: carried SC-1 reads let the Designer draft whole deltas before it noticed Home.tsx was
        # never read (designer-0015, 0017). The owner chose: a scenario re-reads what it needs.
        from sdlc_harness.agents.designer.execution import _inspected_source_refs, _scenario_read_paths

        sc1_ref = "repo:apps/web/src/Profile.tsx#L1@sha256:p"
        sc2_ref = "repo:apps/web/src/Home.tsx#L1@sha256:h"
        sc1_read = {
            "tool_id": "repo.read_batch",
            "status": "succeeded",
            "partition_key": "SC-1|web",
            "evidence_refs": [sc1_ref],
            "output": {"results": [{"path": "apps/web/src/Profile.tsx", "evidence_ref": sc1_ref, "content": "1: x"}]},
        }
        session = {
            "active_partition_key": "SC-2|web",
            "observations": [sc1_read],
            "source_observations": {"web": [sc1_ref]},
            "source_read_paths": ["apps/web/src/Profile.tsx"],
            "repair_observations": {},
        }
        self.assertEqual(_prompt_observations(session, repair_task=None, active_component_id="web"), [])
        self.assertEqual(_inspected_source_refs(session, "web", construction=True), [])
        self.assertEqual(_scenario_read_paths(session, "SC-2"), set())
        # A repair keeps every read of the session.
        self.assertEqual(_inspected_source_refs(session, "web", construction=False), [sc1_ref])
        self.assertEqual(
            _prompt_observations(session, repair_task={"target_id": "SC-1@web"}, active_component_id="web"), [sc1_read]
        )

        sc2_read = {
            "tool_id": "repo.read_batch",
            "status": "succeeded",
            "partition_key": "SC-2|web",
            "evidence_refs": [sc2_ref],
            "output": {
                "results": [
                    {"path": "apps/web/src/Home.tsx", "evidence_ref": sc2_ref, "content": "1: y"},
                    {"path": "apps/web/src/Missing.tsx", "error": "not found"},
                ]
            },
        }
        session["observations"].append(sc2_read)
        session["source_observations"]["web"].append(sc2_ref)
        self.assertEqual(_prompt_observations(session, repair_task=None, active_component_id="web"), [sc2_read])
        self.assertEqual(_inspected_source_refs(session, "web", construction=True), [sc2_ref])
        self.assertEqual(_scenario_read_paths(session, "SC-2"), {"apps/web/src/Home.tsx"})
        # The next partition of the same scenario still sees SC-2's web read, never SC-1's.
        session["active_partition_key"] = "SC-2|api"
        session["source_observations"]["api"] = [sc2_ref]
        self.assertEqual(_prompt_observations(session, repair_task=None, active_component_id="api"), [sc2_read])

    def test_recorded_observations_never_trim_the_active_partition_or_pinned_reads(self) -> None:
        # r7: the 12-item window pushed the pinned SC-1|api read of app.ts out while SC-2|api was running.
        pinned_ref = "repo:apps/api/src/app.ts#L1@sha256:app"
        pinned = {"tool_id": "repo.read", "status": "succeeded", "partition_key": "SC-1|api", "evidence_refs": [pinned_ref]}
        others = [{"tool_id": "repo.search", "status": "succeeded", "partition_key": "SC-1|web", "n": index} for index in range(14)]
        session = {
            "active_partition_key": "SC-2|api",
            "active_component_id": "api",
            "active_repair_target_id": "",
            "observations": [pinned, *others],
            "source_observations": {"api": [pinned_ref]},
            "repair_observations": {},
        }
        for index in range(13):
            DesignerToolLoopExecutor._record_observation(session, {"tool_id": "repo.search", "status": "succeeded", "m": index})

        kept = session["observations"]
        self.assertEqual(kept[0], pinned)
        self.assertEqual([item.get("m") for item in kept if item.get("partition_key") == "SC-2|api"], list(range(13)))
        self.assertEqual([item.get("n") for item in kept if item.get("partition_key") == "SC-1|web"], list(range(2, 14)))
        before = _prompt_observations(session, repair_task=None, active_component_id="api")
        DesignerToolLoopExecutor._record_observation(session, {"tool_id": "repo.search", "status": "succeeded", "m": 13})
        after = _prompt_observations(session, repair_task=None, active_component_id="api")
        self.assertEqual(after[: len(before)], before)

    def test_prompt_observations_scope_construction_memory_to_active_partition(self) -> None:
        web_ref = "repo:apps/web/src/App.tsx#L1@sha256:web"
        api_ref = "repo:apps/api/src/app.ts#L1@sha256:api"
        session = {
            "active_partition_key": "SC-1|web",
            "active_component_id": "web",
            "active_repair_target_id": "",
            "observations": [],
            "source_observations": {"web": [web_ref], "api": [api_ref]},
            "repair_observations": {},
        }
        DesignerToolLoopExecutor._record_observation(
            session,
            {
                "tool_id": "repo.read",
                "status": "succeeded",
                "evidence_refs": [web_ref],
                "output": {"path": "apps/web/src/App.tsx", "content": "web source"},
            },
        )
        DesignerToolLoopExecutor._record_observation(
            session,
            {
                "tool_id": "uiux.search_guidance",
                "status": "succeeded",
                "evidence_refs": ["uiux:sha256:web"],
                "output": {"results": [{"Issue": "Focus"}]},
            },
        )
        DesignerToolLoopExecutor._record_observation(
            session,
            {
                "tool_id": "design.propose_delta",
                "status": "operator_rejected",
                "arguments": {"delta": {"partition": {"scenario_id": "SC-1", "component_id": "web"}}},
            },
        )

        session["active_partition_key"] = "SC-1|api"
        session["active_component_id"] = "api"
        DesignerToolLoopExecutor._record_observation(
            session,
            {
                "tool_id": "repo.read",
                "status": "succeeded",
                "evidence_refs": [api_ref],
                "output": {"path": "apps/api/src/app.ts", "content": "api source"},
            },
        )
        DesignerToolLoopExecutor._record_observation(
            session,
            {
                "tool_id": "design.propose_delta",
                "status": "operator_rejected",
                "arguments": {"delta": {"out_of_scope_behavior": "must not return to the prompt"}},
            },
        )

        observations = _prompt_observations(
            session,
            repair_task=None,
            active_component_id="api",
        )

        self.assertEqual([item["tool_id"] for item in observations], ["repo.read"])
        self.assertEqual(observations[0]["component_id"], "api")
        self.assertEqual(observations[0]["partition_key"], "SC-1|api")
        self.assertEqual(observations[0]["output"]["content"], "api source")

    def test_step_review_pauses_before_tool_and_resumes_saved_action(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target"
            target.mkdir()
            (target / "route.ts").write_text("export const route = '/items';\n", encoding="utf-8")
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            settings = SimpleNamespace(
                llm_mode="deepseek",
                design_llm_call_budget=6,
                llm_structured_max_tokens=1000,
            )
            run_id = "run-step-review"
            requirement = {
                "use_case_id": "UC1",
                "scenario_contract": {
                    "scenarios": [{"id": "SC-1", "surfaces": {"api": {"status": "required"}}}]
                },
            }
            landscape = {
                "artifact_digest": "sha256:repo",
                "components": [{"component_id": "api", "roots": ["."]}],
                "anchors": [
                    {
                        "anchor_id": "RLA-route",
                        "kind": "api_route",
                        "component_id": "api",
                        "path": "route.ts",
                        "symbol": "route",
                    }
                ],
                "scenario_matches": [
                    {"scenario_id": "SC-1", "surface": "api", "candidate_anchor_refs": ["RLA-route"]}
                ],
            }
            binding = {
                "requirement_digest": "sha256:req",
                "repo_landscape_digest": "sha256:repo",
                "workspace_ref": "run_workspace_v1",
                "base_sha": "abc123",
            }

            with self.assertRaises(DesignerExecutionError) as first_pause:
                DesignerToolLoopExecutor(
                    uiux_provider=_FAKE_UIUX,
                    settings=settings,
                    store=store,
                    llm_client=_ScriptedDesignerClient(
                        [{"action": "landscape.search", "arguments": {"scenario_id": "SC-1"}}]
                    ),
                    step_review={"enabled": True},
                ).execute(
                    run_id=run_id,
                    requirement_model=requirement,
                    landscape=landscape,
                    target_path=target,
                    snapshot_binding=binding,
                )

            self.assertEqual(first_pause.exception.error_code, "designer_step_review_required")
            self.assertTrue(first_pause.exception.retriable)
            pending = first_pause.exception.progress["pending_step_review"]
            self.assertEqual(pending["call_id"], "designer-0001")
            exchange = json.loads((root / str(pending["exchange_path"])).read_text(encoding="utf-8"))
            self.assertEqual(exchange["status"], "review_required")
            self.assertEqual(exchange["parsed_action"]["action"], "landscape.search")

            with self.assertRaises(DesignerExecutionError) as second_pause:
                DesignerToolLoopExecutor(
                    uiux_provider=_FAKE_UIUX,
                    settings=settings,
                    store=store,
                    llm_client=_ScriptedDesignerClient(
                        [{"action": "design.inspect_partition", "arguments": {"scenario_id": "SC-1"}}]
                    ),
                    step_review={
                        "enabled": True,
                        "call_id": "designer-0001",
                        "decision": "approve",
                    },
                ).execute(
                    run_id=run_id,
                    requirement_model=requirement,
                    landscape=landscape,
                    target_path=target,
                    snapshot_binding=binding,
                )

            second = second_pause.exception.progress["pending_step_review"]
            self.assertEqual(second["call_id"], "designer-0002")
            journal = root / str(second_pause.exception.journal_path)
            entries = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([item["tool_id"] for item in entries], ["landscape.search"])

            with self.assertRaises(DesignerExecutionError) as third_pause:
                DesignerToolLoopExecutor(
                    uiux_provider=_FAKE_UIUX,
                    settings=settings,
                    store=store,
                    llm_client=_ScriptedDesignerClient(
                        [{"action": "landscape.get_anchor", "arguments": {"anchor_id": "RLA-route"}}]
                    ),
                    step_review={
                        "enabled": True,
                        "call_id": "designer-0002",
                        "decision": "reject",
                        "note": "Inspect the concrete anchor before inspecting the graph.",
                    },
                ).execute(
                    run_id=run_id,
                    requirement_model=requirement,
                    landscape=landscape,
                    target_path=target,
                    snapshot_binding=binding,
                )

            third = third_pause.exception.progress["pending_step_review"]
            third_exchange = json.loads((root / str(third["exchange_path"])).read_text(encoding="utf-8"))
            self.assertIn("Inspect the concrete anchor", third_exchange["prompt"])

    def test_step_review_can_pause_on_input_before_calling_designer(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target"
            target.mkdir()
            (target / "route.ts").write_text("export const route = '/items';\n", encoding="utf-8")
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            settings = load_settings(
                root=root,
                runtime_root=root / ".runtime",
                overrides={
                    "SDLC_LLM_MODE": "deepseek",
                    "SDLC_LLM_API_KEY": "test-only",
                    "SDLC_DESIGN_LLM_CALL_BUDGET": "6",
                },
            )
            requirement = {
                "use_case_id": "UC1",
                "scenario_contract": {
                    "scenarios": [{"id": "SC-1", "surfaces": {"api": {"status": "required"}}}]
                },
            }
            landscape = {
                "artifact_digest": "sha256:repo",
                "components": [{"component_id": "api", "roots": ["."]}],
                "anchors": [
                    {
                        "anchor_id": "RLA-route",
                        "kind": "api_route",
                        "component_id": "api",
                        "path": "route.ts",
                        "symbol": "route",
                    }
                ],
                "scenario_matches": [
                    {"scenario_id": "SC-1", "surface": "api", "candidate_anchor_refs": ["RLA-route"]}
                ],
            }
            binding = {
                "requirement_digest": "sha256:req",
                "repo_landscape_digest": "sha256:repo",
                "workspace_ref": "run_workspace_v1",
                "base_sha": "abc123",
            }
            first_client = _ScriptedDesignerClient(
                [{"action": "landscape.search", "arguments": {"scenario_id": "SC-1"}}]
            )

            with self.assertRaises(DesignerExecutionError) as input_pause:
                DesignerToolLoopExecutor(
                    uiux_provider=_FAKE_UIUX,
                    settings=settings,
                    store=store,
                    llm_client=first_client,
                    step_review={"enabled": True, "review_input": True},
                ).execute(
                    run_id="run-input-step-review",
                    requirement_model=requirement,
                    landscape=landscape,
                    target_path=target,
                    snapshot_binding=binding,
                )

            input_pending = input_pause.exception.progress["pending_step_review"]
            self.assertEqual(input_pending["review_stage"], "input")
            self.assertEqual(input_pending["owner"], "llm_pre_call")
            self.assertTrue(str(input_pending["call_id"]).endswith("-input"))
            self.assertEqual(first_client.prompts, [])
            input_exchange = json.loads(
                (root / str(input_pending["exchange_path"])).read_text(encoding="utf-8")
            )
            self.assertEqual(
                input_exchange["request_options"],
                {
                    "json_mode": True,
                    "max_tokens": 65536,
                    "model": "deepseek-flash",
                    "reasoning_effort": "high",
                    "timeout_seconds": 300,
                },
            )

            second_client = _ScriptedDesignerClient(
                [{"action": "landscape.search", "arguments": {"scenario_id": "SC-1"}}]
            )
            with self.assertRaises(DesignerExecutionError) as output_pause:
                DesignerToolLoopExecutor(
                    uiux_provider=_FAKE_UIUX,
                    settings=settings,
                    store=store,
                    llm_client=second_client,
                    step_review={
                        "enabled": True,
                        "review_input": True,
                        "call_id": input_pending["call_id"],
                        "decision": "approve",
                    },
                ).execute(
                    run_id="run-input-step-review",
                    requirement_model=requirement,
                    landscape=landscape,
                    target_path=target,
                    snapshot_binding=binding,
                )

            self.assertEqual(
                output_pause.exception.error_code,
                "designer_step_review_required",
                output_pause.exception.message,
            )
            output_pending = output_pause.exception.progress["pending_step_review"]
            self.assertEqual(output_pending["call_id"], "designer-0001")
            self.assertNotIn("owner", output_pending)
            self.assertEqual(len(second_client.prompts), 1)

    def test_step_review_pauses_on_invalid_json_instead_of_auto_retrying(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target"
            target.mkdir()
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            settings = SimpleNamespace(
                llm_mode="deepseek",
                design_llm_call_budget=6,
                llm_structured_max_tokens=1000,
            )
            requirement = {
                "use_case_id": "UC1",
                "scenario_contract": {
                    "scenarios": [{"id": "SC-1", "surfaces": {"api": {"status": "required"}}}]
                },
            }
            landscape = {
                "artifact_digest": "sha256:repo",
                "components": [{"component_id": "api", "roots": ["."]}],
                "anchors": [],
                "scenario_matches": [],
            }
            binding = {
                "requirement_digest": "sha256:req",
                "repo_landscape_digest": "sha256:repo",
                "workspace_ref": "run_workspace_v1",
                "base_sha": "abc123",
            }
            malformed = (
                '{"action":"design.propose_delta","arguments":{"delta":{"operations":'
                '[{"node":{"surface_contract":{"transitions":'
                '[{"from":"idle","action":"activate","to":"shown"}]}}}}]}}'
            )

            with self.assertRaises(DesignerExecutionError) as invalid_pause:
                DesignerToolLoopExecutor(
                    uiux_provider=_FAKE_UIUX,
                    settings=settings,
                    store=store,
                    llm_client=_ScriptedDesignerClient([malformed]),
                    step_review={"enabled": True},
                ).execute(
                    run_id="run-invalid-review",
                    requirement_model=requirement,
                    landscape=landscape,
                    target_path=target,
                    snapshot_binding=binding,
                )

            pending = invalid_pause.exception.progress["pending_step_review"]
            self.assertEqual(pending["call_id"], "designer-0001")
            self.assertEqual(pending["parse_error"]["code"], "invalid_json")
            self.assertEqual(invalid_pause.exception.progress["invalid_action_budget"]["used"], 0)
            self.assertEqual(invalid_pause.exception.progress["action_budget"]["used"], 0)

            with self.assertRaises(DesignerExecutionError) as next_pause:
                DesignerToolLoopExecutor(
                    uiux_provider=_FAKE_UIUX,
                    settings=settings,
                    store=store,
                    llm_client=_ScriptedDesignerClient(
                        [{"action": "landscape.search", "arguments": {"scenario_id": "SC-1"}}]
                    ),
                    step_review={
                        "enabled": True,
                        "call_id": "designer-0001",
                        "decision": "reject",
                        "note": "Return one complete valid outer tool-action JSON object.",
                    },
                ).execute(
                    run_id="run-invalid-review",
                    requirement_model=requirement,
                    landscape=landscape,
                    target_path=target,
                    snapshot_binding=binding,
                )

            next_pending = next_pause.exception.progress["pending_step_review"]
            self.assertEqual(next_pending["call_id"], "designer-0002")
            next_exchange = json.loads((root / str(next_pending["exchange_path"])).read_text(encoding="utf-8"))
            self.assertIn("Return one complete valid outer", next_exchange["prompt"])
            self.assertEqual(next_pause.exception.progress["invalid_action_budget"]["used"], 0)

    def test_step_review_approve_of_invalid_json_retries_with_the_harness_hint(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target"
            target.mkdir()
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            settings = SimpleNamespace(llm_mode="deepseek", design_llm_call_budget=6, llm_structured_max_tokens=1000)
            requirement = {
                "use_case_id": "UC1",
                "scenario_contract": {"scenarios": [{"id": "SC-1", "surfaces": {"api": {"status": "required"}}}]},
            }
            landscape = {
                "artifact_digest": "sha256:repo",
                "components": [{"component_id": "api", "roots": ["."]}],
                "anchors": [],
                "scenario_matches": [],
            }
            binding = {
                "requirement_digest": "sha256:req",
                "repo_landscape_digest": "sha256:repo",
                "workspace_ref": "run_workspace_v1",
                "base_sha": "abc123",
            }
            # Closers swapped at the end of the operations: no repair applies.
            malformed = (
                '{"action":"design.propose_delta","arguments":{"delta":{"operations":'
                '[{"op":"add_node","node":{"surface_contract":{"states":["idle"]}}]},"completion_claims":[]}}}'
            )

            def run(script: list[object], review: dict[str, object]) -> DesignerExecutionError:
                with self.assertRaises(DesignerExecutionError) as pause:
                    DesignerToolLoopExecutor(
                        uiux_provider=_FAKE_UIUX,
                        settings=settings,
                        store=store,
                        llm_client=_ScriptedDesignerClient(script),
                        step_review=review,
                    ).execute(
                        run_id="run-invalid-approve",
                        requirement_model=requirement,
                        landscape=landscape,
                        target_path=target,
                        snapshot_binding=binding,
                    )
                return pause.exception

            first = run([malformed], {"enabled": True})
            self.assertEqual(first.progress["pending_step_review"]["parse_error"]["code"], "invalid_json")

            # The approval is not ignored any more: the Harness rejects the output itself and the loop moves on.
            second = run(
                [{"action": "landscape.search", "arguments": {"scenario_id": "SC-1"}}],
                {"enabled": True, "call_id": "designer-0001", "decision": "approve"},
            )
            pending = second.progress["pending_step_review"]
            self.assertEqual(pending["call_id"], "designer-0002")
            self.assertEqual(second.progress["invalid_action_budget"]["used"], 1)
            prompt = json.loads((root / str(pending["exchange_path"])).read_text(encoding="utf-8"))["prompt"]
            self.assertIn("Designer returned invalid JSON. Parsing stopped at character", prompt)
            self.assertIn("the add_node operation object opened at character", prompt)
            rejected = json.loads(
                (root / str(first.progress["pending_step_review"]["exchange_path"])).read_text(encoding="utf-8")
            )
            self.assertEqual(rejected["rejection"]["code"], "invalid_json")
            self.assertEqual(rejected["operator_review"]["decision"], "approve")

    def test_repair_scope_allows_cross_component_read_endpoint_but_blocks_node_write(self) -> None:
        graph = {
            "schema_version": GRAPH_VERSION,
            "artifact_digest": "sha256:graph",
            "nodes": [
                {"id": "VDN-web", "scenario_id": "SC-1", "component_id": "web"},
                {"id": "VDN-api", "scenario_id": "SC-1", "component_id": "api"},
            ],
            "edges": [
                {
                    "id": "VDE-boundary",
                    "scenario_id": "SC-1",
                    "from": "VDN-web",
                    "to": "VDN-api",
                    "kind": "calls",
                    "label": "submit insert",
                }
            ],
            "partitions": [
                {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "web", "coverage": {"ui": "covered"}}
            ],
        }
        finding = {
            "code": "boundary_contract_mismatch",
            "subject_ref": "VDE-boundary",
            "partition": {"scenario_id": "SC-1", "component_id": "web"},
        }
        task = _active_repair_task(
            repair_feedback=[finding],
            graph=graph,
            completed_targets=[],
            landscape={"components": [{"component_id": "web", "roots": ["apps/web"]}]},
            source="inline_composition",
        )
        valid_arguments = {
            "delta": {
                "partition": {"scenario_id": "SC-1", "component_id": "web"},
                "operations": [
                    {"op": "remove_edge", "edge_id": "VDE-boundary"},
                    {
                        "op": "add_edge",
                        "edge": {
                            "from": "VDN-web",
                            "to": "VDN-api",
                            "kind": "calls",
                            "label": "submit insert",
                            "scenario_id": "SC-1",
                        },
                    },
                ],
            }
        }

        _validate_repair_delta_scope(
            arguments=valid_arguments,
            repair_task=task,
            graph=graph,
            run_id="run-scope",
        )
        self.assertTrue(_repair_target_present(target_id="SC-1@web", findings=[finding], graph=graph))

    def test_update_edge_respects_repair_write_scope(self) -> None:
        partition = {"scenario_id": "SC-1", "component_id": "web"}
        task = {
            "partition": partition,
            "write_scope": {
                "removable_edge_ids": ["VDE-writable"],
                "restricted_edge_pairs": [{"from": "VDN-web", "to": "VDN-api", "kind": "calls", "label": "submit"}],
            },
        }
        contract_update = {"op": "update_edge", "edge_id": "VDE-writable", "changes": {"boundary_contract": {}}}
        for operation, expected in (
            ({**contract_update, "edge_id": "VDE-read-only"}, "cannot update edge outside write_scope: VDE-read-only"),
            ({**contract_update, "changes": {"label": "changed"}}, "only change boundary_contract with update_edge"),
        ):
            with self.subTest(operation=operation):
                with self.assertRaises(HarnessError) as caught:
                    _validate_repair_delta_scope(
                        arguments={"delta": {"partition": partition, "operations": [operation]}},
                        repair_task=task, graph={}, run_id="run-scope",
                    )
                self.assertEqual(caught.exception.error_code, "designer_delta_invalid")
                self.assertIn(expected, caught.exception.message)

    def test_shared_edge_finding_gives_each_same_scenario_end_a_turn_and_allows_no_change(self) -> None:
        graph = {
            "schema_version": GRAPH_VERSION,
            "artifact_digest": "sha256:graph",
            "nodes": [
                {"id": "VDN-parent", "scenario_id": "SC-1", "component_id": "web"},
                {"id": "VDN-web", "scenario_id": "SC-3", "component_id": "web"},
                {"id": "VDN-api", "scenario_id": "SC-3", "component_id": "api"},
            ],
            "edges": [
                {"id": "VDE-call", "scenario_id": "SC-3", "from": "VDN-web", "to": "VDN-api", "kind": "calls", "label": "x"},
                {"id": "VDE-return", "scenario_id": "SC-3", "from": "VDN-api", "to": "VDN-web", "kind": "returns", "label": "y"},
                {"id": "VDE-dep", "scenario_id": "SC-3", "from": "VDN-web", "to": "VDN-parent", "kind": "depends_on", "label": "z"},
            ],
            "partitions": [],
        }
        shared = {"id": "SEM-001", "category": "runtime_boundary_feasibility", "severity": "blocking", "subject_ref": "VDE-return"}
        parent_edge = {"id": "SEM-002", "category": "behavior_order", "severity": "blocking", "subject_ref": "VDE-dep"}
        landscape = {"components": [{"component_id": "web", "roots": ["apps/web"]}]}

        api_task = _active_repair_task(repair_feedback=[shared], graph=graph, completed_targets=[], landscape=landscape)
        web_task = _active_repair_task(
            repair_feedback=[shared], graph=graph, completed_targets=["SC-3@api"], landscape=landscape
        )
        parent_task = _active_repair_task(repair_feedback=[parent_edge], graph=graph, completed_targets=[], landscape=landscape)

        self.assertEqual((api_task["target_id"], web_task["target_id"]), ("SC-3@api", "SC-3@web"))
        self.assertTrue(api_task["shared_edge_only"] and web_task["shared_edge_only"])
        self.assertEqual(web_task["write_scope"]["writable_node_ids"], ["VDN-web"])
        self.assertIn("If this side needs no change", web_task["instruction"])
        # The other end lives in an approved scenario, so it is never a write target.
        self.assertEqual(parent_task["target_id"], "SC-3@web")
        self.assertEqual(parent_task["remaining_targets"], ["SC-3@web"])
        self.assertFalse(parent_task["shared_edge_only"])
        self.assertNotIn("If this side needs no change", parent_task["instruction"])

        no_effect = HarnessError("designer_delta_no_effect", "no change")
        self.assertTrue(_accepts_shared_edge_no_change(no_effect, tool_id="design.propose_delta", repair_task=web_task))
        self.assertFalse(_accepts_shared_edge_no_change(no_effect, tool_id="design.propose_delta", repair_task=parent_task))
        self.assertFalse(
            _accepts_shared_edge_no_change(
                HarnessError("designer_delta_invalid", "bad"), tool_id="design.propose_delta", repair_task=web_task
            )
        )

    def test_shared_edge_claim_needs_the_other_end_routed_for_the_same_finding(self) -> None:
        # UC4 H-r1 design_v23 SC-2@api/SC-3@web: adjudication routed a cross-component finding to one side only, yet
        # the prompt said the other component gets its own repair turn and DeepSeek left the fix to it.
        graph = {
            "schema_version": GRAPH_VERSION,
            "artifact_digest": "sha256:graph",
            "nodes": [
                {"id": "VDN-web", "scenario_id": "SC-3", "component_id": "web"},
                {"id": "VDN-api", "scenario_id": "SC-3", "component_id": "api"},
            ],
            "edges": [{"id": "VDE-call", "scenario_id": "SC-3", "from": "VDN-web", "to": "VDN-api", "kind": "calls", "label": "x"}],
            "partitions": [],
        }
        step = {"target_id": "SC-3@web", "diagram_ids": ["VDN-web", "VDE-call"], "expected_change": "web side"}
        finding = {
            "id": "runtime-sc-3:SEM-002",
            "category": "runtime_boundary_feasibility",
            "severity": "blocking",
            "origin": "semantic",
            "subject_ref": "VDE-call",
            "diagram_ids": ["VDN-web", "VDE-call"],
            "repair_steps": [step],
        }

        one_side = _active_repair_task(repair_feedback=[finding], graph=graph, completed_targets=[])
        self.assertEqual(one_side["target_id"], "SC-3@web")
        self.assertFalse(one_side["shared_edge_only"])
        self.assertNotIn("gets its own repair turn", one_side["instruction"])
        self.assertFalse(
            _accepts_shared_edge_no_change(
                HarnessError("designer_delta_no_effect", "no change"), tool_id="design.propose_delta", repair_task=one_side
            )
        )

        both_sides = {
            **finding,
            "repair_steps": [step, {"target_id": "SC-3@api", "diagram_ids": ["VDN-api", "VDE-call"], "expected_change": "api"}],
        }
        task = _active_repair_task(repair_feedback=[both_sides], graph=graph, completed_targets=[])
        self.assertEqual(task["target_id"], "SC-3@web")
        self.assertTrue(task["shared_edge_only"])
        self.assertIn("gets its own repair turn", task["instruction"])

    def test_repair_delta_may_not_strand_a_scenario_node(self) -> None:
        # UC4 H-r1 design_v23 designer-0021 removed EditArticle's only SC-3 call/return pair and every gate passed.
        graph = {
            "nodes": [
                {"id": "VDN-edit", "name": "EditArticle", "scenario_id": "SC-3", "component_id": "web"},
                {"id": "VDN-get", "name": "articlesGet", "scenario_id": "SC-3", "component_id": "api"},
                {"id": "VDN-put", "name": "articlesUpdate", "scenario_id": "SC-3", "component_id": "api"},
                {"id": "VDN-schema", "name": "schema", "scenario_id": "SC-3", "component_id": "database"},
            ],
            "edges": [
                {"id": "VDE-put", "scenario_id": "SC-3", "from": "VDN-edit", "to": "VDN-put", "kind": "calls"},
                {"id": "VDE-404", "scenario_id": "SC-3", "from": "VDN-put", "to": "VDN-edit", "kind": "returns"},
                {"id": "VDE-rule", "scenario_id": "SC-3", "from": "VDN-put", "to": "VDN-get", "kind": "calls"},
                {"id": "VDE-dep", "scenario_id": "SC-3", "from": "VDN-schema", "to": "VDN-get", "kind": "depends_on"},
                {"id": "VDE-other", "scenario_id": "SC-4", "from": "VDN-edit", "to": "VDN-get", "kind": "calls"},
            ],
        }
        task = {
            "write_scope": {"scenario_id": "SC-3"},
            "delta_scaffold": {"partition": {"scenario_id": "SC-3"}, "operations": [{"op": "set_partition_coverage"}]},
        }
        removal = [{"op": "remove_edge", "edge_id": "VDE-put"}, {"op": "remove_edge", "edge_id": "VDE-404"}]

        def check(operations: list[dict[str, object]]) -> None:
            _reject_stranded_scenario_nodes(
                arguments={"delta": {"partition": {"scenario_id": "SC-3"}, "operations": operations}},
                repair_task=task,
                graph=graph,
                run_id="run-strand",
            )

        with self.assertRaises(HarnessError) as caught:
            check(removal)
        self.assertEqual(caught.exception.error_code, "designer_delta_invalid")
        self.assertIn("VDN-edit (EditArticle) loses ['VDE-put', 'VDE-404']", caught.exception.message)
        # The API node keeps VDE-rule; an SC-4 edge and the depends_on edge never count.
        self.assertNotIn("VDN-put", caught.exception.message)
        self.assertNotIn("VDN-schema", caught.exception.message)
        # Giving the page the messages it really sends, or removing it, passes.
        check([*removal, {"op": "add_edge", "edge": {"from": "VDN-edit", "to": "VDN-get", "kind": "calls"}}])
        check([*removal, {"op": "remove_node", "node_id": "VDN-edit"}])
        # Removing a node strands a peer whose only messages went to it.
        with self.assertRaises(HarnessError) as peer:
            check([{"op": "remove_node", "node_id": "VDN-put"}])
        self.assertIn("VDN-edit (EditArticle)", peer.exception.message)
        self.assertIn("VDN-get (articlesGet) loses ['VDE-rule']", peer.exception.message)
        # A Harness-built exact scaffold (runtime_boundary_unreachable removals) is exempt.
        task["delta_scaffold"] = {"partition": {"scenario_id": "SC-3"}, "operations": removal}
        check(removal)

    def test_mixed_repair_turn_still_requires_a_real_change(self) -> None:
        graph = {
            "schema_version": GRAPH_VERSION,
            "artifact_digest": "sha256:graph",
            "nodes": [
                {"id": "VDN-web", "scenario_id": "SC-3", "component_id": "web"},
                {"id": "VDN-api", "scenario_id": "SC-3", "component_id": "api"},
            ],
            "edges": [{"id": "VDE-return", "scenario_id": "SC-3", "from": "VDN-api", "to": "VDN-web", "kind": "returns", "label": "y"}],
            "partitions": [],
        }
        findings = [
            {"id": "SEM-001", "category": "runtime_boundary_feasibility", "severity": "blocking", "subject_ref": "VDE-return"},
            {"id": "SEM-002", "category": "decision_input_sufficiency", "severity": "blocking", "subject_ref": "VDN-api"},
        ]

        task = _active_repair_task(repair_feedback=findings, graph=graph, completed_targets=[])

        self.assertEqual(task["target_id"], "SC-3@api")
        self.assertFalse(task["shared_edge_only"])
        self.assertFalse(
            _accepts_shared_edge_no_change(
                HarnessError("designer_delta_no_effect", "no change"), tool_id="design.propose_delta", repair_task=task
            )
        )

    def test_validator_finding_on_an_edge_is_routed_to_its_source_partition(self) -> None:
        graph = {
            "schema_version": GRAPH_VERSION,
            "artifact_digest": "sha256:graph",
            "nodes": [
                {"id": "VDN-web", "scenario_id": "SC-3", "component_id": "web"},
                {"id": "VDN-api", "scenario_id": "SC-3", "component_id": "api"},
                {"id": "VDN-rule", "scenario_id": "SC-3", "component_id": "api"},
            ],
            "edges": [
                {"id": "VDE-call", "scenario_id": "SC-3", "from": "VDN-web", "to": "VDN-api", "kind": "calls", "label": "x"},
                {"id": "VDE-rule", "scenario_id": "SC-3", "from": "VDN-api", "to": "VDN-rule", "kind": "calls", "label": "y"},
            ],
            "partitions": [],
        }
        edge_finding = {
            "id": "runtime-sc-3:SEM-001",
            "category": "runtime_boundary_feasibility",
            "severity": "blocking",
            "subject_ref": "VDE-call",
        }
        node_finding = {
            "id": "runtime-sc-3:SEM-002",
            "category": "decision_input_sufficiency",
            "severity": "blocking",
            "subject_ref": "VDN-rule",
        }

        task = _active_repair_task(
            repair_feedback=[node_finding, edge_finding],
            graph=graph,
            completed_targets=["SC-3@api"],
            landscape={"components": [{"component_id": "web", "roots": ["apps/web"]}]},
        )

        self.assertIsNotNone(task)
        self.assertEqual(task["target_id"], "SC-3@web")
        self.assertEqual([item["id"] for item in task["findings"]], ["runtime-sc-3:SEM-001"])
        self.assertIn("VDE-call", task["write_scope"]["removable_edge_ids"])
        self.assertTrue(_repair_target_present(target_id="SC-3@web", findings=[edge_finding], graph=graph))

        invalid_arguments = {
            "delta": {
                "partition": {"scenario_id": "SC-1", "component_id": "web"},
                "operations": [{"op": "update_node", "node_id": "VDN-api", "changes": {"name": "changed"}}],
            }
        }
        with self.assertRaises(HarnessError) as blocked:
            _validate_repair_delta_scope(
                arguments=invalid_arguments,
                repair_task=task,
                graph=graph,
                run_id="run-scope",
            )
        self.assertIn("read-only node VDN-api", blocked.exception.message)
        # order_edges moves edges like remove + re-add, so it is bounded by removable_edge_ids.
        task["write_scope"]["removable_edge_ids"] = ["VDE-call"]
        reorder = {
            "delta": {
                "partition": {"scenario_id": "SC-3", "component_id": "web"},
                "operations": [{"op": "order_edges", "edges": ["VDE-call", "VDE-other", "tmp:new"]}],
            }
        }
        with self.assertRaises(HarnessError) as reorder_blocked:
            _validate_repair_delta_scope(arguments=reorder, repair_task=task, graph=graph, run_id="run-scope")
        self.assertIn("reorder edges outside write_scope: ['VDE-other']", reorder_blocked.exception.message)
        reorder["delta"]["operations"][0]["edges"] = ["VDE-call", "tmp:new"]
        _validate_repair_delta_scope(arguments=reorder, repair_task=task, graph=graph, run_id="run-scope")

    def test_semantic_mutation_scope_routes_repair_away_from_observation_node(self) -> None:
        graph = {
            "schema_version": GRAPH_VERSION,
            "artifact_digest": "sha256:graph",
            "nodes": [
                {"id": "VDN-web", "scenario_id": "SC-3", "component_id": "web"},
                {"id": "VDN-api", "scenario_id": "SC-3", "component_id": "api"},
                {"id": "VDN-rule", "scenario_id": "SC-3", "component_id": "api"},
            ],
            "edges": [
                {"id": "VDE-call", "scenario_id": "SC-3", "from": "VDN-web", "to": "VDN-api", "kind": "calls"},
                {"id": "VDE-rule", "scenario_id": "SC-3", "from": "VDN-api", "to": "VDN-rule", "kind": "calls"},
            ],
            "partitions": [],
        }
        finding = {
            "id": "runtime-sc-3:SEM-001",
            "category": "runtime_boundary_feasibility",
            "severity": "blocking",
            "origin": "semantic",
            "subject_ref": "VDN-web",
            "diagram_ids": ["VDN-api", "VDN-rule"],
        }

        task = _active_repair_task(repair_feedback=[finding], graph=graph, completed_targets=[])

        self.assertEqual(task["target_id"], "SC-3@api")
        self.assertEqual(task["remaining_targets"], ["SC-3@api"])
        self.assertEqual(task["write_scope"]["writable_node_ids"], ["VDN-api", "VDN-rule"])
        self.assertEqual([item["id"] for item in task["graph_context"]["read_only_nodes"]], ["VDN-web"])

    def test_structured_repair_steps_wait_for_dependency_and_scope_each_turn(self) -> None:
        graph = {
            "schema_version": GRAPH_VERSION,
            "artifact_digest": "sha256:graph",
            "nodes": [
                {"id": "VDN-api", "scenario_id": "SC-3", "component_id": "api"},
                {"id": "VDN-data", "scenario_id": "SC-3", "component_id": "database"},
            ],
            "edges": [
                {
                    "id": "VDE-call",
                    "scenario_id": "SC-3",
                    "from": "VDN-api",
                    "to": "VDN-data",
                    "kind": "calls",
                },
                {
                    "id": "VDE-return",
                    "scenario_id": "SC-3",
                    "from": "VDN-data",
                    "to": "VDN-api",
                    "kind": "returns",
                },
            ],
            "partitions": [],
        }
        finding = {
            "id": "runtime-sc-3:SEM-001",
            "category": "decision_input_sufficiency",
            "severity": "blocking",
            "origin": "semantic",
            "subject_ref": "VDN-api",
            "diagram_ids": ["VDN-api", "VDN-data", "VDE-call", "VDE-return"],
            "expected_change": "Original cross-component repair request.",
            "repair_steps": [
                {
                    "target_id": "SC-3@database",
                    "diagram_ids": ["VDN-data", "VDE-return"],
                    "expected_change": "Declare the interrupted outcome.",
                    "depends_on": [],
                },
                {
                    "target_id": "SC-3@api",
                    "diagram_ids": ["VDN-api", "VDE-call", "VDE-return"],
                    "expected_change": "Consume interrupted and retry once.",
                    "depends_on": ["SC-3@database"],
                },
            ],
        }

        database_task = _active_repair_task(repair_feedback=[finding], graph=graph, completed_targets=[])
        api_task = _active_repair_task(
            repair_feedback=[finding],
            graph=graph,
            completed_targets=["SC-3@database"],
        )

        self.assertEqual(database_task["target_id"], "SC-3@database")
        self.assertEqual(database_task["remaining_targets"], ["SC-3@database", "SC-3@api"])
        self.assertEqual(database_task["findings"][0]["diagram_ids"], ["VDN-data", "VDE-return"])
        self.assertEqual(database_task["findings"][0]["expected_change"], "Declare the interrupted outcome.")
        self.assertEqual(database_task["write_scope"]["writable_node_ids"], ["VDN-data"])

        self.assertEqual(api_task["target_id"], "SC-3@api")
        self.assertEqual(api_task["remaining_targets"], ["SC-3@api"])
        self.assertEqual(api_task["findings"][0]["diagram_ids"], ["VDN-api", "VDE-call", "VDE-return"])
        self.assertEqual(api_task["findings"][0]["expected_change"], "Consume interrupted and retry once.")
        self.assertEqual(api_task["write_scope"]["writable_node_ids"], ["VDN-api"])
        self.assertIn("prerequisite targets are", api_task["instruction"])
        self.assertIn("scoped to this target", api_task["instruction"])
        self.assertNotIn("authoritative", api_task["instruction"])
        # The step text reaches the Designer once, as the finding's expected_change (UC4 H-r1 design_v23 0017/0021
        # read five copies plus "No blocking finding remains" as the answer key).
        for task in (database_task, api_task):
            self.assertNotIn("expected_postconditions", task)
            self.assertNotIn("repair_steps", task)
            self.assertFalse({"repair_step", "repair_steps"} & set(task["findings"][0]))
            self.assertEqual(json.dumps(task).count(task["findings"][0]["expected_change"]), 1)
        # Each writable node lists its own scenario edges.
        self.assertEqual(
            api_task["graph_context"]["writable_nodes"][0]["scenario_edges"],
            [
                {"edge_id": "VDE-call", "order": None, "kind": "calls", "direction": "outgoing",
                 "peer_id": "VDN-data", "peer_name": ""},
                {"edge_id": "VDE-return", "order": None, "kind": "returns", "direction": "incoming",
                 "peer_id": "VDN-data", "peer_name": ""},
            ],
        )
        self.assertNotIn("scenario_edges", graph["nodes"][0])
        self.assertEqual(
            [item["op"] for item in api_task["delta_scaffold"]["operations"]],
            [],
        )

        rebuild_finding = {
            **finding,
            "remediation_mode": "partition_rebuild",
            "repair_steps": [
                {
                    "target_id": "SC-3@api",
                    "diagram_ids": ["VDN-api", "VDE-call"],
                    "expected_change": "Add the API-side attempt boundary that owns interruption outcomes.",
                    "depends_on": [],
                }
            ],
        }
        rebuild_task = _active_repair_task(
            repair_feedback=[rebuild_finding],
            graph=graph,
            completed_targets=[],
        )
        self.assertEqual(rebuild_task["target_id"], "SC-3@api")
        self.assertEqual(rebuild_task["remaining_targets"], ["SC-3@api"])
        self.assertTrue(rebuild_task["write_scope"]["allow_add_node"])
        self.assertEqual(
            rebuild_task["findings"][0]["expected_change"],
            "Add the API-side attempt boundary that owns interruption outcomes.",
        )

    def test_boundary_repair_scaffold_uses_api_source_for_returns_edge(self) -> None:
        graph = {
            "schema_version": GRAPH_VERSION,
            "artifact_digest": "sha256:graph",
            "nodes": [
                {
                    "id": "VDN-api",
                    "scenario_id": "SC-5",
                    "component_id": "api",
                    "surface": "api",
                    "surface_contract": {
                        "method": "POST",
                        "path": "/cultural-heritage",
                        "request_fields": [
                            {"name": "name"},
                            {"name": "description"},
                            {"name": "category"},
                            {"name": "location"},
                        ],
                        "authorization": "authenticated operator",
                        "authorization_required": True,
                        "responses": [
                            {"status": "201", "outcome": "created"},
                            {"status": "409", "outcome": "duplicate"},
                            {"status": "503", "outcome": "unavailable"},
                        ],
                    },
                },
                {
                    "id": "VDN-ui",
                    "scenario_id": "SC-5",
                    "component_id": "web",
                    "surface": "ui",
                },
            ],
            "edges": [
                {
                    "id": "VDE-return",
                    "scenario_id": "SC-5",
                    "from": "VDN-api",
                    "to": "VDN-ui",
                    "kind": "returns",
                    "label": "return duplicate rejection outcome to the operator notice",
                    "boundary_contract": {
                        "consumer_operation": "show duplicate notice",
                        "provider_operation": "duplicate rejection notice",
                        "input_mapping": [
                            {"from": "duplicate", "to": "duplicate_rejected", "required": True}
                        ],
                        "auth_mapping": [],
                        "response_mapping": [{"from": "409", "to": "duplicate", "required": True}],
                        "error_mapping": [{"from": "503", "to": "unavailable", "required": True}],
                    },
                }
            ],
            "partitions": [
                {
                    "use_case_id": "UC1",
                    "scenario_id": "SC-5",
                    "component_id": "api",
                    "coverage": {"api": "covered"},
                }
            ],
        }
        task = _active_repair_task(
            repair_feedback=[
                {
                    "code": "boundary_contract_mismatch",
                    "subject_ref": "VDE-return",
                    "partition": {"scenario_id": "SC-5", "component_id": "api"},
                }
            ],
            graph=graph,
            completed_targets=[],
            source="inline_composition",
        )

        coverage, update = task["delta_scaffold"]["operations"]
        self.assertEqual(coverage["op"], "set_partition_coverage")
        contract = update["changes"]["boundary_contract"]
        self.assertEqual(update, {"op": "update_edge", "edge_id": "VDE-return", "changes": {"boundary_contract": contract}})
        self.assertEqual(contract["provider_operation"], "POST /cultural-heritage")
        self.assertEqual(
            [item["to"] for item in contract["input_mapping"]],
            ["name", "description", "category", "location"],
        )
        self.assertTrue(contract["auth_mapping"])

        paired = [{"from": "formName", "to": "name", "required": True}]
        paired_task = _active_repair_task(
            repair_feedback=[
                {
                    "code": "boundary_contract_mismatch",
                    "subject_ref": "VDE-return",
                    "partition": {"scenario_id": "SC-5", "component_id": "api"},
                    "contract_diagnostics": {"paired_input_mapping": paired},
                }
            ],
            graph=graph,
            completed_targets=[],
            source="inline_composition",
        )
        paired_update = next(operation for operation in paired_task["delta_scaffold"]["operations"] if operation["op"] == "update_edge")
        self.assertEqual(paired_update["changes"]["boundary_contract"]["input_mapping"], paired)

    def test_repair_prompt_shows_edge_update_and_order_operations(self) -> None:
        graph = {"nodes": [], "edges": [], "partitions": []}
        task = _active_repair_task(
            repair_feedback=[{
                "code": "boundary_contract_mismatch",
                "partition": {"scenario_id": "SC-1", "component_id": "web"},
            }],
            graph=graph,
            completed_targets=[],
            source="inline_composition",
        )
        prompt = _designer_prompt(
            requirement_model={}, landscape={}, graph=graph, observations=[], repair_feedback=[],
            active_partition=None, repair_task=task, observations_since_delta=0, last_invalid_action="",
            source_inspected=True,
        )
        self.assertIn('{"op":"order_edges","scenario_id":"SC-*","edges":[...],"terminal":"..."}', prompt)
        self.assertIn('{"op":"update_edge","edge_id":"VDE-*","changes":{"boundary_contract":{...},"label":"..."}}', prompt)
        self.assertIn("Each update_edge targets the named edge_id and replaces only changes.boundary_contract", prompt)
        self.assertIn("Use order_edges to move edges or change the terminal marker", prompt)
        self.assertNotIn("Use remove_edge plus ordered add_edge", prompt)
        # Only the active finding kind's exact rule is shown, and the task instruction no longer repeats the edit rules.
        self.assertIn("Every active repair finding is boundary_contract_mismatch", prompt)
        self.assertNotIn("runtime_operation_binding_mismatch: submit exactly", prompt)
        self.assertNotIn("runtime_boundary_unreachable: submit exactly", prompt)
        self.assertNotIn("Never remove and re-add an edge only to move or edit it", task["instruction"])
        self.assertNotIn("Do not update read_only_nodes", task["instruction"])

    def test_review_feedback_only_applies_to_the_reviewed_target(self) -> None:
        session = {"last_review_feedback": "fix SC-1 mapping", "last_review_target": "repair:SC-1@api"}
        self.assertEqual(_scoped_review_feedback(session, current_target="repair:SC-1@api"), "fix SC-1 mapping")
        self.assertEqual(_scoped_review_feedback(session, current_target="repair:SC-3@api"), "")
        self.assertEqual(
            _scoped_review_feedback({"last_review_feedback": "legacy note"}, current_target="repair:SC-3@api"),
            "legacy note",
        )

    def test_duplicate_edge_feedback_lists_all_edges_in_one_rejection(self) -> None:
        edges = [
            {
                "id": f"VDE-{index}",
                "scenario_id": "SC-1",
                "from": "VDN-ui",
                "to": f"VDN-{index}",
                "kind": "calls",
                "label": f"call {index}",
                "branch_group": "",
                "guard": "",
            }
            for index in range(1, 4)
        ]
        arguments = {
            "delta": {
                "partition": {"scenario_id": "SC-1"},
                "operations": [
                    {"op": "remove_edge", "edge_id": "VDE-1"},
                    *[
                        {
                            "op": "add_edge",
                            "edge": {
                                "scenario_id": edge["scenario_id"],
                                "from": edge["from"],
                                "to": edge["to"],
                                "kind": edge["kind"],
                                "label": edge["label"],
                            },
                        }
                        for edge in edges
                    ],
                ],
            }
        }

        message = _delta_invalid_message(
            message="Design edge already exists: VDE-2.",
            arguments=arguments,
            graph={"edges": edges},
        )

        self.assertNotIn("VDE-1", message)
        self.assertIn("VDE-2, VDE-3", message)
        self.assertIn("Use update_edge to edit existing edges or order_edges to move them", message)

    def test_bundle_repair_task_is_scoped_to_one_component_partition(self) -> None:
        graph = {
            "nodes": [
                {"id": "VDN-api", "use_case_id": "UC1", "scenario_id": "SC-3", "component_id": "api"},
                {"id": "VDN-web", "use_case_id": "UC1", "scenario_id": "SC-3", "component_id": "web"},
            ],
            "edges": [
                {"id": "VDE-1", "scenario_id": "SC-3", "from": "VDN-api", "to": "VDN-web"},
            ],
            "partitions": [
                {"use_case_id": "UC1", "scenario_id": "SC-3", "component_id": "api", "coverage": {"api": "covered"}},
                {"use_case_id": "UC1", "scenario_id": "SC-3", "component_id": "web", "coverage": {"ui": "covered"}},
            ],
        }
        feedback = [
            {
                "category": "surface_contract_missing",
                "subject_ref": "SC-3:VDN-api:surface_contract",
                "diagram_ids": ["SC-3"],
            },
            {
                "category": "surface_contract_missing",
                "subject_ref": "SC-3:VDN-web:surface_contract",
                "diagram_ids": ["SC-3"],
            },
        ]

        api_task = _active_repair_task(repair_feedback=feedback, graph=graph, completed_targets=[])
        self.assertEqual(api_task["target_id"], "SC-3@api")
        self.assertEqual(api_task["partition"]["component_id"], "api")
        self.assertEqual([item["id"] for item in api_task["graph_context"]["writable_nodes"]], ["VDN-api"])
        self.assertNotIn("nodes", api_task)
        self.assertNotIn("edges_in_current_order", api_task["graph_context"])
        self.assertEqual(len(api_task["findings"]), 1)

        web_task = _active_repair_task(
            repair_feedback=feedback,
            graph=graph,
            completed_targets=["SC-3@api"],
        )
        self.assertEqual(web_task["target_id"], "SC-3@web")
        self.assertEqual(web_task["partition"]["component_id"], "web")
        self.assertEqual([item["id"] for item in web_task["graph_context"]["writable_nodes"]], ["VDN-web"])
        self.assertEqual(len(web_task["findings"]), 1)

    def test_active_partition_groups_missing_surfaces_and_advances_by_component(self) -> None:
        requirement = {
            "use_case_id": "UC1",
            "scenario_contract": {
                "scenarios": [
                    {
                        "id": "SC-1",
                        "requirement_refs": ["REQ-SCENARIO"],
                        "acceptance_refs": ["AC-SCENARIO"],
                        "surfaces": {
                            "ui": {"status": "required", "requirement_refs": ["REQ-UI"]},
                            "api": {"status": "required", "requirement_refs": ["REQ-API"]},
                            "business_rule": {"status": "required", "requirement_refs": ["REQ-RULE"]},
                            "data": {"status": "required", "requirement_refs": ["REQ-DATA"]},
                        },
                    }
                ]
            },
        }
        landscape = {
            "components": [
                {"component_id": "web", "roots": ["apps/web"]},
                {"component_id": "api", "roots": ["apps/api"]},
                {"component_id": "database", "roots": ["packages/db"]},
            ],
            "anchors": [
                {"anchor_id": "RLA-000-contract", "component_id": "contracts", "kind": "service_symbol", "path": "packages/contracts/health.ts", "symbol": "HEALTH_ENDPOINT"},
                {"anchor_id": "RLA-ui", "component_id": "web", "kind": "ui_component", "path": "apps/web/App.tsx", "symbol": "App"},
                {"anchor_id": "RLA-api", "component_id": "api", "kind": "api_route", "path": "apps/api/app.ts", "symbol": "GET /items"},
                {"anchor_id": "RLA-api-app", "component_id": "api", "kind": "service_symbol", "path": "apps/api/app.ts", "symbol": "createApp"},
                {"anchor_id": "RLA-rule", "component_id": "api", "kind": "service_symbol", "path": "apps/api/items.ts", "symbol": "listItems"},
            ],
            "scenario_matches": [
                {"scenario_id": "SC-1", "surface": "ui", "candidate_anchor_refs": ["RLA-ui"]},
                {"scenario_id": "SC-1", "surface": "api", "candidate_anchor_refs": ["RLA-000-contract", "RLA-api"]},
                {"scenario_id": "SC-1", "surface": "business_rule", "candidate_anchor_refs": ["RLA-000-contract", "RLA-rule"]},
            ],
        }
        graph = new_vertical_design_graph(
            run_id="run-active",
            snapshot_binding={"requirement_digest": "req", "repo_landscape_digest": "repo", "workspace_ref": "workspace", "base_sha": "abc"},
        )

        first = _active_partition(requirement_model=requirement, landscape=landscape, graph=graph)

        self.assertEqual(first["partition"]["component_id"], "web")
        self.assertEqual(first["missing_surfaces"], ["ui"])
        self.assertEqual(first["surface_work"][0]["requirement_refs"], ["REQ-UI"])
        self.assertEqual(first["surface_work"][0]["candidate_anchors"][0]["anchor_id"], "RLA-ui")
        self.assertEqual(first["delta_scaffold"]["operations"][0], {"op": "set_partition_coverage", "coverage": {"ui": "covered"}})
        self.assertEqual(first["delta_scaffold"]["operations"][1]["node"]["temp_ref"], "tmp:SC-1:ui")
        # r7 designer-0035: the web partition saw only ui and took SC-3 for a UI-only scenario with no terminal edge.
        self.assertEqual(
            first["later_partitions"],
            [
                {"component_id": "api", "surfaces": ["api", "business_rule"]},
                {"component_id": "database", "surfaces": ["data"]},
            ],
        )

        graph["partitions"] = [
            {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "web", "coverage": {"ui": "covered"}}
        ]
        graph["nodes"] = [
            {"scenario_id": "SC-1", "component_id": "web", "surface": "ui"}
        ]
        second = _active_partition(requirement_model=requirement, landscape=landscape, graph=graph)

        self.assertEqual(second["partition"]["component_id"], "api")
        self.assertEqual(second["missing_surfaces"], ["api", "business_rule"])
        self.assertEqual(second["later_partitions"], [{"component_id": "database", "surfaces": ["data"]}])
        self.assertEqual(second["required_coverage"], {"api": "covered", "business_rule": "covered"})
        self.assertEqual(
            [item["requirement_refs"] for item in second["surface_work"]],
            [["REQ-API"], ["REQ-RULE"]],
        )
        self.assertEqual(
            second["surface_work"][0]["composition_owner_candidates"][0]["anchor_id"],
            "RLA-api-app",
        )
        api_scaffold = second["delta_scaffold"]["operations"][1]["node"]["runtime_binding"]
        self.assertEqual(api_scaffold["attachment"]["owner_ref"], "RLA-api-app")
        self.assertTrue(api_scaffold["target"]["path"].startswith("<new profile-owned"))

        graph["partitions"] = [
            {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "web", "coverage": {"ui": "covered"}},
            {
                "use_case_id": "UC1",
                "scenario_id": "SC-1",
                "component_id": "api",
                "coverage": {"api": "covered", "business_rule": "covered"},
            },
        ]
        graph["nodes"] = [
            {"id": "VDN-ui", "scenario_id": "SC-1", "component_id": "web", "surface": "ui"},
            {"id": "VDN-api", "scenario_id": "SC-1", "component_id": "api", "surface": "api"},
            {
                "id": "VDN-rule",
                "scenario_id": "SC-1",
                "component_id": "api",
                "surface": "business_rule",
                "runtime_binding": {"target": {"symbol": "confirmDeletion"}},
            },
        ]
        graph["edges"] = [
            {"id": "VDE-1", "scenario_id": "SC-1", "order": 1, "from": "VDN-ui", "to": "VDN-api", "kind": "calls", "label": "submit", "terminal": False},
            {"id": "VDE-2", "scenario_id": "SC-1", "order": 2, "from": "VDN-api", "to": "VDN-rule", "kind": "calls", "label": "confirm", "terminal": False},
            {"id": "VDE-3", "scenario_id": "SC-1", "order": 3, "from": "VDN-rule", "to": "VDN-api", "kind": "returns", "label": "confirmed", "terminal": False},
            {"id": "VDE-4", "scenario_id": "SC-1", "order": 4, "from": "VDN-api", "to": "VDN-ui", "kind": "returns", "label": "success", "terminal": True},
        ]

        third = _active_partition(requirement_model=requirement, landscape=landscape, graph=graph)

        self.assertEqual(third["partition"]["component_id"], "database")
        self.assertEqual(third["missing_surfaces"], ["data"])
        self.assertNotIn("later_partitions", third)
        self.assertNotIn("path_insertion", third)
        self.assertNotIn("topology_obligation", third)
        self.assertEqual(
            [item["op"] for item in third["delta_scaffold"]["operations"]],
            ["set_partition_coverage", "add_node"],
        )

    def test_reconcile_removes_only_stale_empty_routing_placeholder(self) -> None:
        requirement = {
            "use_case_id": "UC1",
            "scenario_contract": {
                "scenarios": [
                    {
                        "id": "SC-2",
                        "surfaces": {
                            "ui": {"status": "required", "requirement_refs": ["AF-1"]},
                            "api": {"status": "not_applicable", "requirement_refs": []},
                            "business_rule": {"status": "required", "requirement_refs": ["AF-1"]},
                            "data": {"status": "not_applicable", "requirement_refs": []},
                        },
                    }
                ]
            },
        }
        landscape = {
            "components": [
                {"component_id": "web", "roots": ["apps/web/src"]},
                {"component_id": "api", "roots": ["apps/api/src"]},
            ],
            "anchors": [
                {
                    "anchor_id": "RLA-web",
                    "component_id": "web",
                    "kind": "ui_component",
                    "path": "apps/web/src/App.tsx",
                    "symbol": "App",
                }
            ],
            "scenario_matches": [],
        }
        graph = new_vertical_design_graph(
            run_id="run-stale-placeholder",
            snapshot_binding={
                "requirement_digest": "req",
                "repo_landscape_digest": "repo",
                "workspace_ref": "workspace",
                "base_sha": "abc",
            },
        )
        graph["partitions"] = [
            {
                "use_case_id": "UC1",
                "scenario_id": "SC-2",
                "component_id": "web",
                "coverage": {"ui": "covered"},
                "source_observation_refs": ["repo:web"],
            },
            {
                "use_case_id": "UC1",
                "scenario_id": "SC-2",
                "component_id": "api",
                "coverage": {"business_rule": "missing"},
                "source_observation_refs": [],
            },
        ]
        graph["nodes"] = [
            {"id": "VDN-ui", "scenario_id": "SC-2", "component_id": "web", "surface": "ui"}
        ]
        graph["artifact_digest"] = graph_digest(graph)
        stale_feedback = [
            {
                "category": "design_investigation_missing",
                "subject_ref": "SC-2@api",
            }
        ]

        reconciled, removed = _reconcile_stale_placeholder_partitions(
            requirement_model=requirement,
            landscape=landscape,
            graph=graph,
        )

        self.assertEqual(removed, ["SC-2|api"])
        self.assertEqual(
            [(item["scenario_id"], item["component_id"]) for item in reconciled["partitions"]],
            [("SC-2", "web")],
        )
        self.assertEqual(reconciled["revision"], graph["revision"] + 1)
        self.assertNotEqual(reconciled["artifact_digest"], graph["artifact_digest"])
        self.assertEqual(_applicable_repair_feedback(stale_feedback, graph=graph), [])

        materialized = json.loads(json.dumps(graph))
        materialized["nodes"].append(
            {
                "id": "VDN-api-rule",
                "scenario_id": "SC-2",
                "component_id": "api",
                "surface": "business_rule",
            }
        )
        kept, removed = _reconcile_stale_placeholder_partitions(
            requirement_model=requirement,
            landscape=landscape,
            graph=materialized,
        )
        self.assertEqual(removed, [])
        self.assertEqual(kept, materialized)
        self.assertEqual(_applicable_repair_feedback(stale_feedback, graph=materialized), stale_feedback)
        self.assertIsNone(
            _active_repair_task(
                repair_feedback=stale_feedback,
                graph=materialized,
                completed_targets=[],
                active_partition={"partition": {"scenario_id": "SC-2", "component_id": "web"}},
            )
        )

        missing_surface_feedback = [
            {
                "category": "required_surface_missing",
                "subject_ref": "SURF:SC-2:business_rule",
            }
        ]
        completed = json.loads(json.dumps(graph))
        completed["partitions"][0]["coverage"]["business_rule"] = "covered"
        completed["nodes"].append(
            {
                "id": "VDN-web-rule",
                "scenario_id": "SC-2",
                "component_id": "web",
                "surface": "business_rule",
            }
        )
        self.assertEqual(
            _applicable_repair_feedback(missing_surface_feedback, graph=completed),
            [],
        )

        covered_without_node = json.loads(json.dumps(completed))
        covered_without_node["nodes"] = [
            node for node in covered_without_node["nodes"] if node["surface"] != "business_rule"
        ]
        self.assertEqual(
            _applicable_repair_feedback(missing_surface_feedback, graph=covered_without_node),
            missing_surface_feedback,
        )

        node_without_coverage = json.loads(json.dumps(completed))
        node_without_coverage["partitions"][0]["coverage"]["business_rule"] = "missing"
        self.assertEqual(
            _applicable_repair_feedback(missing_surface_feedback, graph=node_without_coverage),
            missing_surface_feedback,
        )

    def test_ui_only_business_rule_is_routed_to_web(self) -> None:
        requirement = {
            "use_case_id": "UC1",
            "scenario_contract": {
                "scenarios": [
                    {
                        "id": "SC-2",
                        "surfaces": {
                            "ui": {"status": "required", "requirement_refs": ["AF-1"]},
                            "api": {"status": "not_applicable", "requirement_refs": []},
                            "business_rule": {"status": "required", "requirement_refs": ["AF-1"]},
                            "data": {"status": "not_applicable", "requirement_refs": []},
                        },
                    }
                ]
            },
        }
        landscape = {
            "components": [
                {"component_id": "web", "roots": ["apps/web/src"]},
                {"component_id": "api", "roots": ["apps/api/src"]},
            ],
            "anchors": [
                {"anchor_id": "RLA-file", "component_id": "web", "kind": "source_file", "path": "apps/web/src/App.tsx", "symbol": ""},
                {"anchor_id": "RLA-web", "component_id": "web", "kind": "ui_component", "path": "apps/web/src/App.tsx", "symbol": "App"},
                {"anchor_id": "RLA-api-rule", "component_id": "api", "kind": "service_symbol", "path": "apps/api/src/cancel.ts", "symbol": "cancelDeletion"},
            ],
            "scenario_matches": [
                {"scenario_id": "SC-2", "surface": "business_rule", "candidate_anchor_refs": ["RLA-api-rule"]},
            ],
        }
        graph = new_vertical_design_graph(
            run_id="run-local-rule",
            snapshot_binding={"requirement_digest": "req", "repo_landscape_digest": "repo", "workspace_ref": "workspace", "base_sha": "abc"},
        )
        graph["partitions"] = [
            {"use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "web", "coverage": {"ui": "covered"}}
        ]
        graph["nodes"] = [{"id": "VDN-ui", "scenario_id": "SC-2", "component_id": "web", "surface": "ui"}]

        active = _active_partition(requirement_model=requirement, landscape=landscape, graph=graph)

        self.assertEqual(active["partition"]["component_id"], "web")
        self.assertEqual(active["missing_surfaces"], ["business_rule"])
        self.assertEqual(active["surface_work"][0]["candidate_anchors"], [])
        self.assertEqual(
            active["surface_work"][0]["composition_owner_candidates"][0]["anchor_id"],
            "RLA-web",
        )
        # A business rule's owner is the code that calls it, which only the Designer knows: no pre-filled guess.
        self.assertEqual(
            active["delta_scaffold"]["operations"][1]["node"]["runtime_binding"]["attachment"],
            {
                "relation": "called_by",
                "owner_ref": "<RLA-*, runtime-bound VDN-*, the owner_ref of a ui_runtime_context.composition_chain "
                "entry, or the temp_ref of a node this delta adds>",
                "owner_path": "<path of the code that calls this target>",
                "owner_symbol": "<symbol of that caller>",
            },
        )

    def test_backend_candidates_are_dropped_when_the_match_lists_every_component_anchor(self) -> None:
        requirement = {
            "use_case_id": "UC1",
            "scenario_contract": {
                "scenarios": [
                    {"id": "SC-1", "surfaces": {"api": {"status": "required", "requirement_refs": ["MF-3"]}}}
                ]
            },
        }
        routes = [
            {"anchor_id": f"RLA-{index}", "component_id": "api", "kind": "api_route", "path": "apps/api/routes.ts", "symbol": f"{verb} /items"}
            for index, verb in enumerate(("DELETE", "GET", "POST", "PUT"))
        ]
        graph = new_vertical_design_graph(
            run_id="run-non-discriminating",
            snapshot_binding={"requirement_digest": "req", "repo_landscape_digest": "repo", "workspace_ref": "workspace", "base_sha": "abc"},
        )

        def candidates(match_refs: list[str]) -> list[dict[str, object]]:
            landscape = {
                "components": [{"component_id": "api", "roots": ["apps/api"]}],
                "anchors": routes,
                "scenario_matches": [{"scenario_id": "SC-1", "surface": "api", "candidate_anchor_refs": match_refs}],
            }
            active = _active_partition(requirement_model=requirement, landscape=landscape, graph=graph)
            return active["surface_work"][0]["candidate_anchors"]

        # Every anchor matched: the top 3 would be a hash-order pick (DELETE first for an edit), so none is offered.
        self.assertEqual(candidates([item["anchor_id"] for item in routes]), [])
        # A match that actually discriminates is kept.
        self.assertEqual([item["anchor_id"] for item in candidates(["RLA-3"])], ["RLA-3"])

    def test_cross_application_non_api_provider_is_not_runtime_reachable(self) -> None:
        graph = new_vertical_design_graph(
            run_id="run-unreachable-boundary",
            snapshot_binding={"requirement_digest": "req", "repo_landscape_digest": "repo", "workspace_ref": "workspace", "base_sha": "abc"},
        )
        graph["partitions"] = [
            {"use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "web", "coverage": {"ui": "covered"}, "source_observation_refs": ["repo:web"]},
            {"use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "api", "coverage": {"business_rule": "covered"}, "source_observation_refs": ["repo:api"]},
        ]
        graph["nodes"] = [
            {
                "id": "VDN-ui", "use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "web",
                "semantic_key": "SC-2:web:ui", "name": "Cancel dialog", "kind": "ui_interaction", "surface": "ui",
                "disposition": "add", "requirement_refs": ["AF-1"], "evidence_refs": [], "evidence_reason": "New UI.",
                "contract": "Cancel the pending deletion.",
                "runtime_binding": {
                    "schema_version": RUNTIME_BINDING_VERSION, "runtime_kind": "ui_component",
                    "target": {"component_id": "web", "path": "apps/web/src/DeleteView.tsx", "symbol": "DeleteView"},
                    "attachment": {"relation": "rendered_by", "owner_ref": "RLA-web", "owner_path": "apps/web/src/App.tsx", "owner_symbol": "App"},
                    "evidence_refs": ["RLA-web"],
                },
            },
            {
                "id": "VDN-rule", "use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "api",
                "semantic_key": "SC-2:api:business_rule", "name": "Cancel rule", "kind": "business_rule", "surface": "business_rule",
                "disposition": "add", "requirement_refs": ["AF-1"], "evidence_refs": [], "evidence_reason": "New rule.",
                "contract": "Abort the local pending deletion.",
                "runtime_binding": {
                    "schema_version": RUNTIME_BINDING_VERSION, "runtime_kind": "service",
                    "target": {"component_id": "api", "path": "apps/api/src/cancel.ts", "symbol": "cancelDeletion"},
                    "attachment": {"relation": "called_by", "owner_ref": "RLA-api", "owner_path": "apps/api/src/app.ts", "owner_symbol": "createApp"},
                    "evidence_refs": ["RLA-api"],
                },
            },
        ]
        graph["edges"] = [
            {
                "id": "VDE-cancel", "from": "VDN-ui", "to": "VDN-rule", "kind": "calls", "label": "confirm cancellation",
                "scenario_id": "SC-2", "order": 1, "terminal": True,
                "boundary_contract": {
                    "schema_version": BOUNDARY_CONTRACT_VERSION, "consumer_operation": "confirmCancellation",
                    "provider_operation": "cancelDeletion", "input_mapping": [{"from": "confirmed", "to": "confirmed", "required": True}],
                    "auth_mapping": [], "response_mapping": [{"from": "cancelled", "to": "controls enabled", "required": True}], "error_mapping": [],
                },
            }
        ]
        graph["artifact_digest"] = graph_digest(graph)
        landscape = {
            "components": [
                {"component_id": "web", "roots": ["apps/web/src"]},
                {"component_id": "api", "roots": ["apps/api/src"]},
            ],
            "anchors": [],
        }

        findings = design_bundle_findings(graph, landscape=landscape)
        finding = next(item for item in findings if item["category"] == "runtime_boundary_unreachable")

        self.assertEqual(finding["subject_ref"], "VDN-rule")
        self.assertNotIn("add an API", str(finding["expected_change"]))
        repair_task = _active_repair_task(
            repair_feedback=[finding],
            graph=graph,
            completed_targets=[],
            landscape=landscape,
        )
        self.assertEqual(
            repair_task["delta_scaffold"]["operations"],
            [
                {"op": "set_partition_coverage", "coverage": {"business_rule": "missing"}},
                {"op": "remove_edge", "edge_id": "VDE-cancel"},
                {"op": "remove_node", "node_id": "VDN-rule"},
            ],
        )
        arguments = {"delta": repair_task["delta_scaffold"]}
        self.assertTrue(
            _is_exact_deterministic_repair_delta(
                arguments=arguments,
                repair_task=repair_task,
            )
        )
        changed = json.loads(json.dumps(arguments))
        changed["delta"]["operations"] = changed["delta"]["operations"][:-1]
        self.assertFalse(
            _is_exact_deterministic_repair_delta(
                arguments=changed,
                repair_task=repair_task,
            )
        )
        repaired_graph = json.loads(json.dumps(graph))
        repaired_graph["nodes"] = [item for item in repaired_graph["nodes"] if item["id"] != "VDN-rule"]
        repaired_graph["edges"] = []
        self.assertIsNone(
            _active_repair_task(
                repair_feedback=[finding],
                graph=repaired_graph,
                completed_targets=["SC-2@api"],
                landscape=landscape,
            )
        )
        self.assertFalse(
            _repair_task_has_mutation_path(
                {
                    "write_scope": {
                        "allow_add_node": False,
                        "writable_node_ids": [],
                        "removable_edge_ids": [],
                    },
                    "delta_scaffold": {
                        "operations": [
                            {"op": "set_partition_coverage", "coverage": {"business_rule": "missing"}}
                        ]
                    },
                }
            )
        )
        self.assertTrue(
            _repair_task_has_mutation_path(
                {
                    "write_scope": {
                        "allow_add_node": True,
                        "writable_node_ids": [],
                        "removable_edge_ids": [],
                    },
                    "delta_scaffold": {"operations": []},
                }
            )
        )

    def test_active_partition_seeds_v2_branch_parent_edge(self) -> None:
        requirement = {
            "use_case_id": "UC1",
            "scenario_contract": {
                "scenarios": [
                    {"id": "SC-1", "kind": "main", "surfaces": {}},
                    {
                        "id": "SC-2",
                        "kind": "alternative",
                        "surfaces": {"ui": {"status": "required", "requirement_refs": ["ALT-1"]}},
                    },
                ]
            },
        }
        landscape = {
            "components": [{"component_id": "web", "roots": ["apps/web"]}],
            "anchors": [],
            "scenario_matches": [],
        }
        graph = new_vertical_design_graph(
            run_id="run-branch-parent",
            snapshot_binding={
                "requirement_digest": "req",
                "repo_landscape_digest": "repo",
                "workspace_ref": "workspace",
                "base_sha": "abc",
            },
        )
        graph["nodes"] = [
            {
                "id": "VDN-main-ui",
                "scenario_id": "SC-1",
                "component_id": "web",
                "surface": "ui",
                "name": "Main form",
                "disposition": "add",
                "contract": "Render the main form and its branch outcomes.",
                "surface_contract": {"surface": "ui"},
                "runtime_binding": {
                    "runtime_kind": "ui_component",
                    "target": {"path": "apps/web/src/App.tsx", "symbol": "App"},
                },
            }
        ]

        active = _active_partition(requirement_model=requirement, landscape=landscape, graph=graph)

        parent = active["branch_parent_requirement"]
        self.assertEqual(parent["parent_scenario_id"], "SC-1")
        self.assertIn("depends_on is structural", parent["instruction"])
        self.assertEqual(
            active["surface_work"][0]["shared_target_candidates"],
            [
                {
                    "node_id": "VDN-main-ui",
                    "scenario_id": "SC-1",
                    "name": "Main form",
                    "candidate_disposition": "add",
                    "target_origin": "planned",
                    "contract": "Render the main form and its branch outcomes.",
                    "surface_contract": {"surface": "ui"},
                    "runtime_binding": {
                        "runtime_kind": "ui_component",
                        "target": {"path": "apps/web/src/App.tsx", "symbol": "App"},
                    },
                }
            ],
        )
        self.assertEqual(
            active["delta_scaffold"]["operations"][-1],
            {
                "op": "add_edge",
                "edge": {
                    "from": "tmp:SC-2:ui",
                    "to": "VDN-main-ui",
                    "kind": "depends_on",
                    "label": "SC-2 depends on SC-1",
                    "scenario_id": "SC-2",
                    "branch_group": "",
                    "guard": "",
                    "terminal": False,
                },
            },
        )

    def test_active_partition_points_at_other_branch_targets_on_the_same_surface(self) -> None:
        requirement = {
            "use_case_id": "UC1",
            "scenario_contract": {
                "scenarios": [
                    {"id": "SC-1", "kind": "main", "surfaces": {}},
                    {"id": "SC-2", "kind": "exception", "surfaces": {}},
                    {
                        "id": "SC-3",
                        "kind": "exception",
                        "surfaces": {"business_rule": {"status": "required", "requirement_refs": ["EF-3"]}},
                    },
                ]
            },
        }
        landscape = {
            "components": [{"component_id": "api", "roots": ["apps/api"]}],
            "anchors": [],
            "scenario_matches": [],
        }
        graph = new_vertical_design_graph(
            run_id="run-other-targets",
            snapshot_binding={
                "requirement_digest": "req",
                "repo_landscape_digest": "repo",
                "workspace_ref": "workspace",
                "base_sha": "abc",
            },
        )

        def node(node_id: str, scenario_id: str, surface: str, component_id: str = "api") -> dict[str, object]:
            return {
                "id": node_id,
                "scenario_id": scenario_id,
                "component_id": component_id,
                "surface": surface,
                "name": f"{node_id} name",
                "disposition": "add",
                "contract": "secret contract",
                "runtime_binding": {
                    "runtime_kind": "service_symbol",
                    "target": {"path": f"apps/api/src/{node_id}.ts", "symbol": node_id},
                },
            }

        graph["nodes"] = [
            node("VDN-main-rule", "SC-1", "business_rule"),
            node("VDN-sibling-rule", "SC-2", "business_rule"),
            node("VDN-sibling-api", "SC-2", "api"),
            node("VDN-sibling-web", "SC-2", "business_rule", component_id="web"),
            {**node("VDN-unbound", "SC-2", "business_rule"), "runtime_binding": {}},
        ]

        active = _active_partition(requirement_model=requirement, landscape=landscape, graph=graph)

        work = active["surface_work"][0]
        self.assertEqual(work["surface"], "business_rule")
        self.assertEqual(
            work["other_scenario_targets"],
            [
                {
                    "node_id": "VDN-sibling-rule",
                    "scenario_id": "SC-2",
                    "name": "VDN-sibling-rule name",
                    "target": "apps/api/src/VDN-sibling-rule.ts#VDN-sibling-rule",
                }
            ],
        )
        self.assertEqual([item["node_id"] for item in work["shared_target_candidates"]], ["VDN-main-rule"])

    def test_scenario_wide_repair_preserves_only_parent_edge_and_uses_one_write_partition(self) -> None:
        graph = {
            "nodes": [
                {"id": "VDN-web", "scenario_id": "SC-2", "component_id": "web"},
                {"id": "VDN-api", "scenario_id": "SC-2", "component_id": "api"},
                {"id": "VDN-main", "scenario_id": "SC-1", "component_id": "web"},
            ],
            "edges": [
                {
                    "id": "VDE-parent",
                    "scenario_id": "SC-2",
                    "from": "VDN-web",
                    "to": "VDN-main",
                    "kind": "depends_on",
                    "label": "SC-2 depends on SC-1",
                },
                {
                    "id": "VDE-internal",
                    "scenario_id": "SC-2",
                    "from": "VDN-web",
                    "to": "VDN-api",
                    "kind": "calls",
                    "label": "submit",
                },
                {
                    "id": "VDE-cross-call",
                    "scenario_id": "SC-2",
                    "from": "VDN-web",
                    "to": "VDN-main",
                    "kind": "calls",
                    "label": "obsolete cross-scenario behavior",
                },
            ],
            "partitions": [
                {"use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "api"},
                {"use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "web"},
            ],
        }
        task = _active_repair_task(
            repair_feedback=[
                {
                    "category": "branch_parent_missing",
                    "subject_ref": "SC-2",
                    "requirement_ids": ["SC-2"],
                }
            ],
            graph=graph,
            completed_targets=[],
        )

        self.assertEqual(task["target_id"], "SC-2")
        self.assertEqual(
            task["partition"],
            {"use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "api"},
        )
        self.assertEqual(task["write_scope"]["component_id"], "api")
        self.assertEqual(task["write_scope"]["writable_node_ids"], ["VDN-api"])
        self.assertEqual([item["id"] for item in task["graph_context"]["read_only_nodes"]], ["VDN-web"])
        self.assertEqual(
            [item["id"] for item in task["edges_in_current_order"]],
            ["VDE-internal", "VDE-cross-call"],
        )
        self.assertEqual([item["id"] for item in task["graph_context"]["preserved_edges"]], ["VDE-parent"])
        self.assertNotIn("VDE-parent", task["write_scope"]["removable_edge_ids"])
        self.assertIn("VDE-cross-call", task["write_scope"]["removable_edge_ids"])

        _validate_repair_delta_scope(
            arguments={
                "delta": {
                    "partition": task["partition"],
                    "operations": [{"op": "remove_edge", "edge_id": "VDE-cross-call"}],
                }
            },
            repair_task=task,
            graph=graph,
            run_id="run-scenario-repair",
        )

    def test_branch_parent_is_the_main_flow_entry_not_composition_wiring(self) -> None:
        # run_20261102_061023 designer-0012: the hash-ordered pick landed on the SC-1 Root wiring node.
        from sdlc_harness.agents.designer.graph import GRAPH_VERSION
        from sdlc_harness.agents.designer.execution import _branch_parent_scaffold

        requirement = {
            "use_case_id": "UC1",
            "scenario_contract": {
                "scenarios": [{"id": "SC-1", "kind": "main", "surfaces": {}}, {"id": "SC-2", "kind": "alternative", "surfaces": {}}]
            },
        }
        wiring = {
            "id": "VDN-0-wire",
            "scenario_id": "SC-1",
            "surface": "ui",
            "surface_contract": {"surface": "ui", "runtime_surface": {"role": "composition_wiring"}},
        }
        api = {"id": "VDN-1-api", "scenario_id": "SC-1", "surface": "api", "surface_contract": {"surface": "api"}}
        screen = {"id": "VDN-9-screen", "scenario_id": "SC-1", "surface": "ui", "surface_contract": {"surface": "ui"}}
        graph = {"schema_version": GRAPH_VERSION, "nodes": [wiring, api, screen], "edges": []}
        scenario = requirement["scenario_contract"]["scenarios"][1]

        def parent() -> str:
            result = _branch_parent_scaffold(scenario=scenario, requirement_model=requirement, graph=graph, branch_entry_ref="tmp:SC-2:ui")
            assert result is not None
            return str(result["edge"]["to"])

        self.assertEqual(parent(), "VDN-9-screen")  # wiring excluded even with the smallest id
        graph["edges"] = [
            {"id": "VDE-c", "kind": "contains", "from": "VDN-0-wire", "to": "VDN-1-api", "scenario_id": "SC-1", "order": 0},
            {"id": "VDE-1", "kind": "calls", "from": "VDN-1-api", "to": "VDN-9-screen", "scenario_id": "SC-1", "order": 2},
            {"id": "VDE-2", "kind": "calls", "from": "VDN-9-screen", "to": "VDN-1-api", "scenario_id": "SC-1", "order": 1},
        ]
        self.assertEqual(parent(), "VDN-9-screen")  # source of the first ordered behavior edge
        graph["edges"][2]["order"] = 3
        self.assertEqual(parent(), "VDN-1-api")

    def test_branch_parent_is_materialized_and_repair_can_target_only_main_entry(self) -> None:
        requirement = {
            "use_case_id": "UC-general",
            "scenario_contract": {
                "scenarios": [
                    {"id": "SC-1", "kind": "main", "surfaces": {}},
                    {
                        "id": "SC-2",
                        "kind": "exception",
                        "surfaces": {"ui": {"status": "required", "requirement_refs": ["REQ-branch"]}},
                    },
                ]
            },
        }
        graph = {
            "schema_version": GRAPH_VERSION,
            "nodes": [
                {
                    "id": "VDN-wire",
                    "scenario_id": "SC-1",
                    "surface": "ui",
                    "surface_contract": {"runtime_surface": {"role": "composition_wiring"}},
                },
                {"id": "VDN-later", "scenario_id": "SC-1", "surface": "api"},
                {"id": "VDN-entry", "scenario_id": "SC-1", "surface": "ui"},
            ],
            "edges": [
                {
                    "id": "VDE-main",
                    "kind": "calls",
                    "from": "VDN-entry",
                    "to": "VDN-later",
                    "scenario_id": "SC-1",
                    "order": 1,
                }
            ],
            "partitions": [],
        }
        landscape = {
            "components": [{"component_id": "web", "roots": ["apps/web"]}],
            "anchors": [],
            "scenario_matches": [],
        }
        active = _active_partition(requirement_model=requirement, landscape=landscape, graph=graph)
        assert active is not None
        arguments = {
            "delta": {
                "operations": [
                    {
                        "op": "add_node",
                        "node": {"temp_ref": "tmp:SC-2:ui", "surface": "ui"},
                    }
                ]
            }
        }

        materialized = _materialize_branch_parent(
            arguments=arguments,
            active_partition=active,
            requirement_model=requirement,
            graph=graph,
        )

        self.assertEqual(len(arguments["delta"]["operations"]), 1)
        self.assertEqual(
            materialized["delta"]["operations"][-1],
            {"op": "add_edge", "edge": active["branch_parent_requirement"]["edge"]},
        )
        graph["nodes"].append(
            {"id": "VDN-branch", "scenario_id": "SC-2", "component_id": "web", "surface": "ui"}
        )
        graph["partitions"] = [
            {"use_case_id": "UC-general", "scenario_id": "SC-2", "component_id": "web"}
        ]
        task = _active_repair_task(
            repair_feedback=[{"category": "branch_parent_missing", "subject_ref": "SC-2"}],
            graph=graph,
            completed_targets=[],
            requirement_model=requirement,
        )
        assert task is not None
        self.assertEqual(
            task["write_scope"]["allowed_edge_endpoint_ids"],
            ["VDN-branch", "VDN-entry"],
        )

    def test_ambiguous_branch_parent_repair_preserves_first_and_removes_only_excess(self) -> None:
        graph = {
            "schema_version": GRAPH_VERSION,
            "artifact_digest": "sha256:graph",
            "nodes": [
                {"id": "VDN-main", "scenario_id": "SC-1", "component_id": "web"},
                {"id": "VDN-branch-ui", "scenario_id": "SC-2", "component_id": "web"},
                {"id": "VDN-branch-api", "scenario_id": "SC-2", "component_id": "api"},
            ],
            "edges": [
                {
                    "id": "VDE-canonical",
                    "scenario_id": "SC-2",
                    "from": "VDN-branch-ui",
                    "to": "VDN-main",
                    "kind": "depends_on",
                    "label": "SC-2 depends on SC-1",
                },
                {
                    "id": "VDE-excess",
                    "scenario_id": "SC-2",
                    "from": "VDN-branch-api",
                    "to": "VDN-main",
                    "kind": "depends_on",
                    "label": "SC-2 depends on SC-1",
                },
                {
                    "id": "VDE-internal",
                    "scenario_id": "SC-2",
                    "from": "VDN-branch-ui",
                    "to": "VDN-branch-api",
                    "kind": "calls",
                    "label": "submit",
                },
            ],
            "partitions": [
                {"use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "api", "coverage": {"api": "covered"}},
                {"use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "web", "coverage": {"ui": "covered"}},
            ],
        }
        task = _active_repair_task(
            repair_feedback=[
                {
                    "category": "branch_parent_ambiguous",
                    "subject_ref": "SC-2",
                    "diagram_ids": ["VDE-canonical", "VDE-excess"],
                }
            ],
            graph=graph,
            completed_targets=[],
        )

        self.assertEqual([item["id"] for item in task["graph_context"]["preserved_edges"]], ["VDE-canonical"])
        self.assertEqual(task["write_scope"]["removable_edge_ids"], ["VDE-excess"])
        self.assertEqual(
            task["delta_scaffold"]["operations"],
            [
                {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                {"op": "remove_edge", "edge_id": "VDE-excess"},
            ],
        )

    def test_validator_repair_cannot_defer_or_complete_a_blocking_unresolved_item(self) -> None:
        repair_task = {
            "target_id": "SC-2",
            "partition": {"scenario_id": "SC-2", "component_id": "api"},
            "write_scope": {
                "scenario_id": "SC-2",
                "component_id": "api",
                "writable_node_ids": [],
                "removable_edge_ids": [],
                "allowed_edge_endpoint_ids": [],
                "restricted_edge_pairs": [],
                "allow_add_node": False,
            },
        }
        arguments = {
            "delta": {
                "partition": {"scenario_id": "SC-2", "component_id": "api"},
                "operations": [{"op": "set_partition_coverage", "coverage": {"api": "covered"}}],
                "unresolved_items": [{"id": "BLOCK-1", "description": "Parent edge cannot be removed."}],
            }
        }

        with self.assertRaises(HarnessError) as caught:
            _validate_repair_delta_scope(
                arguments=arguments,
                repair_task=repair_task,
                graph={"nodes": []},
                run_id="run-blocking-unresolved",
            )
        self.assertEqual(caught.exception.error_code, "designer_delta_invalid")

        session = {"repair_targets_completed": []}
        _mark_repair_targets_completed(session=session, arguments=arguments, repair_task=repair_task)
        self.assertEqual(session["repair_targets_completed"], [])

    def test_semantic_node_finding_repairs_existing_component_without_adding_node(self) -> None:
        graph = {
            "nodes": [
                {"id": "VDN-cancel", "scenario_id": "SC-2", "component_id": "web"},
                {"id": "VDN-main", "scenario_id": "SC-1", "component_id": "web"},
            ],
            "edges": [
                {
                    "id": "VDE-parent",
                    "scenario_id": "SC-2",
                    "from": "VDN-cancel",
                    "to": "VDN-main",
                    "kind": "depends_on",
                    "label": "SC-2 depends on SC-1",
                }
            ],
            "partitions": [
                {"use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "web", "coverage": {"ui": "covered"}}
            ],
        }

        task = _active_repair_task(
            repair_feedback=[
                {
                    "category": "terminal_state",
                    "subject_ref": "sequence_sc_2:participant:VDN-cancel",
                    "diagram_ids": ["sequence_sc_2"],
                }
            ],
            graph=graph,
            completed_targets=[],
        )

        self.assertEqual(task["target_id"], "SC-2@web")
        self.assertEqual(task["partition"], {"use_case_id": "UC1", "scenario_id": "SC-2", "component_id": "web"})
        self.assertEqual(task["write_scope"]["writable_node_ids"], ["VDN-cancel"])
        self.assertFalse(task["write_scope"]["allow_add_node"])
        self.assertEqual([item["id"] for item in task["graph_context"]["preserved_edges"]], ["VDE-parent"])

        rebuild_task = _active_repair_task(
            repair_feedback=[
                {
                    "category": "decision_input_sufficiency",
                    "origin": "semantic",
                    "remediation_mode": "partition_rebuild",
                    "subject_ref": "VDN-cancel",
                    "diagram_ids": ["VDN-cancel"],
                }
            ],
            graph=graph,
            completed_targets=[],
        )
        self.assertEqual(rebuild_task["remediation_mode"], "partition_rebuild")
        self.assertTrue(rebuild_task["write_scope"]["allow_add_node"])
        self.assertIn("Rebuild this exact scenario/component partition", rebuild_task["instruction"])

    def test_composition_partition_uses_finding_owner_and_one_finding(self) -> None:
        requirement = {
            "use_case_id": "UC1",
            "scenario_contract": {"scenarios": [{"id": "SC-1", "surfaces": {}}]},
        }
        landscape = {
            "components": [{"component_id": "contracts"}, {"component_id": "web"}],
            "anchors": [],
            "scenario_matches": [],
        }
        graph = new_vertical_design_graph(
            run_id="run-composition",
            snapshot_binding={
                "requirement_digest": "sha256:req",
                "repo_landscape_digest": "sha256:repo",
                "workspace_ref": "run_workspace_v1",
                "base_sha": "abc123",
            },
        )
        graph["nodes"] = [
            {"id": "VDN-contracts", "scenario_id": "SC-1", "component_id": "contracts"},
            {"id": "VDN-web", "scenario_id": "SC-1", "component_id": "web"},
        ]
        graph["partitions"] = [
            {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "web", "coverage": {}}
        ]
        findings = [
            {
                "code": "boundary_contract_mismatch",
                "subject_ref": "VDE-edge",
                "diagram_ids": ["SC-1"],
                "partition": {"scenario_id": "SC-1", "component_id": "web"},
            },
            {
                "code": "runtime_path_disconnected",
                "subject_ref": "SC-2",
                "diagram_ids": ["SC-2"],
                "partition": {"scenario_id": "SC-2", "component_id": "contracts"},
            },
        ]

        with patch("sdlc_harness.agents.designer.execution.completion_findings", return_value=findings):
            repair_findings = _composition_repair_findings(
                graph,
                requirement_model=requirement,
                landscape=landscape,
            )
        active = _active_repair_task(
            repair_feedback=repair_findings,
            graph=graph,
            completed_targets=[],
            landscape=landscape,
            source="inline_composition",
        )

        self.assertEqual(active["partition"]["component_id"], "web")
        self.assertEqual(active["findings"], [findings[0]])

    def test_invalid_graph_delta_is_rejected_and_retried_in_same_session(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target"
            target.mkdir()
            (target / "route.ts").write_text("export const route = '/items';\n", encoding="utf-8")
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            settings = SimpleNamespace(
                llm_mode="deepseek",
                design_llm_call_budget=4,
                llm_structured_max_tokens=1000,
            )
            run_id = "run-invalid-delta-retry"
            requirement = {
                "use_case_id": "UC1",
                "scenario_contract": {
                    "scenarios": [{"id": "SC-1", "surfaces": {"api": {"status": "required"}}}]
                },
            }
            landscape = {
                "artifact_digest": "sha256:repo",
                "components": [{"component_id": "api", "roots": ["."], "file_refs": ["route.ts"]}],
                "anchors": [
                    {
                        "anchor_id": "RLA-route",
                        "kind": "api_route",
                        "component_id": "api",
                        "path": "route.ts",
                        "symbol": "route",
                        "evidence_source": "test",
                    }
                ],
                "scenario_matches": [
                    {"scenario_id": "SC-1", "surface": "api", "candidate_anchor_refs": ["RLA-route"]}
                ],
                "snapshot": {},
            }
            binding = {
                "requirement_digest": "sha256:req",
                "repo_landscape_digest": "sha256:repo",
                "workspace_ref": "run_workspace_v1",
                "base_sha": "abc123",
            }
            initial = new_vertical_design_graph(run_id=run_id, snapshot_binding=binding)

            def delta(request_fields: list[object]) -> dict[str, object]:
                return {
                    "schema_version": DELTA_VERSION,
                    "base_graph_digest": initial["artifact_digest"],
                    "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                    "operations": [
                        {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                        {
                            "op": "add_node",
                            "node": {
                                "temp_ref": "tmp:api",
                                "semantic_key": "SC-1:api",
                                "name": "Items route",
                                "kind": "api_contract",
                                "surface": "api",
                                "disposition": "reuse",
                                "requirement_refs": ["REQ-1"],
                                "evidence_refs": ["RLA-route"],
                                "evidence_reason": "",
                                "contract": "Handle the items request.",
                                "surface_contract": {
                                    **VerticalDesignGraphTest._api_contract(),
                                    "request_fields": request_fields,
                                },
                                "runtime_binding": {
                                    "schema_version": RUNTIME_BINDING_VERSION,
                                    "runtime_kind": "api_route",
                                    "target": {"component_id": "api", "path": "route.ts", "symbol": "route"},
                                    "attachment": {
                                        "relation": "registered_by",
                                        "owner_ref": "RLA-route",
                                        "owner_path": "route.ts",
                                        "owner_symbol": "route",
                                    },
                                    "evidence_refs": ["RLA-route"],
                                },
                            },
                        },
                    ],
                    "completion_claims": [{"scenario_id": "SC-1", "surfaces": ["api"]}],
                    "unresolved_items": [],
                }

            result = DesignerToolLoopExecutor(
                uiux_provider=_FAKE_UIUX,
                settings=settings,
                store=store,
                llm_client=_ScriptedDesignerClient(
                    [
                        {"action": "repo.read", "arguments": {"path": "route.ts", "start_line": 1}},
                        # A request field must be an object; the Harness rejects it and the Designer retries.
                        {"action": "design.propose_delta", "arguments": {"delta": delta(["id"])}},
                        {
                            "action": "design.propose_delta",
                            "arguments": {"delta": delta([{"name": "id", "type": "string", "location": "path"}])},
                        },
                    ]
                ),
            ).execute(
                run_id=run_id,
                requirement_model=requirement,
                landscape=landscape,
                target_path=target,
                snapshot_binding=binding,
            )

            self.assertEqual(result.graph["revision"], 1)
            self.assertEqual(result.progress["invalid_action_budget"]["used"], 1)
            self.assertEqual(len(result.delta_paths), 1)
            session = json.loads((root / result.session_path).read_text(encoding="utf-8"))
            self.assertIsNone(session["cursor"]["pending_call"])
            errors = [item["error"]["error_code"] for item in session["observations"] if item.get("error")]
            self.assertEqual(errors, ["vertical_design_graph_invalid"])

    def test_v2_requires_source_read_before_first_component_delta(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target"
            target.mkdir()
            (target / "route.ts").write_text("export const route = '/items';\n", encoding="utf-8")
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            settings = SimpleNamespace(
                llm_mode="deepseek",
                design_llm_call_budget=4,
                llm_structured_max_tokens=1000,
            )
            run_id = "run-v2-source-gate"
            requirement = {
                "use_case_id": "UC1",
                "scenario_contract": {
                    "scenarios": [{"id": "SC-1", "surfaces": {"api": {"status": "required"}}}]
                },
            }
            landscape = {
                "artifact_digest": "sha256:repo",
                "components": [{"component_id": "api", "roots": ["."], "file_refs": ["route.ts"]}],
                "anchors": [
                    {
                        "anchor_id": "RLA-route",
                        "kind": "api_route",
                        "component_id": "api",
                        "path": "route.ts",
                        "symbol": "route",
                        "evidence_source": "test",
                    }
                ],
                "scenario_matches": [
                    {"scenario_id": "SC-1", "surface": "api", "candidate_anchor_refs": ["RLA-route"]}
                ],
                "snapshot": {},
            }
            binding = {
                "requirement_digest": "sha256:req",
                "repo_landscape_digest": "sha256:repo",
                "workspace_ref": "run_workspace_v1",
                "base_sha": "abc123",
            }
            initial = new_vertical_design_graph(run_id=run_id, snapshot_binding=binding)
            delta = {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": initial["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": "tmp:api",
                            "semantic_key": "SC-1:api",
                            "name": "Items route",
                            "kind": "api_contract",
                            "surface": "api",
                            "disposition": "reuse",
                            "requirement_refs": ["REQ-1"],
                            "evidence_refs": ["RLA-route"],
                            "evidence_reason": "",
                            "contract": "Handle the items request.",
                            "surface_contract": VerticalDesignGraphTest._api_contract(),
                            "runtime_binding": {
                                "schema_version": RUNTIME_BINDING_VERSION,
                                "runtime_kind": "api_route",
                                "target": {"component_id": "api", "path": "route.ts", "symbol": "route"},
                                "attachment": {
                                    "relation": "registered_by",
                                    "owner_ref": "RLA-route",
                                    "owner_path": "route.ts",
                                    "owner_symbol": "route",
                                },
                                "evidence_refs": ["RLA-route"],
                            },
                        },
                    },
                ],
                "completion_claims": [{"scenario_id": "SC-1", "surfaces": ["api"]}],
                "unresolved_items": [],
            }
            preview_delta = json.loads(json.dumps(delta))
            preview_delta["partition"]["source_observation_refs"] = ["repo:route.ts#L1@sha256:preview"]
            preview, _ = apply_designer_delta(
                initial,
                preview_delta,
                valid_evidence_refs={"RLA-route", "repo:route.ts#L1@sha256:preview"},
            )
            self.assertEqual(
                completion_findings(preview, required_surfaces={"SC-1": {"api"}}, landscape=landscape),
                [],
            )
            result = DesignerToolLoopExecutor(
                uiux_provider=_FAKE_UIUX,
                settings=settings,
                store=store,
                llm_client=_ScriptedDesignerClient(
                    [
                        {"action": "design.propose_delta", "arguments": {"delta": delta}},
                        {"action": "repo.read", "arguments": {"path": "planned-route.ts", "start_line": 1}},
                        {"action": "repo.read", "arguments": {"path": "route.ts", "start_line": 1}},
                        {"action": "design.propose_delta", "arguments": {"delta": delta}},
                    ]
                ),
            ).execute(
                run_id=run_id,
                requirement_model=requirement,
                landscape=landscape,
                target_path=target,
                snapshot_binding=binding,
            )

            self.assertEqual(result.graph["revision"], 1)
            self.assertEqual(result.progress["invalid_action_budget"]["used"], 2)
            partition = result.graph["partitions"][0]
            self.assertTrue(str(partition["source_observation_refs"][0]).startswith("repo:route.ts#L1@sha256:"))

    def test_transport_pause_resumes_same_session_without_repeating_delta(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target"
            target.mkdir()
            (target / "route.ts").write_text("export const route = '/items';\n", encoding="utf-8")
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            settings = SimpleNamespace(
                llm_mode="deepseek",
                design_llm_call_budget=5,
                llm_structured_max_tokens=1000,
            )
            run_id = "run-resume"
            requirement = {
                "use_case_id": "UC1",
                "scenario_contract": {
                    "scenarios": [{"id": "SC-1", "surfaces": {"api": {"status": "required"}}}]
                },
            }
            landscape = {
                "artifact_digest": "sha256:repo",
                "components": [{"component_id": "api", "roots": ["."], "file_refs": ["route.ts"]}],
                "anchors": [
                    {
                        "anchor_id": "RLA-0000000000000001",
                        "kind": "api_route",
                        "component_id": "api",
                        "path": "route.ts",
                        "symbol": "route",
                        "evidence_source": "test",
                    }
                ],
                "scenario_matches": [
                    {
                        "scenario_id": "SC-1",
                        "surface": "api",
                        "candidate_anchor_refs": ["RLA-0000000000000001"],
                    }
                ],
                "snapshot": {},
            }
            binding = {
                "requirement_digest": "sha256:req",
                "repo_landscape_digest": "sha256:repo",
                "workspace_ref": "run_workspace_v1",
                "base_sha": "abc123",
            }
            initial = new_vertical_design_graph(
                run_id=run_id,
                snapshot_binding=binding,
            )
            delta = {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": initial["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                    {
                        "op": "add_node",
                        "node": {
                            "temp_ref": "tmp:api",
                            "semantic_key": "SC-1:api",
                            "name": "Items route",
                            "kind": "api_contract",
                            "surface": "api",
                            "disposition": "reuse",
                            "requirement_refs": ["REQ-1"],
                            "evidence_refs": ["RLA-0000000000000001"],
                            "evidence_reason": "",
                            "contract": "Handle the items request.",
                            "surface_contract": VerticalDesignGraphTest._api_contract(),
                            "runtime_binding": {
                                "schema_version": RUNTIME_BINDING_VERSION,
                                "runtime_kind": "api_route",
                                "target": {"component_id": "api", "path": "route.ts", "symbol": "route"},
                                "attachment": {
                                    "relation": "registered_by",
                                    "owner_ref": "RLA-0000000000000001",
                                    "owner_path": "route.ts",
                                    "owner_symbol": "route",
                                },
                                "evidence_refs": ["RLA-0000000000000001"],
                            },
                        },
                    },
                ],
                "completion_claims": [],
                "unresolved_items": [],
            }

            with self.assertRaises(DesignerExecutionError) as paused:
                DesignerToolLoopExecutor(uiux_provider=_FAKE_UIUX, settings=settings, store=store, llm_client=_FailingDesignerClient()).execute(
                    run_id=run_id,
                    requirement_model=requirement,
                    landscape=landscape,
                    target_path=target,
                    snapshot_binding=binding,
                )
            self.assertTrue(paused.exception.retriable)

            result = DesignerToolLoopExecutor(
                uiux_provider=_FAKE_UIUX,
                settings=settings,
                store=store,
                llm_client=_ScriptedDesignerClient(
                    [
                        {"action": "repo.read", "arguments": {"path": "route.ts", "start_line": 1}},
                        {"action": "design.inspect_partition", "arguments": {"scenario_id": "SC-1"}},
                        {"action": "landscape.search", "arguments": {"scenario_id": "SC-1", "surface": "api"}},
                        {"action": "design.propose_delta", "arguments": {"delta": delta}},
                        {"action": "complete", "arguments": {}},
                    ]
                ),
            ).execute(
                run_id=run_id,
                requirement_model=requirement,
                landscape=landscape,
                target_path=target,
                snapshot_binding=binding,
            )

            self.assertEqual(result.graph["revision"], 1)
            self.assertEqual(len(result.delta_paths), 1)
            self.assertEqual(result.session_path, paused.exception.session_path)
            self.assertEqual(result.progress["status"], "completed")
            self.assertEqual(result.progress["invalid_action_budget"]["used"], 0)

            node_id = str(result.graph["nodes"][0]["id"])
            repair_delta = {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": result.graph["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                    {"op": "add_edge", "edge": {"from": node_id, "to": node_id, "kind": "depends_on", "label": "retain validated route contract", "scenario_id": "SC-1"}},
                ],
                "completion_claims": [],
                "unresolved_items": [],
            }
            repaired = DesignerToolLoopExecutor(
                uiux_provider=_FAKE_UIUX,
                settings=settings,
                store=store,
                llm_client=_ScriptedDesignerClient(
                    [
                        {"action": "repo.read", "arguments": {"path": "route.ts", "start_line": 1}},
                        {"action": "design.propose_delta", "arguments": {"delta": repair_delta}},
                    ]
                ),
            ).execute(
                run_id=run_id,
                requirement_model=requirement,
                landscape=landscape,
                target_path=target,
                snapshot_binding=binding,
                existing_graph=result.graph,
                repair_feedback=[{"id": "SEM-1", "message": "Add the missing interaction."}],
                session_ordinal=2,
            )
            self.assertEqual(repaired.graph["revision"], 2)
            self.assertEqual(len(repaired.graph["edges"]), 1)

            # Recreate the narrow crash window where the delta artifact reached
            # disk but the session cursor/graph update did not. Resume must
            # reconcile that result instead of issuing the mutation again.
            session_file = root / result.session_path
            persisted = json.loads(session_file.read_text(encoding="utf-8"))
            persisted["status"] = "paused"
            persisted["graph"] = initial
            persisted["delta_paths"] = []
            persisted["budgets"]["action"]["used"] = 0
            persisted["cursor"] = {
                "next_action_index": 4,
                "pending_call": {
                    "call_id": "designer-0004",
                    "stage": "tool",
                    "tool_id": "design.propose_delta",
                    "arguments": {"delta": delta},
                },
            }
            session_file.write_text(json.dumps(persisted), encoding="utf-8")

            reconciled = DesignerToolLoopExecutor(
                uiux_provider=_FAKE_UIUX,
                settings=settings,
                store=store,
                llm_client=_ScriptedDesignerClient([{"action": "complete", "arguments": {}}]),
            ).execute(
                run_id=run_id,
                requirement_model=requirement,
                landscape=landscape,
                target_path=target,
                snapshot_binding=binding,
            )
            self.assertEqual(reconciled.graph["revision"], 1)
            self.assertEqual(reconciled.delta_paths, result.delta_paths)

    def test_inspect_partition_stays_allowed_after_the_observation_quota(self) -> None:
        # r7 designer-0024: the quota was spent on source reads, so the Designer could not inspect the SC-1 rule it
        # wanted to reuse and shared its runtime target blind (S5-B).
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target"
            target.mkdir()
            (target / "route.ts").write_text("export const route = '/items';\n", encoding="utf-8")
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            settings = SimpleNamespace(llm_mode="deepseek", design_llm_call_budget=8, llm_structured_max_tokens=1000)
            requirement = {
                "use_case_id": "UC1",
                "scenario_contract": {"scenarios": [{"id": "SC-1", "surfaces": {"api": {"status": "required"}}}]},
            }
            anchor = {
                "anchor_id": "RLA-0000000000000001",
                "kind": "api_route",
                "component_id": "api",
                "path": "route.ts",
                "symbol": "route",
                "evidence_source": "test",
            }
            landscape = {
                "artifact_digest": "sha256:repo",
                "components": [{"component_id": "api", "roots": ["."], "file_refs": ["route.ts"]}],
                "anchors": [anchor],
                "scenario_matches": [
                    {"scenario_id": "SC-1", "surface": "api", "candidate_anchor_refs": ["RLA-0000000000000001"]}
                ],
                "snapshot": {},
            }
            binding = {
                "requirement_digest": "sha256:req",
                "repo_landscape_digest": "sha256:repo",
                "workspace_ref": "run_workspace_v1",
                "base_sha": "abc123",
            }
            initial = new_vertical_design_graph(run_id="run-inspect", snapshot_binding=binding)
            node = {
                "temp_ref": "tmp:api",
                "semantic_key": "SC-1:api",
                "name": "Items route",
                "kind": "api_contract",
                "surface": "api",
                "disposition": "reuse",
                "requirement_refs": ["REQ-1"],
                "evidence_refs": ["RLA-0000000000000001"],
                "evidence_reason": "",
                "contract": "Handle the items request.",
                "surface_contract": VerticalDesignGraphTest._api_contract(),
                "runtime_binding": {
                    "schema_version": RUNTIME_BINDING_VERSION,
                    "runtime_kind": "api_route",
                    "target": {"component_id": "api", "path": "route.ts", "symbol": "route"},
                    "attachment": {
                        "relation": "registered_by",
                        "owner_ref": "RLA-0000000000000001",
                        "owner_path": "route.ts",
                        "owner_symbol": "route",
                    },
                    "evidence_refs": ["RLA-0000000000000001"],
                },
            }
            delta = {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": initial["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                    {"op": "add_node", "node": node},
                ],
                "completion_claims": [],
                "unresolved_items": [],
            }
            class _RecordingClient(_ScriptedDesignerClient):
                def complete_messages(self, **kwargs: object) -> LlmCompletion:
                    self.prompts.append(str(kwargs["messages"][-1]["content"]))
                    return super().complete_messages()

            client = _RecordingClient(
                [
                    {"action": "repo.read", "arguments": {"path": "route.ts", "start_line": 1}},
                    {"action": "landscape.search", "arguments": {"scenario_id": "SC-1", "surface": "api"}},
                    {"action": "landscape.get_anchor", "arguments": {"anchor_id": "RLA-0000000000000001"}},
                    {"action": "design.inspect_partition", "arguments": {"scenario_id": "SC-1"}},
                    {"action": "design.propose_delta", "arguments": {"delta": delta}},
                    {"action": "complete", "arguments": {}},
                ]
            )
            # The scenario reaches the quota with three observations; the backend limit itself is now six.
            with patch("sdlc_harness.agents.designer.execution.OBSERVATION_ACTION_LIMIT", 3):
                result = DesignerToolLoopExecutor(
                    uiux_provider=_FAKE_UIUX, settings=settings, store=store, llm_client=client
                ).execute(
                    run_id="run-inspect",
                    requirement_model=requirement,
                    landscape=landscape,
                    target_path=target,
                    snapshot_binding=binding,
                )

            self.assertEqual(result.progress["status"], "completed")
            self.assertEqual(result.progress["invalid_action_budget"]["used"], 0)
            journal = root / str(result.journal_path)
            tools = [json.loads(line)["tool_id"] for line in journal.read_text(encoding="utf-8").splitlines()]
            self.assertIn("design.inspect_partition", tools)
            inspect_prompt = client.prompts[3]  # the call that answered with design.inspect_partition
            self.assertIn("\"must_propose_delta_now\":true", inspect_prompt)
            self.assertIn("\"used_since_delta\":3", client.prompts[4])  # inspecting did not count
            self.assertIn(
                "the valid next actions are design.propose_delta, design.report_blocker", inspect_prompt
            )

    def test_delta_binding_an_unread_existing_target_is_rejected_until_that_file_is_read(self) -> None:
        # design_v9 designer-0005: three modify screen nodes, only one target file read; the observation quota was spent.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target"
            target.mkdir()
            (target / "route.ts").write_text("export const route = '/items';\n", encoding="utf-8")
            (target / "other.ts").write_text("export const other = 1;\n", encoding="utf-8")
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            settings = SimpleNamespace(llm_mode="deepseek", design_llm_call_budget=12, llm_structured_max_tokens=1000)
            requirement = {
                "use_case_id": "UC1",
                "scenario_contract": {"scenarios": [{"id": "SC-1", "surfaces": {"api": {"status": "required"}}}]},
            }
            anchor = {"anchor_id": "RLA-0000000000000001", "kind": "api_route", "component_id": "api",
                      "path": "route.ts", "symbol": "route", "evidence_source": "test"}
            landscape = {
                "artifact_digest": "sha256:repo",
                "components": [{"component_id": "api", "roots": ["."], "file_refs": ["route.ts", "other.ts"]}],
                "anchors": [anchor],
                "scenario_matches": [
                    {"scenario_id": "SC-1", "surface": "api", "candidate_anchor_refs": ["RLA-0000000000000001"]}
                ],
                "snapshot": {},
            }
            binding = {"requirement_digest": "sha256:req", "repo_landscape_digest": "sha256:repo",
                       "workspace_ref": "run_workspace_v1", "base_sha": "abc123"}
            initial = new_vertical_design_graph(run_id="run-unread", snapshot_binding=binding)
            node = {
                "temp_ref": "tmp:api", "semantic_key": "SC-1:api", "name": "Items route", "kind": "api_contract",
                "surface": "api", "disposition": "reuse", "requirement_refs": ["REQ-1"],
                "evidence_refs": ["RLA-0000000000000001"], "evidence_reason": "", "contract": "Handle the items request.",
                "surface_contract": VerticalDesignGraphTest._api_contract(),
                "runtime_binding": {
                    "schema_version": RUNTIME_BINDING_VERSION, "runtime_kind": "api_route",
                    "target": {"component_id": "api", "path": "route.ts", "symbol": "route"},
                    "attachment": {"relation": "registered_by", "owner_ref": "RLA-0000000000000001",
                                   "owner_path": "route.ts", "owner_symbol": "route"},
                    "evidence_refs": ["RLA-0000000000000001"],
                },
            }
            delta = {
                "schema_version": DELTA_VERSION, "base_graph_digest": initial["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [{"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                               {"op": "add_node", "node": node}],
                "completion_claims": [], "unresolved_items": [],
            }
            class _RecordingClient(_ScriptedDesignerClient):
                def complete_messages(self, **kwargs: object) -> LlmCompletion:
                    self.prompts.append(str(kwargs["messages"][-1]["content"]))
                    return super().complete_messages()

            client = _RecordingClient(
                [
                    {"action": "repo.read", "arguments": {"path": "other.ts"},
                     "summary": "Target is route.ts#route, reuse; reading other.ts first."},
                    {"action": "landscape.search", "arguments": {"scenario_id": "SC-1", "surface": "api"}},
                    {"action": "landscape.get_anchor", "arguments": {"anchor_id": "RLA-0000000000000001"}},
                    {"action": "design.propose_delta", "arguments": {"delta": delta}},
                    {"action": "repo.read", "arguments": {"path": "route.ts"}},  # past the quota: the gate asked for it
                    {"action": "design.propose_delta", "arguments": {"delta": delta}},
                    {"action": "complete", "arguments": {}},
                ]
            )
            # The scenario reaches the quota with three observations; the backend limit itself is now six.
            with patch("sdlc_harness.agents.designer.execution.OBSERVATION_ACTION_LIMIT", 3):
                result = DesignerToolLoopExecutor(
                    uiux_provider=_FAKE_UIUX, settings=settings, store=store, llm_client=client
                ).execute(run_id="run-unread", requirement_model=requirement, landscape=landscape,
                          target_path=target, snapshot_binding=binding)

            # The first action's summary comes back to the next call of the same partition (DESIGN_NOTES_JSON).
            self.assertNotIn("Target is route.ts#route", client.prompts[0])
            self.assertIn("DESIGN_NOTES_JSON:\n{\"design_notes\":[{\"action\":\"repo.read\","
                          "\"summary\":\"Target is route.ts#route, reuse; reading other.ts first.\"}]}",
                          client.prompts[1])
            self.assertEqual(result.progress["status"], "completed")
            self.assertEqual(result.progress["invalid_action_budget"]["used"], 1)
            session = json.loads((root / str(result.session_path)).read_text(encoding="utf-8"))
            rejected = [item for item in session["observations"] if item.get("code") == "design_target_not_read"]
            self.assertEqual([item["unread_target_paths"] for item in rejected], [["route.ts"]])
            self.assertEqual(session["source_read_paths"], ["other.ts", "route.ts"])
            self.assertEqual(session["required_target_reads"], [])
            self.assertEqual([item["disposition"] for item in result.graph["nodes"]], ["reuse"])

    def test_read_batch_counts_once_and_the_delta_after_it_is_applied_in_the_next_call(self) -> None:
        # design_v16 SC-1|api: one repo.read per call took five calls for five files, and a delta needed a separate
        # design.ready_to_propose call. A batch is one counted observation and the delta follows it directly.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target = root / "target"
            target.mkdir()
            (target / "route.ts").write_text("export const route = '/items';\n", encoding="utf-8")
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            settings = SimpleNamespace(llm_mode="deepseek", design_llm_call_budget=12, llm_structured_max_tokens=1000)
            requirement = {
                "use_case_id": "UC1",
                "scenario_contract": {"scenarios": [{"id": "SC-1", "surfaces": {"api": {"status": "required"}}}]},
            }
            anchor = {"anchor_id": "RLA-0000000000000001", "kind": "api_route", "component_id": "api",
                      "path": "route.ts", "symbol": "route", "evidence_source": "test"}
            landscape = {
                "artifact_digest": "sha256:repo",
                "components": [{"component_id": "api", "roots": ["."], "file_refs": ["route.ts"]}],
                "anchors": [anchor],
                "scenario_matches": [
                    {"scenario_id": "SC-1", "surface": "api", "candidate_anchor_refs": ["RLA-0000000000000001"]}
                ],
                "snapshot": {},
            }
            binding = {"requirement_digest": "sha256:req", "repo_landscape_digest": "sha256:repo",
                       "workspace_ref": "run_workspace_v1", "base_sha": "abc123"}
            initial = new_vertical_design_graph(run_id="run-ready", snapshot_binding=binding)
            node = {
                "temp_ref": "tmp:api", "semantic_key": "SC-1:api", "name": "Items route", "kind": "api_contract",
                "surface": "api", "disposition": "reuse", "requirement_refs": ["REQ-1"],
                "evidence_refs": ["RLA-0000000000000001"], "evidence_reason": "", "contract": "Handle the items request.",
                "surface_contract": VerticalDesignGraphTest._api_contract(),
                "runtime_binding": {
                    "schema_version": RUNTIME_BINDING_VERSION, "runtime_kind": "api_route",
                    "target": {"component_id": "api", "path": "route.ts", "symbol": "route"},
                    "attachment": {"relation": "registered_by", "owner_ref": "RLA-0000000000000001",
                                   "owner_path": "route.ts", "owner_symbol": "route"},
                    "evidence_refs": ["RLA-0000000000000001"],
                },
            }
            delta = {
                "schema_version": DELTA_VERSION, "base_graph_digest": initial["artifact_digest"],
                "partition": {"use_case_id": "UC1", "scenario_id": "SC-1", "component_id": "api"},
                "operations": [{"op": "set_partition_coverage", "coverage": {"api": "covered"}},
                               {"op": "add_node", "node": node}],
                "completion_claims": [], "unresolved_items": [],
            }

            class _RecordingClient(_ScriptedDesignerClient):
                def complete_messages(self, **kwargs: object) -> LlmCompletion:
                    self.prompts.append(str(kwargs["messages"][-1]["content"]))
                    return super().complete_messages()

            (target / "other.ts").write_text("export const other = 1;\n", encoding="utf-8")
            client = _RecordingClient(
                [
                    {"action": "repo.read_batch", "arguments": {"requests": [
                        {"path": "route.ts"}, {"path": "other.ts"}, {"path": "missing.ts"}]}},
                    {"action": "design.propose_delta", "arguments": {"delta": delta}},
                    {"action": "complete", "arguments": {}},
                ]
            )
            result = DesignerToolLoopExecutor(
                uiux_provider=_FAKE_UIUX, settings=settings, store=store, llm_client=client
            ).execute(run_id="run-ready", requirement_model=requirement, landscape=landscape,
                      target_path=target, snapshot_binding=binding)

            self.assertEqual(result.progress["status"], "completed")
            self.assertEqual(result.progress["invalid_action_budget"]["used"], 0)
            self.assertEqual(len(result.delta_paths), 1)
            self.assertIn('"used_since_delta":1', client.prompts[1])
            self.assertIn('"source_inspected":true', client.prompts[1])
            self.assertIn('"allowed_next_actions":["repo.read_batch","repo.read","repo.search"', client.prompts[1])
            session = json.loads((root / str(result.session_path)).read_text(encoding="utf-8"))
            self.assertEqual(session["source_read_paths"], ["route.ts", "other.ts"])
            self.assertEqual(len(session["source_observations"]["api"]), 2)
            partition = result.graph["partitions"][0]
            self.assertTrue(str(partition["source_observation_refs"][0]).startswith("repo:route.ts#L1@sha256:"))

    def test_construction_next_actions_follow_the_loop_gates(self) -> None:
        self.assertEqual(
            _construction_next_actions(source_inspected=False, must_propose=False),
            ["repo.read_batch", "repo.read", "codegraph.query"],
        )
        investigating = _construction_next_actions(source_inspected=True, must_propose=False)
        self.assertIn("repo.read_batch", investigating)
        self.assertIn("design.propose_delta", investigating)
        self.assertEqual(
            _construction_next_actions(source_inspected=True, must_propose=True),
            ["design.propose_delta", "design.inspect_partition", "design.report_blocker"],
        )

    def test_requested_read_paths_cover_single_and_batch_reads(self) -> None:
        # A batch past the quota is allowed only when every path it reads is one design_target_not_read asked for.
        self.assertEqual(_requested_read_paths("repo.read", {"path": "a\\b.ts"}), ["a/b.ts"])
        self.assertEqual(
            _requested_read_paths("repo.read_batch", {"requests": [{"path": "a.ts"}, {"path": "b.ts"}]}),
            ["a.ts", "b.ts"],
        )
        self.assertEqual(_requested_read_paths("repo.search", {"query": "x"}), [])

    def test_unread_existing_targets_checks_only_existing_target_dispositions(self) -> None:
        def node(disposition: str, path: str) -> dict[str, object]:
            return {"disposition": disposition, "runtime_binding": {"target": {"path": path}}}

        graph = {"nodes": [{"id": "VDN-1", **node("modify", "kept.ts")}]}
        delta = {"delta": {"operations": [
            {"op": "add_node", "node": node("modify", "a.ts")},
            {"op": "add_node", "node": node("add", "new.ts")},
            {"op": "add_node", "node": node("no_change", "seen.ts")},
            {"op": "update_node", "node_id": "VDN-1", "changes": {"contract": "only text"}},
            {"op": "update_node", "node_id": "VDN-1", "changes": {"disposition": "reuse"}},
        ]}}
        self.assertEqual(_unread_existing_targets(delta, graph=graph, read_paths={"seen.ts"}), ["a.ts", "kept.ts"])

    def test_unread_existing_targets_includes_the_as_is_hop_providing_a_required_input(self) -> None:
        # design_v10: ArticleEditor (target) was read, NewArticle (the hop passing onSubmit, owner of the save) was not.
        graph = {"nodes": [], "snapshot_binding": {"ui_repo_context": {
            "composition_chain": [{"ref": "App.tsx#App"}, {"ref": "NewArticle.tsx#NewArticle"}],
            "components": {"Editor.tsx#Editor": {}},
        }}}

        def ui_node(provided_by: str) -> dict[str, object]:
            return {"disposition": "modify", "runtime_binding": {"target": {"path": "Editor.tsx"}},
                    "surface_contract": {"runtime_surface": {"required_inputs": [
                        {"name": "onSubmit", "provided_by": provided_by}]}}}

        delta = {"delta": {"operations": [{"op": "add_node", "node": ui_node("NewArticle.tsx#NewArticle")}]}}
        self.assertEqual(_unread_existing_targets(delta, graph=graph, read_paths={"Editor.tsx"}), ["NewArticle.tsx"])
        planned = {"delta": {"operations": [{"op": "add_node", "node": ui_node("Planned.tsx#Planned")}]}}
        self.assertEqual(_unread_existing_targets(planned, graph=graph, read_paths={"Editor.tsx"}), [])


class RepoAwareDesignerWorkflowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.template = GitRepositoryTemplate(populate_typescript_target)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.template.close()

    def test_l3_fake_run_publishes_bundle_and_phase3_accepts_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(__file__).resolve().parents[1]
            temp_path = Path(temp)
            target = self.template.materialize(temp_path / "target")
            runtime = temp_path / ".runtime"
            settings = load_settings(
                root=root,
                runtime_root=runtime,
                overrides={
                    "SDLC_LLM_MODE": "fake",
                    "SDLC_SYNC_MODE": "mock",
                    "SDLC_PROJECT_PROFILE": "typescript_fullstack_v1",
                    "SDLC_DESIGN_LLM_CALL_BUDGET": "24",
                    "SDLC_TARGET_REPO_PATH": str(target.canonical),
                    "SDLC_TARGET_REPO_REMOTE": str(target.remote.resolve()),
                    "SDLC_TARGET_BASE_BRANCH": "main",
                    "SDLC_TARGET_WORKTREE_ROOT": str(temp_path / "worktrees"),
                },
            )
            created = PhaseOneWorkflow(settings).start_or_get_run(dataset="eTour", use_case="UC1", requested_by="test")
            self.assertEqual(created["designer_contract_version"], GRAPH_VERSION)
            self.assertEqual(created[VERTICAL_TRACE_STATE_KEY], VERTICAL_TRACE_GRAPH_VERSION)
            self.assertEqual(created[VERTICAL_TRACE_MODE_STATE_KEY], "enforce")

            designed = PhaseTwoWorkflow(settings).approve_checkpoint(run_id=str(created["run_id"]))

            self.assertEqual(designed["status"], "waiting_design_approval", designed)
            self.assertEqual(designed["designer_execution"]["status"], "completed")
            self.assertEqual(designed[DESIGN_BUNDLE_STATE_KEY], DESIGN_BUNDLE_VERSION)
            self.assertEqual(designed["quality_reports"]["design_validation"]["mode"], GRAPH_VERSION)
            bundle_summary = designed["quality_reports"]["design_bundle"]
            self.assertEqual(bundle_summary["runtime_binding_coverage"]["bound"], bundle_summary["runtime_binding_coverage"]["total"])
            self.assertEqual(bundle_summary["investigation_evidence_coverage"]["observed"], bundle_summary["investigation_evidence_coverage"]["total"])
            self.assertEqual(bundle_summary["runtime_path_coverage"]["connected"], bundle_summary["runtime_path_coverage"]["required"])
            for key in (
                "vertical_design_graph",
                "design_projection_manifest",
                "design_finding_ledger",
                "design_artifact",
                "class_diagram_graph",
                "sequence_diagram_graph",
                "requirement_design_trace",
                "design_component_view",
                "design_surface_view",
                "vertical_trace_graph",
                "vertical_trace_validation",
            ):
                self.assertIn(key, designed["latest_artifacts"])
            graph_path = root / str(designed["latest_artifacts"]["vertical_design_graph"])
            graph = json.loads(graph_path.read_text(encoding="utf-8"))
            self.assertEqual(graph["schema_version"], GRAPH_VERSION)
            self.assertGreater(graph["revision"], 0)
            self.assertTrue(graph["nodes"])
            self.assertEqual(designed["pending_checkpoint"]["vertical_design_graph"], designed["latest_artifacts"]["vertical_design_graph"])
            sync_report_path = root / str(designed["last_sync"]["report"])
            sync_report = json.loads(sync_report_path.read_text(encoding="utf-8"))
            self.assertIn("vertical_design_graph_ref", sync_report["checkpoint"])
            self.assertIn("projection_manifest_ref", sync_report["checkpoint"])
            self.assertIn("vertical_trace_graph_ref", sync_report["checkpoint"])
            self.assertIn("vertical_trace_validation_ref", sync_report["checkpoint"])
            trace_report = json.loads(
                (root / str(designed["latest_artifacts"]["vertical_trace_validation"])).read_text(encoding="utf-8")
            )
            self.assertEqual(trace_report["mode"], "enforce")
            self.assertIn("vertical_trace", designed["quality_reports"])
            component_view = json.loads((root / str(designed["latest_artifacts"]["design_component_view"])).read_text(encoding="utf-8"))
            surface_view = json.loads((root / str(designed["latest_artifacts"]["design_surface_view"])).read_text(encoding="utf-8"))
            self.assertEqual(component_view["schema_version"], "design_component_view_v2")
            self.assertIn("@startuml", component_view["plantuml"])
            self.assertEqual(surface_view["schema_version"], "design_surface_view_v2")
            self.assertTrue(surface_view["business_rules"])
            self.assertFalse(surface_view["ui"])
            self.assertFalse(surface_view["api"])
            self.assertFalse(surface_view["data"])
            self.assertEqual(
                {item["surface"] for item in surface_view["not_applicable"]},
                {"ui", "api", "data"},
            )
            mock_page = (root / str(next(target["path"] for target in sync_report["targets"] if target["tool"] == "confluence"))).read_text(encoding="utf-8")
            for heading in (
                "1. Tóm tắt dành cho người duyệt",
                "2. Tính năng sẽ hoạt động như thế nào?",
                "3. Hệ thống sẽ thay đổi ở đâu?",
                "4. Các hợp đồng chính cần biết",
                "5. Điểm cần review trước khi duyệt",
            ):
                self.assertIn(heading, mock_page)
            for heading in ("System Architecture", "UI States and Interactions", "API Contracts", "Business Rules", "Data Model and Operations", "AS-IS / GAP / TO-BE Impact", "Requirement to Design Trace", "Compatibility UML"):
                self.assertIn(heading, mock_page)
            for detail in ("Authorization", "Inputs", "Migration", "TO-BE contract"):
                self.assertIn(detail, mock_page)
            self.assertIn("<summary>Mở phụ lục kỹ thuật", mock_page)
            self.assertLess(mock_page.index("1. Tóm tắt dành cho người duyệt"), mock_page.index("System Architecture"))
            confluence_body = _confluence_design_storage_body(
                PhaseTwoWorkflow(settings).store,
                str(created["run_id"]),
                str(designed["source_ref"]),
                {str(key): str(value) for key, value in designed["latest_artifacts"].items()},
            )
            for heading in (
                "<h2>1. Tóm tắt dành cho người duyệt</h2>",
                "<h2>2. Tính năng sẽ hoạt động như thế nào?</h2>",
                "<h2>3. Hệ thống sẽ thay đổi ở đâu?</h2>",
                "<h2>4. Các hợp đồng chính cần biết</h2>",
                "<h2>5. Điểm cần review trước khi duyệt</h2>",
                "<h2>Phụ lục kỹ thuật</h2>",
                "<h2>Phụ lục UML</h2>",
            ):
                self.assertIn(heading, confluence_body)
            for heading in (
                "<h2>System Architecture</h2>",
                "<h2>UI States and Interactions</h2>",
                "<h2>API Contracts</h2>",
                "<h2>Business Rules</h2>",
                "<h2>Data Model and Operations</h2>",
                "<h2>AS-IS / GAP / TO-BE Impact</h2>",
                "<h2>Requirement to Design Trace</h2>",
            ):
                self.assertIn(heading, confluence_body)
            self.assertIn("Mở phụ lục kỹ thuật: contracts, trace, artifacts và quality report", confluence_body)
            self.assertLess(confluence_body.index("1. Tóm tắt dành cho người duyệt"), confluence_body.index("System Architecture"))
            self.assertIn("plantuml-confluence", confluence_body)

            legacy_graph = json.loads(graph_path.read_text(encoding="utf-8"))
            for node in legacy_graph["nodes"]:
                node.pop("surface_contract", None)
            legacy_graph["artifact_digest"] = graph_digest(legacy_graph)
            graph_path.write_text(json.dumps(legacy_graph, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            state = PhaseTwoWorkflow(settings).store.read_state(str(created["run_id"]))
            state.pop(DESIGN_BUNDLE_STATE_KEY, None)
            state.update(
                {
                    "current_phase": "design_investigating",
                    "status": "design_blocked",
                    "allowed_next_actions": ["revalidate_design", "get_status", "cancel_run"],
                    "last_error": {
                        "ok": False,
                        "error_code": "designer_invalid_action_exhausted",
                        "message": "Designer exceeded its invalid-action budget.",
                        "run_id": str(created["run_id"]),
                    },
                    "designer_execution": {
                        **dict(state.get("designer_execution") or {}),
                        "status": "blocked",
                        "session_ordinal": 2,
                        "design_version": 2,
                    },
                }
            )
            PhaseTwoWorkflow(settings).store.write_state(state)

            revalidated = PhaseTwoWorkflow(settings).revalidate_design(run_id=str(created["run_id"]))
            self.assertEqual(revalidated["status"], "waiting_design_approval", revalidated)
            self.assertEqual(revalidated[DESIGN_BUNDLE_STATE_KEY], DESIGN_BUNDLE_VERSION)
            self.assertEqual(revalidated["designer_execution"]["session_ordinal"], 3)
            self.assertNotEqual(revalidated["latest_artifacts"]["vertical_design_graph"], str(designed["latest_artifacts"]["vertical_design_graph"]))
            revalidated_graph = json.loads((root / str(revalidated["latest_artifacts"]["vertical_design_graph"])).read_text(encoding="utf-8"))
            self.assertTrue(all(node.get("surface_contract") for node in revalidated_graph["nodes"]))

            planned = PhaseThreeWorkflow(settings).approve_design_checkpoint(
                run_id=str(created["run_id"]),
                checkpoint_id=str(revalidated["pending_checkpoint"]["checkpoint_id"]),
            )
            self.assertEqual(planned["status"], "waiting_implementation_plan_review", planned)

    def test_vertical_trace_enforce_passes_and_admits_phase3(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(__file__).resolve().parents[1]
            temp_path = Path(temp)
            target = self.template.materialize(temp_path / "target")
            settings = load_settings(
                root=root,
                runtime_root=temp_path / ".runtime",
                overrides={
                    "SDLC_LLM_MODE": "fake",
                    "SDLC_SYNC_MODE": "mock",
                    "SDLC_PROJECT_PROFILE": "typescript_fullstack_v1",
                    "SDLC_DESIGN_LLM_CALL_BUDGET": "24",
                    "SDLC_TARGET_REPO_PATH": str(target.canonical),
                    "SDLC_TARGET_REPO_REMOTE": str(target.remote.resolve()),
                    "SDLC_TARGET_BASE_BRANCH": "main",
                    "SDLC_TARGET_WORKTREE_ROOT": str(temp_path / "worktrees"),
                },
            )
            created = PhaseOneWorkflow(settings).start_or_get_run(dataset="eTour", use_case="UC1", requested_by="test")
            designed = PhaseTwoWorkflow(settings).approve_checkpoint(run_id=str(created["run_id"]))

            self.assertEqual(designed[VERTICAL_TRACE_MODE_STATE_KEY], "enforce")
            self.assertEqual(designed["status"], "waiting_design_approval", designed)
            self.assertTrue(designed["quality_reports"]["vertical_trace"]["ok"])
            self.assertEqual(designed["quality_reports"]["vertical_trace"]["blocking_count"], 0)

            planned = PhaseThreeWorkflow(settings).approve_design_checkpoint(
                run_id=str(created["run_id"]),
                checkpoint_id=str(designed["pending_checkpoint"]["checkpoint_id"]),
            )
            self.assertEqual(planned["status"], "waiting_implementation_plan_review", planned)

    def test_new_runs_always_pin_the_vertical_designer_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(__file__).resolve().parents[1]
            temp_path = Path(temp)
            target = self.template.materialize(temp_path / "target")
            settings = load_settings(
                root=root,
                runtime_root=temp_path / ".runtime",
                overrides={
                    "SDLC_LLM_MODE": "fake",
                    "SDLC_SYNC_MODE": "mock",
                    "SDLC_PROJECT_PROFILE": "typescript_fullstack_v1",
                    "SDLC_TARGET_REPO_PATH": str(target.canonical),
                    "SDLC_TARGET_REPO_REMOTE": str(target.remote.resolve()),
                    "SDLC_TARGET_BASE_BRANCH": "main",
                    "SDLC_TARGET_WORKTREE_ROOT": str(temp_path / "worktrees"),
                },
            )

            created = PhaseOneWorkflow(settings).start_or_get_run(
                dataset="eTour",
                use_case="UC1",
                requested_by="test",
            )

            self.assertEqual(created["designer_contract_version"], GRAPH_VERSION)


class ErrorOnlyApiBoundaryTest(unittest.TestCase):
    def test_error_only_api_needs_no_response_mapping(self) -> None:
        # run_20261102_061023 designer-0021: the gate forced a fake success mapping on a 503-only API.
        provider = {
            "surface": "api",
            "surface_contract": {
                "method": "DELETE",
                "path": "/items/{id}",
                "request_fields": [],
                "responses": [{"status": "503", "outcome": "rolled back"}],
                "authorization_required": False,
            },
        }
        contract = {
            "provider_operation": "DELETE /items/{id}",
            "input_mapping": [],
            "response_mapping": [],
            "error_mapping": [{"from": "503", "to": "failed", "required": True}],
        }
        self.assertEqual(_boundary_contract_diagnostics(contract, provider)["mismatches"], [])
        provider["surface_contract"]["responses"].append({"status": "204", "outcome": "deleted"})
        self.assertEqual(_boundary_contract_diagnostics(contract, provider)["mismatches"], ["add response_mapping"])

    def test_wrong_surface_contract_version_names_the_written_and_expected_value(self) -> None:
        # r7 designer-0017 copied the nested experience contract version onto the surface contract.
        with self.assertRaises(HarnessError) as wrong:
            _validate_surface_contract(
                {"schema_version": "ui_experience_contract_v2", "surface": "ui"},
                surface="ui",
                node_id="VDN-ui",
                run_id="run-version",
            )
        self.assertIn(
            "schema_version is 'ui_experience_contract_v2', expected 'design_surface_contract_v1'", wrong.exception.message
        )

    def test_experience_fields_written_beside_the_experience_contract_are_named(self) -> None:
        # r7 designer-0019 closed experience_contract early, leaving runtime_states and visual_contract outside it.
        contract = {
            "schema_version": SURFACE_CONTRACT_VERSION,
            "surface": "ui",
            "entrypoint": "ArticlePage",
            "states": ["ready"],
            "transitions": [{"from": "ready", "action": "open", "to": "ready", "outcome": "shown"}],
            "validations": [],
            "outcomes": ["shown"],
            "experience_contract": {"schema_version": "ui_experience_contract_v2", "screen": {}},
            "runtime_states": {},
            "visual_contract": {},
        }
        with self.assertRaises(HarnessError) as misplaced:
            _validate_surface_contract(contract, surface="ui", node_id="VDN-ui", run_id="run-test")
        self.assertIn(
            "surface_contract holds runtime_states, visual_contract, which belong inside "
            "surface_contract.experience_contract",
            misplaced.exception.message,
        )
        contract["experience_contract"].update(
            runtime_states=contract.pop("runtime_states"), visual_contract=contract.pop("visual_contract")
        )
        with self.assertRaises(HarnessError) as nested:
            _validate_surface_contract(contract, surface="ui", node_id="VDN-ui", run_id="run-test")
        self.assertNotIn("belong inside", nested.exception.message)

    def test_unmapped_request_field_names_the_near_miss_target(self) -> None:
        # r7 designer-0010 wrote "to": "slug (path)" for the request field "slug".
        provider = {
            "surface": "api",
            "surface_contract": {
                "method": "PUT",
                "path": "/api/articles/:slug",
                "request_fields": [{"location": "path", "name": "slug", "type": "string"}],
                "responses": [],
                "authorization_required": False,
            },
        }
        contract = {
            "provider_operation": "PUT /api/articles/:slug",
            "input_mapping": [{"from": "slug", "to": "slug (path)", "required": True}],
            "response_mapping": [],
            "error_mapping": [],
        }
        self.assertEqual(
            _boundary_contract_diagnostics(contract, provider)["mismatches"],
            ["map required input targets ['slug'] (mapped targets that match no request field name: ['slug (path)'])"],
        )
        contract["input_mapping"][0]["to"] = "slug"
        self.assertEqual(_boundary_contract_diagnostics(contract, provider)["mismatches"], [])
        # design_v19 designer-0007: an optional request field (Conduit's tagList) is mapped with required=false.
        provider["surface_contract"]["request_fields"].append({"location": "body", "name": "tagList", "type": "string[]"})
        contract["input_mapping"].append({"from": "tagList", "to": "tagList", "required": False})
        self.assertEqual(_boundary_contract_diagnostics(contract, provider)["mismatches"], [])
        contract["input_mapping"].pop()
        self.assertEqual(
            _boundary_contract_diagnostics(contract, provider)["mismatches"], ["map required input targets ['tagList']"]
        )


class SameComponentBoundaryTest(unittest.TestCase):
    def test_same_component_edges_with_a_contract_are_checked(self) -> None:
        # run_20261102_061023 designer-0008: an api -> business_rule return inside one component reversed its
        # input_mapping, and the gate skipped it because both nodes shared a component.
        from sdlc_harness.agents.designer.graph import _runtime_composition_findings

        def node(node_id: str, surface: str, symbol: str, kind: str, contract: dict[str, object]) -> dict[str, object]:
            return {
                "id": node_id,
                "scenario_id": "SC-1",
                "component_id": "api",
                "surface": surface,
                "disposition": "add",
                "surface_contract": {"surface": surface, **contract},
                "runtime_binding": {
                    "runtime_kind": kind,
                    "target": {"component_id": "api", "path": f"apps/api/src/{symbol}.ts", "symbol": symbol},
                },
            }

        api = node(
            "VDN-api", "api", "deleteRoute", "api_route",
            {"method": "DELETE", "path": "/x/{id}", "request_fields": [{"name": "id", "type": "string", "location": "path"}],
             "responses": [{"status": "204", "outcome": "ok"}], "authorization_required": False},
        )
        rule = node("VDN-rule", "business_rule", "deleteRule", "service", {"inputs": ["itemId"], "decision": "d", "outcomes": ["ok"]})
        calls = {
            "provider_operation": "deleteRule",
            "input_mapping": [{"from": "id", "to": "itemId", "required": True}],
            "response_mapping": [{"from": "ok", "to": "ok", "required": True}],
            "error_mapping": [],
        }
        reversed_return = {**calls, "input_mapping": [{"from": "itemId", "to": "id", "required": True}]}

        def boundary_subjects(returns_contract: dict[str, object] | None) -> list[str]:
            edges = [
                {"id": "VDE-c", "kind": "calls", "from": "VDN-api", "to": "VDN-rule", "scenario_id": "SC-1", "order": 1, "boundary_contract": calls},
                {"id": "VDE-r", "kind": "returns", "from": "VDN-rule", "to": "VDN-api", "scenario_id": "SC-1", "order": 2,
                 **({"boundary_contract": returns_contract} if returns_contract is not None else {})},
            ]
            graph = {"run_id": "r", "schema_version": GRAPH_VERSION, "nodes": [api, rule], "edges": edges, "partitions": []}
            findings = _runtime_composition_findings(
                graph,
                required_surfaces={"SC-1": {"api", "business_rule"}},
                landscape={"components": [{"component_id": "api", "roots": ["apps/api/src"]}], "anchors": []},
            )
            return [str(item.get("subject_ref")) for item in findings if item.get("code") == "boundary_contract_mismatch"]

        self.assertEqual(boundary_subjects(reversed_return), ["VDE-r"])
        self.assertEqual(boundary_subjects(calls), [])
        # A same-component edge without a contract keeps the old behavior (not checked).
        self.assertEqual(boundary_subjects(None), [])


class BusinessRuleBoundaryInputsTest(unittest.TestCase):
    def test_delta_rejects_new_business_rule_input_mismatch_before_commit(self) -> None:
        binding = {
            "requirement_digest": "sha256:req",
            "repo_landscape_digest": "sha256:repo",
            "workspace_ref": "run_workspace_v1",
            "base_sha": "abc123",
        }
        graph = new_vertical_design_graph(run_id="run-business-rule-delta", snapshot_binding=binding)
        graph["partitions"] = [
            {
                "use_case_id": "UC-1",
                "scenario_id": "SC-2",
                "component_id": "web",
                "coverage": {"ui": "covered", "business_rule": "covered"},
                "source_observation_refs": ["RLA-web-app"],
            }
        ]
        graph["nodes"] = [
            {
                "id": "VDN-ui",
                "use_case_id": "UC-1",
                "scenario_id": "SC-2",
                "component_id": "web",
                "semantic_key": "SC-2:web:ui",
                "name": "Cancellation screen",
                "kind": "ui_interaction",
                "surface": "ui",
                "disposition": "add",
                "requirement_refs": ["AC-4"],
                "evidence_refs": [],
                "evidence_reason": "The cancellation screen is new.",
                "contract": "Block controls until cancellation completion is visible.",
                "surface_contract": {
                    "schema_version": SURFACE_CONTRACT_VERSION,
                    "surface": "ui",
                    "entrypoint": "DeleteCulturalHeritagePanel",
                    "states": ["cancelling", "cancelled"],
                    "transitions": [
                        {
                            "from": "cancelling",
                            "action": "show cancellation completion",
                            "to": "cancelled",
                            "outcome": "controls are enabled",
                        }
                    ],
                    "validations": [],
                    "outcomes": ["controls are enabled"],
                    "runtime_surface": {
                        "schema_version": RUNTIME_SURFACE_BINDING_VERSION,
                        "screen_id": "cancellation-screen",
                        "entrypoint": "apps/web/src/AppShell.tsx#AppShell",
                        "composition_path": [
                            "apps/web/src/AppShell.tsx#AppShell",
                            "apps/web/src/DeleteCulturalHeritagePanel.tsx#DeleteCulturalHeritagePanel",
                        ],
                        "required_inputs": [],
                        "runnable_status": "bound",
                        "evidence_refs": [],
                    },
                },
                "runtime_binding": {
                    "schema_version": RUNTIME_BINDING_VERSION,
                    "runtime_kind": "ui_component",
                    "target": {
                        "component_id": "web",
                        "path": "apps/web/src/DeleteCulturalHeritagePanel.tsx",
                        "symbol": "DeleteCulturalHeritagePanel",
                    },
                    "attachment": {
                        "relation": "rendered_by",
                        "owner_ref": "RLA-web-app",
                        "owner_path": "apps/web/src/AppShell.tsx",
                        "owner_symbol": "AppShell",
                    },
                    "evidence_refs": ["RLA-web-app"],
                },
            },
            {
                "id": "VDN-rule",
                "use_case_id": "UC-1",
                "scenario_id": "SC-2",
                "component_id": "web",
                "semantic_key": "SC-2:web:business_rule",
                "name": "Cancellation control rule",
                "kind": "business_rule",
                "surface": "business_rule",
                "disposition": "add",
                "requirement_refs": ["AC-4"],
                "evidence_refs": [],
                "evidence_reason": "The cancellation rule is new.",
                "contract": "Resolve whether cancellation controls are blocked or enabled.",
                "surface_contract": {
                    "schema_version": SURFACE_CONTRACT_VERSION,
                    "surface": "business_rule",
                    "inputs": ["cancellationConfirmed", "cancellationCompletedVisible"],
                    "decision": "Block after confirmation and enable after completion is visible.",
                    "outcomes": ["controls_blocked", "controls_enabled"],
                },
                "runtime_binding": {
                    "schema_version": RUNTIME_BINDING_VERSION,
                    "runtime_kind": "service",
                    "target": {
                        "component_id": "web",
                        "path": "apps/web/src/cancellation-control-rule.ts",
                        "symbol": "resolveCancellationControlState",
                    },
                    "attachment": {
                        "relation": "called_by",
                        "owner_ref": "RLA-web-app",
                        "owner_path": "apps/web/src/AppShell.tsx",
                        "owner_symbol": "AppShell",
                    },
                    "evidence_refs": ["RLA-web-app"],
                },
            },
        ]
        graph["artifact_digest"] = graph_digest(graph)
        delta = {
            "schema_version": DELTA_VERSION,
            "base_graph_digest": graph["artifact_digest"],
            "partition": {
                "use_case_id": "UC-1",
                "scenario_id": "SC-2",
                "component_id": "web",
            },
            "operations": [
                {
                    "op": "add_edge",
                    "edge": {
                        "from": "VDN-ui",
                        "to": "VDN-rule",
                        "kind": "calls",
                        "label": "resolve cancellation controls",
                        "scenario_id": "SC-2",
                        "terminal": True,
                        "boundary_contract": {
                            "schema_version": BOUNDARY_CONTRACT_VERSION,
                            "consumer_operation": "DeleteCulturalHeritagePanel handles cancellation",
                            "provider_operation": "resolveCancellationControlState",
                            "input_mapping": [
                                {
                                    "from": "cancellationConfirmed",
                                    "to": "cancellationConfirmed",
                                    "required": True,
                                }
                            ],
                            "auth_mapping": [],
                            "response_mapping": [
                                {"from": "controls_blocked", "to": "controls blocked", "required": True}
                            ],
                            "error_mapping": [],
                        },
                    },
                }
            ],
            "completion_claims": [],
            "unresolved_items": [],
        }

        with self.assertRaises(HarnessError) as caught:
            apply_designer_delta(graph, delta, valid_evidence_refs={"RLA-web-app"})

        self.assertEqual(caught.exception.error_code, "designer_delta_invalid")
        self.assertIn("map required input targets ['cancellationCompletedVisible']", caught.exception.message)
        # r7 designer-0030: the edge is named as the Designer wrote it, not by a VDE id it never saw.
        self.assertIn("VDN-ui -> VDN-rule (calls): Boundary contract mismatch", caught.exception.message)
        self.assertNotIn("VDE-", caught.exception.message)
        self.assertEqual(graph["revision"], 0)
        self.assertEqual(graph["edges"], [])

    def test_delta_edges_are_named_with_the_temp_refs_the_designer_wrote(self) -> None:
        before = {"edges": [{"id": "VDE-old", "from": "VDN-a", "to": "VDN-b", "kind": "calls"}]}
        candidate = {
            "edges": [
                {"id": "VDE-old", "from": "VDN-a", "to": "VDN-b", "kind": "calls"},
                {"id": "VDE-new", "from": "VDN-api", "to": "VDN-ui", "kind": "returns"},
            ]
        }
        self.assertEqual(
            _delta_written_names(before, candidate, {"tmp:SC-2:api": "VDN-api"}),
            # Edges first, so the edge name keeps the temp_ref; then the new node itself (r7 designer-0038).
            {"VDE-new": "tmp:SC-2:api -> VDN-ui (returns)", "VDN-api": "tmp:SC-2:api"},
        )
        self.assertEqual(
            list(_delta_written_names(before, candidate, {"tmp:SC-2:api": "VDN-api"})), ["VDE-new", "VDN-api"]
        )

    def test_attachment_owner_named_by_a_temp_ref_of_the_same_delta_gets_its_node_id(self) -> None:
        # r7 designer-0029: the delete rule is called_by the API node added in the same delta (owner_ref tmp:SC-2:api).
        binding = {
            "requirement_digest": "sha256:req",
            "repo_landscape_digest": "sha256:repo",
            "workspace_ref": "run_workspace_v1",
            "base_sha": "abc123",
        }
        graph = new_vertical_design_graph(run_id="run-temp-owner", snapshot_binding=binding)

        def rule(temp_ref: str, symbol: str, owner_ref: str) -> dict[str, object]:
            return {
                "temp_ref": temp_ref,
                "semantic_key": f"SC-1:web:{symbol}",
                "name": symbol,
                "kind": "business_rule",
                "surface": "business_rule",
                "disposition": "add",
                "requirement_refs": ["AC-1"],
                "evidence_refs": [],
                "evidence_reason": "The rule is new.",
                "contract": "Decide.",
                "surface_contract": {
                    "schema_version": SURFACE_CONTRACT_VERSION,
                    "surface": "business_rule",
                    "inputs": ["value"],
                    "decision": "Allow or reject.",
                    "outcomes": ["allowed", "rejected"],
                },
                "runtime_binding": {
                    "schema_version": RUNTIME_BINDING_VERSION,
                    "runtime_kind": "service",
                    "target": {"component_id": "web", "path": f"apps/web/src/{symbol}.ts", "symbol": symbol},
                    "attachment": {
                        "relation": "called_by",
                        "owner_ref": owner_ref,
                        "owner_path": "apps/web/src/AppShell.tsx",
                        "owner_symbol": "AppShell",
                    },
                    "evidence_refs": ["RLA-web-app"],
                },
            }

        def delta(owner_ref: str) -> dict[str, object]:
            return {
                "schema_version": DELTA_VERSION,
                "base_graph_digest": graph["artifact_digest"],
                "partition": {"use_case_id": "UC-1", "scenario_id": "SC-1", "component_id": "web"},
                "operations": [
                    {"op": "set_partition_coverage", "coverage": {"business_rule": "covered"}},
                    # The caller is added after the rule that names it.
                    {"op": "add_node", "node": rule("tmp:callee", "decideCallee", owner_ref)},
                    {"op": "add_node", "node": rule("tmp:caller", "decideCaller", "RLA-web-app")},
                ],
                "completion_claims": [],
                "unresolved_items": [],
            }

        written = delta("tmp:caller")
        updated, temp_refs = apply_designer_delta(graph, written, valid_evidence_refs={"RLA-web-app"})
        callee = next(node for node in updated["nodes"] if node["id"] == temp_refs["tmp:callee"])
        self.assertEqual(callee["runtime_binding"]["attachment"]["owner_ref"], temp_refs["tmp:caller"])
        # The Designer's own delta keeps what it wrote.
        self.assertEqual(written["operations"][1]["node"]["runtime_binding"]["attachment"]["owner_ref"], "tmp:caller")

        with self.assertRaises(HarnessError) as unknown:
            apply_designer_delta(graph, delta("tmp:missing"), valid_evidence_refs={"RLA-web-app"})
        self.assertIn("owner_ref tmp:missing is the temp_ref of no node added in this delta", unknown.exception.message)

    def test_every_declared_business_rule_input_must_be_mapped(self) -> None:
        # Mirrors run_20261102_061023: the rule declared a confirmation input that no caller supplies.
        provider = {
            "surface": "business_rule",
            "surface_contract": {"inputs": ["culturalHeritageId", "confirmation"], "decision": "d", "outcomes": ["deleted"]},
        }
        contract = {"input_mapping": [{"from": "id", "to": "culturalHeritageId", "required": True}]}
        diagnostics = _boundary_contract_diagnostics(contract, provider)
        self.assertEqual(diagnostics["missing_input_targets"], ["confirmation"])
        self.assertEqual(diagnostics["mismatches"], ["map required input targets ['confirmation']"])
        contract["input_mapping"].append({"from": "confirmed", "to": "confirmation", "required": True})
        self.assertEqual(_boundary_contract_diagnostics(contract, provider)["mismatches"], [])
        contract["input_mapping"].append(
            {"from": "completionVisible", "to": "cancellationCompletedVisible", "required": True}
        )
        diagnostics = _boundary_contract_diagnostics(contract, provider)
        self.assertEqual(diagnostics["undeclared_input_targets"], ["cancellationCompletedVisible"])
        self.assertEqual(
            diagnostics["mismatches"],
            ["remove undeclared input targets ['cancellationCompletedVisible']"],
        )
        self.assertEqual(_boundary_contract_diagnostics({}, provider)["mismatches"], ["add boundary_contract"])


class DesignerAtomicWriteTest(unittest.TestCase):
    def test_session_write_retries_a_briefly_locked_file(self) -> None:
        from pathlib import Path

        from sdlc_harness.agents.designer.execution import _write_json_atomic

        original = Path.replace
        calls: list[int] = []

        def locked_once(self: Path, target: Path) -> Path:
            calls.append(1)
            if len(calls) == 1:
                # Conduit UC4 H-r1: "[WinError 5] Access is denied" while a scanner held the session file.
                raise PermissionError(5, "Access is denied")
            return original(self, target)

        with tempfile.TemporaryDirectory() as directory, patch.object(Path, "replace", locked_once), patch(
            "sdlc_harness.agents.designer.execution.time.sleep"
        ):
            path = Path(directory) / "designer_loop_session_v1.json"
            _write_json_atomic(path, {"ok": True})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"ok": True})
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
