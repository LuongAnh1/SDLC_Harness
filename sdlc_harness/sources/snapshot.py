"""Ghim đầu vào của Requirement để run có thể đọc lại đúng nội dung ban đầu.

Bản JSON lưu văn bản cùng định danh, nguồn gốc và dấu kiểm nội dung. Khi đọc,
Harness đối chiếu đường dẫn với thư mục artifact của run và tính lại dấu kiểm.

    `write_source_snapshot_v2` → `write_json_immutable`
    `load_source_snapshot_v2` → `_fingerprint` → `UseCaseSource`
    `write_use_case_packet` → bản Markdown của use case để đối chiếu"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any

from ..core.errors import HarnessError
from ..storage.runtime import RuntimeStore
from .fixtures import UseCaseSource, source_provenance_entry

SOURCE_SNAPSHOT_VERSION = "source_snapshot_v2"


def write_source_snapshot_v2(*, store: RuntimeStore, run_id: str, source: UseCaseSource) -> str:
    path = _source_snapshot_path(store=store, run_id=run_id, source_id=source.source_id)
    artifact_ref = store.relative(path)
    provenance = source_provenance_entry(source=source, artifact_ref=artifact_ref)
    payload: dict[str, object] = {
        "artifact_version": SOURCE_SNAPSHOT_VERSION,
        "run_id": run_id,
        "dataset": source.dataset,
        "use_case": source.use_case,
        **provenance,
        "text": source.text,
    }
    write_json_immutable(path, payload, run_id=run_id)
    return artifact_ref


def read_source_snapshot_v2(
    *,
    store: RuntimeStore,
    run_id: str,
    expected_source: dict[str, Any],
) -> str:
    source_id = str(expected_source.get("id") or "")
    artifact_ref = str(expected_source.get("artifact_ref") or "")
    path = (store.repo_root / artifact_ref).resolve()
    expected_path = _source_snapshot_path(store=store, run_id=run_id, source_id=source_id).resolve()
    if path != expected_path:
        raise HarnessError(
            "source_snapshot_corrupted",
            "Requirement V2 source snapshot path does not match its stable source ID.",
            run_id=run_id,
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessError(
            "source_snapshot_corrupted",
            f"Cannot read Requirement V2 source snapshot: {artifact_ref}",
            run_id=run_id,
        ) from exc
    text = payload.get("text") if isinstance(payload, dict) else None
    expected_fields = ("id", "type", "source_ref", "locator", "revision", "artifact_ref", "fingerprint")
    if (
        not isinstance(text, str)
        or payload.get("artifact_version") != SOURCE_SNAPSHOT_VERSION
        or payload.get("run_id") != run_id
        or any(payload.get(field) != expected_source.get(field) for field in expected_fields)
        or _fingerprint(text) != expected_source.get("fingerprint")
    ):
        raise HarnessError(
            "source_snapshot_corrupted",
            "Requirement V2 source snapshot identity or fingerprint does not match the canonical model.",
            run_id=run_id,
        )
    return text


def load_source_snapshot_v2(
    *,
    store: RuntimeStore,
    run_id: str,
    artifact_ref: str,
) -> UseCaseSource:
    """Khôi phục source từ snapshot bất biến, không gọi lại adapter bên ngoài."""

    path = (store.repo_root / artifact_ref).resolve()
    artifacts_dir = store.artifact_path(run_id, "placeholder.json").parent.resolve()
    if path.parent != artifacts_dir:
        raise HarnessError(
            "source_snapshot_corrupted",
            "Requirement source snapshot is outside its owning run.",
            run_id=run_id,
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessError(
            "source_snapshot_corrupted",
            "Requirement source snapshot is missing or unreadable.",
            run_id=run_id,
        ) from exc
    if not isinstance(payload, dict):
        raise HarnessError("source_snapshot_corrupted", "Requirement source snapshot is invalid.", run_id=run_id)
    source_id = str(payload.get("id") or "")
    expected_path = _source_snapshot_path(store=store, run_id=run_id, source_id=source_id).resolve()
    text = payload.get("text")
    required_text = ("dataset", "use_case", "source_ref", "type", "locator", "fingerprint")
    if (
        path != expected_path
        or payload.get("artifact_version") != SOURCE_SNAPSHOT_VERSION
        or payload.get("run_id") != run_id
        or payload.get("artifact_ref") != artifact_ref
        or not isinstance(text, str)
        or not source_id
        or any(not isinstance(payload.get(name), str) for name in required_text)
        or _fingerprint(text) != payload.get("fingerprint")
    ):
        raise HarnessError(
            "source_snapshot_corrupted",
            "Requirement source snapshot identity or fingerprint is invalid.",
            run_id=run_id,
        )
    revision = payload.get("revision")
    if revision is not None and not isinstance(revision, str):
        raise HarnessError("source_snapshot_corrupted", "Requirement source revision is invalid.", run_id=run_id)
    return UseCaseSource(
        dataset=str(payload["dataset"]),
        use_case=str(payload["use_case"]),
        source_ref=str(payload["source_ref"]),
        source_path=None,
        text=text,
        source_id=source_id,
        source_type=str(payload["type"]),
        locator=str(payload["locator"]),
        revision=revision,
    )


def write_json_immutable(
    path: Path,
    data: dict[str, object],
    *,
    run_id: str,
    ignore_created_at: bool = False,
) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            current = json.loads(path.read_text(encoding="utf-8"))
            expected: Any = data
            if ignore_created_at and isinstance(current, dict):
                current = {key: value for key, value in current.items() if key != "created_at"}
                expected = {key: value for key, value in data.items() if key != "created_at"}
            if current == expected:
                return
            raise HarnessError(
                "requirement_revision_conflict",
                f"Requirement revision artifact already exists with different content: {path.name}",
                run_id=run_id,
            )
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except HarnessError:
        raise
    except (OSError, json.JSONDecodeError) as exc:
        raise HarnessError("runtime_write_failed", str(exc), run_id=run_id) from exc


def _fingerprint(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _source_snapshot_path(*, store: RuntimeStore, run_id: str, source_id: str) -> Path:
    if re.fullmatch(r"SRC-[1-9]\d*", source_id) is None:
        raise HarnessError(
            "source_snapshot_corrupted",
            f"Invalid Requirement V2 source ID: {source_id!r}.",
            run_id=run_id,
        )
    return store.artifact_path(run_id, f"source_snapshot_{source_id}_v2.json")


def write_use_case_packet(*, store: RuntimeStore, run_id: str, source: UseCaseSource) -> str:
    """Lưu bản use case thô đã được đóng gói để truy vết."""

    path = store.run_dir(run_id) / "artifacts" / "use_case_packet_v1.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    source_location = store.relative(source.source_path) if source.source_path else source.source_ref
    content = f"""# Use Case Packet V1

- Dataset: {source.dataset}
- Use case: {source.use_case}
- Source ref: `{source.source_ref}`
- Source location: `{source_location}`

## Raw Use Case

{source.text}
"""
    path.write_text(content, encoding="utf-8")
    return store.relative(path)
