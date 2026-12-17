"""Gọi Codex CLI cho các lượt H-OC và trả kết quả cho workflow."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from uuid import uuid4

from ..core.config import Settings
from ..core.errors import HarnessError
from ..events import emit_current
from ..storage.runtime import RuntimeStore
from ..core.process import kill_process_tree
from ..storage.locks import WorkspaceFileLock
from .answers import LlmCompletion

_PROCESS_STARTED_AT = datetime.now(timezone.utc)
_STALE_STOP_LOCK = threading.Lock()
_ROLE = re.compile(r"[a-z][a-z0-9-]{0,40}")
_THREAD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_USAGE_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")

# G15 lives in command_rules.py (rules by program, owner 2026-11-29); kept importable here for the worker and tests.
from .command_rules import GUIDANCE as G15_GUIDANCE, forbidden_command  # noqa: E402


@dataclass(frozen=True)
class CodexTurn:
    completion: LlmCompletion
    session_id: str
    touched: tuple[str, ...]
    outside: tuple[str, ...]
    commands_path: Path | None = None


@dataclass(frozen=True)
class CodexMcp:
    node: Path
    args: tuple[str, ...]
    log_path: Path


def _mcp_flags(mcp: CodexMcp) -> list[str]:
    prefix = "mcp_servers.chrome-devtools."
    env = ", ".join(f"{key}={json.dumps(os.environ[key], ensure_ascii=False)}"
                    for key in ("SystemRoot", "PROGRAMFILES") if key in os.environ)
    args = [*mcp.args, f"--logFile={mcp.log_path.as_posix()}"]
    return [
        "-c", prefix + "command=" + json.dumps(mcp.node.as_posix(), ensure_ascii=False),
        "-c", prefix + "args=" + json.dumps(args, ensure_ascii=False),
        "-c", prefix + "startup_timeout_sec=30",
        "-c", prefix + 'default_tools_approval_mode="approve"',
        "-c", prefix + "env={" + env + "}",
    ]


def _find_codex() -> str | None:
    executable = shutil.which("codex")
    if executable:
        return executable
    local = os.environ.get("LOCALAPPDATA")
    if local:
        path = Path(local) / "Programs" / "OpenAI" / "Codex" / "bin" / "codex.exe"
        if path.is_file():
            return str(path)
    return None


def _run_turn(
    argv: list[str],
    *,
    root: Path,
    task: str,
    timeout: int,
    on_line: Callable[[bytes], None],
    stderr_path: Path,
    env: dict[str, str] | None = None,
    cancel: threading.Event | None = None,
) -> int:
    # Separate spool handles let us persist events during the turn without waiting on descendant-held pipes.
    # ignore_cleanup_errors: a killed Codex tree can still hold the spool briefly on Windows (WinError 32); a cleanup
    # failure must never replace the exception that stopped the turn (a G15 stop looked like a transport failure).
    with tempfile.TemporaryDirectory(prefix="sdlc-codex-", ignore_cleanup_errors=True) as temp:
        events_path = Path(temp) / "events.jsonl"
        with (Path(temp) / "prompt").open("w+b") as prompt, events_path.open("wb") as output, stderr_path.open("xb") as stderr:
            prompt.write(task.encode("utf-8"))
            prompt.seek(0)
            with events_path.open("rb") as events:
                process = subprocess.Popen(
                    argv, cwd=root, stdin=prompt, stdout=output, stderr=stderr,
                    start_new_session=os.name != "nt", env=env,
                )
                deadline = time.monotonic() + timeout
                pending = b""

                def drain(*, final: bool = False) -> None:
                    nonlocal pending
                    while chunk := events.read(65536):
                        lines = (pending + chunk).split(b"\n")
                        pending = lines.pop()
                        for line in lines:
                            if line.strip():
                                on_line(line)
                        if not final:
                            return
                    if final and pending.strip():
                        on_line(pending)

                try:
                    while True:
                        code = process.poll()
                        drain(final=code is not None)
                        if code is not None:
                            return code
                        if cancel is not None and cancel.is_set():  # the Harness pauses this turn (low memory)
                            raise HarnessError("hoc_turn_paused", "The Harness paused the turn: the machine ran short of memory.")
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(argv, timeout)
                        try:
                            process.wait(timeout=min(remaining, 0.1))
                        except subprocess.TimeoutExpired:
                            pass
                except BaseException as exc:
                    if process.poll() is None:
                        kill_process_tree(process)
                        try:
                            process.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            pass
                    if isinstance(exc, subprocess.TimeoutExpired):
                        drain()
                    raise


class CodexWorker:
    """Run each role in its own persisted Codex thread and worktree."""

    def __init__(
        self, settings: Settings, *, run_id: str, model: str, effort: str, reviewer_model: str, reviewer_effort: str,
        check_stop: bool = True,
    ):
        self.check_stop = check_stop
        self.run_id = run_id
        self.model = model
        self.effort = effort
        self.reviewer_model = reviewer_model
        self.reviewer_effort = reviewer_effort
        self.store = RuntimeStore(repo_root=settings.repo_root, runtime_root=settings.runtime_root)

    def _check_stop_request(self):
        run = self.store.run_dir(self.run_id)
        path = run / "stop_request.json"

        def read():
            data = json.loads(path.read_bytes())
            at = datetime.fromisoformat(data["requested_at"])
            if at.tzinfo is None or not isinstance(data["reason"], str) or not data["reason"].strip():
                raise ValueError("Invalid stop request.")
            return at, data["reason"]

        try:
            at, reason = read()
            if at < _PROCESS_STARTED_AT:
                # Serialize the recheck/rename with parallel agents and with a newer request from the server.
                with _STALE_STOP_LOCK, WorkspaceFileLock(self.store.runtime_root / "locks" / f"stop-{self.run_id}.lock"):
                    at, reason = read()
                    if at < _PROCESS_STARTED_AT:
                        audit = run / "audit"
                        audit.mkdir(exist_ok=True)
                        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
                        path.rename(audit / f"stop_request_{stamp}_stale.json")
                        return
        except FileNotFoundError:
            return
        except (ValueError, KeyError, TypeError, OSError, HarnessError) as exc:
            raise HarnessError("run_stop_requested", "Không đọc được yêu cầu dừng của owner.", run_id=self.run_id) from exc
        raise HarnessError("run_stop_requested", f"Owner yêu cầu dừng lúc {at.isoformat()}: {reason}", run_id=self.run_id)

    def turn(
        self, *, role: str, root: Path, task: str, timeout: int, read_only: bool = False,
        env: dict[str, str] | None = None, continuation: str | None = None,
        cancel: threading.Event | None = None, command_gate: Callable[[str], str | None] | None = None,
        mcp: CodexMcp | None = None,
    ) -> CodexTurn:
        """One turn; `env` adds keys to the Codex process environment (its shells inherit them). `continuation`
        replaces `task` when the role's saved thread is resumed (the thread already holds the task). Setting
        `cancel` kills the turn (`hoc_turn_paused`); `command_gate` may refuse a starting command with a message
        (`hoc_memory_short`), like G15 but for the machine's state."""

        if self.check_stop:
            self._check_stop_request()
        if not _ROLE.fullmatch(role):
            raise self._error(f"Invalid Codex role {role!r}.")
        executable = _find_codex()
        if executable is None:
            raise self._error("Codex executable was not found.")
        started = time.monotonic()
        mode = "read-only" if read_only else "workspace-write"
        model, effort = (self.reviewer_model, self.reviewer_effort) if read_only else (self.model, self.effort)
        session_name = f"codex_{role.replace('-', '_')}_session_v1.json"
        try:
            root = root.resolve(strict=True)
            answer = self.store.artifact_path(self.run_id, f"codex_{role}_{uuid4().hex}_answer.txt")
            if not root.is_dir() or answer.resolve().is_relative_to(root) or answer.exists():
                raise self._error("Codex requires a directory worktree and a fresh answer path outside it.")
            lock = self.store.runtime_root / "locks" / f"codex-{self.run_id}-{role}.lock"
            with WorkspaceFileLock(lock, run_id=self.run_id):
                answer.parent.mkdir(parents=True, exist_ok=True)
                result = self._turn(executable, session_name, root, mode, answer, task, timeout, model=model, effort=effort,
                                    env=env, continuation=continuation, cancel=cancel, command_gate=command_gate, mcp=mcp)
        except HarnessError as exc:
            if exc.error_code in {"llm_transport_failed", "run_stop_requested", "hoc_forbidden_command", "hoc_turn_paused",
                                  "hoc_memory_short"}:  # the flow decides what follows
                raise
            raise self._error(f"Could not store or lock the Codex {role} turn ({exc.error_code}).") from exc
        except (OSError, UnicodeError, ValueError, subprocess.TimeoutExpired) as exc:
            try:  # diagnostic: keep the traceback, the message only names the exception class
                self.store.artifact_path(self.run_id, f"codex_{role}_{uuid4().hex}_error.txt").write_text(
                    "".join(traceback.format_exception(exc)), encoding="utf-8")
            except OSError:
                pass
            raise self._error(f"Codex {role} turn could not complete ({type(exc).__name__}).") from exc

        emit_current(
            category="llm", event_type="codex_call_completed", message="Codex call completed.",
            data={"model": model, "effort": effort, "role": role, "session_id": result.session_id,
                  "duration_seconds": round(time.monotonic() - started, 3), **(result.completion.usage or {})},
        )
        return result

    def _error(self, message: str) -> HarnessError:
        return HarnessError("llm_transport_failed", message, run_id=self.run_id)

    def _saved(
        self, session_name: str, root: Path, mode: str, *, model: str, effort: str,
    ) -> tuple[str | None, dict[str, int]]:
        path = self.store.artifact_path(self.run_id, session_name)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None, dict.fromkeys(_USAGE_FIELDS, 0)
        if not isinstance(data, dict):
            raise self._error("Invalid saved Codex session.")
        thread = data.get("thread_id")
        if not isinstance(thread, str) or not _THREAD.fullmatch(thread):
            raise self._error("Invalid saved Codex thread ID.")
        if not isinstance(data.get("root"), str) or Path(data["root"]) != root or data.get("mode") != mode:
            raise self._error("Saved Codex session is bound to a different root or sandbox mode.")
        if data.get("model") != model or data.get("effort") != effort:
            raise self._error("Saved Codex session is bound to a different model or effort.")
        return thread, self._usage(data.get("cumulative_usage"))

    def _usage(self, usage: object, *, previous: dict[str, int] | None = None) -> dict[str, int]:
        if not isinstance(usage, dict):
            raise self._error("Codex usage is missing or malformed.")
        values = {}
        for key in _USAGE_FIELDS:
            value = usage.get(key)
            if key == "reasoning_output_tokens" and key not in usage and previous is not None:
                value = previous[key]
            if type(value) is not int or value < (previous or {}).get(key, 0):
                raise self._error(f"Invalid cumulative Codex usage field {key}.")
            values[key] = value
        return values

    def _turn(
        self, executable: str, session_name: str, root: Path, mode: str, answer: Path, task: str, timeout: int, *,
        model: str, effort: str, env: dict[str, str] | None = None, continuation: str | None = None,
        cancel: threading.Event | None = None, command_gate: Callable[[str], str | None] | None = None,
        mcp: CodexMcp | None = None,
    ) -> CodexTurn:
        expected, previous = self._saved(session_name, root, mode, model=model, effort=effort)
        if expected and continuation:
            task = continuation
        # Codex reads the task from a spool that is deleted: keep the exact stdin beside the answer (ops, evaluation).
        answer.with_name(answer.name.replace("_answer.txt", "_prompt.txt")).write_bytes(task.encode("utf-8"))
        argv = [executable, "exec"]
        if expected:
            argv += ["resume", expected]
        argv += ["-m", model, "-c", f"model_reasoning_effort={effort}", "-c", 'windows.sandbox="elevated"']
        argv += ["-c", f'sandbox_mode="{mode}"'] if expected else ["-s", mode, "-C", str(root)]
        if mcp is not None:
            argv += _mcp_flags(mcp)
        argv += ["--ignore-user-config", "--json", "-o", str(answer), "-"]

        thread = None
        cumulative = None
        failed = None
        touched: dict[str, None] = {}
        commands_path = answer.with_name(answer.name.replace("_answer.txt", "_commands.jsonl"))
        mcp_path = answer.with_name(answer.name.replace("_answer.txt", "_mcp.jsonl"))
        ux_role = session_name in {"codex_ux_session_v1.json", "codex_reviewer_ux_session_v1.json"}
        private = self.store.run_dir(self.run_id) / "acceptance"
        forbidden_paths = []
        if not session_name.startswith("codex_acceptance"):
            forbidden_paths.append(private)
            try:
                forbidden_paths.append(os.path.relpath(private, root))
            except ValueError:  # Different Windows drives.
                pass

        def audit(kind: str, item: dict) -> None:
            """Log every shell command of the turn; a G15 command kills the turn as soon as it starts."""

            command = item.get("command")
            if not isinstance(command, str) or not command:
                raise self._error("Invalid Codex command item.")
            rule = forbidden_command(command, e2e_config=(env or {}).get("SDLC_E2E_CONFIG"),
                                     qa=re.fullmatch(r"codex_qa(_g[1-9][0-9]*)?_session_v1\.json", session_name) is not None,
                                     ux=ux_role, forbidden_paths=forbidden_paths)
            row = {"event": kind, "command": command, "exit_code": item.get("exit_code"),
                   "output_tail": str(item.get("aggregated_output") or "")[-2000:]}
            if rule:  # the mark lets ops and eval count G15 stops in every phase, not only in the Phase 4 journal
                row.update(error_code="hoc_forbidden_command", rule=rule)
            with commands_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
            if rule:
                raise HarnessError(
                    "hoc_forbidden_command", f"G15 forbidden command ({rule}): {command[:300]} [{G15_GUIDANCE[rule]}]",
                    run_id=self.run_id,
                )
            refused = command_gate(command) if command_gate is not None and kind == "item.started" else None
            if refused:
                raise HarnessError("hoc_memory_short", f"{refused}: {command[:300]}", run_id=self.run_id)

        def save(thread_id: str, usage: dict[str, int]) -> None:
            self.store.write_json_artifact(self.run_id, session_name, {
                "thread_id": thread_id, "root": str(root), "mode": mode, "model": model, "effort": effort,
                "cumulative_usage": usage,
            })

        def on_line(line: bytes) -> None:
            nonlocal thread, cumulative, failed
            event = json.loads(line)
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise self._error("Invalid Codex event.")
            kind = event["type"]
            if kind == "thread.started":
                identity = event.get("thread_id")
                if not isinstance(identity, str) or not _THREAD.fullmatch(identity):
                    raise self._error("Invalid Codex thread ID.")
                if (expected and expected != identity) or (thread and thread != identity):
                    raise self._error("Codex returned a different thread ID.")
                if thread is None and expected is None:
                    save(identity, previous)
                thread = identity
            elif kind in {"turn.failed", "error"}:
                failed = kind
            elif kind == "turn.completed":
                if thread is None or cumulative is not None:
                    raise self._error("Unexpected Codex completion event.")
                cumulative = self._usage(event.get("usage"), previous=previous)
                save(thread, cumulative)
            elif kind == "item.started":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "command_execution":
                    audit(kind, item)
                if isinstance(item, dict) and item.get("type") == "mcp_tool_call":
                    server, tool = item.get("server"), item.get("tool")
                    if server != "chrome-devtools" or tool == "evaluate_script":
                        with mcp_path.open("a", encoding="utf-8") as handle:
                            handle.write(json.dumps({"event": kind, "server": server, "tool": tool,
                                                     "error_code": "hoc_forbidden_command"}, ensure_ascii=False) + "\n")
                        raise HarnessError("hoc_forbidden_command", f"G15 forbidden MCP tool {server}/{tool}",
                                           run_id=self.run_id)
            elif kind == "item.completed":
                item = event.get("item")
                if not isinstance(item, dict):
                    raise self._error("Invalid Codex completed item.")
                if item.get("type") == "command_execution":
                    audit(kind, item)
                if item.get("type") == "mcp_tool_call":
                    row = {key: item.get(key) for key in ("server", "tool", "status", "error")}
                    row["arguments"] = json.dumps(item.get("arguments"), ensure_ascii=False)[:2000]
                    with mcp_path.open("a", encoding="utf-8") as handle:
                        handle.write(json.dumps(row, ensure_ascii=False) + "\n")
                if item.get("type") == "file_change":
                    changes = item.get("changes")
                    if not isinstance(changes, list):
                        raise self._error("Invalid Codex file changes.")
                    for change in changes:
                        path = change.get("path") if isinstance(change, dict) else None
                        if not isinstance(path, str) or not path or "\0" in path:
                            raise self._error("Invalid Codex file change path.")
                        touched[path] = None

        # rtk (the owner's ~/.codex rule) cannot find its config directory inside the elevated sandbox even with HOME
        # set, and fails each command it wraps; with CLAUDE_CONFIG_DIR it runs (probe 2026-11-30, SQ plan section 16).
        # modern-web-guidance (an owner skill's CLI) sends each search query to Google unless DISABLE_TELEMETRY=1.
        process_env = {"CLAUDE_CONFIG_DIR": str(Path.home() / ".claude"), **os.environ, "DISABLE_TELEMETRY": "1",
                       **(env or {})}
        code = _run_turn(argv, root=root, task=task, timeout=timeout, on_line=on_line,
                         stderr_path=answer.with_name(answer.name.replace("_answer.txt", "_stderr.txt")),
                         env=process_env, **({"cancel": cancel} if cancel else {}))
        if failed or code:
            raise self._error(f"Codex turn failed ({failed or f'exit {code}'}).")
        if thread is None or cumulative is None:
            raise self._error("Codex did not report a thread and a completed turn.")
        if answer.is_symlink() or not answer.is_file():
            raise self._error("Codex answer file is missing or invalid.")
        content = answer.read_text(encoding="utf-8")
        if not content.strip():
            raise self._error("Codex answer is empty.")
        usage = {key: cumulative[key] - previous[key] for key in _USAGE_FIELDS}
        usage.update(
            prompt_tokens=usage["input_tokens"], completion_tokens=usage["output_tokens"],
            total_tokens=usage["input_tokens"] + usage["output_tokens"],
        )
        temp = Path(tempfile.gettempdir()).resolve()
        outside = []
        for path in touched:
            resolved = (root / path).resolve()
            if not resolved.is_relative_to(root) and not resolved.is_relative_to(temp):
                outside.append(path)
        return CodexTurn(LlmCompletion(content=content, finish_reason="stop", usage=usage),
                         thread, tuple(touched), tuple(outside), commands_path if commands_path.exists() else None)
