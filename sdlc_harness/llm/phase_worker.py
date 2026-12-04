"""Select the pinned Phase 1–3 transport while keeping the Markdown flows' file contract."""

import os
from pathlib import Path

from ..core.config import Settings
from ..core.errors import HarnessError
from .client import LlmCompletion
from .codex import CodexWorker
from .opencode import OpenCodeWorker


def pin_phase_worker(settings: Settings) -> dict[str, str]:
    return {
        "worker": settings.phase_worker,
        "model": settings.phase_codex_model,
        "effort": settings.phase_codex_effort,
        "reviewer_model": settings.phase_codex_reviewer_model,
        "reviewer_effort": settings.phase_codex_reviewer_effort,
    }


def phase_worker(
    settings: Settings, *, run_id: str, pin: dict[str, str] | None, opencode: type[OpenCodeWorker],
    model: str, reviewer: bool = False,
) -> OpenCodeWorker:
    if pin is None or isinstance(pin, dict) and pin.get("worker") == "opencode":
        return opencode(settings, run_id=run_id, model=model)
    prefix = "reviewer_" if reviewer else ""
    if isinstance(pin, dict) and pin.get("worker") == "codex":
        selected, effort = pin.get(f"{prefix}model"), pin.get(f"{prefix}effort")
        if isinstance(selected, str) and selected.strip() and isinstance(effort, str) and effort.strip():
            return CodexPhaseWorker(settings, run_id=run_id, model=selected, effort=effort)
    raise HarnessError("phase_worker_pin_invalid", "The run's Phase 1–3 worker pin is invalid.", run_id=run_id)


class CodexPhaseWorker(OpenCodeWorker):
    """Share the workspace, refs and file-delivery contract with the OpenCode transport."""

    _backend = "Codex"

    def __init__(self, settings: Settings, *, run_id: str, model: str, effort: str):
        self._bind_workspace(settings, run_id)
        self.model = model
        self.codex = CodexWorker(settings, run_id=run_id, model=model, effort=effort,
                                 reviewer_model=model, reviewer_effort=effort)

    def turn(
        self,
        *,
        task: str,
        timeout: int,
        role: str | None = None,
        output_ref: str | None = None,
        editable_refs: tuple[str, ...] = (),
        allow_ok: bool = False,
        exclusive: bool = True,
    ) -> tuple[LlmCompletion, str]:
        with self._root() as root:
            if exclusive:
                return self._codex_turn(root, task, timeout, role, output_ref, editable_refs, allow_ok)
        return self._codex_turn(root, task, timeout, role, output_ref, editable_refs, allow_ok)

    def _codex_turn(
        self, root: Path, task: str, timeout: int, role: str | None, output_ref: str | None,
        editable_refs: tuple[str, ...], allow_ok: bool,
    ) -> tuple[LlmCompletion, str]:
        refs = (*editable_refs, output_ref) if output_ref is not None else editable_refs
        allowed = {self._checked_path(root, ref) for ref in refs}
        # Design's reviewer-final and Phase 4's reviewer-final need separate threads.
        reply = self.codex.turn(role=f"phase-{role or 'worker'}", root=root, task=task, timeout=timeout)
        changes = dict.fromkeys((*reply.outside, *reply.touched))
        denied = []
        for ref in changes:
            path = Path(os.path.abspath(root / ref))
            if path not in allowed or path.resolve() != path:
                denied.append(ref)
        if denied:
            raise HarnessError("phase_write_outside_scope", f"Codex changed files outside its assigned refs: {denied[:5]}.",
                               run_id=self.run_id)
        completion = self._file_completion(root, reply.completion, output_ref, allow_ok)
        return completion, reply.session_id

    def paths_outside_worktree(self, session_id: str) -> None:
        # Codex file_change is checked in turn(). It does not export the paths of all file reads.
        return None
