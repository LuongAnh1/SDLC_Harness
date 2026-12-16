import hashlib
import shutil
import subprocess

import pytest

from sdlc_harness.core.config import load_settings
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.storage.runtime import RuntimeStore
from sdlc_harness.workflows.manifest import PHASE_PROMPT_DIRS, pinned_prompt, write_phase_manifest


def test_manifest_keeps_first_snapshot(tmp_path, monkeypatch):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init")
    tracked = tmp_path / "tracked"
    tracked.touch()
    git("add", "tracked")
    git("-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-m", "baseline")
    tracked.write_text("changed")
    defaults = tmp_path / "defaults"
    shutil.copytree(PHASE_PROMPT_DIRS["design"], defaults)
    monkeypatch.setitem(PHASE_PROMPT_DIRS, "design", defaults)
    settings = load_settings(root=tmp_path, overrides={
        "SDLC_API_TOKEN": "secret1", "ATLASSIAN_API_TOKEN": "secret2", "SDLC_PHASE_CODEX_MODEL": "custom",
    })
    store = RuntimeStore(repo_root=tmp_path, runtime_root=settings.runtime_root)
    manifest = write_phase_manifest(store, settings, "run_x", "design", models={}, started_mid_phase=True)
    assert len(manifest["harness"]["commit"]) == 40 and manifest["harness"]["dirty"] is True
    assert manifest["started_mid_phase"] is True
    config = manifest["config"]
    assert config["values"]["SDLC_PHASE_CODEX_MODEL"] == "custom"
    assert config["sources"]["SDLC_PHASE_CODEX_MODEL"] == "override"
    for section in config.values():
        assert {"SDLC_API_TOKEN", "ATLASSIAN_API_TOKEN"}.isdisjoint(section)
    assert {row["id"] for row in manifest["prompts"]} == {p.name for p in defaults.glob("*.md")}
    for row in manifest["prompts"]:
        data = (defaults / row["id"]).read_bytes()
        assert (store.run_dir("run_x") / row["path"]).read_bytes() == data
        assert row["sha256"] == hashlib.sha256(data).hexdigest()
        (defaults / row["id"]).write_bytes(b"changed")
    assert write_phase_manifest(store, settings, "run_x", "design", models={}, started_mid_phase=False) == manifest
    for row in manifest["prompts"]:
        assert hashlib.sha256((store.run_dir("run_x") / row["path"]).read_bytes()).hexdigest() == row["sha256"]


def test_non_git_and_missing_pin(tmp_path):
    settings = load_settings(root=tmp_path)
    store = RuntimeStore(repo_root=tmp_path, runtime_root=settings.runtime_root)
    manifest = write_phase_manifest(store, settings, "run_x", "execution", models={}, started_mid_phase=False)
    version = manifest["harness"]
    assert version["commit"] is None and version["dirty"] is None and version["error"]
    with pytest.raises(HarnessError) as error:
        pinned_prompt(store, "run_x", "plan", "hoc_planner.md")
    assert error.value.error_code == "prompt_pin_missing"
