"""Structure and public command routing of the H-OC graph."""

from __future__ import annotations

import ast
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from sdlc_harness.application.action_specs import public_dashboard_schema
from sdlc_harness.application.commands import ApplicationCommand
from sdlc_harness.application.service import ApplicationService
from sdlc_harness.core.config import load_settings
from sdlc_harness.workers.phase import pin_phase_worker
from sdlc_harness.workflows.retirement import CURRENT_CONTRACT_PINS
from sdlc_harness.profiles import build_profile_snapshot
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.workflows import graph
from sdlc_harness.workflows.design.workflow import HocDesignWorkflow
from sdlc_harness.workflows.plan.workflow import HocPlanWorkflow
from sdlc_harness.workflows.requirement.workflow import HocRequirementWorkflow
from sdlc_harness.workflows.execution.workflow import HocExecutionWorkflow

from tests._support import REPO_ROOT

PACKAGE = REPO_ROOT / "sdlc_harness"
WORKFLOW_CLASSES = {
    graph.HOC_REQUIREMENT: HocRequirementWorkflow,
    graph.HOC_DESIGN: HocDesignWorkflow,
    graph.HOC_PLAN: HocPlanWorkflow,
    graph.PHASE_HOC: HocExecutionWorkflow,
}
RUN_STATE_KEYS = {"allowed_next_actions", "current_phase", "summary_for_user"}


def _run_statuses_written_by_code() -> set[str]:
    """Constant statuses in run-state updates and in `status = ...` assignments of the workflows."""

    def constants(value: ast.AST) -> list[str]:
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            return [value.value]
        if isinstance(value, ast.Name) and value.id in aliases:
            return [aliases[value.id]]
        if isinstance(value, ast.IfExp):
            return constants(value.body) + constants(value.orelse)
        return []

    found: set[str] = set()
    for path in PACKAGE.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        aliases = {n.targets[0].id: n.value.value for n in tree.body if isinstance(n, ast.Assign)
                   and isinstance(n.targets[0], ast.Name) and isinstance(n.value, ast.Constant)
                   and isinstance(n.value.value, str)}
        # Local statuses also describe QA checks and seed validation. Resolve variables
        # only where a function writes them as the status of the main run.
        run_status_assignments = set()
        for func in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)):
            variables = set()
            for mapping in (n for n in ast.walk(func) if isinstance(n, ast.Dict)):
                fields = {k.value: v for k, v in zip(mapping.keys, mapping.values) if isinstance(k, ast.Constant)}
                if RUN_STATE_KEYS & fields.keys() and isinstance(fields.get("status"), ast.Name):
                    variables.add(fields["status"].id)
            for assignment in (n for n in ast.walk(func) if isinstance(n, ast.Assign)):
                if any(isinstance(target, ast.Name) and target.id in variables for target in assignment.targets):
                    run_status_assignments.add(assignment)
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                keys = {key.value: value for key, value in zip(node.keys, node.values) if isinstance(key, ast.Constant)}
                if "status" in keys and RUN_STATE_KEYS & set(keys):
                    found.update(constants(keys["status"]))
            elif isinstance(node, ast.Call):
                fields = {kw.arg: kw.value for kw in node.keywords}
                if "status" in fields and RUN_STATE_KEYS & fields.keys():
                    found.update(constants(fields["status"]))
            elif node in run_status_assignments:
                target = node.targets[0]
                if isinstance(target, ast.Name) and target.id in {"status", "resume_status"}:
                    found.update(constants(node.value))
    return found


