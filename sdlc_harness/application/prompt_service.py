"""Đọc danh mục và điều khiển kho phiên bản prompt Phase 1–3 cho trang ops."""

from hashlib import sha256
from pathlib import Path
import re

from ..core.config import load_settings
from ..core.errors import HarnessError
from ..workflows import prompt_store as store
from .hoc_read import display_path


def _source(prompt_id):
    if not isinstance(prompt_id, str) or not re.fullmatch(r"[a-z0-9_]+\.md", prompt_id):
        raise HarnessError("prompt_unknown", "Unknown prompt ID.")
    return store._default_path(prompt_id)


def _integer(version):
    if type(version) is not int:
        raise HarnessError("invalid_request", "version must be an integer.")


def _version_info(folder, row, default, digest):
    try:
        data = (folder / f"v{row['version']}.md").read_bytes()
    except FileNotFoundError:
        data = None
    return {**row, "intact": data is not None and sha256(data).hexdigest() == row["sha256"],
            "same_as_default": data is not None and data.replace(b"\r\n", b"\n") == default.replace(b"\r\n", b"\n"),
            "made_from_old_default": row["default_sha256"] != digest,
            "placeholder_errors": store._slot_errors(data or b"", default)}


def _prompt(settings, phase, source, *, detail):
    default = source.read_bytes()
    digest = sha256(default).hexdigest()
    folder = store._folder(settings, source)
    index = store._read_index(folder)
    active = index["active"]
    # The catalog only needs the selected version's content.
    versions = [_version_info(folder, row, default, digest) for row in index["versions"]
                if detail or row["version"] == active]
    changed = any(v["version"] == active and v["made_from_old_default"] and not v["same_as_default"] for v in versions)
    result = {"id": source.name, "phase": phase, "default_sha256": digest,
              "placeholders": sorted({s.decode("ascii") for s in store._SLOT.findall(default)}),
              "active": active, "default_changed": changed, "versions": versions if detail else len(index["versions"])}
    if detail:
        result["default_text"] = default.decode("utf-8")
    return result


class PromptService:
    def __init__(self, root, runtime_root, usage):
        self.root = Path(root).resolve()
        self.runtime_root = runtime_root
        self.usage = usage

    def _settings(self):
        return load_settings(root=self.root, runtime_root=self.runtime_root)

    def catalog(self):
        settings = self._settings()
        runs = {}
        for item in self.usage():
            runs.setdefault(item["id"], set()).add(item["run_id"])
        prompts = []
        for phase, directory in store.PHASE_PROMPT_DIRS.items():
            for source in sorted(directory.glob("*.md")):
                if source.is_file() and re.fullmatch(r"[a-z0-9_]+\.md", source.name):
                    row = _prompt(settings, phase, source, detail=False)
                    prompts.append({**row, "used_by": len(runs.get(source.name, ()))})
        return {"store": display_path(self.root, settings.runtime_config_path.parent / "prompts"), "prompts": prompts}

    def _detail(self, settings, source):
        phase = next(k for k, directory in store.PHASE_PROMPT_DIRS.items() if directory == source.parent)
        result = _prompt(settings, phase, source, detail=True)
        versions = {(v["version"], v["sha256"]) for v in result["versions"] if v["intact"]}
        usage = []
        for row in self.usage():
            if row["id"] == source.name:
                if (row["version"], row["sha256"]) in versions:
                    matches = "store_version"
                elif row["sha256"] == result["default_sha256"]:
                    matches = "current_default"
                else:
                    matches = "other"
                usage.append({**row, "matches": matches})
        return {**result, "usage": usage}

    def detail(self, prompt_id):
        return self._detail(self._settings(), _source(prompt_id))

    def version_text(self, prompt_id, version):
        folder = store._folder(self._settings(), _source(prompt_id))
        _integer(version)
        store._version(store._read_index(folder), version)
        try:
            text = (folder / f"v{version}.md").read_bytes().decode("utf-8")
        except FileNotFoundError:
            raise HarnessError("prompt_version_missing", "Saved prompt file is missing.") from None
        except UnicodeDecodeError:
            raise HarnessError("prompt_version_invalid", "Saved prompt is not UTF-8.") from None
        return {"version": version, "text": text}

    def save(self, prompt_id, text, note=""):
        settings, source = self._settings(), _source(prompt_id)
        if not isinstance(text, str) or not isinstance(note, str) or len(note) > 500:
            raise HarnessError("invalid_request", "text and note must be strings; note is limited to 500 characters.")
        try:
            data = text.encode("utf-8")
            note.encode("utf-8")
        except UnicodeEncodeError:
            raise HarnessError("prompt_version_invalid", "Prompt and note must be UTF-8.") from None
        row = store.save_version(settings, prompt_id, data, note)
        return {**self._detail(settings, source), "saved": row["version"]}

    def select(self, prompt_id, version):
        settings, source = self._settings(), _source(prompt_id)
        if version is not None:
            _integer(version)
            folder = store._folder(settings, source)
            row = store._version(store._read_index(folder), version)
            try:
                store._checked_data(folder, row, source.read_bytes())
            except FileNotFoundError:
                raise HarnessError("prompt_version_invalid", "Saved prompt file is missing.") from None
        store.select_version(settings, prompt_id, version)
        return self._detail(settings, source)

    def export(self, prompt_id, version):
        settings, source = self._settings(), _source(prompt_id)
        _integer(version)
        if not source.resolve().is_relative_to(self.root):
            raise HarnessError("prompt_unknown", "Default prompt is outside the server repository.")
        try:
            exported = store.export_version(settings, prompt_id, version)
        except FileNotFoundError:
            raise HarnessError("prompt_version_invalid", "Saved prompt file is missing.") from None
        return {**self._detail(settings, source), "exported": exported.relative_to(self.root).as_posix()}
