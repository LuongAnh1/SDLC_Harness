"""Chuẩn bị chỉ mục CodeGraph của worktree trước khi Harness thu ngữ cảnh repo.

Nếu worktree chưa có chỉ mục, Harness khởi tạo. Với chỉ mục có sẵn, Harness đồng bộ
trước khi đọc trạng thái. Kết quả ghi lại dấu kiểm của chỉ mục và một đoạn truy vấn thử.

    `CodeGraphContextProvider.prepare_index` → `_run_codegraph_init` hoặc `_run_codegraph_sync`
    `_run_codegraph_status` → `_validated_snapshot` → `_run_codegraph_explore`"""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from ..core.errors import HarnessError

DEFAULT_TIMEOUT_SECONDS = 45
CODEGRAPH_SNAPSHOT_VERSION = "repo_codegraph_snapshot_v1"
class CodeGraphContextProvider:
    """Chuẩn bị index CodeGraph cho worktree của run."""

    def __init__(self, *, timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS):
        self.timeout_seconds = timeout_seconds

    def prepare_index(self, target_path: Path) -> dict[str, object]:
        """Khởi tạo index cho đúng snapshot worktree trước khi thu context."""

        before = (target_path / ".codegraph").exists()
        initialized = False
        if not before:
            _run_codegraph_init(target_path=target_path, timeout_seconds=self.timeout_seconds)
            initialized = True
        after = (target_path / ".codegraph").exists()
        smoke = None
        if after:
            if not initialized:
                _run_codegraph_sync(target_path=target_path, timeout_seconds=self.timeout_seconds)
            status = _run_codegraph_status(target_path=target_path, timeout_seconds=self.timeout_seconds)
            snapshot = _validated_snapshot(status)
            smoke = _run_codegraph_explore(
                target_path=target_path,
                query="project structure entrypoints tests",
                timeout_seconds=self.timeout_seconds,
            )
        else:
            snapshot = {}
        return {
            "codegraph_exists_before": before,
            "codegraph_exists_after": after,
            "codegraph_initialized": initialized,
            "smoke_ok": bool(after),
            "smoke_excerpt": _truncate(smoke or "", limit=2000),
            "snapshot": snapshot,
        }


def _run_codegraph_explore(*, target_path: Path, query: str, timeout_seconds: int) -> str:
    for command in (["rtk", "codegraph", "explore", query], ["codegraph", "explore", query]):
        try:
            completed = subprocess.run(
                command,
                cwd=str(target_path),
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout_seconds,
            )
            return completed.stdout.strip()
        except FileNotFoundError:
            continue
        except subprocess.TimeoutExpired as exc:
            raise HarnessError(
                "target_repo_codegraph_failed",
                f"CodeGraph explore timed out after {timeout_seconds}s.",
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or exc.stdout or "").strip()
            raise HarnessError(
                "target_repo_codegraph_failed",
                f"CodeGraph explore failed: {_truncate(stderr, limit=500)}",
            ) from exc
    raise HarnessError(
        "target_repo_codegraph_failed",
        "CodeGraph command was not found. Install CodeGraph or run through the expected local toolchain.",
    )


def _run_codegraph_sync(*, target_path: Path, timeout_seconds: int) -> None:
    _run_codegraph_command(
        target_path=target_path,
        arguments=["sync", ".", "--quiet"],
        timeout_seconds=timeout_seconds,
    )


def _run_codegraph_status(*, target_path: Path, timeout_seconds: int) -> dict[str, object]:
    return _run_codegraph_json(
        target_path=target_path,
        command=["status", ".", "--json"],
        timeout_seconds=timeout_seconds,
    )


def _run_codegraph_json(
    *,
    target_path: Path,
    command: list[str],
    timeout_seconds: int,
    list_key: str = "",
) -> dict[str, object]:
    raw = _run_codegraph_command(
        target_path=target_path,
        arguments=command,
        timeout_seconds=timeout_seconds,
    )
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HarnessError("target_repo_codegraph_failed", "CodeGraph returned invalid JSON.") from exc
    # `query --json` and `files --json` print a JSON array of entries.
    if isinstance(payload, list) and list_key:
        return {list_key: payload}
    if not isinstance(payload, dict):
        raise HarnessError("target_repo_codegraph_failed", "CodeGraph returned an invalid JSON object.")
    return payload