class WorkflowGraphShapeTest(unittest.TestCase):
    def test_every_run_status_the_code_writes_is_a_graph_node(self) -> None:
        written = _run_statuses_written_by_code()

        self.assertEqual(sorted(written - set(graph.NODES_BY_STATUS)), [])
        self.assertIn("waiting_hoc_base_review", written)  # from a named checkpoint status
        self.assertIn("waiting_requirement_approval", written)  # from a `status = ...` assignment

    def test_every_graph_status_appears_in_the_code(self) -> None:
        source = "\n".join(
            path.read_text(encoding="utf-8-sig") for path in PACKAGE.rglob("*.py") if path.name != "graph.py"
        )

        self.assertEqual([node.status for node in graph.NODES if f'"{node.status}"' not in source], [])

    def test_nodes_are_unique_and_well_formed(self) -> None:
        self.assertEqual(len(graph.NODES), len(graph.NODES_BY_STATUS))
        stages = {stage_id for stage_id, _ in graph.STAGES}
        for node in graph.NODES:
            with self.subTest(status=node.status):
                self.assertIn(node.kind, graph.KINDS)
                self.assertTrue(not node.stage or node.stage in stages)
                moves = bool(node.continue_routes or node.approve or node.step_review)
                if node.kind in {"generate", "evaluate", "agent", "deterministic"}:
                    self.assertTrue(node.continue_routes, "work nodes need a continue route")
                if node.kind == "step_review":
                    self.assertIsNotNone(node.step_review)
                if node.kind == "terminal":
                    self.assertEqual(moves, node.status == "hoc_execution_approved")
                if node.kind == "running":
                    # A running node must have exactly one recovery route.
                    self.assertFalse(node.approve or node.step_review)
                    self.assertEqual(len(node.continue_routes), 1)
                if node.continue_routes:
                    self.assertIsNotNone(node.continue_routes[-1])
        self.assertTrue(set(graph.PHASE_STAGES.values()) <= stages)

    def test_every_handler_approval_resume_and_predicate_exists(self) -> None:
        workflows = WORKFLOW_CLASSES
        for node in graph.NODES:
            with self.subTest(status=node.status):
                if node.continue_routes:
                    workflow = workflows[node.workflow]
                    for route in node.continue_routes:
                        self.assertTrue(callable(getattr(workflow, route.handler, None)), route.handler)
                        for predicate in route.when:
                            self.assertTrue(callable(getattr(workflow, predicate, None)), predicate)
                if node.approve:
                    self.assertTrue(callable(getattr(workflows[node.approve.workflow], node.approve.method, None)))
                if node.step_review:
                    workflow = workflows[node.step_review.workflow]
                    self.assertTrue(callable(getattr(workflow, node.step_review.method, None)))

    def test_dashboard_workflow_comes_from_the_graph(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            workflow = public_dashboard_schema(load_settings(root=Path(root)))["workflow"]

        self.assertEqual([node["id"] for node in workflow["nodes"]], [stage for stage, _ in graph.STAGES])
        for node in graph.NODES:
            if node.stage:
                self.assertEqual(workflow["status_nodes"][node.status], node.stage)
        self.assertEqual(workflow["status_nodes"]["hoc_executing"], "execution")
        self.assertEqual(workflow["phase_nodes"]["hoc_execution"], "execution")
        self.assertNotIn("blocked", workflow["status_nodes"])  # A blocked run uses its current phase.


class WorkflowGraphParityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.settings = load_settings(
            root=Path(self.temp_dir.name), overrides={"SDLC_SYNC_MODE": "mock"}
        )

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def _recorders(self, calls: list[tuple[str, str]], state: dict[str, object]) -> dict[str, type]:
        def factory(class_name: str) -> type:
            class Recorder:
                def __init__(self, settings, **kwargs) -> None:
                    self.kwargs = kwargs
                    self.store = type(
                        "Store",
                        (),
                        {
                            "read_state": staticmethod(lambda run_id: state),
                            # Resuming an interrupted `running` node records the recovery first.
                            "write_state": staticmethod(lambda new_state: None),
                        },
                    )()

                def __getattr__(self, method: str):
                    def call(**kwargs):
                        calls.append((class_name, method, tuple(sorted(self.kwargs))))
                        return {"status": "recorded"}

                    return call

            return Recorder

        return {name: factory(name) for name in WORKFLOW_CLASSES}

    def test_approvals_match_approval_dispatcher(self) -> None:
        for node in (*graph.NODES, graph.Node("not_a_status", "", "", "terminal")):
            calls: list[tuple[str, str, tuple[str, ...]]] = []
            state = {"status": node.status, "requirement_opencode_flow": "markdown_first_v3",
                     "phase_worker_config": pin_phase_worker(self.settings)}
            service = ApplicationService(root=self.settings.repo_root)
            with patch.multiple("sdlc_harness.application.service", **self._recorders(calls, state)):
                try:
                    service._execute_unlocked(ApplicationCommand("approve-checkpoint", {"run_id": "run_graph"}),
                                              settings=self.settings, state=state)
                    got: tuple[str, ...] = calls[-1][:2]
                except HarnessError as exc:
                    got = ("error", exc.error_code)
            if node.approve is not None:
                expected: tuple[str, ...] = (node.approve.workflow, node.approve.method)
            elif node.status in graph.APPROVAL_REFUSALS:
                expected = ("error", graph.APPROVAL_REFUSALS[node.status][0])
            else:
                expected = ("error", "checkpoint_not_current")
            self.assertEqual(got, expected, node.status)

    # ------------------------------------------------------------------ continue-run routing in the service

    def test_service_continue_routing_matches_graph(self) -> None:
        service = ApplicationService(root=Path(self.temp_dir.name))
        for node in (*graph.NODES, graph.Node("not_a_status", "", "", "terminal")):
            calls: list[tuple[str, str, tuple[str, ...]]] = []
            state = {"status": node.status, "requirement_opencode_flow": "markdown_first_v3",
                     "phase_worker_config": pin_phase_worker(self.settings)}
            with (
                patch.multiple("sdlc_harness.application.service", **self._recorders(calls, state)),
                patch("sdlc_harness.application.service.RuntimeStore") as store,
            ):
                store.return_value.read_state.return_value = state
                command = ApplicationCommand("continue-run", {"run_id": "run_graph"})
                if not node.step_review and not node.continue_routes:
                    with self.assertRaises(HarnessError) as error:
                        service._execute_unlocked(command, settings=self.settings, state=state)
                    self.assertEqual(error.exception.error_code, "run_not_continuable")
                    self.assertEqual(calls, [])
                    continue
                service._execute_unlocked(command, settings=self.settings, state=state)
            got = calls[-1]
            if node.step_review:
                review = node.step_review
                expected = (review.workflow, review.method, (review.argument,))
            else:
                expected = (node.workflow, node.continue_routes[0].handler, ())
            self.assertEqual(got, expected, node.status)

    def test_service_refuses_continue_on_unmarked_runs_regardless_of_graph_node(self) -> None:
        service = ApplicationService(root=self.settings.repo_root)
        store = HocRequirementWorkflow(self.settings).store
        snapshot = build_profile_snapshot(project_profile_id="typescript_fullstack_v1",
                                          target_remote="local-target", target_base_branch="main")
        command = ApplicationCommand("continue-run", {"run_id": "run_graph"}, runtime_root=self.settings.runtime_root)
        for node in graph.NODES:
            with self.subTest(status=node.status):
                store.write_state({"run_id": "run_graph", "status": node.status,
                                   "profile_snapshot": snapshot.to_dict(), **CURRENT_CONTRACT_PINS})
                with self.assertRaises(HarnessError) as ctx:
                    service.execute(command)
                self.assertEqual(ctx.exception.error_code, "h_api_run_retired")
