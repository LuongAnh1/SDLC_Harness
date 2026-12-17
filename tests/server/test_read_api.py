"""Kiểm thử contract và bảo mật cho HTTP API chỉ đọc của Slice 2."""

from __future__ import annotations

from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import hashlib
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sdlc_harness.application import ApplicationReadService
from sdlc_harness.application.action_specs import ACTION_SPECS
from sdlc_harness.application.read_service import MAX_ARTIFACT_BYTES, _sanitize_value
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.events import EventStore
from sdlc_server.http import ApiServerConfig, create_server
from sdlc_harness.profiles import build_profile_snapshot
from sdlc_harness.storage.runtime import RuntimeStore
from sdlc_harness.workflows.retirement import CURRENT_CONTRACT_PINS

from tests._support import REPO_ROOT


def test_windows_path_mask_preserves_text_after_paths():
    for text, expected in (
        (r"Cannot find D:\foo is broken", "Cannot find <local-path> is broken"),
        (r"D:\Dự án cá nhân\Do_an_II\SDLC_Target_Conduit", "<local-path>"),
        ("D:/Dự án cá nhân/Do_an_II/x.ts:12 failed", "<local-path> failed"),
        (r"see D:\\Dự án cá nhân\\Do_an_II now", "see <local-path> now"),
    ):
        assert _sanitize_value(text, secrets=(), roots=()) == expected


class ReadApiFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.root = REPO_ROOT
        self.temp_dir = TemporaryDirectory()
        self.runtime_root = Path(self.temp_dir.name) / ".runtime"
        self.api_token = "slice-2-test-token"
        self.env = patch.dict(
            os.environ,
            {
                "SDLC_API_TOKEN": self.api_token,
                "ATLASSIAN_API_TOKEN": "slice-2-atlassian-secret",
            },
        )
        self.env.start()
        self.store = RuntimeStore(repo_root=self.root, runtime_root=self.runtime_root)
        self.run_id = "run_20261018_slice2"
        self.artifact_path = self.store.artifact_path(self.run_id, "requirement-model.json")
        self.artifact_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifact_path.write_text(
            json.dumps({"title": "Public requirement", "stable_id": "UC-S2"}),
            encoding="utf-8",
        )
        hidden_path = self.store.artifact_path(self.run_id, "developer-work-packet.json")
        hidden_path.write_text('{"prompt": "private"}', encoding="utf-8")
        self.state = {
            "ok": True,
            "run_id": self.run_id,
            "source_ref": "jira:SDLC-42",
            "requirement_contract_version": "v2",
            **CURRENT_CONTRACT_PINS,
            "requirement_opencode_flow": "markdown_first_v3",
            "created_at": "2026-10-18T01:00:00Z",
            "updated_at": "2026-10-18T02:00:00Z",
            "current_phase": "design_review",
            "status": "waiting_design_approval",
            "latest_artifacts": {
                "requirement_model": str(self.artifact_path),
                "developer_work_packet": str(hidden_path),
            },
            "pending_checkpoint": {"id": "cp-design", "type": "design_approval"},
            "allowed_next_actions": ["approve_checkpoint", "get_status"],
            "last_sync": {
                "status": "success",
                "url": "https://example.atlassian.net/wiki/page",
                "token": self.api_token,
            },
            "last_error": None,
            "quality_reports": {},
            "workspace": {"worktree_path": str(self.root / "private-worktree")},
            "summary_for_user": (
                f"See https://example.test/result at {self.root}; "
                "credential=slice-2-atlassian-secret"
            ),
            "llm": {"mode": "fake", "model": "test"},
            "developer_execution": {},
            "profile_snapshot": build_profile_snapshot(
                project_profile_id="typescript_fullstack_v1",
                target_remote="https://github.com/example/target.git",
                target_base_branch="main",
            ).to_dict(),
        }
        self.store.write_state(self.state)
        self.read_service = ApplicationReadService(root=self.root, runtime_root=self.runtime_root)

    def install_browser_evidence(self) -> tuple[bytes, Path]:
        content = b"\x89PNG\r\n\x1a\nread-api-evidence"
        evidence_dir = self.store.run_dir(self.run_id) / "browser_execution" / "baseline" / "v1" / "evidence"
        evidence_dir.mkdir(parents=True, exist_ok=True)
        image_path = evidence_dir / "V-0__desktop__s00.png"
        image_path.write_bytes(content)
        manifest_path = self.store.write_json_artifact(
            self.run_id,
            "browser_baseline_evidence_manifest_v1.json",
            {
                "schema_version": "browser_evidence_v1",
                "evidence_dir": "browser_execution/baseline/v1/evidence",
                "records": [
                    {
                        "capture_key": "V-0:desktop:s00",
                        "view_id": "V-0",
                        "viewport_id": "desktop",
                        "step": 0,
                        "screenshot": {"file": image_path.name, "sha256": hashlib.sha256(content).hexdigest()},
                    }
                ],
            },
        )
        state = self.store.read_state(self.run_id)
        state["latest_artifacts"]["browser_baseline_evidence_manifest"] = str(manifest_path)
        self.store.write_state(state)
        return content, manifest_path

    def tearDown(self) -> None:
        self.env.stop()
        self.temp_dir.cleanup()


