"""Xếp các yêu cầu ghi của API vào hàng đợi có một worker.

Khi nhận lại cùng yêu cầu với cùng khóa chống lặp, hàng đợi trả biên nhận
của thao tác cũ. Worker gọi dịch vụ ứng dụng và lưu kết quả để client đọc lại.

    `OperationManager.submit` → `OperationStore.create_operation` → đưa vào hàng đợi
    `_worker_loop` → `_execute` → `ApplicationService.execute` → `_finish`"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
from queue import Empty, Full, Queue
from threading import Event, RLock, Thread
import time
from typing import Any, Callable

from sdlc_harness.application import ApplicationCommand, ApplicationService
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.events import EventDraft, bind_current_run, emit_current, emit_for_run, event_scope
from sdlc_harness.application.hoc_read import _path, _run_locked
from sdlc_harness.core.process import kill_process_group
from sdlc_harness.storage.locks import WorkspaceFileLock
from . import process
from .store import OperationStore, utc_now_iso


_LOGGER = logging.getLogger("sdlc_harness.operations")
_STOP = object()


@dataclass(frozen=True)
class OperationWorkItem:
    operation_id: str
    command: ApplicationCommand


class OperationManager:
    """Persist before acknowledgement, then execute commands with one worker."""

    def __init__(
        self,
        *,
        store: OperationStore,
        application_service: ApplicationService,
        queue_limit: int,
        public_value: Callable[[Any], Any] | None = None,
        open_process=process.open_process,
    ):
        if queue_limit < 1:
            raise HarnessError("api_config_invalid", "API queue limit must be at least one.")
        self.store = store
        self.application_service = application_service
        self.queue_limit = queue_limit
        self.public_value = public_value or (lambda value: value)
        self._queue: Queue[OperationWorkItem | object] = Queue(maxsize=queue_limit)
        self._lock = RLock()
        self._open_process = open_process
        self._processes = {}
        self._children = {}
        self._shutdown = Event()
        self._accepting = True
        self._stopped = False
        self._running_operation_id: str | None = None
        self._active_by_run: dict[str, str] = {}
        self._pending_events: dict[str, list[EventDraft]] = {}
        self.store.ensure_layout()
        self.store.rebuild_idempotency_indexes()
        interrupted = self.store.interrupt_incomplete(
            message="Operation was interrupted by an API process restart and was not replayed."
        )
        for operation_id in interrupted:
            record = self.store.read_operation(operation_id)
            run_id = str(record.get("run_id") or "")
            if run_id:
                self._emit_operation_event(record, event_type="operation_interrupted")
        for record in self.store.list_operations():
            if record.get("status") == "running" and record.get("process"):
                op = record["operation_id"]
                self._processes[op] = record
                self._active_by_run[record["run_id"]] = op
        self._reap()
        self._monitor = Thread(target=self._monitor_processes, name="sdlc-process-monitor", daemon=True)
        self._monitor.start()
        self._worker = Thread(target=self._worker_loop, name="sdlc-operation-worker", daemon=True)
        self._worker.start()

    def submit(
        self,
        *,
        command: ApplicationCommand,
        public_command: str,
        run_id: str | None,
        requested_by: str,
        sync_mode: str,
        idempotency_key: str,
        canonical_request: dict[str, object],
        validate_new: Callable[[], None] | None = None,
    ) -> dict[str, object]:
        key = idempotency_key.strip()
        if not key:
            raise HarnessError("idempotency_key_required", "Idempotency-Key header is required.")
        if len(key) > 256:
            raise HarnessError("idempotency_key_invalid", "Idempotency-Key must not exceed 256 characters.")
        key_hash = sha256_text(key)
        request_hash = canonical_json_hash(canonical_request)
        with self._lock:
            existing_index = self.store.read_idempotency(key_hash)
            if existing_index is not None:
                if existing_index.get("request_hash") != request_hash:
                    raise HarnessError(
                        "idempotency_conflict",
                        "Idempotency-Key was already used with a different request.",
                        run_id=run_id,
                    )
                existing = self.store.read_operation(str(existing_index.get("operation_id") or ""))
                return self._receipt(existing, replayed=True)
            if validate_new is not None:
                validate_new()
            if not self._accepting:
                raise HarnessError("operation_manager_stopping", "Operation manager is shutting down.")
            if run_id and run_id in self._active_by_run:
                raise HarnessError(
                    "run_operation_in_progress",
                    f"Run already has a nonterminal operation: {run_id}",
                    run_id=run_id,
                )
            if self._queue.full():
                raise HarnessError("operation_queue_full", "Operation queue is full.")
            record = self.store.create_operation(
                command=public_command,
                run_id=run_id,
                requested_by=requested_by,
                sync_mode=sync_mode,
                request_hash=request_hash,
                idempotency_key_hash=key_hash,
            )
            operation_id = str(record["operation_id"])
            try:
                self.store.write_idempotency(
                    key_hash=key_hash,
                    request_hash=request_hash,
                    operation_id=operation_id,
                    created_at=str(record["created_at"]),
                )
            except HarnessError:
                self._interrupt_record(
                    record,
                    message="Operation could not be enqueued after persistence.",
                )
                raise
            try:
                self._queue.put_nowait(OperationWorkItem(operation_id=operation_id, command=command))
            except Full as exc:
                self._interrupt_record(
                    record,
                    message="Operation queue became full after persistence.",
                )
                raise HarnessError("operation_queue_full", "Operation queue is full.") from exc
            if run_id:
                self._active_by_run[run_id] = operation_id
                self._emit_operation_event(record, event_type="operation_queued")
            else:
                self._pending_events[operation_id] = [
                    self._operation_draft(record, event_type="operation_queued")
                ]
            return self._receipt(record, replayed=False)

    def get_public_operation(self, operation_id: str) -> dict[str, object]:
        return self._public_operation(self.store.read_operation(operation_id), include_terminal=True)

    def list_public_summaries(
        self,
        *,
        limit: int = 20,
        run_id: str | None = None,
    ) -> list[dict[str, object]]:
        records = self.store.list_operations(limit=None if run_id else limit)
        if run_id is not None:
            records = [record for record in records if record.get("run_id") == run_id][:limit]
        return [self._public_operation(record, include_terminal=False) for record in records]

    def queue_status(self) -> dict[str, object]:
        with self._lock:
            return {
                "available": self._accepting,
                "status": "ready" if self._accepting else "stopping",
                "queued": self._queue.qsize(),
                "running": 1 if self._running_operation_id else 0,
                "capacity": self.queue_limit,
                "workers": 1,
            }

    def run_when_idle(self, callback: Callable[[], Any]) -> Any:
        """Serialize a synchronous config mutation against operation submission."""

        with self._lock:
            if (self._running_operation_id or not self._queue.empty() or self._pending_events
                    or any(op not in self._processes for op in self._active_by_run.values())):
                raise HarnessError(
                    "config_busy",
                    "Runtime config cannot change while an operation is queued or running.",
                )
            return callback()

    def shutdown(self, *, timeout_seconds: int) -> None:
        with self._lock:
            if self._stopped:
                return
            self._accepting = False
            self._shutdown.set()
            while True:
                try:
                    item = self._queue.get_nowait()
                except Empty:
                    break
                if isinstance(item, OperationWorkItem):
                    record = self.store.read_operation(item.operation_id)
                    self._interrupt_record(
                        record,
                        message="Queued operation was interrupted during API shutdown.",
                    )
                    self._release_run(record)
                self._queue.task_done()
            self._queue.put_nowait(_STOP)
        self._monitor.join()
        self._worker.join(timeout=max(0, timeout_seconds))
        with self._lock:
            if self._worker.is_alive() and self._running_operation_id:
                record = self.store.read_operation(self._running_operation_id)
                if record.get("status") == "running":
                    self._interrupt_record(
                        record,
                        message="Running operation exceeded the API shutdown timeout.",
                    )
                    self._release_run(record)
            self._stopped = True

    def _worker_loop(self) -> None:
        while True:
            item = self._queue.get()
            try:
                if item is _STOP:
                    return
                assert isinstance(item, OperationWorkItem)
                self._execute(item)
            finally:
                self._queue.task_done()

    def _execute(self, item: OperationWorkItem) -> None:
        with self._lock:
            record = self.store.read_operation(item.operation_id)
            if record.get("status") != "queued":
                self._release_run(record)
                return
            now = utc_now_iso()
            record.update({"status": "running", "started_at": now, "updated_at": now})
            self.store.write_operation(record)
            self._running_operation_id = item.operation_id
            buffered = self._pending_events.pop(item.operation_id, [])
        started = self._operation_draft(record, event_type="operation_started")
        if record.get("run_id"):
            self._emit_operation_event(record, event_type="operation_started")
        else:
            buffered.append(started)
        with event_scope(
            runtime_root=self.store.runtime_root,
            command=item.command.name,
            operation_id=item.operation_id,
            run_id=str(record.get("run_id") or "") or None,
            buffered=buffered,
        ):
            try:
                if record.get("run_id") and record["command"] in process.PROCESS_ACTIONS:
                    self._launch(record, item.command)
                    return
                result = self.application_service.execute(item.command)
            except HarnessError as exc:
                self._finish(item.operation_id, status="failed", result=None, error=exc.to_response())
            except Exception:
                _LOGGER.exception("Unhandled operation execution error: %s", item.operation_id)
                self._finish(
                    item.operation_id,
                    status="failed",
                    result=None,
                    error={"ok": False, "error_code": "internal_error", "message": "Internal server error."},
                )
            else:
                if isinstance(result, dict):
                    self._finish(item.operation_id, status="succeeded", result=result, error=None)
                else:
                    self._finish(
                        item.operation_id,
                        status="failed",
                        result=None,
                        error={
                            "ok": False,
                            "error_code": "invalid_application_result",
                            "message": "Application service returned a non-object result.",
                        },
                    )

    def _directory(self, record):
        run = _path(self.store.runtime_root, "runs/" + record["run_id"])
        return _path(run, "ops_processes/" + record["operation_id"])

    def _launch(self, record, command):
        with self._lock:
            if self.store.read_operation(record["operation_id"])["status"] != "running":
                return
            directory = self._directory(record)
            job = _path(directory, "job.json")
            self.store._write_json(job, {
                "version": "ops_job_v1", "operation_id": record["operation_id"], "root": str(self.application_service.root),
                "runtime_root": str(self.store.runtime_root), "created_at": record["created_at"],
                "command": {"name": command.name, "arguments": dict(command.arguments),
                            "settings_overrides": dict(command.settings_overrides)},
            })
            child = self._open_process(job)
            # A restart must never see a published PID before its child owns alive.lock.
            deadline = time.monotonic() + 15
            while not process.alive(directory) and child.poll() is None:
                if time.monotonic() >= deadline:
                    raise HarnessError("operation_process_lost", "Child did not acquire its lifetime lock.")
                time.sleep(0.025)
            op = record["operation_id"]
            record["process"] = {"pid": child.pid, "started_at": record["started_at"],
                                 "log": f"ops_processes/{op}/output.log"}
            self.store.write_operation(record)
            self._children[op] = child
            self._processes[op] = record
            self._running_operation_id = None

    def active_process(self, run_id):
        with self._lock:
            record = self._processes.get(self._active_by_run.get(run_id))
            if record and process.alive(self._directory(record)):
                return {"operation_id": record["operation_id"], "command": record["command"], **record["process"]}
            return None

    def _monitor_processes(self):
        while not self._shutdown.wait(1):
            self._reap()

    def _reap(self):
        with self._lock:
            for op, record in list(self._processes.items()):
                try:
                    directory = self._directory(record)
                    if process.alive(directory):
                        continue
                    try:
                        result = json.loads(_path(directory, "result.json").read_bytes())
                    except (FileNotFoundError, ValueError):
                        result = {}
                    succeeded = (isinstance(result, dict) and result.get("exit_code") == 0
                                 and isinstance(result.get("result"), dict))
                    error = result.get("error") if isinstance(result, dict) else None
                    if not succeeded and not isinstance(error, dict):
                        error = {"ok": False, "error_code": "operation_process_lost", "message": "No complete process result."}
                    self._close_process(record, "succeeded" if succeeded else "failed",
                                        result=result["result"] if succeeded else None, error=error,
                                        finished_at=result.get("finished_at") if isinstance(result, dict) else None)
                except (OSError, HarnessError):
                    _LOGGER.exception("Could not finalize process operation %s", op)

    def _close_process(self, record, status, *, result=None, error=None, finished_at=None):
        run_dir = self._directory(record).parent.parent
        stop = _path(run_dir, "stop_request.json")
        if stop.exists():
            audit = _path(run_dir, "audit")
            audit.mkdir(exist_ok=True)
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            stop.replace(audit / f"stop_request_{stamp}.json")
        now = utc_now_iso()
        record.update(status=status, updated_at=now, finished_at=finished_at or now, result=result, error=error)
        self.store.write_operation(record)
        op = record["operation_id"]
        self._processes.pop(op)
        child = self._children.pop(op, None)
        if child is not None:
            child.poll()
        self._release_run(record)
        event = {"succeeded": "operation_completed", "failed": "operation_failed", "interrupted": "operation_killed"}[status]
        self._emit_operation_event(record, event_type=event)

    def stop_run(self, run, mode, reason, requested_by, expected=None):
        run_id = run.name
        with self._lock:
            if mode == "after_turn":
                if not _run_locked(run):
                    raise HarnessError("run_not_running", "Run is not locked.", run_id=run_id)
                request = {"version": "stop_request_v1", "requested_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
                           "requested_by": requested_by, "reason": reason}
                with WorkspaceFileLock(self.store.runtime_root / "locks" / f"stop-{run_id}.lock"):
                    self.store._write_json(_path(run, "stop_request.json"), request)
                emit_for_run(runtime_root=self.store.runtime_root, run_id=run_id, operation_id=self._active_by_run.get(run_id),
                             category="operation", event_type="run_stop_requested", message=reason, data=request)
                return {"ok": True, "run_id": run_id, "mode": mode, "stop_request": request}
            active = self.active_process(run_id)
            if not active or (expected is not None and expected != f'"{active["operation_id"]}"'):
                raise HarnessError("run_process_not_found", "No live operation process for this run.", run_id=run_id)
            record = self._processes[active["operation_id"]]
            directory = self._directory(record)
            kill_process_group(active["pid"])
            deadline = time.monotonic() + 10
            while process.alive(directory):
                if time.monotonic() >= deadline:
                    raise HarnessError("operation_kill_timeout", "Process still holds alive.lock.", run_id=run_id)
                time.sleep(0.05)
            self._close_process(record, "interrupted", error={"ok": False, "error_code": "operation_killed",
                                                             "message": "Owner dừng ngay: " + reason})
            return {"ok": True, "mode": mode, "run_id": run_id, "operation_id": active["operation_id"]}

    def _finish(
        self,
        operation_id: str,
        *,
        status: str,
        result: dict[str, object] | None,
        error: dict[str, object] | None,
    ) -> None:
        with self._lock:
            record = self.store.read_operation(operation_id)
            if record.get("status") != "running":
                self._running_operation_id = None
                self._release_run(record)
                return
            now = utc_now_iso()
            result_run_id = str((result or {}).get("run_id") or "").strip()
            if result_run_id:
                record["run_id"] = result_run_id
            record.update(
                {
                    "status": status,
                    "updated_at": now,
                    "finished_at": now,
                    "result": result,
                    "error": error,
                }
            )
            self.store.write_operation(record)
            self._running_operation_id = None
            self._release_run(record)
        run_id = str(record.get("run_id") or "")
        if run_id:
            bind_current_run(run_id)
            event_type = "operation_completed" if status == "succeeded" else "operation_failed"
            emit_current(
                category="operation",
                event_type=event_type,
                message="Operation completed." if status == "succeeded" else "Operation failed.",
                data=self._operation_data(record),
                timestamp=str(record.get("finished_at") or "") or None,
            )

    def _interrupt_record(self, record: dict[str, object], *, message: str) -> None:
        now = utc_now_iso()
        record.update(
            {
                "status": "interrupted",
                "updated_at": now,
                "finished_at": now,
                "result": None,
                "error": {
                    "ok": False,
                    "error_code": "operation_interrupted",
                    "message": message,
                },
            }
        )
        self.store.write_operation(record)
        operation_id = str(record.get("operation_id") or "")
        self._pending_events.pop(operation_id, None)
        if record.get("run_id"):
            self._emit_operation_event(record, event_type="operation_interrupted")

    def _operation_draft(self, record: dict[str, object], *, event_type: str) -> EventDraft:
        messages = {
            "operation_queued": "Operation queued.",
            "operation_started": "Operation started.",
            "operation_completed": "Operation completed.",
            "operation_failed": "Operation failed.",
            "operation_interrupted": "Operation interrupted.",
            "operation_killed": "Owner stopped the process.",
        }
        timestamp_key = {
            "operation_queued": "created_at",
            "operation_started": "started_at",
            "operation_completed": "finished_at",
            "operation_failed": "finished_at",
            "operation_interrupted": "finished_at",
            "operation_killed": "finished_at",
        }[event_type]
        return EventDraft(
            category="operation",
            event_type=event_type,
            message=messages[event_type],
            data=self._operation_data(record),
            timestamp=str(record.get(timestamp_key) or "") or None,
        )

    @staticmethod
    def _operation_data(record: dict[str, object]) -> dict[str, object]:
        error = record.get("error")
        return {
            "operation_command": str(record.get("command") or ""),
            "sync_mode": str(record.get("sync_mode") or ""),
            "error_code": str(error.get("error_code") or "") if isinstance(error, dict) else "",
        }

    def _emit_operation_event(self, record: dict[str, object], *, event_type: str) -> None:
        run_id = str(record.get("run_id") or "")
        if not run_id:
            return
        draft = self._operation_draft(record, event_type=event_type)
        emit_for_run(
            runtime_root=self.store.runtime_root,
            run_id=run_id,
            operation_id=str(record.get("operation_id") or "") or None,
            category=draft.category,
            event_type=draft.event_type,
            message=draft.message,
            data=draft.data,
            timestamp=draft.timestamp,
        )

    def _release_run(self, record: dict[str, object]) -> None:
        run_id = str(record.get("run_id") or "")
        operation_id = str(record.get("operation_id") or "")
        if run_id and self._active_by_run.get(run_id) == operation_id:
            self._active_by_run.pop(run_id, None)

    def _receipt(self, record: dict[str, object], *, replayed: bool) -> dict[str, object]:
        operation_id = str(record.get("operation_id") or "")
        return {
            "ok": True,
            "operation_id": operation_id,
            "operation_status": record.get("status"),
            "run_id": record.get("run_id"),
            "status_url": f"/api/v1/operations/{operation_id}",
            "idempotency_replayed": replayed,
        }

    def _public_operation(
        self,
        record: dict[str, object],
        *,
        include_terminal: bool,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "ok": True,
            "operation_id": record.get("operation_id"),
            "operation_status": record.get("status"),
            "command": record.get("command"),
            "process": record.get("process"),
            "run_id": record.get("run_id"),
            "requested_by": record.get("requested_by"),
            "sync_mode": record.get("sync_mode"),
            "created_at": record.get("created_at"),
            "started_at": record.get("started_at"),
            "finished_at": record.get("finished_at"),
        }
        if include_terminal:
            payload["result"] = self.public_value(record.get("result"))
            payload["error"] = self.public_value(record.get("error"))
        else:
            error = record.get("error")
            payload["error_code"] = error.get("error_code") if isinstance(error, dict) else None
        return self.public_value(payload)


def canonical_json_hash(value: dict[str, object]) -> str:
    try:
        encoded = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise HarnessError("invalid_request", "Request cannot be canonicalized.") from exc
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def sha256_text(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()
