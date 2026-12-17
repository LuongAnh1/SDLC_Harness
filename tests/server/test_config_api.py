"""Kiểm thử contract HTTP cho cấu hình runtime của Slice 6."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from sdlc_harness.core.config import load_settings
from sdlc_harness.workflows.prompt_store import PHASE_PROMPT_DIRS
from sdlc_server.http import ApiServerConfig, create_server


class ConfigApiTests(unittest.TestCase):
    def setUp(self) -> None:
        clean_environment = dict(os.environ)
        clean_environment.pop("SDLC_PROJECT_PROFILE", None)
        self.environment = patch.dict(os.environ, clean_environment, clear=True)
        self.environment.start()
        self.temp_dir = TemporaryDirectory()
        self.root = Path(self.temp_dir.name) / "repo"
        self.root.mkdir()
        self.runtime_root = self.root / ".runtime"
        self.token = "slice-6-api-token"
        (self.root / ".env").write_text(
            "SDLC_API_TOKEN=slice-6-api-token\nATLASSIAN_API_TOKEN=hidden-llm-secret\n",
            encoding="utf-8",
        )
        self.server = create_server(
            config=ApiServerConfig(host="127.0.0.1", port=0, token=self.token),
            root=self.root,
            runtime_root=self.runtime_root,
        )
        self.thread = Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        host, port = self.server.server_address
        self.base_url = f"http://{host}:{port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.temp_dir.cleanup()
        self.environment.stop()

    def request(
        self,
        path: str,
        *,
        method: str = "GET",
        body: dict[str, object] | None = None,
        token: str | None = None,
    ) -> tuple[int, dict[str, object]]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        request = Request(f"{self.base_url}{path}", method=method, data=data, headers=headers)
        try:
            response = urlopen(request, timeout=3)
        except HTTPError as exc:
            response = exc
        payload = json.loads(response.read().decode("utf-8"))
        return response.status, payload

    def test_prompt_routes(self) -> None:
        directory = self.root / "defaults"
        directory.mkdir()
        source = directory / "a.md"
        source.write_bytes(b"{{A}}\r\n")
        catalog = "/api/v1/prompts"
        prompt = catalog + "/a.md"
        routes = [
            ("GET", catalog, None), ("GET", prompt, None),
            ("POST", prompt + "/versions", {"text": "v1 {{A}}", "note": "edit"}),
            ("GET", prompt + "/versions/1", None), ("PUT", prompt + "/active", {"version": 1}),
            ("POST", prompt + "/export", {"version": 1}),
        ]
        with patch.dict(PHASE_PROMPT_DIRS, {"requirement": directory}, clear=True):
            for method, path, body in routes:
                with self.subTest(path=path):
                    self.assertEqual(self.request(path, method=method)[0], 401)
                    invalid = self.request(path + "?x=1", method=method, token=self.token)
                    self.assertEqual((invalid[0], invalid[1]["error_code"]), (400, "invalid_query"))
                    status, result = self.request(path, method=method, body=body, token=self.token)
                    self.assertEqual(status, 200, result)
            self.assertEqual(source.read_bytes(), b"v1 {{A}}")
            source.write_bytes(b"{{NEW}}")
            for method, path, body, status, code in [
                ("GET", catalog + "/..%2Fa.md", None, 404, "prompt_unknown"),
                ("GET", prompt + "/versions/9", None, 404, "prompt_version_missing"),
                ("GET", prompt + "/versions/a", None, 404, "prompt_version_missing"),
                ("GET", prompt + "/versions/0", None, 404, "prompt_version_missing"),
                ("PUT", prompt + "/active", {"version": 1}, 409, "prompt_version_stale"),
                ("POST", prompt + "/versions", {"text": "x"}, 400, "prompt_version_invalid"),
                ("POST", prompt + "/versions", {"note": "x"}, 400, "invalid_request"),
                ("POST", prompt + "/export", {"version": 1, "other": 2}, 400, "invalid_request"),
            ]:
                with self.subTest(path=path, code=code):
                    got, result = self.request(path, method=method, body=body, token=self.token)
                    self.assertEqual((got, result["error_code"]), (status, code))

    def test_get_requires_auth_returns_schema_and_never_leaks_secrets(self) -> None:
        status, unauthorized = self.request("/api/v1/config")
        self.assertEqual(status, 401)
        self.assertEqual(unauthorized["error_code"], "unauthorized")

        status, payload = self.request("/api/v1/config", token=self.token)
        self.assertEqual(status, 200)
        self.assertEqual(payload["version"], "runtime_config_v1")
        self.assertEqual(
            [section["id"] for section in payload["sections"]],
            [
                "api",
                "phases",
                "execution",
                "qa_ux",
                "acceptance",
                "target",
                "sync",
            ],
        )
        self.assertNotIn("hidden-llm-secret", json.dumps(payload))
        target_section = next(section for section in payload["sections"] if section["id"] == "target")
        profile_field = next(
            field for field in target_section["fields"] if field["name"] == "SDLC_PROJECT_PROFILE"
        )
        self.assertEqual(profile_field["value"], "typescript_fullstack_v1")
        self.assertEqual(profile_field["source"], "default")
        self.assertEqual(profile_field["options"], ["typescript_fullstack_v1"])
        names = {field["name"] for s in payload["sections"] for field in s["fields"]}
        self.assertFalse({"SDLC_IMPLEMENTATION_VALIDATION_TRIALS", "SDLC_IMPLEMENTATION_VALIDATION_STEP_REVIEW_ENABLED",
                          "SDLC_DESIGNER_LOOP_ENABLED", "SDLC_VERTICAL_TRACE_MODE", "SDLC_DESIGNER_CONTRACT_VERSION",
                          "SDLC_DESIGN_SEMANTIC_REVIEW_MODE"} & names)
        phases = next(s for s in payload["sections"] if s["id"] == "phases")
        design_step_review_field = next(f for f in phases["fields"] if f["name"] == "SDLC_DESIGN_STEP_REVIEW_ENABLED")
        self.assertFalse(design_step_review_field["value"])
        self.assertEqual(design_step_review_field["source"], "default")
        path_field = next(
            field for field in target_section["fields"] if field["name"] == "SDLC_TARGET_REPO_PATH"
        )
        remote_field = next(
            field for field in target_section["fields"] if field["name"] == "SDLC_TARGET_REPO_REMOTE"
        )
        self.assertEqual(path_field["value"], "../SDLC_Target_TypeScript")
        self.assertEqual(path_field["source"], "default")
        self.assertEqual(
            remote_field["value"],
            "https://github.com/LuongAnh1/SDLC_Target_TypeScript.git",
        )
        self.assertEqual(remote_field["source"], "default")

        health_status, health = self.request("/api/v1/health")
        self.assertEqual(health_status, 200)
        self.assertTrue(health["capabilities"]["config_api"])

    def test_put_applies_next_operation_settings_without_creating_operation(self) -> None:
        before = self.server.operation_manager.store.list_operations()
        status, payload = self.request(
            "/api/v1/config",
            method="PUT",
            token=self.token,
            body={
                "values": {
                    "SDLC_HOC_QA_PARALLEL": 6,
                    "SDLC_PROJECT_PROFILE": "typescript_fullstack_v1",
                    "SDLC_SYNC_MODE": "both",
                }
            },
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            payload["mutation"]["changed_keys"],
            ["SDLC_HOC_QA_PARALLEL", "SDLC_PROJECT_PROFILE", "SDLC_SYNC_MODE"],
        )
        settings = load_settings(root=self.root, runtime_root=self.runtime_root)
        self.assertEqual(settings.hoc_qa_parallel, 6)
        self.assertEqual(settings.project_profile_id, "typescript_fullstack_v1")
        self.assertEqual(settings.sync_mode, "both")
        self.assertEqual(self.server.operation_manager.store.list_operations(), before)

    def test_secret_blank_is_keep_and_response_is_masked(self) -> None:
        status, first = self.request(
            "/api/v1/config",
            method="PUT",
            token=self.token,
            body={"values": {"ATLASSIAN_API_TOKEN": "new-sync-secret"}},
        )
        self.assertEqual(status, 200)
        self.assertNotIn("new-sync-secret", json.dumps(first))
        status, kept = self.request(
            "/api/v1/config",
            method="PUT",
            token=self.token,
            body={"values": {"ATLASSIAN_API_TOKEN": ""}},
        )
        self.assertEqual(status, 200)
        self.assertEqual(kept["mutation"]["changed_keys"], [])
        self.assertEqual(load_settings(root=self.root, runtime_root=self.runtime_root).atlassian_api_token, "new-sync-secret")

    def test_reset_supports_field_section_and_both(self) -> None:
        self.request(
            "/api/v1/config",
            method="PUT",
            token=self.token,
            body={
                "values": {
                    "SDLC_PHASE_CODEX_MODEL": "model-x",
                    "SDLC_HOC_QA_PARALLEL": 7,
                    "SDLC_PROJECT_PROFILE": "typescript_fullstack_v1",
                }
            },
        )
        status, one = self.request(
            "/api/v1/config/reset",
            method="POST",
            token=self.token,
            body={"keys": ["SDLC_HOC_QA_PARALLEL", "SDLC_PROJECT_PROFILE"]},
        )
        self.assertEqual(status, 200)
        self.assertEqual(
            one["mutation"]["changed_keys"],
            ["SDLC_HOC_QA_PARALLEL", "SDLC_PROJECT_PROFILE"],
        )
        self.assertEqual(
            load_settings(root=self.root, runtime_root=self.runtime_root).project_profile_id,
            "typescript_fullstack_v1",
        )
        status, section = self.request(
            "/api/v1/config/reset",
            method="POST",
            token=self.token,
            body={"section": "phases", "keys": []},
        )
        self.assertEqual(status, 200)
        self.assertEqual(section["mutation"]["changed_keys"], ["SDLC_PHASE_CODEX_MODEL"])

    def test_invalid_read_only_locked_and_busy_mutations_have_stable_statuses(self) -> None:
        cases = [
            ({"UNKNOWN": "x"}, 400, "config_invalid"),
            ({"SDLC_API_HOST": "0.0.0.0"}, 400, "config_read_only"),
            ({"SDLC_HOC_QA_PARALLEL": -1}, 400, "config_invalid"),
            ({"SDLC_PROJECT_PROFILE": "unknown_profile"}, 400, "config_invalid"),
        ]
        for values, expected_status, expected_code in cases:
            status, payload = self.request(
                "/api/v1/config",
                method="PUT",
                token=self.token,
                body={"values": values},
            )
            self.assertEqual((status, payload["error_code"]), (expected_status, expected_code))

        with patch.dict(os.environ, {"SDLC_HOC_QA_PARALLEL": "8"}):
            status, payload = self.request(
                "/api/v1/config",
                method="PUT",
                token=self.token,
                body={"values": {"SDLC_HOC_QA_PARALLEL": 2}},
            )
        self.assertEqual((status, payload["error_code"]), (409, "config_locked"))

        self.server.operation_manager._running_operation_id = "op_test_busy"
        try:
            status, payload = self.request(
                "/api/v1/config/reset",
                method="POST",
                token=self.token,
                body={"section": "phases"},
            )
        finally:
            self.server.operation_manager._running_operation_id = None
        self.assertEqual((status, payload["error_code"]), (409, "config_busy"))

    def test_corrupted_config_returns_generic_contract_with_specific_error_code(self) -> None:
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        (self.runtime_root / "config.json").write_text("{broken", encoding="utf-8")
        status, payload = self.request("/api/v1/config", token=self.token)
        self.assertEqual(status, 500)
        self.assertEqual(payload["error_code"], "config_corrupted")


if __name__ == "__main__":
    unittest.main()
