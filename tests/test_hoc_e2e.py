"""The integration agent's e2e session with a fake runner and a fake service process (no Docker, no browser)."""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from sdlc_harness.core.errors import HarnessError
from sdlc_harness.profiles import build_verification_stage_policy, get_project_profile
from sdlc_harness.storage.runtime import RuntimeStore
from sdlc_harness.workflows import hoc_e2e as e2e

RUN = "run_20261128_120000_00000003"
POLICY = build_verification_stage_policy(project=get_project_profile("typescript_fullstack_v1"))


@pytest.fixture
def session(tmp_path, monkeypatch):
    store = RuntimeStore(repo_root=tmp_path, runtime_root=tmp_path / "runtime")
    root = tmp_path / "h"
    root.mkdir()
    seen = {"stages": [], "processes": [], "prepared": "passed", "boots": True}

    class Runner:
        def run_harness_stages(self, *, target_path, run_id, verification_policy, stage_ids):
            assert target_path == root and run_id == RUN
            seen["stages"].append(stage_ids)
            return SimpleNamespace(status=seen["prepared"], reason="prepare failed", to_dict=lambda: {})

    class Process:
        def __init__(self, argv, *, cwd, stdout, stderr, env):
            self.env = env
            seen["processes"].append((argv, cwd, env))
            if seen["boots"]:
                Path(env["SDLC_E2E_READY"]).write_text("ready", encoding="utf-8")

        def poll(self):
            return None if seen["boots"] else 1

        def wait(self, timeout):
            assert Path(self.env["SDLC_E2E_STOP"]).exists()
            return 0

    monkeypatch.setattr(e2e, "VerificationRunner", Runner)
    monkeypatch.setattr(e2e, "sandbox_browsers", lambda runtime_root: tmp_path / "browsers")
    monkeypatch.setattr(e2e.shutil, "which", lambda name: "npx-fake")
    monkeypatch.setattr(e2e.subprocess, "Popen", Process)
    return store, root, seen, tmp_path


def test_session_prepares_boots_the_repository_servers_and_cleans_up(session):
    store, root, seen, tmp_path = session
    with e2e.integration_e2e_session(root, store=store, run_id=RUN, verification_policy=POLICY) as env:
        config = (root / e2e.AGENT_CONFIG).read_text(encoding="utf-8")
        assert 'import base from "../../playwright.config"' in config and "webServer: undefined" in config
        assert env["SDLC_E2E_CONFIG"] == e2e.AGENT_CONFIG and env["CI"] == "1"
        assert env["DATABASE_URL"].startswith("postgresql://") and env["PLAYWRIGHT_BROWSERS_PATH"] == str(tmp_path / "browsers")
    assert seen["stages"] == [("database_ready", "migrate_and_seed", "frontend_build")]
    argv, cwd, process_env = seen["processes"][0]
    assert argv == ["npx-fake", "playwright", "test", "--config", "docs/sdlc-local/playwright.hold.config.ts"]
    assert cwd == root and process_env["DATABASE_URL"] == env["DATABASE_URL"]
    assert list((root / "docs/sdlc-local").iterdir()) == []
    assert e2e.e2e_command().endswith("playwright test <spec files> --config " + e2e.AGENT_CONFIG)


def test_a_fresh_database_session_recreates_the_run_database_before_migrations(session, monkeypatch):
    """Owner 2026-11-30 (r4 epoch 4): QA sessions and evidence runs start from migrations and the seed alone; S4's
    sessions keep the database as it is."""

    from sdlc_harness.workflows import hoc_qa_copies

    store, root, seen, _ = session
    recreated = []
    monkeypatch.setattr(hoc_qa_copies, "recreate_database",
                        lambda where, admin: recreated.append((where, admin, list(seen["stages"]))))
    with e2e.integration_e2e_session(root, store=store, run_id=RUN, verification_policy=POLICY, fresh_database=True):
        pass
    assert len(recreated) == 1 and recreated[0][0] == root and recreated[0][1].startswith("postgresql://")
    assert recreated[0][2] == [("database_ready",)]  # the server is up, nothing migrated yet
    assert seen["stages"] == [("database_ready",), ("database_ready", "migrate_and_seed", "frontend_build")]


def test_recreate_database_drops_and_creates_the_run_database_from_the_maintenance_database(tmp_path, monkeypatch):
    from sdlc_harness.workflows import hoc_qa_copies

    calls = []
    monkeypatch.setattr(hoc_qa_copies, "_run_bounded",
                        lambda argv, **kwargs: calls.append((argv, kwargs["env"]["DATABASE_URL"]))
                        or SimpleNamespace(returncode=0, stderr=""))
    hoc_qa_copies.recreate_database(tmp_path, "postgresql://postgres:postgres@127.0.0.1:50233/sdlc_app")
    (argv, url), = calls
    assert argv[-3:] == ["fresh", "postgres", "sdlc_app"] and url.endswith(":50233/postgres")
    assert 'if (action === "fresh") await client.query("CREATE DATABASE " + copy);' in argv[2]


