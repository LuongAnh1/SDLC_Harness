"""Cấp Codex worker và quy định cách trao đổi file trong worktree cho luồng Markdown của Phase 1–3."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import threading
from uuid import uuid4

from ..core.config import Settings
from ..core.errors import HarnessError
from ..workspaces.manager import RunWorkspaceManager
from .codex import CodexWorker
from .answers import LlmCompletion

_LOCAL_DOCS = Path("docs/sdlc-local")
_ROOT_GUARD = threading.Lock()


def pin_phase_worker(settings: Settings) -> dict[str, str]:
    return {
        "worker": settings.phase_worker,
        "model": settings.phase_codex_model,
        "effort": settings.phase_codex_effort,
        "reviewer_model": settings.phase_codex_reviewer_model,
        "reviewer_effort": settings.phase_codex_reviewer_effort,
    }


def require_phase_worker_pin(pin: object, *, run_id: str) -> dict[str, str]:
    if isinstance(pin, dict) and pin.get("worker") == "codex":
        return pin
    raise HarnessError("phase_worker_pin_invalid", "Phase 1–3 require a persisted Codex worker pin.", run_id=run_id)


def phase_worker(
    settings: Settings, *, run_id: str, pin: dict[str, str] | None, reviewer: bool = False,
) -> CodexPhaseWorker:
    pin = require_phase_worker_pin(pin, run_id=run_id)
    prefix = "reviewer_" if reviewer else ""
    model, effort = pin.get(f"{prefix}model"), pin.get(f"{prefix}effort")
    if not (isinstance(model, str) and model.strip() and isinstance(effort, str) and effort.strip()):
        raise HarnessError("phase_worker_pin_invalid", "The run's Phase 1–3 worker pin is invalid.", run_id=run_id)
    return CodexPhaseWorker(settings, run_id=run_id, model=model, effort=effort)


def final_answer(text: str) -> str:
    """The verdict line of a file-delivery turn: a worker may explain itself before its final line (OK or a path)."""

    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1].strip("\x60*").strip().replace("\\", "/") if lines else ""


class _PhaseWorkspace:
    def _bind_workspace(self, settings: Settings, run_id: str) -> None:
        self.settings = settings
        self.run_id = run_id
        self.workspaces = RunWorkspaceManager(settings)
        self.store = self.workspaces.store

    def _file_completion(
        self, root: Path, completion: LlmCompletion, output_ref: str | None, allow_ok: bool,
    ) -> LlmCompletion:
        if output_ref is None or completion.finish_reason != "stop":
            return completion
        answer = final_answer(completion.content)
        if allow_ok and answer == "OK":
            if (root / output_ref).exists():
                raise HarnessError("llm_transport_failed", f"{self._backend} returned OK alongside an output file.", run_id=self.run_id)
            return replace(completion, content="OK")
        if answer != output_ref:
            raise HarnessError("llm_transport_failed", f"Expected {self._backend} to return {output_ref}.", run_id=self.run_id)
        if not self._read(root, output_ref).strip():
            raise HarnessError("llm_transport_failed", f"{self._backend} output {output_ref} is empty.", run_id=self.run_id)
        return replace(completion, content=output_ref)

    def reserve(self, prefix: str, suffix: str) -> str:
        """A fresh, Git-ignored output path that does not exist yet."""

        with self._root() as root:
            path = self._local_docs(root) / f"{prefix}-{uuid4().hex}{suffix}"
            if path.exists() or path.is_symlink():
                raise HarnessError("llm_transport_failed", "The assigned OpenCode output path already exists.", run_id=self.run_id)
            return self._ignored_ref(root, path)

    def local_ref(self, name: str) -> str:
        """A fixed, Git-ignored path under the local docs directory."""

        with self._root() as root:
            return self._ignored_ref(root, self._local_docs(root) / name)

    def stage(self, label: str, suffix: str, text: str) -> str:
        """Write an immutable, content-addressed input file and return its path."""

        data = text.encode("utf-8")
        with self._root() as root:
            path = self._local_docs(root) / f"{label}-{sha256(data).hexdigest()[:16]}{suffix}"
            ref = self._ignored_ref(root, path)
            try:
                with path.open("xb") as handle:
                    handle.write(data)
                return ref
            except FileExistsError:
                if path.read_bytes() == data:
                    return ref
            except OSError as exc:
                raise HarnessError("llm_transport_failed", "Could not stage an OpenCode input.", run_id=self.run_id) from exc
        raise HarnessError("llm_transport_failed", "An OpenCode input conflicts with its saved snapshot.", run_id=self.run_id)

    def read(self, ref: str) -> str:
        with self._root() as root:
            return self._read(root, ref)

    def write(self, ref: str, text: str) -> None:
        with self._root() as root:
            path = self._checked_path(root, ref)
            path.write_bytes(text.encode("utf-8"))

    def remove(self, ref: str) -> None:
        with self._root() as root:
            self._checked_path(root, ref).unlink(missing_ok=True)

    def worktree(self) -> Path:
        """The run worktree (resolved under the workspace lock, which is released again)."""

        with self._root() as root:
            return root

    def repo_file_checker(self) -> Callable[[str], bool]:
        """A read-only test for repository files or directories cited as evidence (a directory such as a migrations
        folder is valid evidence); the worktree root itself and a path that leaves the worktree never count."""

        with self._root() as root:
            pass

        def exists(ref: str) -> bool:
            path = (root / ref.strip().strip("/")).resolve()
            return path != root and path.is_relative_to(root) and path.exists()

        return exists

    @contextmanager
    def _root(self) -> Iterator[Path]:
        with _ROOT_GUARD, self.workspaces.locked_workspace(self.run_id) as workspace:
            yield Path(workspace.worktree_path).resolve()

    def _checked_path(self, root: Path, ref: str) -> Path:
        path = root / ref
        if path.resolve() != path or not ref.startswith(f"{_LOCAL_DOCS.as_posix()}/"):
            raise HarnessError("llm_transport_failed", f"{self._backend} file {ref} is outside its directory.", run_id=self.run_id)
        return path

    def _read(self, root: Path, ref: str) -> str:
        path = self._checked_path(root, ref)
        try:
            if path.is_file():
                return path.read_bytes().decode("utf-8")
        except (OSError, UnicodeError) as exc:
            raise HarnessError("llm_transport_failed", f"Could not read {self._backend} file {ref}.", run_id=self.run_id) from exc
        raise HarnessError("llm_transport_failed", f"Expected a file from {self._backend} at {ref}.", run_id=self.run_id)

    def _local_docs(self, root: Path) -> Path:
        path = root / _LOCAL_DOCS
        ignore = path / ".gitignore"
        try:
            if path.resolve() == path and ignore.resolve() == ignore:
                path.mkdir(parents=True, exist_ok=True)
                try:
                    with ignore.open("x", encoding="utf-8") as handle:
                        handle.write("*\n")
                except FileExistsError:
                    if not ignore.is_file():
                        raise
                return path
        except OSError as exc:
            raise HarnessError("llm_transport_failed", "Could not prepare the OpenCode artifact directory.", run_id=self.run_id) from exc
        raise HarnessError(
            "llm_transport_failed", "The OpenCode artifact directory must be inside the run worktree.", run_id=self.run_id,
        )

    def _ignored_ref(self, root: Path, path: Path) -> str:
        ref = path.relative_to(root).as_posix()
        self.workspaces._git(root, "check-ignore", "-q", "--", ref, error_code="llm_transport_failed", run_id=self.run_id)
        return ref


class CodexPhaseWorker(_PhaseWorkspace):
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
