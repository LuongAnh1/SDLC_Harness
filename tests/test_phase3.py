"""Sync and settings contracts for saved implementation_plan_review checkpoints."""

from __future__ import annotations
import json
from pathlib import Path
import tempfile
import unittest
from sdlc_harness.core.config import load_settings
from sdlc_harness.sync.atlassian import real_sync_implementation_plan_checkpoint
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

    def test_settings_reads_implementation_plan_repair_limit(self) -> None:
        self.assertEqual(self.settings.implementation_plan_repair_limit, 2)
        settings = self._settings(SDLC_IMPLEMENTATION_PLAN_REPAIR_LIMIT="0")

        self.assertEqual(settings.implementation_plan_repair_limit, 0)

    def test_sync_run_resyncs_implementation_plan_checkpoint(self) -> None:
        phase3 = saved_checkpoint(self.settings, "implementation_plan_review")

        synced = RunIntake(self.settings).sync_run(run_id=str(phase3["run_id"]))

        self.assertEqual(synced["run_id"], phase3["run_id"])
        self.assertEqual(synced["last_sync"]["phase"], "implementation_plan_review")
        self.assertEqual(synced["last_sync"]["status"], "mock_synced")
        self.assertIn("implementation plan", synced["summary_for_user"])

    def test_get_status_reads_phase3_state(self) -> None:
        phase3 = saved_checkpoint(self.settings, "implementation_plan_review")

        status = RunIntake(self.settings).get_status(run_id=str(phase3["run_id"]))

        self.assertEqual(status["status"], "waiting_implementation_plan_review")
        self.assertEqual(status["pending_checkpoint"]["type"], "implementation_plan_review")
        self.assertEqual(status["last_sync"]["phase"], "implementation_plan_review")

    def test_real_sync_implementation_plan_writes_jira_and_confluence_targets(self) -> None:
        phase3 = saved_checkpoint(self.settings, "implementation_plan_review")
        settings = self._settings(
            SDLC_SYNC_MODE="real",
            ATLASSIAN_BASE_URL="https://example.atlassian.net",
            ATLASSIAN_EMAIL="test@example.com",
            ATLASSIAN_API_TOKEN="secret",
            JIRA_SYNC_ENABLED="1",
            JIRA_SYNC_ISSUE_KEY="SDLC-1",
            CONFLUENCE_SYNC_ENABLED="1",
            CONFLUENCE_SYNC_SPACE_ID="98315",
            CONFLUENCE_SYNC_PARENT_PAGE_ID="294923",
        )
        artifact_paths = {str(key): str(value) for key, value in phase3["latest_artifacts"].items()}
        calls: list[tuple[str, str, dict[str, object] | None]] = []

        def fake_request(method: str, url: str, payload: dict[str, object] | None):
            calls.append((method, url, payload))
            if url.endswith("/wiki/api/v2/pages"):
                return {"id": "30003", "_links": {"webui": "/spaces/SDLC/pages/30003/Implementation"}}
            if "/comment" in url:
                return {"id": "10003"}
            self.fail(f"Unexpected request: {method} {url}")

        result = real_sync_implementation_plan_checkpoint(
            store=RunIntake(self.settings).store,
            settings=settings,
            run_id=str(phase3["run_id"]),
            source_ref=str(phase3["source_ref"]),
            artifact_paths=artifact_paths,
            request_json=fake_request,
        )

        self.assertEqual(result["status"], "synced")
        self.assertEqual(result["phase"], "implementation_plan_review")
        self.assertEqual([call[0] for call in calls], ["POST", "POST"])
        jira_payload = calls[1][2]
        self.assertIsNotNone(jira_payload)
        self.assertNotIn(
            str(self.runtime_root).replace("\\", "\\\\"),
            json.dumps(jira_payload, ensure_ascii=False),
        )
        confluence_payload = calls[0][2]
        self.assertIsNotNone(confluence_payload)
        confluence_body = confluence_payload["body"]["value"]
        self.assertIn("<h1>SDLC Harness - UC1 - Implementation Plan Checkpoint</h1>", confluence_body)
        self.assertIn(
            "SDLC-HARNESS-CHECKPOINT::implementation_plan::dataset_use_case:eTour:UC1",
            confluence_body,
        )
        self.assertIn("<h2>Decision Needed</h2>", confluence_body)
        self.assertIn("<h2>Execution Steps</h2>", confluence_body)
        self.assertIn("<h2>Code Targets</h2>", confluence_body)
        self.assertIn("<th>Code target</th>", confluence_body)
        self.assertNotIn("target_repo-worktrees", confluence_body)
        self.assertNotIn("<th>Local path</th>", confluence_body)
        self.assertIn("Implement or update methods from the class diagram.", confluence_body)
        self.assertIn("Raw Markdown Artifact", confluence_body)
        self.assertIn('ac:parameter ac:name="language">markdown', confluence_body)
        self.assertIn("Design-to-code mappings", confluence_body)
        self.assertIn("Implementation Plan V5", confluence_body)
        self.assertNotIn("<p>| Design element | Type | Planned code target | Reason | Test intent |</p>", confluence_body)
        jira_payload = calls[1][2]
        self.assertIsNotNone(jira_payload)
        jira_blocks = jira_payload["body"]["content"]
        self.assertIn("Implementation plan review", jira_blocks[0]["content"][0]["text"])
        summary_list = next(block for block in jira_blocks if block["type"] == "bulletList")
        self.assertTrue(
            any(
                "Confluence review page" in item["content"][0]["content"][0]["text"]
                for item in summary_list["content"]
            )
        )

    def test_real_sync_implementation_plan_resync_uses_put(self) -> None:
        phase3 = saved_checkpoint(self.settings, "implementation_plan_review")
        settings = self._settings(
            SDLC_SYNC_MODE="real",
            ATLASSIAN_BASE_URL="https://example.atlassian.net",
            ATLASSIAN_EMAIL="test@example.com",
            ATLASSIAN_API_TOKEN="secret",
            JIRA_SYNC_ENABLED="1",
            JIRA_SYNC_ISSUE_KEY="SDLC-1",
            CONFLUENCE_SYNC_ENABLED="1",
            CONFLUENCE_SYNC_SPACE_ID="98315",
            CONFLUENCE_SYNC_PARENT_PAGE_ID="294923",
        )
        artifact_paths = {str(key): str(value) for key, value in phase3["latest_artifacts"].items()}
        calls: list[tuple[str, str, dict[str, object] | None]] = []

        def fake_request(method: str, url: str, payload: dict[str, object] | None):
            calls.append((method, url, payload))
            if method == "GET" and "/wiki/api/v2/pages/" in url:
                return {"version": {"number": 7}, "_links": {"webui": "/spaces/SDLC/pages/30003/Implementation"}}
            if method == "PUT" and "/wiki/api/v2/pages/" in url:
                return {"id": "30003", "_links": {"webui": "/spaces/SDLC/pages/30003/Implementation"}}
            if method == "PUT" and "/comment/" in url:
                return {"id": "10003"}
            self.fail(f"Unexpected request: {method} {url}")

        store = RunIntake(self.settings).store
        sync_dir = self.runtime_root / "runs" / str(phase3["run_id"]) / "sync"
        (sync_dir / "tool_sync_report_v3.json").write_text(
            json.dumps(
                {
                    "targets": [
                        {"tool": "confluence", "status": "synced", "external_id": "30003"},
                        {"tool": "jira", "status": "synced", "external_id": "10003"},
                    ]
                }
            ),
            encoding="utf-8",
        )

        result = real_sync_implementation_plan_checkpoint(
            store=store,
            settings=settings,
            run_id=str(phase3["run_id"]),
            source_ref=str(phase3["source_ref"]),
            artifact_paths=artifact_paths,
            request_json=fake_request,
        )

        self.assertEqual(result["status"], "synced")
        self.assertEqual([call[0] for call in calls], ["GET", "PUT", "PUT"])

    def test_real_sync_implementation_plan_ignores_phase2_targets(self) -> None:
        phase3 = saved_checkpoint(self.settings, "implementation_plan_review")
        settings = self._settings(
            SDLC_SYNC_MODE="real",
            ATLASSIAN_BASE_URL="https://example.atlassian.net",
            ATLASSIAN_EMAIL="test@example.com",
            ATLASSIAN_API_TOKEN="secret",
            JIRA_SYNC_ENABLED="1",
            JIRA_SYNC_ISSUE_KEY="SDLC-1",
            CONFLUENCE_SYNC_ENABLED="1",
            CONFLUENCE_SYNC_SPACE_ID="98315",
            CONFLUENCE_SYNC_PARENT_PAGE_ID="294923",
        )
        artifact_paths = {str(key): str(value) for key, value in phase3["latest_artifacts"].items()}
        sync_dir = self.runtime_root / "runs" / str(phase3["run_id"]) / "sync"
        (sync_dir / "tool_sync_report_v2.json").write_text(
            json.dumps(
                {
                    "targets": [
                        {"tool": "confluence", "status": "synced", "external_id": "30002"},
                        {"tool": "jira", "status": "synced", "external_id": "10002"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        calls: list[tuple[str, str, dict[str, object] | None]] = []

        def fake_request(method: str, url: str, payload: dict[str, object] | None):
            calls.append((method, url, payload))
            if method == "POST" and url.endswith("/wiki/api/v2/pages"):
                return {"id": "30003", "_links": {"webui": "/spaces/SDLC/pages/30003/Implementation"}}
            if method == "POST" and "/comment" in url:
                return {"id": "10003"}
            self.fail(f"Unexpected request: {method} {url}")

        result = real_sync_implementation_plan_checkpoint(
            store=RunIntake(self.settings).store,
            settings=settings,
            run_id=str(phase3["run_id"]),
            source_ref=str(phase3["source_ref"]),
            artifact_paths=artifact_paths,
            request_json=fake_request,
        )

        self.assertEqual(result["status"], "synced")
        self.assertEqual([call[0] for call in calls], ["POST", "POST"])
        report = json.loads((self.repo_root / str(result["report"])).read_text(encoding="utf-8"))
        self.assertEqual(report["targets"][0]["operation"], "created")
        self.assertEqual(report["targets"][1]["operation"], "created")

    def test_real_sync_implementation_plan_recreates_deleted_jira_comment(self) -> None:
        phase3 = saved_checkpoint(self.settings, "implementation_plan_review")
        settings = self._settings(
            SDLC_SYNC_MODE="real",
            ATLASSIAN_BASE_URL="https://example.atlassian.net",
            ATLASSIAN_EMAIL="test@example.com",
            ATLASSIAN_API_TOKEN="secret",
            JIRA_SYNC_ENABLED="1",
            JIRA_SYNC_ISSUE_KEY="SDLC-1",
            CONFLUENCE_SYNC_ENABLED="1",
            CONFLUENCE_SYNC_SPACE_ID="98315",
            CONFLUENCE_SYNC_PARENT_PAGE_ID="294923",
        )
        artifact_paths = {str(key): str(value) for key, value in phase3["latest_artifacts"].items()}
        sync_dir = self.runtime_root / "runs" / str(phase3["run_id"]) / "sync"
        (sync_dir / "tool_sync_report_v3.json").write_text(
            json.dumps(
                {
                    "targets": [
                        {"tool": "confluence", "status": "synced", "external_id": "30003"},
                        {"tool": "jira", "status": "synced", "external_id": "10003"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        calls: list[tuple[str, str, dict[str, object] | None]] = []

        def fake_request(method: str, url: str, payload: dict[str, object] | None):
            calls.append((method, url, payload))
            if method == "GET" and "/wiki/api/v2/pages/" in url:
                return {"version": {"number": 7}, "_links": {"webui": "/spaces/SDLC/pages/30003/Implementation"}}
            if method == "PUT" and "/wiki/api/v2/pages/" in url:
                return {"id": "30003", "_links": {"webui": "/spaces/SDLC/pages/30003/Implementation"}}
            if method == "PUT" and "/comment/10003" in url:
                raise RuntimeError('Atlassian API HTTP 404: {"errorMessages":["Can not find a comment for the id: 10003."]}')
            if method == "POST" and "/comment" in url:
                return {"id": "10004"}
            self.fail(f"Unexpected request: {method} {url}")

        result = real_sync_implementation_plan_checkpoint(
            store=RunIntake(self.settings).store,
            settings=settings,
            run_id=str(phase3["run_id"]),
            source_ref=str(phase3["source_ref"]),
            artifact_paths=artifact_paths,
            request_json=fake_request,
        )

        self.assertEqual(result["status"], "synced")
        self.assertEqual([call[0] for call in calls], ["GET", "PUT", "PUT", "POST"])
        report = json.loads((self.repo_root / str(result["report"])).read_text(encoding="utf-8"))
        self.assertEqual(report["targets"][1]["operation"], "created")
        self.assertEqual(report["targets"][1]["external_id"], "10004")

    def test_real_sync_implementation_plan_partial_failure_keeps_artifacts(self) -> None:
        phase3 = saved_checkpoint(self.settings, "implementation_plan_review")
        settings = self._settings(
            SDLC_SYNC_MODE="real",
            ATLASSIAN_BASE_URL="https://example.atlassian.net",
            ATLASSIAN_EMAIL="test@example.com",
            ATLASSIAN_API_TOKEN="secret",
            JIRA_SYNC_ENABLED="1",
            JIRA_SYNC_ISSUE_KEY="SDLC-1",
            CONFLUENCE_SYNC_ENABLED="1",
            CONFLUENCE_SYNC_SPACE_ID="98315",
            CONFLUENCE_SYNC_PARENT_PAGE_ID="294923",
        )
        artifact_paths = {str(key): str(value) for key, value in phase3["latest_artifacts"].items()}

        def fake_request(method: str, url: str, payload: dict[str, object] | None):
            if url.endswith("/wiki/api/v2/pages"):
                return {"id": "30003", "_links": {"webui": "/spaces/SDLC/pages/30003/Implementation"}}
            raise RuntimeError("jira unavailable")

        result = real_sync_implementation_plan_checkpoint(
            store=RunIntake(self.settings).store,
            settings=settings,
            run_id=str(phase3["run_id"]),
            source_ref=str(phase3["source_ref"]),
            artifact_paths=artifact_paths,
            request_json=fake_request,
        )

        self.assertEqual(result["status"], "partial_failed")
        self.assertTrue((self.repo_root / str(phase3["latest_artifacts"]["implementation_plan"])).exists())