@pytest.mark.parametrize(("prepared", "boots", "message"), [
    ("failed", True, "Preparing the database and web build failed"),
    ("passed", False, "The services did not start"),
])
def test_session_fails_closed_and_leaves_nothing_staged(session, prepared, boots, message):
    store, root, seen, _ = session
    seen.update(prepared=prepared, boots=boots)
    with pytest.raises(HarnessError, match=message) as error:
        with e2e.integration_e2e_session(root, store=store, run_id=RUN, verification_policy=POLICY):
            raise AssertionError("the turn must not start")
    assert error.value.error_code == "hoc_e2e_session_failed"
    assert not (root / e2e.AGENT_CONFIG).exists()


@pytest.mark.skipif(os.name != "nt", reason="the browser copy is for the Windows Codex sandbox")
def test_sandbox_browsers_copies_the_needed_browsers_once(tmp_path, monkeypatch):
    source = tmp_path / "ms-playwright"
    for name in ("chromium_headless_shell-1248", "ffmpeg-1013", "chromium-1248"):
        (source / name).mkdir(parents=True)
        (source / name / "marker.txt").write_text(name, encoding="utf-8")
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(source))
    target = e2e.sandbox_browsers(tmp_path / "runtime")
    assert sorted(path.name for path in target.iterdir()) == ["chromium_headless_shell-1248", "ffmpeg-1013"]
    (target / "ffmpeg-1013" / "marker.txt").write_text("kept", encoding="utf-8")
    e2e.sandbox_browsers(tmp_path / "runtime")
    assert (target / "ffmpeg-1013" / "marker.txt").read_text(encoding="utf-8") == "kept"


@pytest.mark.parametrize(("status", "code", "expected"), [
    ("passed", 0, "passed"),
    ("failed", 1, "failed"),
    ("timedOut", 1, "failed"),
    (None, 0, "not_found"),
    ("skipped", 0, None),
    ("failed", 0, None),
    ("wrong_file", 0, None),
    ("global_error", 1, None),
])
def test_selected_tests_uses_json_report_and_logs_each_call(session, monkeypatch, status, code, expected):
    store, root, seen, _ = session
    report_paths = []

    def run(argv, *, cwd, env, timeout):
        assert argv[:3] == ["npx-fake", "playwright", "test"]
        pattern, line = argv[3].rsplit(":", 1)
        assert line == "7"
        assert re.search(pattern, str(root / "tests/e2e/nested/a[1].spec.ts"))
        assert not re.search(pattern, str(root / "tests/e2e/nested/aX1Y.spec.ts"))
        assert argv[4:] == ["--config", e2e.AGENT_CONFIG, "--reporter=json", "--retries=0", "--pass-with-no-tests"]
        assert env["DATABASE_URL"].startswith("postgresql://") and env["SDLC_E2E_CONFIG"] == e2e.AGENT_CONFIG
        assert cwd == str(root) and timeout > 0
        report = {"config": {"rootDir": str(root / "tests/e2e")}, "errors": [], "suites": []}
        if status == "global_error":
            report["errors"].append({"message": "load failure"})
        elif status:
            spec = {"file": "nested/a[1].spec.ts" if status != "wrong_file" else "unrelated.spec.ts", "line": 7,
                    "tests": [{"expectedStatus": "passed", "results": [{"status": status}]}]}
            report["suites"] = [{"suites": [{"specs": [spec]}]}]
        path = Path(env["PLAYWRIGHT_JSON_OUTPUT_FILE"])
        path.write_text(json.dumps(report), encoding="utf-8")
        report_paths.append(path)
        return SimpleNamespace(returncode=code, stdout="conflicting prose: 1 failed", stderr="")

    monkeypatch.setattr(e2e, "_run_bounded", run)
    tests = [{"path": "tests/e2e/nested/a[1].spec.ts", "line": 7, "level": "ui"}]
    if expected:
        results = e2e.run_selected_tests(root, tests, run_id=RUN, policy=POLICY, store=store)
        assert [result["status"] for result in results] == [expected]
        artifact = store.repo_root / results[0]["log_ref"]
    else:
        with pytest.raises(HarnessError) as error:
            e2e.run_selected_tests(root, tests, run_id=RUN, policy=POLICY, store=store)
        assert error.value.error_code == "hoc_selected_tests_failed"
        artifact, = (store.run_dir(RUN) / "artifacts").glob("hoc_selected_tests_*.json")

    result = json.loads(artifact.read_bytes())
    assert result["tests"][0]["test"] == tests[0]
    assert ("error" in result) == (not expected)
    assert len(seen["processes"]) == len(report_paths) == 1
    assert report_paths[0].parent == root / "docs/sdlc-local"
    assert not report_paths[0].exists()
