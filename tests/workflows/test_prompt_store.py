from hashlib import sha256
import json
import shutil

import pytest

from sdlc_harness.core.config import load_settings
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.workflows.prompt_store import (
    PHASE_PROMPT_DIRS, export_version, list_versions, resolve_prompt, save_version, select_version,
)


@pytest.fixture
def prompt(tmp_path, monkeypatch):
    directory = tmp_path / "defaults"
    shutil.copytree(PHASE_PROMPT_DIRS["design"], directory)
    monkeypatch.setitem(PHASE_PROMPT_DIRS, "design", directory)
    source = directory / "design_review_common.md"
    source.write_bytes(b"Review {{REQ_REF}} and {{DESIGN_REF}}.\n")
    return load_settings(root=tmp_path), source


def test_save_select_and_export(prompt):
    settings, source = prompt
    default = source.read_bytes()
    custom = "Đọc {{DESIGN_REF}} rồi {{REQ_REF}}.\r\n".encode()
    folder = settings.runtime_config_path.parent / "prompts" / source.stem
    versions = []
    for number, data in enumerate((custom, custom * 2), 1):
        note = f"draft {number}"
        row = save_version(settings, source.name, data, note)
        assert (folder / f"v{number}.md").read_bytes() == data
        assert row["version"] == number and row["note"] == note and row["created_at"]
        assert row["default_sha256"] == sha256(default).hexdigest()
        assert row["sha256"] == sha256(data).hexdigest()
        versions.append(row)
    assert json.loads((folder / "index.json").read_bytes()) == {"active": None, "versions": versions}
    assert resolve_prompt(settings, "design", source.name) == (default, {"source": "default"})

    select_version(settings, source.name, 2)
    with pytest.raises(HarnessError) as exc:
        select_version(settings, source.name, 3)
    assert exc.value.error_code == "prompt_version_missing"
    assert resolve_prompt(settings, "design", source.name) == (custom * 2, {"source": "custom", "version": 2})
    assert list_versions(settings, source.name) == {
        "active": 2, "versions": versions, "default_sha256": sha256(default).hexdigest(), "default_changed": False,
    }
    select_version(settings, source.name, None)
    assert resolve_prompt(settings, "design", source.name) == (default, {"source": "default"})
    assert export_version(settings, source.name, 1) == source
    assert source.read_bytes() == custom


@pytest.mark.parametrize(("data", "details"), [
    (b"", ["blank", "{{REQ_REF}}", "{{DESIGN_REF}}"]),
    (b" \r\n\t", ["blank"]),
    (b"{{REQ_REF}} {{DESIGN_REF}}\xff", ["UTF-8"]),
    (b"x" * (64 * 1024 + 1), ["64 KiB", "{{REQ_REF}}", "{{DESIGN_REF}}"]),
    (b"{{REQ_REF}}", ["{{DESIGN_REF}}"]),
    (b"{{REQ_REF}} {{DESIGN_REF}} {{EXTRA}}", ["{{EXTRA}}"]),
], ids=["empty", "blank", "encoding", "size", "missing", "extra"])
def test_invalid_prompt_writes_nothing(prompt, data, details):
    settings, source = prompt
    with pytest.raises(HarnessError) as exc:
        save_version(settings, source.name, data)
    assert exc.value.error_code == "prompt_version_invalid"
    assert all(detail in exc.value.message for detail in details)
    assert not (settings.runtime_config_path.parent / "prompts").exists()


def test_unknown_id_and_wrong_phase(prompt):
    settings, source = prompt
    with pytest.raises(HarnessError) as exc:
        save_version(settings, "../defaults/" + source.name, source.read_bytes())
    assert exc.value.error_code == "prompt_unknown"
    with pytest.raises(HarnessError) as exc:
        resolve_prompt(settings, "plan", source.name)
    assert exc.value.error_code == "prompt_unknown"
    assert not (settings.runtime_config_path.parent / "prompts").exists()


def test_changed_default_and_stale_version(prompt):
    settings, source = prompt
    default = source.read_bytes()
    custom = b"Updated: " + default
    save_version(settings, source.name, custom)
    select_version(settings, source.name, 1)
    source.write_bytes(default + b"More detail")
    assert list_versions(settings, source.name)["default_changed"] is True
    assert resolve_prompt(settings, "design", source.name) == (custom, {"source": "custom", "version": 1})
    new_default = default.replace(b"{{REQ_REF}}", b"{{NEW_REF}}")
    source.write_bytes(new_default)
    with pytest.raises(HarnessError) as resolve_error:
        resolve_prompt(settings, "design", source.name)
    with pytest.raises(HarnessError) as export_error:
        export_version(settings, source.name, 1)
    for error in (resolve_error, export_error):
        assert error.value.error_code == "prompt_version_stale"
        assert "{{NEW_REF}}" in error.value.message and "{{REQ_REF}}" in error.value.message
    assert source.read_bytes() == new_default
