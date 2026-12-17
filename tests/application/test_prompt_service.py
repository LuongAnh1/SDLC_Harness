from hashlib import sha256
import json

import pytest

from sdlc_harness.application.hoc_read import HocReadService
from sdlc_harness.application.prompt_service import PromptService
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.workflows.prompt_store import PHASE_PROMPT_DIRS


@pytest.fixture
def prompts(tmp_path, monkeypatch):
    for phase, names in [("requirement", ["z.md", "a.md"]), ("design", ["b.md"]), ("plan", ["c.md"])]:
        directory = tmp_path / phase
        directory.mkdir()
        monkeypatch.setitem(PHASE_PROMPT_DIRS, phase, directory)
        for name in names:
            (directory / name).write_bytes(b"{{Z}} {{A}} {{Z}}\r\n")
    return PromptService(tmp_path, tmp_path / "runtime", lambda: []), tmp_path / "requirement/a.md"


def test_catalog_detail_and_usage_across_roots(prompts, tmp_path):
    service, source = prompts
    default = source.read_bytes()
    custom = "Edited {{A}} {{Z}}\r\n"
    saved = service.save(source.name, custom, "first")
    version = saved["versions"][0]
    assert saved["saved"] == 1 and saved["active"] is None
    assert saved["default_text"] == default.decode()
    assert service.version_text("a.md", 1) == {"version": 1, "text": custom}
    roots = [tmp_path / "one", tmp_path / "two"]
    for location, run_id, phase, digest in [
        (roots[0], "run_a", "requirement", version["sha256"]),
        (roots[0], "run_a", "design", sha256(default).hexdigest()),
        (roots[1], "run_b", "requirement", "other-sha"),
    ]:
        run = location / "runs" / run_id
        artifacts = run / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        (run / "state.json").write_text("{}")
        (artifacts / f"harness_manifest_{phase}_v1.json").write_text(json.dumps(
            {"prompts": [{"id": source.name, "source": "custom", "version": 1, "sha256": digest}]}))
    old = roots[1] / "runs/run_old"
    old.mkdir()
    (old / "state.json").write_text("{}")
    service.usage = HocReadService(tmp_path, roots).prompt_usage
    catalog = service.catalog()
    assert catalog["store"] == "runtime/prompts"
    assert [(p["id"], p["used_by"]) for p in catalog["prompts"]] == [
        ("a.md", 2), ("z.md", 0), ("b.md", 0), ("c.md", 0)]
    assert catalog["prompts"][0]["placeholders"] == ["{{A}}", "{{Z}}"]
    detail = service.detail(source.name)
    assert [(u["root"], u["run_id"], u["phase"], u["matches"]) for u in detail["usage"]] == [
        ("one", "run_a", "requirement", "store_version"), ("one", "run_a", "design", "current_default"),
        ("two", "run_b", "requirement", "other")]


def test_compares_bytes_checks_integrity_and_revalidates_selection(prompts, tmp_path):
    service, source = prompts
    lf = source.read_text(encoding="utf-8")
    assert service.save("a.md", lf)["versions"][0]["same_as_default"]
    service.save("a.md", lf + "edit\n")
    service.select("a.md", 2)
    result = service.export("a.md", 2)
    assert result["exported"] == "requirement/a.md"
    assert result["active"] == 2 and not result["default_changed"]
    assert result["versions"][1]["same_as_default"] and result["versions"][1]["made_from_old_default"]
    source.write_bytes(source.read_bytes() + b"{{NEW}}")
    result = service.detail("a.md")
    assert result["default_changed"] and result["versions"][0]["intact"]
    assert result["versions"][0]["placeholder_errors"] == ["Missing placeholders: {{NEW}}"]
    with pytest.raises(HarnessError) as exc:
        service.select("a.md", 1)
    assert exc.value.error_code == "prompt_version_stale"
    path = tmp_path / "runtime/prompts/a/v1.md"
    path.write_text("modified")
    assert not service.detail("a.md")["versions"][0]["intact"]
    with pytest.raises(HarnessError) as exc:
        service.select("a.md", 1)
    assert exc.value.error_code == "prompt_version_invalid"
    path.unlink()
    assert not service.detail("a.md")["versions"][0]["intact"]
    assert service.select("a.md", None)["active"] is None


@pytest.mark.parametrize("prompt_id", ["../a.md", "X.md", "absent.md"])
def test_rejects_unknown_prompts(prompts, prompt_id):
    with pytest.raises(HarnessError) as exc:
        prompts[0].detail(prompt_id)
    assert exc.value.error_code == "prompt_unknown"


@pytest.mark.parametrize(("method", "args"), [
    ("save", (False,)), ("save", ("ok", None)), ("save", ("ok", "x" * 501)),
    ("select", (True,)), ("version_text", ("1",)), ("export", (None,)),
])
def test_rejects_invalid_types(prompts, method, args):
    with pytest.raises(HarnessError) as exc:
        getattr(prompts[0], method)("a.md", *args)
    assert exc.value.error_code == "invalid_request"
