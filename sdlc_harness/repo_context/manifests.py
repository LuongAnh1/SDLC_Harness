"""Đọc package.json và các dependency của từng npm workspace trong worktree đích.

Plan, bộ phân giải import và các lượt thực thi dùng danh sách này để nhận diện package."""

from __future__ import annotations

import json
from pathlib import Path

def package_workspaces(root: Path) -> list[dict[str, object]]:
    manifests = [root / "package.json"]
    for parent in ("apps", "packages"):
        if (root / parent).is_dir():
            manifests.extend(sorted((root / parent).glob("*/package.json")))
    result = []
    for path in manifests:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        result.append(
            {
                "manifest": path.relative_to(root).as_posix(),
                "name": str(payload.get("name") or ""),
                "version": str(payload.get("version") or ""),
                "dependencies": sorted(dict(payload.get("dependencies") or {})),
                "dev_dependencies": sorted(dict(payload.get("devDependencies") or {})),
            }
        )
    return result
