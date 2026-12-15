"""Kiểm thử artifact phân loại GAP của Requirement workflow."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from sdlc_harness.workflows.requirement.gaps import (
    finish_gap_report,
    validate_requirement_gap_report,
)
from sdlc_harness.workflows.requirement.gaps import read_requirement_gap_report, write_requirement_gap_report
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.workflows.requirement.legacy_session import canonical_json_hash
from sdlc_harness.storage.runtime import RuntimeStore


class RequirementGapReportTest(unittest.TestCase):


    def test_canonical_hash_is_stable_across_key_order(self) -> None:
        self.assertEqual(canonical_json_hash({"b": 2, "a": 1}), canonical_json_hash({"a": 1, "b": 2}))

    def test_source_unavailable_is_a_failed_environment_gap(self) -> None:
        report = finish_gap_report(
            candidates=[],
            run_id="run_source_failure",
            error=HarnessError(
                "source_snapshot_corrupted",
                "The immutable source snapshot no longer matches its digest.",
            ),
        )

        self.assertEqual(report["status"], "failed")
        self.assertEqual(len(report["gaps"]), 1)
        gap = report["gaps"][0]
        self.assertEqual(gap["type"], "source_unavailable")
        self.assertEqual(gap["owner"], "environment")
        self.assertEqual(gap["route"], "fail")

    def test_tool_protocol_error_is_not_misclassified_as_a_requirement_gap(self) -> None:
        report = finish_gap_report(
            candidates=[],
            run_id="run_tool_failure",
            error=HarnessError("requirement_source_query_invalid", "Invalid query."),
        )

        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["gaps"], [])

    def test_digest_detects_tampering(self) -> None:
        report = finish_gap_report(run_id="run_tamper", candidates=[], error=HarnessError("source_snapshot_corrupted", "corrupt"))
        report["gaps"][0]["message"] = "tampered"

        with self.assertRaises(HarnessError) as context:
            validate_requirement_gap_report(report, run_id="run_tamper")
        self.assertEqual(context.exception.error_code, "requirement_gap_report_invalid")

    def test_artifact_round_trip_validates_the_report(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = RuntimeStore(repo_root=root, runtime_root=root / ".runtime")
            store.ensure_layout()
            report = finish_gap_report(run_id="run_round_trip", candidates=[], error=HarnessError("source_snapshot_corrupted", "corrupt"))

            artifact_ref = write_requirement_gap_report(
                store=store,
                run_id="run_round_trip",
                report=report,
            )
            restored = read_requirement_gap_report(
                store=store,
                run_id="run_round_trip",
                artifact_ref=artifact_ref,
            )

        self.assertEqual(restored, report)


if __name__ == "__main__":
    unittest.main()
