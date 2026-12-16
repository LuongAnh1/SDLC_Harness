"""Ghim cấu hình, phiên bản Harness và prompt khi run bắt đầu một phase."""

import hashlib
import json
import os
from pathlib import Path
import subprocess

from ..core.errors import HarnessError
from ..core.process import run_bounded
from ..storage.runtime import utc_now_iso
from .prompt_store import PHASE_PROMPT_DIRS, default_prompt, resolve_prompt

__all__ = ["PHASE_PROMPT_DIRS", "default_prompt", "pinned_prompt", "write_phase_manifest"]


def _git_version(root):
    def git(*args):
        result = run_bounded(["git", *args], cwd=str(root), env=os.environ.copy(), timeout=10)
        if result.returncode:
            raise ValueError(result.stderr.strip() or f"git exited {result.returncode}")
        return result.stdout.strip()

    try:
        return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain", "--untracked-files=no")),
                "error": None}
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return {"commit": None, "dirty": None, "error": str(exc)[:240]}


def write_phase_manifest(store, settings, run_id, phase, *, models, started_mid_phase) -> dict:
    name = f"harness_manifest_{phase}_v1.json"
    artifact = store.artifact_path(run_id, name)
    if artifact.exists():
        return json.loads(artifact.read_bytes())

    prompts = []
    if phase != "execution":
        resolved = {path.name: resolve_prompt(settings, phase, path.name)
                    for path in sorted(PHASE_PROMPT_DIRS[phase].glob("*.md")) if path.is_file()}
        for prompt_id, (data, metadata) in resolved.items():
            relative = Path("prompts") / phase / prompt_id
            target = store.run_dir(run_id) / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            prompts.append({"id": prompt_id, **metadata, "sha256": hashlib.sha256(data).hexdigest(),
                            "path": relative.as_posix()})
    manifest = {
        "schema": "harness_manifest_v1", "phase": phase, "created_at": utc_now_iso(),
        "started_mid_phase": started_mid_phase, "harness": _git_version(settings.repo_root),
        "config": {"values": settings.config_values, "sources": settings.config_sources},
        "models": {k: models[k] for k in ("model", "effort", "reviewer_model", "reviewer_effort") if k in models},
        "prompts": prompts, "prompts_in_code": phase == "execution",
    }
    store.write_json_artifact(run_id, name, manifest)
    return manifest


def pinned_prompt(store, run_id, phase, name) -> str:
    path = store.run_dir(run_id) / "prompts" / phase / name
    try:
        return path.read_text(encoding="utf-8").rstrip()
    except FileNotFoundError as exc:
        raise HarnessError("prompt_pin_missing", f"Missing pinned prompt: {phase}/{name}", run_id=run_id) from exc
