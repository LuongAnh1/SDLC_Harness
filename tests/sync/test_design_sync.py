"""Sync and settings contracts for saved design_approval checkpoints."""

from __future__ import annotations
import json
from pathlib import Path
import tempfile
import unittest
from sdlc_harness.core.config import load_settings
from sdlc_harness.core.errors import HarnessError
from sdlc_sync.atlassian_transport import _find_remote_confluence_checkpoint
from sdlc_sync.atlassian import real_sync_design_checkpoint
from sdlc_sync.command import sync_run
from tests._support import REPO_ROOT
from tests._legacy_checkpoint import saved_checkpoint
from sdlc_harness.workflows.run_intake import RunIntake


class CheckpointSyncTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo_root = REPO_ROOT
        self.runtime_root = Path(temp.name) / ".runtime"
        self.settings = self._settings()

    def _settings(self, **overrides):
        return load_settings(root=self.repo_root, runtime_root=self.runtime_root, overrides={
            "SDLC_SYNC_MODE": "mock",
            **overrides,
        })

    def test_sync_run_resyncs_design_checkpoint(self) -> None:
        approved = saved_checkpoint(self.settings, "design_approval")

        self.assertIn("sync_run", approved["allowed_next_actions"])

        run_id = str(approved["run_id"])
        state = RunIntake(self.settings).store.read_state(run_id)
        synced = sync_run(self.settings, run_id=run_id, state=state)

        self.assertEqual(synced["run_id"], approved["run_id"])
        self.assertEqual(synced["last_sync"]["phase"], "design_checkpoint")
        self.assertEqual(synced["last_sync"]["status"], "mock_synced")
        self.assertIn("review design", synced["summary_for_user"])

    def test_real_sync_design_writes_jira_and_confluence_targets(self) -> None:
        settings = load_settings(
            root=self.repo_root,
            runtime_root=self.runtime_root,
            overrides={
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

    def _remote_settings(self, *, confluence=True):
        return self._settings(
            SDLC_SYNC_MODE="real", ATLASSIAN_BASE_URL="https://example.atlassian.net",
            ATLASSIAN_EMAIL="test@example.com", ATLASSIAN_API_TOKEN="secret",
            JIRA_SYNC_ENABLED="1", JIRA_SYNC_ISSUE_KEY="SDLC-1",
            CONFLUENCE_SYNC_ENABLED="1" if confluence else "0",
            CONFLUENCE_SYNC_SPACE_ID="98315", CONFLUENCE_SYNC_PARENT_PAGE_ID="294923",
        )

    def test_real_sync_recovers_remote_ids_and_resync_keeps_them(self) -> None:
        settings = self._remote_settings()
        approved = saved_checkpoint(self.settings, "design_approval")
        calls: list[tuple[str, str, dict[str, object] | None]] = []

        def fake_request(method: str, url: str, payload: dict[str, object] | None):
            calls.append((method, url, payload))
            if method == "GET" and "/wiki/api/v2/pages?" in url:
                return {"results": [{"id": "20004", "title": "SDLC Harness - SDLC-1 - Design Checkpoint"}]}
            if method == "GET" and url.endswith("/wiki/api/v2/pages/20004"):
                return {"id": "20004", "version": {"number": 3}}
            if method == "PUT" and url.endswith("/wiki/api/v2/pages/20004"):
                return {"id": "20004", "_links": {"webui": "/spaces/SDLC/pages/20004/Design"}}
            if method == "GET" and "/comment?maxResults=100" in url:
                return {
                    "comments": [
                        {
                            "id": "10004",
                            "body": self._adf("SDLC-HARNESS-CHECKPOINT::design::jira_issue:SDLC-1"),
                        }
                    ]
                }
            if method == "PUT" and url.endswith("/comment/10004"):
                return {"id": "10004"}
            self.fail(f"Unexpected request: {method} {url}")

        first = real_sync_design_checkpoint(
            store=RunIntake(self.settings).store,
            settings=settings,
            run_id=approved["run_id"],
            source_ref="jira_issue:SDLC-1",
            artifact_paths=approved["latest_artifacts"],
            request_json=fake_request,
        )
        second = real_sync_design_checkpoint(
            store=RunIntake(self.settings).store,
            settings=settings,
            run_id=approved["run_id"],
            source_ref="jira_issue:SDLC-1",
            artifact_paths=approved["latest_artifacts"],
            request_json=fake_request,
        )

        self.assertEqual(first["status"], "synced")
        self.assertEqual(second["status"], "synced")
        for result in (first, second):
            ids = {target["tool"]: target["external_id"] for target in result["targets"]}
            self.assertEqual(ids["jira"], "10004")
            self.assertEqual(ids["confluence"], "20004")
        self.assertFalse(any(method == "POST" for method, _, _ in calls))
        rendered = json.dumps([payload for _, _, payload in calls if payload], ensure_ascii=False)
        self.assertNotIn(str(self.runtime_root).replace("\\", "\\\\"), rendered)
        self.assertIn("SDLC-HARNESS-CHECKPOINT::design::jira_issue:SDLC-1", rendered)

    def test_ambiguous_remote_checkpoint_fails_closed(self) -> None:
        settings = self._remote_settings(confluence=False)
        approved = saved_checkpoint(self.settings, "design_approval")

        def fake_request(method: str, url: str, payload: dict[str, object] | None):
            self.assertEqual(method, "GET")
            return {
                "comments": [
                    {"id": "1", "body": self._adf("SDLC-HARNESS-CHECKPOINT::design::jira_issue:SDLC-1")},
                    {"id": "2", "body": self._adf("SDLC-HARNESS-CHECKPOINT::design::jira_issue:SDLC-1")},
                ]
            }

        result = real_sync_design_checkpoint(
            store=RunIntake(self.settings).store,
            settings=settings,
            run_id=approved["run_id"],
            source_ref="jira_issue:SDLC-1",
            artifact_paths=approved["latest_artifacts"],
            request_json=fake_request,
        )

        self.assertEqual(result["status"], "failed")
        report = json.loads((self.repo_root / result["report"]).read_text(encoding="utf-8"))
        jira = next(target for target in report["targets"] if target["tool"] == "jira")
        self.assertEqual(jira["error_code"], "remote_sync_ambiguous")

    def test_legacy_confluence_page_is_migrated_only_when_unique(self) -> None:
        settings = self._remote_settings()

        def unique_request(method: str, url: str, payload: dict[str, object] | None):
            if "/wiki/api/v2/pages?" in url:
                return {"results": []}
            return {
                "results": [
                    {
                        "id": "legacy-1",
                        "title": "Design Checkpoint - eTour UC1 - run_old",
                        "body": {"storage": {"value": "Source: jira_issue:SDLC-1"}},
                    }
                ]
            }

        matched = _find_remote_confluence_checkpoint(
            settings,
            unique_request,
            "jira_issue:SDLC-1",
            "design",
        )
        self.assertEqual(matched, "legacy-1")

        def ambiguous_request(method: str, url: str, payload: dict[str, object] | None):
            if "/wiki/api/v2/pages?" in url:
                return {"results": []}
            return {
                "results": [
                    {
                        "id": "legacy-1",
                        "title": "Design Checkpoint - eTour UC1 - run_old",
                        "body": {"storage": {"value": "Source: jira_issue:SDLC-1"}},
                    },
                    {
                        "id": "legacy-2",
                        "title": "Design Checkpoint - eTour UC1 - run_older",
                        "body": {"storage": {"value": "Source: jira_issue:SDLC-1"}},
                    },
                ]
            }

        with self.assertRaises(HarnessError) as context:
            _find_remote_confluence_checkpoint(
                settings,
                ambiguous_request,
                "jira_issue:SDLC-1",
                "design",
            )
        self.assertEqual(context.exception.error_code, "remote_sync_ambiguous")

    def test_legacy_confluence_pages_from_another_source_are_ignored(self) -> None:
        settings = self._remote_settings()

        def request(method: str, url: str, payload: dict[str, object] | None):
            if "/wiki/api/v2/pages?" in url:
                return {"results": []}
            return {
                "results": [
                    {
                        "id": "legacy-1",
                        "title": "Design Checkpoint - eTour UC1 - run_old",
                        "body": {"storage": {"value": "Source: dataset_use_case:eTour:UC1"}},
                    },
                    {
                        "id": "legacy-2",
                        "title": "Design Checkpoint - eTour UC1 - run_older",
                        "body": {"storage": {"value": "Source: dataset_use_case:eTour:UC1"}},
                    },
                ]
            }

        matched = _find_remote_confluence_checkpoint(
            settings,
            request,
            "jira_issue:SDLC-2",
            "design",
        )

        self.assertIsNone(matched)

    @staticmethod
    def _adf(text: str) -> dict[str, object]:
        return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}]}
