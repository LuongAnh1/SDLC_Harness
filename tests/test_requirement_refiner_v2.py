"""Kiểm thử tinh chỉnh Requirement Model V2 có cấu trúc và ghi artifact."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
import unittest

from sdlc_harness.agents.requirements.refiner_v2 import RequirementModelV2Refiner
from sdlc_harness.agents.requirements.renderer_v2 import (
    render_formal_use_case_v2,
    render_requirement_packet_v2,
)
from sdlc_harness.agents.requirements.projection_v2 import validate_requirement_v2_projections
from sdlc_harness.artifacts import write_requirement_v2_artifacts
from sdlc_harness.core.config import load_settings
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.llm.client import LlmCompletion
from sdlc_harness.llm.step_review import LlmStepReviewRequired
from sdlc_harness.sources.fixtures import UseCaseSource
from sdlc_harness.storage.runtime import RuntimeStore


class ScriptedLlmClient:
    def __init__(self, completions: list[object], *, max_tokens: int = 4096):
        self.completions = list(completions)
        self.settings = SimpleNamespace(llm_structured_max_tokens=max_tokens)
        self.calls: list[dict[str, object]] = []

    def complete_with_metadata(self, **kwargs: object) -> LlmCompletion:
        self.calls.append(dict(kwargs))
        completion = self.completions.pop(0)
        if callable(completion):
            return completion(kwargs)
        assert isinstance(completion, LlmCompletion)
        return completion


class RequirementModelV2RefinerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        root = Path(__file__).resolve().parents[1]
        source_path = root / "fixtures" / "etour" / "UC2.txt"
        cls.source = UseCaseSource(
            dataset="eTour",
            use_case="UC2",
            source_ref="dataset_use_case:eTour:UC2",
            source_path=source_path,
            text=source_path.read_text(encoding="utf-8").strip(),
        )
        cls.payload = json.loads(
            (root / "tests" / "fixtures" / "requirement_v2" / "uc2.json").read_text(encoding="utf-8")
        )

    def completion(
        self,
        payload: dict[str, object] | str,
        *,
        finish_reason: str = "stop",
        usage: dict[str, object] | None = None,
    ) -> LlmCompletion:
        content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        return LlmCompletion(content=content, finish_reason=finish_reason, usage=usage or {})

    def refine(self, *completions: LlmCompletion):
        scripted = [
            self.as_complete(item) if isinstance(item, LlmCompletion) else item
            for item in completions
        ]
        client = ScriptedLlmClient(self.source_actions() + scripted)
        result = RequirementModelV2Refiner(client).refine(
            self.source,
            run_id="run_v2_test",
            source_artifact_ref=".runtime/runs/run_v2_test/artifacts/use_case_packet_v1.md",
        )
        return result, client

    def source_actions(self) -> list[LlmCompletion]:
        return [
            self.completion({"action": "source.list", "arguments": {}, "summary": "list"}),
            self.completion(
                {
                    "action": "source.read",
                    "arguments": {"source_id": "SRC-1", "start_line": 1, "line_count": 200},
                    "summary": "read",
                }
            ),
        ]

    def test_open_questions_without_effective_blocking_get_it_from_python(self) -> None:
        # The prompt no longer asks for effective_blocking; Python must still set it on every question.
        without = deepcopy(self.payload)
        for question in without["open_questions"]:
            question.pop("effective_blocking")

        baseline, _ = self.refine(self.completion(self.payload))
        result, _ = self.refine(self.completion(without))

        self.assertEqual(result.final_report.status, baseline.final_report.status)
        self.assertEqual(
            [question["effective_blocking"] for question in result.model.open_questions],
            [question["effective_blocking"] for question in baseline.model.open_questions],
        )

    def test_step_review_pauses_before_input_and_after_output_without_skipping_action(self) -> None:
        client = ScriptedLlmClient(self.source_actions() + [self.completion(self.payload)])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            run_id = "run_requirement_step_review"
            artifact_ref = ".runtime/runs/run_requirement_step_review/artifacts/use_case_packet_v1.md"

            with self.assertRaises(LlmStepReviewRequired) as input_pause:
                RequirementModelV2Refiner(
                    client,
                    store=store,
                    step_review={"enabled": True, "review_input": True},
                ).refine(
                    self.source,
                    run_id=run_id,
                    source_artifact_ref=artifact_ref,
                )

            self.assertEqual(input_pause.exception.progress["review_stage"], "input")
            self.assertEqual(client.calls, [])
            input_exchange = json.loads(
                (root / str(input_pause.exception.progress["exchange_path"])).read_text(encoding="utf-8")
            )
            self.assertEqual(input_exchange["status"], "input_pending")
            self.assertEqual(input_exchange["raw_completion"], "")

            with self.assertRaises(LlmStepReviewRequired) as output_pause:
                RequirementModelV2Refiner(
                    client,
                    store=store,
                    step_review={
                        "enabled": True,
                        "review_input": True,
                        "call_id": input_pause.exception.progress["call_id"],
                        "decision": "approve",
                    },
                ).refine(
                    self.source,
                    run_id=run_id,
                    source_artifact_ref=artifact_ref,
                    resume=True,
                )

            self.assertEqual(output_pause.exception.progress["review_stage"], "output")
            self.assertEqual(len(client.calls), 1)

            with self.assertRaises(LlmStepReviewRequired) as next_input_pause:
                RequirementModelV2Refiner(
                    client,
                    store=store,
                    step_review={
                        "enabled": True,
                        "review_input": True,
                        "call_id": output_pause.exception.progress["call_id"],
                        "decision": "approve",
                    },
                ).refine(
                    self.source,
                    run_id=run_id,
                    source_artifact_ref=artifact_ref,
                    resume=True,
                )

            self.assertEqual(next_input_pause.exception.progress["review_stage"], "input")
            self.assertIn("requirement-refiner-0002", str(next_input_pause.exception.progress["call_id"]))
            self.assertEqual(len(client.calls), 1)
            journal = json.loads(
                (store.artifact_path(run_id, "requirement_source_journal_v1.json")).read_text(encoding="utf-8")
            )
            self.assertEqual(journal["calls"][0]["action"], "source.list")

    def test_resume_after_completed_refiner_keeps_completed_journal(self) -> None:
        client = ScriptedLlmClient(
            self.source_actions() + [self.as_complete(self.completion(self.payload))]
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            run_id = "run_requirement_completed_resume"
            artifact_ref = (
                ".runtime/runs/run_requirement_completed_resume/artifacts/use_case_packet_v1.md"
            )
            refiner = RequirementModelV2Refiner(client, store=store)

            first = refiner.refine(
                self.source,
                run_id=run_id,
                source_artifact_ref=artifact_ref,
            )
            call_count = len(client.calls)
            resumed = refiner.refine(
                self.source,
                run_id=run_id,
                source_artifact_ref=artifact_ref,
                resume=True,
            )

            self.assertEqual(resumed.model.to_dict(), first.model.to_dict())
            self.assertEqual(len(client.calls), call_count)
            journal = json.loads(
                store.artifact_path(run_id, "requirement_source_journal_v1.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(journal["status"], "completed")

    def test_refiner_selects_list_navigation_and_synthesis_profiles(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            settings = load_settings(
                root=root,
                runtime_root=root / ".runtime",
                overrides={
                    "SDLC_PHASE1_REFINER_LIST_MODEL": "list-model",
                    "SDLC_PHASE1_REFINER_NAVIGATION_MODEL": "navigation-model",
                    "SDLC_PHASE1_REFINER_SYNTHESIS_MODEL": "synthesis-model",
                },
            )
            client = ScriptedLlmClient(
                self.source_actions() + [self.as_complete(self.completion(self.payload))]
            )
            client.settings = settings
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")

            refiner = RequirementModelV2Refiner(client, store=store)
            result = refiner.refine(
                self.source,
                run_id="run_requirement_profiles",
                source_artifact_ref=(
                    ".runtime/runs/run_requirement_profiles/artifacts/use_case_packet_v1.md"
                ),
            )

            self.assertEqual(
                [call["model"] for call in client.calls],
                ["list-model", "navigation-model", "synthesis-model"],
            )
            self.assertEqual(
                [call["reasoning_effort"] for call in client.calls],
                ["none", "low", "high"],
            )
            self.assertEqual(
                [call["max_tokens"] for call in client.calls],
                [2048, 4096, 65536],
            )
            prompts = [str(call["prompt"]) for call in client.calls]
            self.assertNotIn("# Requirement Model V2 Structured Output", prompts[0])
            self.assertIn('{"action":"source.list"', prompts[0])
            self.assertNotIn("# Requirement Model V2 Structured Output", prompts[1])
            self.assertIn('{"action":"source.search|source.read"', prompts[1])
            self.assertIn("# Requirement Model V2 Structured Output", prompts[2])
            self.assertIn('{"action":"source.search|source.read|complete"', prompts[2])
            # The model contract must not contradict the action envelope (Conduit UC1: bare models returned).
            self.assertIn('{"action":"complete","arguments":{"requirement_model":{...}}', prompts[2])
            self.assertNotIn("Return exactly one JSON object", prompts[2])
            # Prompt matches the validator: QR may join scenarios, verifies targets are listed, Python binds questions.
            self.assertIn("`POST-*`, `BR-*`, or `QR-*`", prompts[2])
            self.assertIn("never restate a\n  `QR-*` as a `BR-*`", prompts[2])
            self.assertIn("`verifies` may list any requirement IDs", prompts[2])
            self.assertIn("Return every scenario `open_question_refs` as an empty list", prompts[2])
            # Same source boundary as the coverage reviewer: no questions about unmentioned validation or mechanisms.
            self.assertIn("Apply this test only to a decision that the source introduces", prompts[2])
            self.assertIn("how the system stores or compares identities belongs to Design", prompts[2])
            # Conduit UC4 H-r1: a refusal whose request answer the source leaves open was dropped as "UI copy".
            self.assertIn("A refusal is observable to the actor and also at the application's request boundary", prompts[2])
            self.assertIn("The rule about exact UI copy does not cover it", prompts[2])
            self.assertIn("A question's `affects` lists every requirement whose text or pass/fail result", prompts[2])
            # No silent choices inside `explicit` items, and a checklist for overlaps and related records.
            self.assertIn("`explicit` text says no more than its quoted evidence", prompts[2])
            self.assertIn("Check every pair of clauses that can apply to the same situation", prompts[2])
            self.assertIn("names other records related to it, check that the model states", prompts[2])
            self.assertIn("two clauses whose conditions can hold at\n  the same time", prompts[2])
            self.assertNotIn('"effective_blocking"', prompts[2])
            self.assertIn('"key":"stable_key","answer":"User-facing answer"', prompts[2])
            self.assertIn("internal application API or service endpoint", prompts[2])
            self.assertIn(
                "Do not mark `api` as `not_applicable` merely because the source omits",
                prompts[2],
            )
            # Surface requirement_refs are each surface's scope (Design reads them so), not a justifying sample.
            self.assertIn("every scenario-local behavior or acceptance criterion this surface takes part in", prompts[2])
            self.assertIn("a step the actor performs through the interface belongs to `ui`", prompts[2])
            self.assertIn("Never leave an item off a surface to keep an open question away from it", prompts[2])
            self.assertNotIn("criteria that justify it", prompts[2])

            unrelated_model = replace(
                result.model,
                open_questions=[
                    {
                        **question,
                        "affects": [
                            ref for ref in question.get("affects", []) if ref != "AF-1"
                        ],
                    }
                    for question in result.model.open_questions
                ],
            )
            repair_prompt = refiner._action_prompt(
                source=self.source,
                source_count=1,
                history=[
                    {
                        "action": "complete",
                        "result": {
                            "validation_report": {
                                "ok": False,
                                "issues": [],
                                "blocking_question_ids": ["Q-1"],
                            }
                        },
                    }
                ],
                action_index=4,
                repair_base=unrelated_model,
                repair_report={
                    "ok": False,
                    "issues": [
                        {
                            "code": "branch_behavior_without_clarification",
                            "path": "flows.alternatives[0]",
                            "message": "AF-1 is missing steps.",
                            "subject_ref": "AF-1",
                            "missing_fields": ["steps"],
                        }
                    ],
                    "blocking_question_ids": ["Q-1"],
                },
                profile_name="refiner_repair",
            )
            self.assertIn("# Requirement Repair Delta V1", repair_prompt)
            self.assertIn('{"action":"requirement.propose_delta"', repair_prompt)
            self.assertNotIn("# Requirement Model V2 Structured Output", repair_prompt)
            self.assertNotIn('"blocking_question_ids"', repair_prompt)
            state_json = repair_prompt.split("TOOL_STATE_JSON_BEGIN\n", 1)[1].split(
                "\nTOOL_STATE_JSON_END", 1
            )[0]
            repair_state = json.loads(state_json)["repair_context"]
            self.assertNotIn(
                "blocking_question_ids", repair_state["validation_report"]
            )
            self.assertEqual(
                repair_state["repair_targets"],
                [
                    {
                        "issue_code": "branch_behavior_without_clarification",
                        "issue_path": "flows.alternatives[0]",
                        "subject_ref": "AF-1",
                        "missing_fields": ["steps"],
                        "eligible_existing_question_ids": [],
                    }
                ],
            )
            repair_context = {"repair_base": result.model}
            self.assertEqual(
                RequirementModelV2Refiner._profile_name(
                    session={"budgets": {"candidate_remaining": 2}},
                    context=repair_context,
                ),
                "refiner_repair",
            )
            self.assertEqual(
                RequirementModelV2Refiner._profile_name(
                    session={"budgets": {"candidate_remaining": 1}},
                    context=repair_context,
                ),
                "refiner_final_repair",
            )

    def as_complete(self, completion: LlmCompletion) -> LlmCompletion:
        if completion.finish_reason == "length":
            return completion
        try:
            payload = json.loads(completion.content)
        except json.JSONDecodeError:
            return completion
        if isinstance(payload, dict) and "action" not in payload:
            payload = deepcopy(payload)
            for evidence in payload.get("evidence", []) if isinstance(payload.get("evidence"), list) else []:
                if isinstance(evidence, dict):
                    evidence["observation_ref"] = "OBS-1"
            payload = {
                "action": "complete",
                "arguments": {"requirement_model": payload},
                "summary": "complete",
            }
        return LlmCompletion(
            content=json.dumps(payload, ensure_ascii=False),
            finish_reason=completion.finish_reason,
            usage=completion.usage,
        )

    def delta_action(self, operations: list[dict[str, object]]):
        def completion(call: dict[str, object]) -> LlmCompletion:
            prompt = str(call["prompt"])
            raw_state = prompt.split("TOOL_STATE_JSON_BEGIN\n", 1)[1].split(
                "\nTOOL_STATE_JSON_END", 1
            )[0]
            state = json.loads(raw_state)
            repair = state["repair_context"]
            return self.completion(
                {
                    "action": "requirement.propose_delta",
                    "arguments": {
                        "requirement_delta": {
                            "schema_version": "requirement_delta_v1",
                            "base_candidate_sha256": repair["base_candidate_sha256"],
                            "operations": operations,
                        }
                    },
                    "summary": "Apply the bounded validator repair.",
                }
            )

        return completion

    def test_valid_json_is_stamped_by_python_and_keeps_clarification_state(self) -> None:
        payload = deepcopy(self.payload)
        payload["schema_version"] = "hostile"
        payload["revision"] = 999
        payload["run_id"] = "wrong"
        payload["decisions"] = [{"id": "D-pretend"}]
        payload["source"] = {"source_id": "SRC-999", "source_ref": "hostile"}
        payload["provenance_ledger"] = {
            "schema_version": "hostile",
            "sources": [{"id": "SRC-999", "source_ref": "hostile"}],
        }
        for evidence in payload["evidence"]:
            evidence["source_id"] = "SRC-999"
        result, client = self.refine(self.completion(payload, usage={"completion_tokens": 1200}))

        self.assertEqual(result.model.schema_version, "requirement_model_v2")
        self.assertEqual(result.model.revision, 1)
        self.assertEqual(result.model.run_id, "run_v2_test")
        self.assertEqual(result.model.decisions, [])
        self.assertEqual(result.model.source["source_id"], "SRC-1")
        self.assertEqual(result.model.provenance_ledger["schema_version"], "requirement_provenance_v1")
        self.assertEqual(result.model.provenance_ledger["sources"][0]["id"], "SRC-1")
        self.assertTrue(all(item["source_id"] == "SRC-1" for item in result.model.evidence))
        self.assertEqual(result.final_report.status, "clarification_required")
        self.assertFalse(result.repaired)
        self.assertEqual(
            result.model.source["fingerprint"],
            "sha256:" + hashlib.sha256(self.source.text.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(result.attempts[0].usage, {"completion_tokens": 1200})
        self.assertEqual(len(client.calls), 3)
        self.assertTrue(all(call["json_mode"] for call in client.calls))
        self.assertTrue(all(call["max_tokens"] == 4096 for call in client.calls))

    def test_llm_output_may_omit_python_owned_provenance(self) -> None:
        payload = deepcopy(self.payload)
        payload.pop("provenance_ledger")
        payload["source"] = {}
        for evidence in payload["evidence"]:
            evidence.pop("source_id", None)

        result, client = self.refine(self.completion(payload))

        self.assertTrue(result.final_report.ok)
        self.assertEqual(result.model.source["source_id"], "SRC-1")
        self.assertEqual(result.model.provenance_ledger["sources"][0]["id"], "SRC-1")
        self.assertEqual(len(client.calls), 3)

    def test_tool_prompt_explains_scenario_and_surface_question_relationships(self) -> None:
        _, client = self.refine(self.completion(self.payload))
        prompt = str(client.calls[2]["prompt"])
        self.assertIn("scenario-local allowlist", prompt)
        self.assertIn("question's `affects`", prompt)
        self.assertIn("surface's `requirement_refs`", prompt)
        self.assertIn("Never put", prompt)
        self.assertIn("AC-*", prompt)
        self.assertIn("Gap routing before clarification", prompt)
        self.assertIn('category="source_conflict"', prompt)
        self.assertIn("Never ask a human to repair", prompt)

    def test_truncated_action_uses_bounded_action_retry(self) -> None:
        result, client = self.refine(
            self.completion('{"use_case":', finish_reason="length"),
            self.completion(self.payload),
        )
        self.assertFalse(result.repaired)
        self.assertEqual([attempt.purpose for attempt in result.attempts], ["initial"])
        self.assertEqual(len(client.calls), 4)

    def test_unparseable_action_fails_after_bounded_retries(self) -> None:
        client = ScriptedLlmClient(
            self.source_actions()
            + [self.completion("not json"), self.completion("still not json")]
        )
        with self.assertRaises(HarnessError) as context:
            RequirementModelV2Refiner(client, max_action_retries=1).refine(
                self.source,
                run_id="run_v2_test",
                source_artifact_ref="use_case_packet_v1.md",
            )
        self.assertEqual(context.exception.error_code, "requirement_tool_action_invalid")
        self.assertEqual(len(client.calls), 4)

    def test_second_truncated_output_has_stable_error(self) -> None:
        client = ScriptedLlmClient(
            self.source_actions()
            + [
                self.completion('{"action":', finish_reason="length"),
                self.completion('{"action":', finish_reason="length"),
            ]
        )
        with self.assertRaises(HarnessError) as context:
            RequirementModelV2Refiner(client, max_action_retries=1).refine(
                self.source,
                run_id="run_v2_test",
                source_artifact_ref="use_case_packet_v1.md",
            )
        self.assertEqual(context.exception.error_code, "requirement_tool_action_truncated")
        self.assertEqual(len(client.calls), 4)

    def test_grounding_violation_uses_one_validator_repair(self) -> None:
        invalid = deepcopy(self.payload)
        invalid["evidence"][0]["quote"] = "invented evidence"
        result, client = self.refine(self.completion(invalid), self.completion(self.payload))
        self.assertTrue(result.repaired)
        self.assertEqual(result.attempts[1].purpose, "validator_repair")
        self.assertIn("requirement_evidence_observation_invalid", str(client.calls[3]["prompt"]))
        self.assertTrue(result.final_report.ok)
        missing = [
            gap for gap in result.gap_report["gaps"] if gap["type"] == "missing_evidence"
        ]
        self.assertTrue(missing)
        self.assertTrue(all(gap["status"] == "resolved" for gap in missing))

    def test_repair_prompt_explains_acceptance_and_scenario_question_fixes(self) -> None:
        invalid = deepcopy(self.payload)
        scenario = invalid["scenario_contract"]["scenarios"][0]
        scenario["requirement_refs"].append("AC-1")
        scenario["open_question_refs"] = []
        result, client = self.refine(
            self.completion(invalid),
            self.delta_action(
                [
                    {
                        "op": "entity.update",
                        "target_id": "SC-1",
                        "fields": {
                            "requirement_refs": [
                                ref for ref in scenario["requirement_refs"] if ref != "AC-1"
                            ]
                        },
                    }
                ]
            ),
        )
        self.assertTrue(result.repaired)
        repair_prompt = str(client.calls[3]["prompt"])
        self.assertIn("Move every AC-* ID out of scenario.requirement_refs", repair_prompt)
        self.assertIn("scenario.open_question_refs", repair_prompt)
        self.assertIn("Every added open question must be bound in the same delta", repair_prompt)
        self.assertIn("surface.open_question_refs", repair_prompt)
        self.assertIn("Preserve existing question references", repair_prompt)
        self.assertIn("repair_context.repair_targets", repair_prompt)
        self.assertIn("eligible_existing_question_ids", repair_prompt)
        self.assertIn("must appear in the question's `affects` list", repair_prompt)
        self.assertIn("requirement.propose_delta", repair_prompt)
        self.assertIn("Requirement Repair Delta V1", repair_prompt)
        self.assertNotIn("## Required `requirement_model` shape", repair_prompt)

    def test_invalid_question_options_use_bounded_delta_repair(self) -> None:
        invalid = deepcopy(self.payload)
        question = invalid["open_questions"][0]
        question.update(
            {
                "answer_mode": "multiple_choice",
                "options": ["Cancel without saving", "Keep the pending operation"],
                "recommended_option": None,
            }
        )
        result, client = self.refine(
            self.completion(invalid),
            self.delta_action(
                [
                    {
                        "op": "entity.update",
                        "target_id": "Q-1",
                        "fields": {
                            "options": [
                                {
                                    "key": "cancel_without_saving",
                                    "answer": "Cancel without saving",
                                    "implication": "No pending change is committed.",
                                },
                                {
                                    "key": "keep_pending",
                                    "answer": "Keep the pending operation",
                                    "implication": "The operation can be resumed later.",
                                },
                            ]
                        },
                    }
                ]
            ),
        )

        self.assertTrue(result.repaired)
        self.assertTrue(result.final_report.ok)
        repair_prompt = str(client.calls[3]["prompt"])
        self.assertIn("invalid_question_option", repair_prompt)
        self.assertIn('"key":"stable_key","answer":"User-facing answer"', repair_prompt)

    def test_full_model_repair_is_rejected_when_delta_base_exists(self) -> None:
        invalid = deepcopy(self.payload)
        scenario = invalid["scenario_contract"]["scenarios"][0]
        scenario["requirement_refs"].append("AC-1")
        result, client = self.refine(
            self.completion(invalid),
            self.completion(self.payload),
            self.delta_action(
                [
                    {
                        "op": "entity.update",
                        "target_id": "SC-1",
                        "fields": {
                            "requirement_refs": [
                                ref for ref in scenario["requirement_refs"] if ref != "AC-1"
                            ]
                        },
                    }
                ]
            ),
        )

        self.assertTrue(result.final_report.ok)
        self.assertEqual(len(client.calls), 5)
        self.assertIn("requirement_delta_required", str(client.calls[4]["prompt"]))

    def test_applied_delta_is_persisted_and_journal_arguments_are_sanitized(self) -> None:
        invalid = deepcopy(self.payload)
        scenario = invalid["scenario_contract"]["scenarios"][0]
        scenario["requirement_refs"].append("AC-1")
        delta = self.delta_action(
            [
                {
                    "op": "entity.update",
                    "target_id": "SC-1",
                    "fields": {
                        "requirement_refs": [
                            ref for ref in scenario["requirement_refs"] if ref != "AC-1"
                        ]
                    },
                }
            ]
        )
        client = ScriptedLlmClient(
            self.source_actions() + [self.as_complete(self.completion(invalid)), delta]
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            result = RequirementModelV2Refiner(client, store=store).refine(
                self.source,
                run_id="run_v2_test",
                source_artifact_ref=".runtime/runs/run_v2_test/artifacts/use_case_packet_v1.md",
            )
            delta_artifact = json.loads(
                (root / result.delta_artifact_paths[0]).read_text(encoding="utf-8")
            )
            journal = json.loads((root / result.source_journal_path).read_text(encoding="utf-8"))

        self.assertEqual(delta_artifact["status"], "applied")
        self.assertEqual(delta_artifact["delta"]["schema_version"], "requirement_delta_v1")
        delta_call = journal["calls"][-1]
        self.assertEqual(delta_call["action"], "requirement.propose_delta")
        self.assertIn("delta_sha256", delta_call["arguments"])
        self.assertNotIn("requirement_delta", delta_call["arguments"])

    def test_rejected_delta_is_persisted_then_retried_within_action_budget(self) -> None:
        invalid = deepcopy(self.payload)
        scenario = invalid["scenario_contract"]["scenarios"][0]
        scenario["requirement_refs"].append("AC-1")
        rejected_delta = self.delta_action(
            [
                {
                    "op": "entity.update",
                    "target_id": "SC-1",
                    "fields": {"id": "SC-999"},
                }
            ]
        )
        accepted_delta = self.delta_action(
            [
                {
                    "op": "entity.update",
                    "target_id": "SC-1",
                    "fields": {
                        "requirement_refs": [
                            ref for ref in scenario["requirement_refs"] if ref != "AC-1"
                        ]
                    },
                }
            ]
        )
        client = ScriptedLlmClient(
            self.source_actions()
            + [self.as_complete(self.completion(invalid)), rejected_delta, accepted_delta]
        )
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            result = RequirementModelV2Refiner(client, store=store).refine(
                self.source,
                run_id="run_v2_test",
                source_artifact_ref=(
                    ".runtime/runs/run_v2_test/artifacts/use_case_packet_v1.md"
                ),
            )
            rejected_artifact = json.loads(
                (
                    root
                    / ".runtime/runs/run_v2_test/artifacts/requirement_delta_v1_a1.json"
                ).read_text(encoding="utf-8")
            )
            applied_artifact = json.loads(
                (
                    root
                    / ".runtime/runs/run_v2_test/artifacts/requirement_delta_v1_a2.json"
                ).read_text(encoding="utf-8")
            )
            journal = json.loads(
                (
                    root
                    / ".runtime/runs/run_v2_test/artifacts/requirement_source_journal_v1.json"
                ).read_text(encoding="utf-8")
            )

        self.assertTrue(result.final_report.ok)
        self.assertEqual(rejected_artifact["status"], "rejected")
        self.assertEqual(
            rejected_artifact["error"]["error_code"],
            "requirement_delta_policy_violation",
        )
        self.assertEqual(applied_artifact["status"], "applied")
        self.assertEqual(journal["status"], "completed")
        rejected_call, accepted_call = journal["calls"][-2:]
        self.assertEqual(rejected_call["tool_result"]["status"], "rejected")
        self.assertEqual(accepted_call["tool_result"]["status"], "succeeded")
        for delta_call in (rejected_call, accepted_call):
            self.assertEqual(delta_call["action"], "requirement.propose_delta")
            self.assertIn("delta_sha256", delta_call["arguments"])
            self.assertNotIn("requirement_delta", delta_call["arguments"])

    def test_invalid_root_schema_uses_bounded_validator_repair(self) -> None:
        result, _ = self.refine(self.completion({"use_case": {}}), self.completion(self.payload))
        self.assertTrue(result.repaired)
        self.assertEqual(result.attempts[0].parse_status, "schema_failed")
        self.assertEqual(result.attempts[1].purpose, "validator_repair")

    def test_missing_scenario_contract_uses_bounded_validator_repair(self) -> None:
        legacy = deepcopy(self.payload)
        legacy.pop("scenario_contract")
        result, client = self.refine(self.completion(legacy), self.completion(self.payload))
        self.assertTrue(result.repaired)
        self.assertEqual(result.attempts[0].parse_status, "schema_failed")
        self.assertEqual(result.attempts[1].purpose, "validator_repair")
        self.assertIn("scenario_contract", str(client.calls[3]["prompt"]))

    def test_invalid_after_validator_repair_fails_closed(self) -> None:
        invalid = deepcopy(self.payload)
        invalid["evidence"][0]["quote"] = "invented evidence"
        client = ScriptedLlmClient(
            self.source_actions()
            + [self.as_complete(self.completion(invalid)), self.as_complete(self.completion(invalid))]
        )
        with self.assertRaises(HarnessError) as context:
            RequirementModelV2Refiner(client).refine(
                self.source,
                run_id="run_v2_test",
                source_artifact_ref="use_case_packet_v1.md",
            )
        self.assertEqual(context.exception.error_code, "requirement_model_v2_validation_failed")
        self.assertEqual(len(client.calls), 4)

    def test_exception_placement_violations_use_one_bounded_repair(self) -> None:
        invalid = deepcopy(self.payload)
        invalid["flows"]["main"][0]["action"] = "Cancel the operation."
        invalid["postconditions"][0]["text"] = "Connection failure is reported."

        result, client = self.refine(
            self.completion(invalid),
            self.delta_action(
                [
                    {
                        "op": "entity.update",
                        "target_id": "MF-1",
                        "fields": {"action": self.payload["flows"]["main"][0]["action"]},
                    },
                    {
                        "op": "entity.update",
                        "target_id": "POST-1",
                        "fields": {"text": self.payload["postconditions"][0]["text"]},
                    },
                ]
            ),
        )

        self.assertTrue(result.repaired)
        self.assertEqual([attempt.purpose for attempt in result.attempts], ["initial", "validator_repair"])
        repair_prompt = str(client.calls[3]["prompt"])
        self.assertIn("exception_in_main_flow", repair_prompt)
        self.assertIn("exception_in_postcondition", repair_prompt)
        self.assertIn("flows.exceptions", repair_prompt)
        self.assertTrue(result.final_report.ok)

    def test_unapproved_semantic_violation_still_fails_without_repair(self) -> None:
        invalid = deepcopy(self.payload)
        invalid["assumptions"] = [
            {
                "id": "ASM-1",
                "text": "The operator uses a desktop browser.",
                "status": "explicit",
                "evidence_refs": [],
                "open_question_refs": [],
                "reason": "Not confirmed by the source.",
                "affects": [],
            }
        ]
        client = ScriptedLlmClient(self.source_actions() + [self.as_complete(self.completion(invalid))])
        with self.assertRaises(HarnessError) as context:
            RequirementModelV2Refiner(client).refine(
                self.source,
                run_id="run_v2_test",
                source_artifact_ref="use_case_packet_v1.md",
            )
        self.assertEqual(context.exception.error_code, "requirement_model_v2_validation_failed")
        self.assertEqual(len(client.calls), 3)

    def test_projection_validator_detects_modified_output(self) -> None:
        result, _ = self.refine(self.completion(self.payload))
        packet = render_requirement_packet_v2(result.model)
        formal = render_formal_use_case_v2(result.model)
        report = validate_requirement_v2_projections(
            result.model,
            requirement_packet=packet + "changed\n",
            formal_use_case=formal,
        )
        self.assertFalse(report.ok)
        self.assertEqual(len(report.issues), 1)

    def test_artifact_writer_writes_revisioned_bundle(self) -> None:
        result, _ = self.refine(self.completion(self.payload))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            artifacts = write_requirement_v2_artifacts(
                store=store,
                run_id="run_v2_test",
                refinement_result=result,
            )
            self.assertEqual(
                set(artifacts),
                {
                    "requirement_model",
                    "requirement_packet",
                    "formal_use_case",
                    "requirement_validation",
                    "requirement_decisions",
                },
            )
            for relative_path in artifacts.values():
                self.assertTrue((root / relative_path).is_file())
            model = json.loads((root / artifacts["requirement_model"]).read_text(encoding="utf-8"))
            audit = json.loads((root / artifacts["requirement_validation"]).read_text(encoding="utf-8"))
            self.assertEqual(model["validation"]["status"], "clarification_required")
            self.assertTrue(audit["projection_report"]["ok"])
            self.assertEqual(audit["attempts"][0]["max_tokens"], 4096)

    def test_artifact_writer_rejects_run_mismatch_and_invalid_report(self) -> None:
        result, _ = self.refine(self.completion(self.payload))
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            with self.assertRaises(HarnessError) as mismatch:
                write_requirement_v2_artifacts(
                    store=store,
                    run_id="another_run",
                    refinement_result=result,
                )
            self.assertEqual(mismatch.exception.error_code, "requirement_model_v2_validation_failed")

            invalid_report = replace(result.final_report, ok=False, status="invalid")
            with self.assertRaises(HarnessError) as invalid:
                write_requirement_v2_artifacts(
                    store=store,
                    run_id="run_v2_test",
                    refinement_result=replace(result, final_report=invalid_report),
                )
            self.assertEqual(invalid.exception.error_code, "requirement_model_v2_validation_failed")

    def test_repair_guidance_routes_acceptance_ids_and_new_questions_correctly(self) -> None:
        instruction = RequirementModelV2Refiner._repair_instruction(
            {
                "report_dict": {
                    "issues": [
                        {
                            "code": "scenario_coverage_missing",
                            "path": "scenario_contract.scenarios",
                            "message": "Requirement behavior is not covered by a scenario: AC-6.",
                        },
                        {
                            "code": "unknown_without_question",
                            "path": "acceptance_criteria[4]",
                            "message": "Unknown requirement must reference an open question.",
                        },
                    ]
                }
            },
            use_delta=True,
        )

        self.assertIn("AC-* IDs go to scenario.acceptance_refs", instruction)
        self.assertIn("scenario.open_question_refs", instruction)
        self.assertIn("surface", instruction)


if __name__ == "__main__":
    unittest.main()
