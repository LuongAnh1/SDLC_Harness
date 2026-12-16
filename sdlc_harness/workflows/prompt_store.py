"""Lưu phiên bản prompt cạnh cấu hình runtime và chọn bản ghim cho run mới."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from ..core.config import Settings
from ..core.errors import HarnessError
from ..storage.locks import RuntimeActionLock
from ..storage.runtime import utc_now_iso

PHASE_PROMPT_DIRS = {
    phase: Path(__file__).resolve().parents[1] / "agents" / phase / "prompts"
    for phase in ("requirement", "design", "plan")
}
_SLOT = re.compile(rb"\{\{[A-Z0-9_]+\}\}")


def _default_path(prompt_id: str, phase: str | None = None) -> Path:
    for key, directory in PHASE_PROMPT_DIRS.items():
        if phase is None or phase == key:
            for path in directory.glob("*.md"):
                if path.name == prompt_id and path.is_file():
                    return path
    raise HarnessError("prompt_unknown", f"Unknown prompt: {prompt_id!r}")


def default_prompt(phase: str, name: str) -> bytes:
    return _default_path(name, phase).read_bytes()


def _folder(settings: Settings, source: Path) -> Path:
    return settings.runtime_config_path.parent / "prompts" / source.stem


def _read_index(folder: Path) -> dict:
    try:
        return json.loads((folder / "index.json").read_bytes())
    except FileNotFoundError:
        return {"active": None, "versions": []}


def _replace(path: Path, data: bytes) -> None:
    temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temp.write_bytes(data)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _write_index(folder: Path, index: dict) -> None:
    _replace(folder / "index.json", (json.dumps(index, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _slot_errors(data: bytes, default: bytes) -> list[str]:
    actual, expected = set(_SLOT.findall(data)), set(_SLOT.findall(default))
    errors = []
    for label, slots in (("Missing", expected - actual), ("Extra", actual - expected)):
        if slots:
            errors.append(f"{label} placeholders: " + b", ".join(sorted(slots)).decode("ascii"))
    return errors


def save_version(settings: Settings, prompt_id: str, data: bytes, note: str = "") -> dict:
    source = _default_path(prompt_id)
    default = source.read_bytes()
    errors = _slot_errors(data, default)
    try:
        if not data.decode("utf-8").strip():
            errors.append("Prompt is blank")
    except UnicodeDecodeError:
        errors.append("Prompt must be UTF-8")
    if len(data) > 64 * 1024:
        errors.append("Prompt exceeds 64 KiB")
    if errors:
        raise HarnessError("prompt_version_invalid", "; ".join(errors))

    folder = _folder(settings, source)
    with RuntimeActionLock(folder.parent / ".lock", run_id=None):
        index = _read_index(folder)
        version = max((row["version"] for row in index["versions"]), default=0) + 1
        folder.mkdir(exist_ok=True)
        # A process may have stopped after creating vN.md but before publishing its index.
        while (folder / f"v{version}.md").exists():
            version += 1
        path = folder / f"v{version}.md"
        with path.open("xb") as handle:
            handle.write(data)
        row = {"version": version, "sha256": sha256(data).hexdigest(), "default_sha256": sha256(default).hexdigest(),
               "note": note, "created_at": utc_now_iso()}
        index["versions"].append(row)
        _write_index(folder, index)
        return row


def _version(index: dict, version: int) -> dict:
    for row in index["versions"]:
        if type(version) is int and row["version"] == version:
            return row
    raise HarnessError("prompt_version_missing", f"Unknown prompt version: {version!r}")


def select_version(settings: Settings, prompt_id: str, version: int | None) -> dict:
    folder = _folder(settings, _default_path(prompt_id))
    with RuntimeActionLock(folder.parent / ".lock", run_id=None):
        index = _read_index(folder)
        if version is not None:
            _version(index, version)
        if index["active"] != version:
            index["active"] = version
            _write_index(folder, index)
        return index


def list_versions(settings: Settings, prompt_id: str) -> dict:
    source = _default_path(prompt_id)
    index = _read_index(_folder(settings, source))
    digest = sha256(source.read_bytes()).hexdigest()
    active = index["active"]
    changed = active is not None and _version(index, active)["default_sha256"] != digest
    return {**index, "default_sha256": digest, "default_changed": changed}


def _checked_data(folder: Path, row: dict, default: bytes) -> bytes:
    path = folder / f"v{row['version']}.md"
    data = path.read_bytes()
    if sha256(data).hexdigest() != row["sha256"]:
        raise HarnessError("prompt_version_invalid", f"Saved prompt checksum differs: {path.name}")
    errors = _slot_errors(data, default)
    if errors:
        raise HarnessError("prompt_version_stale", "; ".join(errors))
    return data


def resolve_prompt(settings: Settings, phase: str, name: str) -> tuple[bytes, dict]:
    source = _default_path(name, phase)
    folder = _folder(settings, source)
    index = _read_index(folder)
    default = source.read_bytes()
    active = index["active"]
    if active is None:
        return default, {"source": "default"}
    data = _checked_data(folder, _version(index, active), default)
    return data, {"source": "custom", "version": active}


def export_version(settings: Settings, prompt_id: str, version: int) -> Path:
    source = _default_path(prompt_id)
    folder = _folder(settings, source)
    row = _version(_read_index(folder), version)
    data = _checked_data(folder, row, source.read_bytes())
    _replace(source, data)
    return source
