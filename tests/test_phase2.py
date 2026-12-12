"""Sync and settings contracts for saved design_approval checkpoints."""

from __future__ import annotations
import json
from pathlib import Path
import tempfile
import unittest
from sdlc_harness.core.config import load_settings
from sdlc_harness.sync.atlassian import real_sync_design_checkpoint
from tests._legacy_checkpoint import saved_checkpoint
from sdlc_harness.workflows.run_intake import RunIntake


class CheckpointSyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo_root = Path(__file__).resolve().parents[1]
        self.runtime_root = Path(temp.name) / ".runtime"
        self.settings = self._settings()

    def _settings(self, **overrides):
        return load_settings(root=self.repo_root, runtime_root=self.runtime_root, overrides={
            "SDLC_LLM_MODE": "fake", "SDLC_SYNC_MODE": "mock", "SDLC_DESIGN_REPAIR_LIMIT": "2",
            "SDLC_IMPLEMENTATION_PLAN_REPAIR_LIMIT": "2", **overrides,
        })

    def test_settings_reads_design_repair_limit(self) -> None:
        self.assertEqual(self.settings.design_repair_limit, 2)
        self.assertEqual(self.settings.design_llm_call_budget, 16)
        self.assertEqual(self.settings.designer_partition_action_budget, 12)
        self.assertEqual(self.settings.designer_scenario_repair_action_budget, 4)

    def test_sync_run_resyncs_design_checkpoint(self) -> None:
        approved = saved_checkpoint(self.settings, "design_approval")

        self.assertIn("sync_run", approved["allowed_next_actions"])

        synced = RunIntake(self.settings).sync_run(run_id=str(approved["run_id"]))

        self.assertEqual(synced["run_id"], approved["run_id"])
        self.assertEqual(synced["last_sync"]["phase"], "design_checkpoint")
        self.assertEqual(synced["last_sync"]["status"], "mock_synced")
        self.assertIn("review design", synced["summary_for_user"])

    def test_real_sync_design_writes_jira_and_confluence_targets(self) -> None:
        settings = load_settings(
            root=self.repo_root,
            runtime_root=self.runtime_root,
            overrides={
                "SDLC_LLM_MODE": "fake",
                "SDLC_SYNC_MODE": "real",
                "ATLASSIAN_BASE_URL": "https://example.atlassian.net",
                "ATLASSIAN_EMAIL": "test@example.com",
                "ATLASSIAN_API_TOKEN": "secret",
                "JIRA_SYNC_ENABLED": "1",
                "JIRA_SYNC_ISSUE_KEY": "SDLC-1",
                "CONFLUENCE_SYNC_ENABLED": "1",
                "CONFLUENCE_SYNC_SPACE_ID": "98315",
                "CONFLUENCE_SYNC_PARENT_PAGE_ID": "294923",
            },
        )
        approved = saved_checkpoint(self.settings, "design_approval")
        artifact_paths = {str(key): str(value) for key, value in approved["latest_artifacts"].items()}
        calls: list[tuple[str, str, dict[str, object] | None]] = []

        def fake_request(method: str, url: str, payload: dict[str, object] | None):
            calls.append((method, url, payload))
            if "/comment" in url:
                return {"id": "10002"}
            if url.endswith("/wiki/api/v2/pages"):
                return {"id": "20002", "_links": {"webui": "/spaces/SDLC/pages/20002/Design"}}
            self.fail(f"Unexpected request: {method} {url}")

        result = real_sync_design_checkpoint(
            store=RunIntake(self.settings).store,
            settings=settings,
            run_id=str(approved["run_id"]),
            source_ref=str(approved["source_ref"]),
            artifact_paths=artifact_paths,
            request_json=fake_request,
        )

        self.assertEqual(result["status"], "synced")
        self.assertEqual(result["phase"], "design_checkpoint")
        self.assertEqual([call[0] for call in calls], ["POST", "POST"])
        jira_payload = calls[0][2]
        self.assertIsNotNone(jira_payload)
        self.assertNotIn(
            str(self.runtime_root).replace("\\", "\\\\"),
            json.dumps(jira_payload, ensure_ascii=False),
        )
        self.assertIn("Design review", jira_payload["body"]["content"][0]["content"][0]["text"])
        jira_blocks = jira_payload["body"]["content"]
        self.assertTrue(any(block["type"] == "codeBlock" for block in jira_blocks))
        self.assertTrue(
            any(
                block["type"] == "heading" and block["content"][0]["text"] == "Repository landscape"
                for block in jira_blocks
            )
        )
        self.assertTrue(
            any(
                block["type"] == "heading" and block["content"][0]["text"] == "Diagrams"
                for block in jira_blocks
            )
        )
        confluence_payload = calls[1][2]
        self.assertIsNotNone(confluence_payload)
        confluence_body = confluence_payload["body"]["value"]
        self.assertIn("<h1>SDLC Harness - UC1 - Design Checkpoint</h1>", confluence_body)
        self.assertIn("SDLC-HARNESS-CHECKPOINT::design::dataset_use_case:eTour:UC1", confluence_body)
        self.assertIn("<h2>Phụ lục UML</h2>", confluence_body)
        self.assertIn("<h2>Repository Landscape</h2>", confluence_body)
        self.assertIn("<h3>Class Diagram</h3>", confluence_body)
        self.assertIn("<h3>Sequence Diagram</h3>", confluence_body)
        self.assertIn("<ac:adf-extension>", confluence_body)
        self.assertIn("plantuml-confluence", confluence_body)
        self.assertIn('key="diagram-code"', confluence_body)
        self.assertIn('ac:name="code"', confluence_body)
        self.assertNotIn("<ac:image", confluence_body)
        self.assertIn("@startuml", confluence_body)
        self.assertIn("<h2>Quality Report</h2>", confluence_body)
        report = json.loads((self.repo_root / str(result["report"])).read_text(encoding="utf-8"))
        self.assertEqual(report["version"], "tool_sync_report_v2")
        self.assertEqual(report["phase"], "design_checkpoint")
        self.assertEqual(report["mode"], "real")
        self.assertEqual(report["targets"][0]["operation"], "created")
        self.assertEqual(report["targets"][1]["operation"], "created")
        self.assertNotIn("diagram_images", report["targets"][1])

    def test_real_sync_design_creates_targets_even_when_phase1_report_exists(self) -> None:
        settings = load_settings(
            root=self.repo_root,
            runtime_root=self.runtime_root,
            overrides={
                "SDLC_LLM_MODE": "fake",
                "SDLC_SYNC_MODE": "real",
                "ATLASSIAN_BASE_URL": "https://example.atlassian.net",
                "ATLASSIAN_EMAIL": "test@example.com",
                "ATLASSIAN_API_TOKEN": "secret",
                "JIRA_SYNC_ENABLED": "1",
                "JIRA_SYNC_ISSUE_KEY": "SDLC-1",
                "CONFLUENCE_SYNC_ENABLED": "1",
                "CONFLUENCE_SYNC_SPACE_ID": "98315",
                "CONFLUENCE_SYNC_PARENT_PAGE_ID": "294923",
            },
        )
        approved = saved_checkpoint(self.settings, "design_approval")
        run_id = str(approved["run_id"])
        artifact_paths = {str(key): str(value) for key, value in approved["latest_artifacts"].items()}
        sync_dir = self.runtime_root / "runs" / run_id / "sync"
        (sync_dir / "tool_sync_report_v1.json").write_text(
            json.dumps(
                {
                    "targets": [
                        {"tool": "jira", "status": "synced", "external_id": "10001"},
                        {"tool": "confluence", "status": "synced", "external_id": "20001"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        calls: list[tuple[str, str, dict[str, object] | None]] = []

        def fake_request(method: str, url: str, payload: dict[str, object] | None):
            calls.append((method, url, payload))
            if method == "POST" and "/comment" in url:
                return {"id": "10002"}
            if method == "POST" and url.endswith("/wiki/api/v2/pages"):
                return {"id": "20002", "_links": {"webui": "/spaces/SDLC/pages/20002/Design"}}
            self.fail(f"Unexpected request: {method} {url}")

        result = real_sync_design_checkpoint(
            store=RunIntake(self.settings).store,
            settings=settings,
            run_id=run_id,
            source_ref=str(approved["source_ref"]),
            artifact_paths=artifact_paths,
            request_json=fake_request,
        )

        self.assertEqual(result["status"], "synced")
        self.assertEqual([call[0] for call in calls], ["POST", "POST"])
        report = json.loads((self.repo_root / str(result["report"])).read_text(encoding="utf-8"))
        self.assertEqual(report["targets"][0]["operation"], "created")
        self.assertEqual(report["targets"][1]["operation"], "created")

    def test_real_sync_design_records_partial_failure(self) -> None:
        settings = load_settings(
            root=self.repo_root,
            runtime_root=self.runtime_root,
            overrides={
                "SDLC_LLM_MODE": "fake",
                "SDLC_SYNC_MODE": "real",
                "ATLASSIAN_BASE_URL": "https://example.atlassian.net",
                "ATLASSIAN_EMAIL": "test@example.com",
                "ATLASSIAN_API_TOKEN": "secret",
                "JIRA_SYNC_ENABLED": "1",
                "JIRA_SYNC_ISSUE_KEY": "SDLC-1",
                "CONFLUENCE_SYNC_ENABLED": "1",
                "CONFLUENCE_SYNC_SPACE_ID": "98315",
                "CONFLUENCE_SYNC_PARENT_PAGE_ID": "294923",
            },
        )
        approved = saved_checkpoint(self.settings, "design_approval")
        artifact_paths = {str(key): str(value) for key, value in approved["latest_artifacts"].items()}

        def fake_request(method: str, url: str, payload: dict[str, object] | None):
            if "/comment" in url:
                return {"id": "10002"}
            raise RuntimeError("boom")

        result = real_sync_design_checkpoint(
            store=RunIntake(self.settings).store,
            settings=settings,
            run_id=str(approved["run_id"]),
            source_ref=str(approved["source_ref"]),
            artifact_paths=artifact_paths,
            request_json=fake_request,
        )

        self.assertEqual(result["status"], "partial_failed")