class ApplicationReadServiceTests(ReadApiFixture):
    def test_h_api_projection_requires_persisted_state(self) -> None:
        state = dict(self.state)
        state.pop("requirement_opencode_flow")
        state.update(allowed_next_actions=["approve_checkpoint", "get_status", "sync_run"],
                     summary_for_user="Ready for approval")
        self.store.write_state(state)
        path = self.store.state_path(self.run_id)
        before = path.read_bytes()
        projected = self.read_service.get_run(run_id=self.run_id)
        self.assertEqual(projected["allowed_next_actions"], ["get_status", "sync_run"])
        self.assertIn("retired H-API", projected["summary_for_user"])
        self.assertEqual(path.read_bytes(), before)

        payload = dict(state, run_id="run_missing", latest_artifacts={})
        fallback = self.read_service.public_value(payload)
        self.assertEqual(fallback["allowed_next_actions"], payload["allowed_next_actions"])
        self.assertEqual(fallback["summary_for_user"], payload["summary_for_user"])

    def test_legacy_run_remains_readable_but_hides_retired_actions(self) -> None:
        legacy = dict(self.state)
        legacy.update(
            {
                "run_id": "run_legacy_java",
                "allowed_next_actions": [
                    "approve_checkpoint",
                    "continue_run",
                    "sync_run",
                    "cancel_run",
                    "get_status",
                ],
                "summary_for_user": "Approve this checkpoint.",
            }
        )
        legacy.pop("profile_snapshot")
        self.store.write_state(legacy)

        result = self.read_service.get_run(run_id="run_legacy_java")

        self.assertEqual(result["execution_profile"]["classification"], "legacy_java_v1")
        self.assertEqual(result["allowed_next_actions"], ["sync_run", "get_status"])
        self.assertIn("legacy_java_v1 đã retire", result["summary_for_user"])
        self.assertNotIn("Approve this checkpoint", result["summary_for_user"])

    def test_list_runs_is_sorted_limited_and_does_not_create_missing_storage(self) -> None:
        older_state = dict(self.state)
        older_state.update(
            {
                "run_id": "run_20261018_older",
                "updated_at": "2026-10-18T00:30:00Z",
                "latest_artifacts": {},
            }
        )
        self.store.write_state(older_state)

        result = self.read_service.list_runs(limit=1)

        self.assertEqual(result["count"], 1)
        self.assertEqual(result["runs"][0]["run_id"], self.run_id)

        missing_runtime = Path(self.temp_dir.name) / "missing-runtime"
        empty_service = ApplicationReadService(root=self.root, runtime_root=missing_runtime)
        self.assertEqual(empty_service.list_runs(limit=10)["runs"], [])
        self.assertFalse(missing_runtime.exists())

    def test_get_run_projects_artifact_metadata_and_redacts_private_values(self) -> None:
        result = self.read_service.get_run(run_id=self.run_id)
        encoded = json.dumps(result, ensure_ascii=False)

        metadata = result["latest_artifacts"]
        self.assertEqual(set(metadata), {"requirement_model"})
        self.assertEqual(
            metadata["requirement_model"]["url"],
            f"/api/v1/runs/{self.run_id}/artifacts/requirement_model",
        )
        self.assertEqual(metadata["requirement_model"]["media_type"], "application/json")
        self.assertGreater(metadata["requirement_model"]["size_bytes"], 0)
        self.assertIn("https://example.test/result", encoded)
        self.assertNotIn(str(self.root), encoded)
        self.assertNotIn(self.api_token, encoded)
        self.assertNotIn("slice-2-atlassian-secret", encoded)
        self.assertEqual(result["workspace"]["worktree_path"], "<local-path>")

    def test_get_run_exposes_deferred_requirement_handoff_metadata(self) -> None:
        state = dict(self.state)
        state.update(
            {
                "current_phase": "requirement_review",
                "status": "waiting_requirement_approval",
                "requirement_clarification_policy_version": "clarification_disposition_v1",
                "pending_checkpoint": {
                    "id": "cp-requirement",
                    "type": "requirement_approval",
                    "deferred_to_design_count": 1,
                    "deferred_to_design_question_ids": ["Q-1"],
                },
                "quality_reports": {
                    "requirement_clarification_disposition": {
                        "policy_version": "clarification_disposition_v1",
                        "deferred_to_design_count": 1,
                        "deferred_to_design_question_ids": ["Q-1"],
                    }
                },
            }
        )
        self.store.write_state(state)

        result = self.read_service.get_run(run_id=self.run_id)

        self.assertEqual(result["requirement_clarification_policy_version"], "clarification_disposition_v1")
        self.assertEqual(result["pending_checkpoint"]["deferred_to_design_count"], 1)
        self.assertEqual(result["pending_checkpoint"]["deferred_to_design_question_ids"], ["Q-1"])
        self.assertEqual(
            result["quality_reports"]["requirement_clarification_disposition"]["policy_version"],
            "clarification_disposition_v1",
        )

    def test_run_reads_expose_minimal_profile_metadata_without_target_identity(self) -> None:
        state = dict(self.state)
        state["profile_snapshot"] = build_profile_snapshot(
            project_profile_id="typescript_fullstack_v1",
            target_remote="https://github.com/example/private-target.git",
            target_base_branch="private-main",
        ).to_dict()
        self.store.write_state(state)

        detail = self.read_service.get_run(run_id=self.run_id)
        summary = self.read_service.list_runs(limit=1)["runs"][0]
        encoded = json.dumps({"detail": detail, "summary": summary}, ensure_ascii=False)

        expected = {
            "classification": "profiled",
            "snapshot_version": "profile_snapshot_v2",
            "project_profile_id": "typescript_fullstack_v1",
            "language_profile_id": "typescript_v1",
        }
        self.assertEqual(detail["execution_profile"], expected)
        self.assertEqual(summary["execution_profile"], expected)
        self.assertNotIn("private-target", encoded)
        self.assertNotIn("private-main", encoded)

    def test_read_public_json_artifact(self) -> None:
        result = self.read_service.read_artifact(
            run_id=self.run_id,
            artifact_key="requirement_model",
        )

        self.assertEqual(result["media_type"], "application/json")
        self.assertEqual(result["content"]["stable_id"], "UC-S2")

    def test_browser_evidence_image_requires_a_manifest_capture_key_and_matching_hash(self) -> None:
        content, manifest_path = self.install_browser_evidence()

        result = self.read_service.read_browser_evidence_image(
            run_id=self.run_id,
            manifest_key="browser_baseline_evidence_manifest",
            capture_key="V-0:desktop:s00",
        )
        self.assertEqual((result["media_type"], result["content"]), ("image/png", content))

        with self.assertRaises(HarnessError) as missing:
            self.read_service.read_browser_evidence_image(
                run_id=self.run_id,
                manifest_key="browser_baseline_evidence_manifest",
                capture_key="V-0:mobile:s00",
            )
        self.assertEqual(missing.exception.error_code, "artifact_not_found")

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["records"][0]["screenshot"]["sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(HarnessError) as changed:
            self.read_service.read_browser_evidence_image(
                run_id=self.run_id,
                manifest_key="browser_baseline_evidence_manifest",
                capture_key="V-0:desktop:s00",
            )
        self.assertEqual(changed.exception.error_code, "artifact_corrupted")

    def test_browser_evidence_image_cannot_escape_the_run_directory(self) -> None:
        _, manifest_path = self.install_browser_evidence()
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["evidence_dir"] = "../outside"
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

        with self.assertRaises(HarnessError) as escaped:
            self.read_service.read_browser_evidence_image(
                run_id=self.run_id,
                manifest_key="browser_baseline_evidence_manifest",
                capture_key="V-0:desktop:s00",
            )
        self.assertEqual(escaped.exception.error_code, "artifact_not_found")

    def test_read_repo_landscape_artifact(self) -> None:
        landscape_path = self.store.write_json_artifact(
            self.run_id,
            "repo_landscape_v1.json",
            {
                "schema_version": "repo_landscape_v1",
                "run_id": self.run_id,
                "summary": {"component_count": 5, "blocking_count": 0},
            },
        )
        state = self.store.read_state(self.run_id)
        state["latest_artifacts"]["repo_landscape"] = str(landscape_path)
        self.store.write_state(state)

        detail = self.read_service.get_run(run_id=self.run_id)
        result = self.read_service.read_artifact(
            run_id=self.run_id,
            artifact_key="repo_landscape",
        )

        self.assertIn("repo_landscape", detail["latest_artifacts"])
        self.assertEqual(result["content"]["schema_version"], "repo_landscape_v1")
        self.assertEqual(result["content"]["summary"]["blocking_count"], 0)

    def test_read_l3_design_bundle_artifacts(self) -> None:
        state = self.store.read_state(self.run_id)
        keys = (
            "vertical_design_graph",
            "design_component_view",
            "design_surface_view",
            "design_projection_manifest",
            "design_finding_ledger",
            "vertical_trace_graph",
            "vertical_trace_validation",
        )
        for key in keys:
            path = self.store.write_json_artifact(
                self.run_id,
                f"{key}_v1.json",
                {
                    "schema_version": (
                        "vertical_design_graph_v1"
                        if key == "vertical_design_graph"
                        else ("vertical_trace_graph_v1" if key == "vertical_trace_graph" else f"{key}_v1")
                    )
                },
            )
            state["latest_artifacts"][key] = str(path)
        self.store.write_state(state)

        detail = self.read_service.get_run(run_id=self.run_id)
        self.assertTrue(set(keys).issubset(detail["latest_artifacts"]))
        for key in keys:
            result = self.read_service.read_artifact(run_id=self.run_id, artifact_key=key)
            self.assertIn("schema_version", result["content"])

    def test_read_clarification_policy_shadow_artifact(self) -> None:
        shadow_path = self.store.write_json_artifact(
            self.run_id,
            "requirement_clarification_policy_shadow_v1_r1.json",
            {
                "schema_version": "requirement_clarification_policy_shadow_v1",
                "mode": "shadow",
                "summary": {"would_change_count": 1},
            },
        )
        state = self.store.read_state(self.run_id)
        state["latest_artifacts"]["requirement_clarification_policy_shadow"] = str(shadow_path)
        self.store.write_state(state)

        detail = self.read_service.get_run(run_id=self.run_id)
        result = self.read_service.read_artifact(
            run_id=self.run_id,
            artifact_key="requirement_clarification_policy_shadow",
        )

        self.assertIn("requirement_clarification_policy_shadow", detail["latest_artifacts"])
        self.assertEqual(result["content"]["mode"], "shadow")
        self.assertEqual(result["content"]["summary"]["would_change_count"], 1)

    def test_read_requirement_reasonable_defaults_artifact(self) -> None:
        report_path = self.store.write_json_artifact(
            self.run_id,
            "requirement_reasonable_defaults_v1_r1.json",
            {
                "schema_version": "requirement_reasonable_defaults_v1",
                "summary": {"applied_count": 1, "assumption_ids": ["ASM-1"]},
            },
        )
        state = self.store.read_state(self.run_id)
        state["latest_artifacts"]["requirement_reasonable_defaults"] = str(report_path)
        self.store.write_state(state)

        detail = self.read_service.get_run(run_id=self.run_id)
        result = self.read_service.read_artifact(
            run_id=self.run_id,
            artifact_key="requirement_reasonable_defaults",
        )

        self.assertIn("requirement_reasonable_defaults", detail["latest_artifacts"])
        self.assertEqual(result["content"]["summary"]["applied_count"], 1)
        self.assertEqual(result["content"]["summary"]["assumption_ids"], ["ASM-1"])

    def test_artifact_allowlist_and_run_directory_boundary_are_fail_closed(self) -> None:
        with self.assertRaises(HarnessError) as hidden:
            self.read_service.read_artifact(
                run_id=self.run_id,
                artifact_key="developer_work_packet",
            )
        self.assertEqual(hidden.exception.error_code, "artifact_not_found")

        outside = Path(self.temp_dir.name) / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        state = self.store.read_state(self.run_id)
        state["latest_artifacts"]["test_report"] = str(outside)
        self.store.write_state(state)
        with self.assertRaises(HarnessError) as escaped:
            self.read_service.read_artifact(run_id=self.run_id, artifact_key="test_report")
        self.assertEqual(escaped.exception.error_code, "artifact_not_found")

    def test_oversized_artifact_is_rejected(self) -> None:
        large_path = self.store.artifact_path(self.run_id, "test-report.txt")
        large_path.write_text("x" * (MAX_ARTIFACT_BYTES + 1), encoding="utf-8")
        state = self.store.read_state(self.run_id)
        state["latest_artifacts"]["test_report"] = str(large_path)
        self.store.write_state(state)

        with self.assertRaises(HarnessError) as context:
            self.read_service.read_artifact(run_id=self.run_id, artifact_key="test_report")
        self.assertEqual(context.exception.error_code, "artifact_too_large")

    def test_invalid_identifiers_and_limits_are_rejected(self) -> None:
        for call in (
            lambda: self.read_service.list_runs(limit=0),
            lambda: self.read_service.list_runs(limit=201),
            lambda: self.read_service.get_run(run_id="../outside"),
            lambda: self.read_service.read_artifact(
                run_id=self.run_id,
                artifact_key="../state",
            ),
        ):
            with self.assertRaises(HarnessError):
                call()


class HttpReadApiTests(ReadApiFixture):
    def setUp(self) -> None:
        super().setUp()
        self.server = create_server(
            config=ApiServerConfig(host="127.0.0.1", port=0, token=self.api_token),
            root=self.root,
            runtime_root=self.runtime_root,
            read_service=self.read_service,
        )
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.host, self.port = self.server.server_address
        self.base_url = f"http://{self.host}:{self.port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        super().tearDown()

    def request(
        self,
        path: str,
        *,
        method: str = "GET",
        token: str | None = None,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], object | None]:
        request_headers = dict(headers or {})
        if token is not None:
            request_headers["Authorization"] = f"Bearer {token}"
        request = Request(
            f"{self.base_url}{path}",
            method=method,
            data=data,
            headers=request_headers,
        )
        try:
            response = urlopen(request, timeout=3)
        except HTTPError as exc:
            response = exc
        body = response.read()
        payload = json.loads(body.decode("utf-8")) if body else None
        return response.status, dict(response.headers), payload

    def test_stop_route_requires_token_and_cli_lock(self):
        base = "/api/v1/runs/" + self.run_id

        def stop(mode, reason, token):
            return self.request(base + "/stop", method="POST", token=token,
                                headers={"Content-Type": "application/json"},
                                data=json.dumps({"mode": mode, "reason": reason}).encode())

        self.assertEqual(stop("now", "pause", None)[0], 401)
        for mode, reason in [("later", "x"), ("now", " "), ("after_turn", "x" * 501)]:
            status, _, error = stop(mode, reason, self.api_token)
            self.assertEqual((status, error["error_code"]), (400, "invalid_request"))
        self.assertEqual(stop("after_turn", "x", self.api_token)[2]["error_code"], "run_not_running")
        with self.store.run_lock(self.run_id):
            self.assertEqual(stop("now", "x", self.api_token)[2]["error_code"], "run_process_not_found")
            for reason in ("pause", "changed reason"):
                status, _, body = stop("after_turn", reason, self.api_token)
                self.assertEqual(status, 200)
                self.assertEqual(body["stop_request"]["requested_by"], "owner")
            header = self.request(base + "/hoc", token=self.api_token)[2]
            self.assertIsNone(header["active_process"])
            self.assertEqual(header["stop_request"]["reason"], "changed reason")
            self.assertEqual(header["stop_request"]["version"], "stop_request_v1")

    def test_health_is_unauthenticated_and_declares_slice_capabilities(self) -> None:
        status, headers, payload = self.request("/api/v1/health")

        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["capabilities"]["read_api"])
        self.assertTrue(payload["capabilities"]["write_api"])
        self.assertTrue(payload["capabilities"]["operation_queue"])
        self.assertTrue(payload["capabilities"]["dashboard"])
        self.assertEqual(payload["queue"]["workers"], 1)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertNotIn("Access-Control-Allow-Origin", headers)

    def test_ops_read_routes(self) -> None:
        answer = self.store.artifact_path(self.run_id, "codex_base_ab12_answer.txt")
        answer.write_text("DONE", encoding="utf-8")
        base = f"/api/v1/runs/{self.run_id}"
        routes = [
            ("/api/v1/ops/roots", "roots"), ("/api/v1/ops/runs?limit=1", "runs"),
            (base + "/hoc", "phases"), (base + "/hoc/journal?cursor=0&type=StageStarted&stage=S0&limit=1", "rows"),
            (base + "/hoc/pending", "pending_checkpoint"), (base + "/hoc/turns", "turns"), (base + "/hoc/turns/base_ab12", "answer"),
            (base + "/cost", "total"), (base + "/manifest", "known"), (base + "/files?dir=artifacts", "files"),
            (base + "/config", "known"), (base + "/hoc/stages", "stages"), (base + "/hoc/phases/requirement", "documents"),
            (base + "/hoc/diff?a=state.json&b=state.json", "identical"),
            (base + "/files/state.json", "run_id"),
        ]
        for route, key in routes:
            with self.subTest(route=route):
                self.assertEqual(self.request(route)[0], 401)
                status, _, payload = self.request(route, token=self.api_token)
                self.assertEqual(status, 200)
                self.assertIn(key, payload)
        for path in ("/api/v1/runs/unknown/config", "/api/v1/runs/unknown/hoc/stages", "/api/v1/runs/unknown/hoc/phases/plan", "/api/v1/runs/unknown/hoc/diff?a=state.json&b=state.json",
                     "/api/v1/runs/unknown/hoc/pending", "/api/v1/runs/unknown/hoc", base + "/hoc/turns/missing", base + "/files/artifacts/missing.md"):
            self.assertEqual(self.request(path, token=self.api_token)[0], 404)
        for path in (base + "/hoc/pending?x=1", base + "/config?x=1", base + "/hoc/stages?x=1", base + "/hoc/phases/missing", base + "/hoc/diff?a=state.json",
                     base + "/hoc/diff?a=x&a=y&b=z", base + "/hoc/diff?a=x&b=y&other=z",
                     base + "/files/artifacts/%2e%2e/state.json", base + "/hoc/journal?cursor=-1",
                     base + "/hoc/journal?stage=x&stage=y", "/api/v1/ops/runs?root=unregistered"):
            self.assertEqual(self.request(path, token=self.api_token)[0], 400)

    def test_eval_routes(self) -> None:
        ids = (self.run_id, "other_run")
        for run_id in ids:
            self.store.write_state({**self.state, "run_id": run_id, "use_case": "UC4"})
            self.store.write_json_artifact(run_id, "harness_manifest_requirement_v1.json", {"phase": "requirement"})
        base = "/api/v1/eval"
        compare = base + "/compare?runs=" + ",".join(ids)
        card = f"/api/v1/runs/{self.run_id}/eval"
        for path, key in ((base + "/runs?use_case=UC4", "runs"), (compare, "factors"), (card, "diagnostics")):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 401)
                status, _, data = self.request(path, token=self.api_token)
                self.assertEqual(status, 200)
                self.assertIn(key, data)
        for path, status, code in (
            (base + "/runs?x=1", 400, "invalid_query"),
            (base + "/runs?use_case=x&use_case=y", 400, "invalid_query"),
            (base + "/compare", 400, "invalid_query"), (compare + "&other=1", 400, "invalid_query"),
            (card + "?x=1", 400, "invalid_query"), (base + "/compare?runs=one", 400, "eval_compare_invalid"),
            (base + "/compare?runs=other_run,absent", 404, "run_not_found"),
            ("/api/v1/runs/absent/eval", 404, "run_not_found"),
        ):
            with self.subTest(path=path):
                actual, _, data = self.request(path, token=self.api_token)
                self.assertEqual((actual, data["error_code"]), (status, code))

    def test_ops_reads_runtime_roots_from_startup_config(self) -> None:
        with patch.dict(os.environ, {"SDLC_OPS_RUNTIME_ROOTS": str(self.runtime_root) + ";missing-ops-root"}):
            other = create_server(config=ApiServerConfig(port=0), root=self.root, runtime_root=self.runtime_root)
        try:
            roots = other.hoc_read.roots()["roots"]
            self.assertEqual([r["exists"] for r in roots], [True, False])
            self.assertEqual(roots[1]["root"], "missing-ops-root")
        finally:
            other.server_close()

    def test_all_read_routes_return_public_contracts(self) -> None:
        status, _, runs = self.request("/api/v1/runs?limit=1", token=self.api_token)
        self.assertEqual(status, 200)
        self.assertEqual(runs["runs"][0]["run_id"], self.run_id)

        status, _, run = self.request(
            f"/api/v1/runs/{self.run_id}",
            token=self.api_token,
        )
        self.assertEqual(status, 200)
        self.assertEqual(run["run_id"], self.run_id)

        status, _, artifact = self.request(
            f"/api/v1/runs/{self.run_id}/artifacts/requirement_model",
            token=self.api_token,
        )
        self.assertEqual(status, 200)
        self.assertEqual(artifact["content"]["stable_id"], "UC-S2")

        status, _, snapshot = self.request(
            "/api/v1/dashboard/snapshot?limit=1",
            token=self.api_token,
        )
        self.assertEqual(status, 200)
        self.assertEqual(snapshot["run_count"], 1)
        self.assertEqual(snapshot["operations"], [])

        status, _, schema = self.request(
            "/api/v1/dashboard/schema",
            token=self.api_token,
        )
        self.assertEqual(status, 200)
        self.assertEqual(schema["version"], "dashboard_schema_v1")
        self.assertEqual(set(schema["actions"]), set(ACTION_SPECS))
        self.assertEqual([node["id"] for node in schema["workflow"]["nodes"]], ["requirement", "design", "plan", "execution"])

    def test_browser_evidence_route_returns_png_bytes_and_requires_auth(self) -> None:
        content, _ = self.install_browser_evidence()
        path = (
            f"/api/v1/runs/{self.run_id}/browser-evidence/"
            "browser_baseline_evidence_manifest/V-0%3Adesktop%3As00"
        )
        request = Request(
            f"{self.base_url}{path}",
            headers={"Authorization": f"Bearer {self.api_token}"},
        )
        response = urlopen(request, timeout=3)
        self.assertEqual(response.status, 200)
        self.assertTrue(response.headers["Content-Type"].startswith("image/png"))
        self.assertEqual(response.read(), content)

        status, _, payload = self.request(path)
        self.assertEqual(status, 401)
        self.assertEqual(payload["error_code"], "unauthorized")

    def test_http_status_exposes_profile_ids_without_target_remote_or_branch(self) -> None:
        state = dict(self.state)
        state["profile_snapshot"] = build_profile_snapshot(
            project_profile_id="typescript_fullstack_v1",
            target_remote="https://github.com/example/private-target.git",
            target_base_branch="private-main",
        ).to_dict()
        self.store.write_state(state)

        status, _, run = self.request(
            f"/api/v1/runs/{self.run_id}",
            token=self.api_token,
        )
        encoded = json.dumps(run, ensure_ascii=False)

        self.assertEqual(status, 200)
        self.assertEqual(run["execution_profile"]["classification"], "profiled")
        self.assertEqual(run["execution_profile"]["project_profile_id"], "typescript_fullstack_v1")
        self.assertNotIn("private-target", encoded)
        self.assertNotIn("private-main", encoded)

    def test_dashboard_assets_are_same_origin_public_and_hardened(self) -> None:
        response = urlopen(f"{self.base_url}/", timeout=3)
        html = response.read().decode("utf-8")
        headers = dict(response.headers)
        self.assertEqual(response.status, 200)
        self.assertIn("SDLC OPS", html)
        self.assertIn("/assets/dashboard.js", html)
        self.assertIn("default-src 'self'", headers["Content-Security-Policy"])
        self.assertEqual(headers["X-Frame-Options"], "DENY")

        for path, media_type in (
            ("/assets/dashboard.css", "text/css"),
            ("/assets/dashboard.js", "text/javascript"),
        ):
            asset = urlopen(f"{self.base_url}{path}", timeout=3)
            self.assertEqual(asset.status, 200)
            self.assertTrue(asset.headers["Content-Type"].startswith(media_type))
            self.assertTrue(asset.read())

    def test_run_operations_route_filters_other_runs(self) -> None:
        store = self.server.operation_manager.store
        for index, run_id in enumerate((self.run_id, "run_other"), start=1):
            store.create_operation(
                command="continue_run",
                run_id=run_id,
                requested_by="dashboard:operator",
                sync_mode="mock",
                request_hash="sha256:" + str(index) * 64,
                idempotency_key_hash="sha256:" + str(index + 2) * 64,
            )

        status, _, payload = self.request(
            f"/api/v1/runs/{self.run_id}/operations?limit=10",
            token=self.api_token,
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["run_id"], self.run_id)
        self.assertEqual(len(payload["operations"]), 1)
        self.assertEqual(payload["operations"][0]["run_id"], self.run_id)

    def test_event_route_supports_cursor_limit_auth_and_read_only_behavior(self) -> None:
        EventStore(runtime_root=self.runtime_root).append(
            run_id=self.run_id,
            category="workflow",
            event_type="workflow_state_changed",
            phase="design_review",
            status="waiting_design_approval",
            message="Workflow state changed.",
            data={
                "previous_phase": "design",
                "current_phase": "design_review",
                "previous_status": "running",
                "current_status": "waiting_design_approval",
            },
        )
        event_path = self.runtime_root / "runs" / self.run_id / "events.jsonl"
        before = event_path.read_bytes()
        status, _, payload = self.request(
            f"/api/v1/runs/{self.run_id}/events?after=1&limit=1",
            token=self.api_token,
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["after"], 1)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["next_cursor"], payload["events"][-1]["sequence"])
        self.assertEqual(event_path.read_bytes(), before)

        status, _, unauthorized = self.request(f"/api/v1/runs/{self.run_id}/events")
        self.assertEqual(status, 401)
        self.assertEqual(unauthorized["error_code"], "unauthorized")
        for query in ("after=-1", "after=x", "limit=0", "limit=201", "other=1", "after=1&after=2"):
            status, _, error = self.request(
                f"/api/v1/runs/{self.run_id}/events?{query}",
                token=self.api_token,
            )
            self.assertEqual(status, 400, query)
            self.assertEqual(error["error_code"], "invalid_query")

    def test_auth_is_required_for_non_health_routes(self) -> None:
        status, headers, payload = self.request("/api/v1/runs")
        self.assertEqual(status, 401)
        self.assertEqual(payload["error_code"], "unauthorized")
        self.assertEqual(headers["WWW-Authenticate"], "Bearer")

        status, _, payload = self.request("/api/v1/runs", token="wrong")
        self.assertEqual(status, 401)
        self.assertEqual(payload["error_code"], "unauthorized")

    def test_bad_queries_and_encoded_traversal_return_json_400(self) -> None:
        for path in (
            "/api/v1/runs?limit=zero",
            "/api/v1/runs?limit=1&limit=2",
            f"/api/v1/runs/{self.run_id}/artifacts/%2e%2e",
        ):
            status, _, payload = self.request(path, token=self.api_token)
            self.assertEqual(status, 400, path)
            self.assertFalse(payload["ok"])

    def test_missing_resources_return_json_404(self) -> None:
        for path in (
            "/api/v1/unknown",
            "/api/v1/runs/run_missing",
            f"/api/v1/runs/{self.run_id}/artifacts/test_report",
        ):
            status, _, payload = self.request(path, token=self.api_token)
            self.assertEqual(status, 404, path)
            self.assertFalse(payload["ok"])

    def test_unsupported_methods_return_json_405(self) -> None:
        for method in ("PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"):
            status, _, payload = self.request(
                "/api/v1/runs",
                method=method,
                token=self.api_token,
                data=b"" if method not in {"HEAD"} else None,
            )
            self.assertEqual(status, 405, method)
            if method == "HEAD":
                self.assertIsNone(payload)
            else:
                self.assertEqual(payload["error_code"], "method_not_allowed")

    def test_oversized_request_returns_json_413_without_reading_body(self) -> None:
        connection = HTTPConnection(self.host, self.port, timeout=3)
        connection.request(
            "POST",
            "/api/v1/runs",
            headers={
                "Authorization": f"Bearer {self.api_token}",
                "Content-Length": str(self.server.config.max_request_body_bytes + 1),
            },
        )
        response = connection.getresponse()
        payload = json.loads(response.read().decode("utf-8"))
        connection.close()

        self.assertEqual(response.status, 413)
        self.assertEqual(payload["error_code"], "payload_too_large")

    def test_unhandled_error_returns_generic_json_500(self) -> None:
        original = self.read_service.list_runs

        def fail(*, limit: int) -> dict[str, object]:
            raise RuntimeError("private failure detail")

        self.read_service.list_runs = fail  # type: ignore[method-assign]
        try:
            status, _, payload = self.request("/api/v1/runs", token=self.api_token)
        finally:
            self.read_service.list_runs = original  # type: ignore[method-assign]

        self.assertEqual(status, 500)
        self.assertEqual(payload["error_code"], "internal_error")
        self.assertNotIn("private failure detail", json.dumps(payload))

    def test_read_routes_do_not_mutate_persisted_state(self) -> None:
        state_path = self.store.state_path(self.run_id)
        before = state_path.read_bytes()
        before_mtime = state_path.stat().st_mtime_ns

        for path in (
            "/api/v1/runs",
            f"/api/v1/runs/{self.run_id}",
            f"/api/v1/runs/{self.run_id}/artifacts/requirement_model",
            f"/api/v1/runs/{self.run_id}/events",
            "/api/v1/dashboard/snapshot",
        ):
            status, _, _ = self.request(path, token=self.api_token)
            self.assertEqual(status, 200)

        self.assertEqual(state_path.read_bytes(), before)
        self.assertEqual(state_path.stat().st_mtime_ns, before_mtime)

    def test_server_shutdown_stops_serving_thread(self) -> None:
        self.assertTrue(self.thread.is_alive())
        self.server.shutdown()
        self.thread.join(timeout=3)
        self.assertFalse(self.thread.is_alive())


class ApiServerConfigurationTests(unittest.TestCase):
    def test_loopback_can_run_without_token(self) -> None:
        ApiServerConfig(host="127.0.0.1", port=7788, token="").validate()
        ApiServerConfig(host="::1", port=7788, token="").validate()

    def test_non_loopback_requires_token(self) -> None:
        with self.assertRaises(HarnessError) as context:
            ApiServerConfig(host="0.0.0.0", port=7788, token="").validate()
        self.assertEqual(context.exception.error_code, "api_token_required")


if __name__ == "__main__":
    unittest.main()