def _run_codegraph_command(
    *,
    target_path: Path,
    arguments: list[str],
    timeout_seconds: int,
) -> str:
    for prefix in (["rtk", "codegraph"], ["codegraph"]):
        try:
            completed = subprocess.run(
                [*prefix, *arguments],
                cwd=str(target_path),
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout_seconds,
            )
            return completed.stdout.strip()
        except FileNotFoundError:
            continue
        except subprocess.TimeoutExpired as exc:
            raise HarnessError(
                "target_repo_codegraph_failed",
                f"CodeGraph command timed out after {timeout_seconds}s.",
            ) from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or exc.stdout or "").strip()
            raise HarnessError(
                "target_repo_codegraph_failed",
                f"CodeGraph command failed: {_truncate(detail, limit=500)}",
            ) from exc
    raise HarnessError(
        "target_repo_codegraph_failed",
        "CodeGraph command was not found. Install CodeGraph or run through the expected local toolchain.",
    )


def _validated_snapshot(status: dict[str, object]) -> dict[str, object]:
    index = status.get("index") if isinstance(status.get("index"), dict) else {}
    pending_total = _pending_change_count(status)
    stale_reasons: list[str] = []
    if not bool(status.get("initialized")):
        stale_reasons.append("not_initialized")
    if str(index.get("state") or "") != "complete":
        stale_reasons.append("index_incomplete")
    if bool(index.get("reindexRecommended")):
        stale_reasons.append("reindex_recommended")
    mismatch = status.get("worktreeMismatch")
    if mismatch is not None and mismatch is not False and mismatch != "":
        stale_reasons.append("worktree_mismatch")
    if pending_total:
        stale_reasons.append("pending_changes")
    if stale_reasons:
        raise HarnessError(
            "target_repo_codegraph_stale",
            "CodeGraph index is not fresh after sync: " + ", ".join(stale_reasons),
        )
    return _with_snapshot_digest({
        "schema_version": CODEGRAPH_SNAPSHOT_VERSION,
        "status": "fresh",
        "version": str(status.get("version") or ""),
        "file_count": int(status.get("fileCount") or 0),
        "node_count": int(status.get("nodeCount") or 0),
        "edge_count": int(status.get("edgeCount") or 0),
        "languages": sorted(str(item) for item in status.get("languages", []) if str(item)),
        "extraction_version": int(index.get("currentExtractionVersion") or 0),
    })


def _pending_change_count(status: dict[str, object]) -> int:
    pending = status.get("pendingChanges") if isinstance(status.get("pendingChanges"), dict) else {}
    return sum(int(pending.get(key) or 0) for key in ("added", "modified", "removed"))


def _with_snapshot_digest(value: dict[str, object]) -> dict[str, object]:
    payload = {key: item for key, item in value.items() if key != "artifact_digest"}
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return {**payload, "artifact_digest": "sha256:" + hashlib.sha256(encoded).hexdigest()}


def _run_codegraph_init(*, target_path: Path, timeout_seconds: int) -> None:
    for command in (["rtk", "codegraph", "init"], ["codegraph", "init"]):
        try:
            subprocess.run(
                command,
                cwd=str(target_path),
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=timeout_seconds,
            )
            return
        except FileNotFoundError:
            continue
        except subprocess.TimeoutExpired as exc:
            raise HarnessError(
                "target_repo_codegraph_failed",
                f"CodeGraph init timed out after {timeout_seconds}s.",
            ) from exc
        except subprocess.CalledProcessError as exc:
            stderr = (exc.stderr or exc.stdout or "").strip()
            raise HarnessError(
                "target_repo_codegraph_failed",
                f"CodeGraph init failed: {_truncate(stderr, limit=500)}",
            ) from exc
    raise HarnessError(
        "target_repo_codegraph_failed",
        "CodeGraph command was not found. Install CodeGraph or run through the expected local toolchain.",
    )


def _truncate(text: str, *, limit: int) -> str:
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[:limit].rstrip() + "\n\n... truncated ..."
