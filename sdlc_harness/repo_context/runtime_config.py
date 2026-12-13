"""Read workspace manifests and dependencies from the target worktree."""

from __future__ import annotations

import json
from pathlib import Path

def _workspaces(root: Path) -> list[dict[str, object]]:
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
