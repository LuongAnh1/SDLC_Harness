import hashlib
import shutil
import subprocess

import pytest

from sdlc_harness.core.config import load_settings
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.storage.runtime import RuntimeStore
from sdlc_harness.workflows.manifest import PHASE_PROMPT_DIRS, pinned_prompt, write_phase_manifest
from sdlc_harness.workflows.prompt_store import save_version, select_version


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


def test_manifest_pins_selected_version(tmp_path, monkeypatch):
    defaults = tmp_path / "defaults"
    shutil.copytree(PHASE_PROMPT_DIRS["design"], defaults)
    monkeypatch.setitem(PHASE_PROMPT_DIRS, "design", defaults)
    source = defaults / "design_review_common.md"
    settings = load_settings(root=tmp_path)
    store = RuntimeStore(repo_root=tmp_path, runtime_root=settings.runtime_root)
    custom = b"Custom review.\r\n" + source.read_bytes()
    save_version(settings, source.name, custom)
    select_version(settings, source.name, 1)

    def manifest(run_id):
        return write_phase_manifest(store, settings, run_id, "design", models={}, started_mid_phase=False)

    first = manifest("run_x")
    for row in first["prompts"]:
        pinned = (store.run_dir("run_x") / row["path"]).read_bytes()
        if row["id"] == source.name:
            assert row["source"] == "custom" and row["version"] == 1
            assert pinned == custom
        else:
            assert row["source"] == "default" and "version" not in row
            assert pinned == (defaults / row["id"]).read_bytes()
        assert row["sha256"] == hashlib.sha256(pinned).hexdigest()
    assert {row["id"] for row in first["prompts"]} == {p.name for p in defaults.glob("*.md")}

    source.write_bytes(source.read_bytes() + b" {{NEW}}")
    assert manifest("run_x") == first
    with pytest.raises(HarnessError) as exc:
        manifest("run_y")
    assert exc.value.error_code == "prompt_version_stale"
    assert not store.artifact_path("run_y", "harness_manifest_design_v1.json").exists()
    assert not (store.run_dir("run_y") / "prompts").exists()
