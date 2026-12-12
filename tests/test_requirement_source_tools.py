"""Kiểm thử catalog nguồn chỉ đọc và vòng tool của Requirement Refiner."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import unittest

from sdlc_harness.agents.requirements.source_tools import RequirementSourceCatalog
from sdlc_harness.core.errors import HarnessError


class RequirementSourceCatalogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = "Alpha first\nbeta target\nGamma third\nbeta fourth"
        self.entry = {
            "id": "SRC-1",
            "type": "dataset",
            "source_ref": "dataset:test:UC1",
            "locator": "dataset:test:UC1",
            "revision": None,
            "artifact_ref": ".runtime/runs/run_tools/artifacts/use_case_packet_v1.md",
            "fingerprint": "sha256:" + hashlib.sha256(self.text.encode("utf-8")).hexdigest(),
        }

    def catalog(self, *, text: str | None = None) -> RequirementSourceCatalog:
        return RequirementSourceCatalog(
            run_id="run_tools",
            sources=[self.entry],
            source_text_by_id={"SRC-1": self.text if text is None else text},
        )

    def test_list_search_and_read_are_bounded_and_deterministic(self) -> None:
        catalog = self.catalog()

        listed = catalog.list_sources()
        searched = catalog.search(query="BETA", max_results=1)
        read = catalog.read(source_id="SRC-1", start_line=2, line_count=500)

        self.assertEqual(listed["sources"][0]["line_count"], 4)
        self.assertEqual(len(searched["matches"]), 1)
        self.assertTrue(searched["truncated"])
        self.assertEqual(searched["matches"][0]["line_start"], 1)
        self.assertEqual(read["line_start"], 2)
        self.assertEqual(read["line_end"], 4)
        self.assertTrue(read["end_of_source"])

    def test_unknown_source_and_invalid_range_fail_as_structured_results(self) -> None:
        catalog = self.catalog()

        unknown = catalog.read(source_id="SRC-X")
        invalid = catalog.read(source_id="SRC-1", start_line=0)
        invalid_ids = catalog.search(query="beta", source_ids=["SRC-X"])

        self.assertEqual(unknown["error_code"], "requirement_source_not_allowed")
        self.assertEqual(invalid["error_code"], "requirement_source_range_invalid")
        self.assertEqual(invalid_ids["error_code"], "requirement_source_not_allowed")

    def test_catalog_rejects_snapshot_fingerprint_drift(self) -> None:
        with self.assertRaises(HarnessError) as context:
            self.catalog(text=self.text + " changed")
        self.assertEqual(context.exception.error_code, "source_snapshot_corrupted")

    def test_catalog_rejects_empty_source_and_line_larger_than_read_budget(self) -> None:
        for text in ("   ", "x" * 12_001):
            entry = deepcopy(self.entry)
            entry["fingerprint"] = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
            with self.subTest(length=len(text)), self.assertRaises(HarnessError) as context:
                RequirementSourceCatalog(
                    run_id="run_tools",
                    sources=[entry],
                    source_text_by_id={"SRC-1": text},
                )
            self.assertEqual(context.exception.error_code, "requirement_source_catalog_invalid")

    def test_catalog_rejects_incomplete_source_metadata(self) -> None:
        entry = deepcopy(self.entry)
        entry.pop("artifact_ref")
        with self.assertRaises(HarnessError) as context:
            RequirementSourceCatalog(
                run_id="run_tools",
                sources=[entry],
                source_text_by_id={"SRC-1": self.text},
            )
        self.assertEqual(context.exception.error_code, "requirement_source_catalog_invalid")

    def test_catalog_returns_defensive_source_copies(self) -> None:
        catalog = self.catalog()
        sources = catalog.sources
        sources[0]["source_ref"] = "changed"
        self.assertEqual(catalog.sources[0]["source_ref"], "dataset:test:UC1")
