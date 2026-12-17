"""Durable operation receipts, process recovery and owner stops (no Codex)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from sdlc_harness.application import ApplicationCommand, ApplicationService
from sdlc_harness.application.hoc_read import _lock_held
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.core.process import kill_process_tree
from sdlc_server.operations import OperationManager, OperationStore
from sdlc_server.operations.process import open_process


def wait_for(read):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if result := read():
            return result
        time.sleep(0.025)
    pytest.fail("Timed out waiting for " + str(read))


def submit(manager, run_id="run_missing", key="one"):
    return manager.submit(command=ApplicationCommand(name="continue-run", arguments={"run_id": run_id},
                          runtime_root=manager.store.runtime_root), public_command="continue_run", run_id=run_id,
                          requested_by="owner", sync_mode="mock", idempotency_key=key, canonical_request={"run": run_id}
                          )["operation_id"]


def test_real_process_publishes_failed_result_and_exit_code(tmp_path):
    children = []

    def launch(job):
        child = open_process(job)
        children.append(child)
        return child

    store = OperationStore(runtime_root=tmp_path / "runtime")
    manager = OperationManager(store=store, application_service=ApplicationService(root=tmp_path),
                               queue_limit=1, open_process=launch)
    try:
        op = submit(manager)
        wait_for(lambda: store.read_operation(op)["status"] == "failed")
        public = manager.get_public_operation(op)
        child, = children
        assert child.wait(timeout=5) == 1
        assert public["process"]["pid"] == child.pid != os.getpid()
        log = store.runtime_root / "runs/run_missing" / public["process"]["log"]
        assert log.is_file()
        job = json.loads(log.with_name("job.json").read_bytes())
        assert job["root"] == str(tmp_path) and job["runtime_root"] == str(store.runtime_root)
        terminal = json.loads(log.with_name("result.json").read_bytes())
        assert terminal["finished_at"] and terminal["exit_code"] == 1
        assert terminal["error"] == public["error"] and public["error"]["error_code"] == "run_not_found"
    finally:
        manager.shutdown(timeout_seconds=2)


@pytest.mark.parametrize("succeeded", [True, False])
def test_startup_finalizes_finished_or_lost_process(tmp_path, succeeded):
    store = OperationStore(runtime_root=tmp_path)
    record = store.create_operation(command="continue_run", run_id="run_process", requested_by="owner", sync_mode="mock",
                                    request_hash="req", idempotency_key_hash="sha256:" + "a" * 64)
    op = record["operation_id"]
    log = f"ops_processes/{op}/output.log"
    store.write_operation({**record, "status": "running", "process": dict(pid=1, log=log, started_at=record["created_at"])})
    run = tmp_path / "runs/run_process"
    directory = (run / log).parent
    directory.mkdir(parents=True)
    (run / "stop_request.json").write_text('{"reason":"pause"}')
    if succeeded:
        (directory / "result.json").write_text(json.dumps({"exit_code": 0, "finished_at": record["created_at"],
                                                           "result": {"ok": True}}))
    manager = OperationManager(store=store, application_service=ApplicationService(root=tmp_path), queue_limit=1)
    try:
        public = manager.get_public_operation(op)
        if succeeded:
            assert public["operation_status"] == "succeeded" and public["result"] == {"ok": True}
        else:
            assert public["operation_status"] == "failed" and public["error"]["error_code"] == "operation_process_lost"
        assert not (run / "stop_request.json").exists() and len(list((run / "audit").glob("stop_request_*.json"))) == 1
        assert manager.active_process("run_process") is None
    finally:
        manager.shutdown(timeout_seconds=2)


def test_live_process_reattaches_and_stop_kills_grandchild(tmp_path):
    store = OperationStore(runtime_root=tmp_path / "runtime")
    service = ApplicationService(root=tmp_path)
    children = []
    grandchild = """
import sys, time
from pathlib import Path
from sdlc_harness.storage.locks import RuntimeActionLock
with RuntimeActionLock(Path(sys.argv[1]), run_id="run_process"):
    time.sleep(30)
"""
    worker = """
import subprocess, sys, time
from pathlib import Path
from sdlc_harness.storage.locks import RuntimeActionLock
directory = Path(sys.argv[1]).parent
with RuntimeActionLock(directory / "alive.lock", run_id="run_process"):
    subprocess.Popen([sys.executable, "-c", sys.argv[2], str(directory / "grandchild.lock")])
    time.sleep(30)
"""

    def launch(job):
        flags = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
        with job.with_name("output.log").open("wb") as log:
            child = subprocess.Popen([sys.executable, "-c", worker, str(job), grandchild],
                                     cwd=Path(__file__).resolve().parents[2], stdin=subprocess.DEVNULL,
                                     stdout=log, stderr=subprocess.STDOUT, **flags)
        children.append(child)
        return child

    manager = OperationManager(store=store, application_service=service, queue_limit=2, open_process=launch)
    try:
        op = submit(manager, "run_process")
        wait_for(lambda: manager.active_process("run_process"))
        run = store.runtime_root / "runs/run_process"
        directory = run / "ops_processes" / op
        wait_for(lambda: _lock_held(directory / "grandchild.lock"))
        assert manager.run_when_idle(lambda: "saved") == "saved"
        manager.shutdown(timeout_seconds=2)
        manager = OperationManager(store=store, application_service=service, queue_limit=2)
        assert manager.active_process("run_process")["pid"] == children[0].pid
        with pytest.raises(HarnessError) as exc:
            submit(manager, "run_process", "duplicate")
        assert exc.value.error_code == "run_operation_in_progress"
        with pytest.raises(HarnessError) as exc:
            manager.stop_run(run, "now", "old dialog", "owner", '"old-operation"')
        assert exc.value.error_code == "run_process_not_found"
        (run / "stop_request.json").write_text('{"reason":"pause"}')
        assert manager.stop_run(run, "now", "test", "owner")["operation_id"] == op
        children[0].wait(timeout=5)
        wait_for(lambda: not _lock_held(directory / "grandchild.lock"))
        assert manager.active_process("run_process") is None
        public = manager.get_public_operation(op)
        assert public["operation_status"] == "interrupted" and public["error"]["error_code"] == "operation_killed"
        assert list((run / "audit").glob("stop_request_*.json"))
        assert "operation_killed" in (run / "events.jsonl").read_text(encoding="utf-8")
    finally:
        for child in children:
            if child.poll() is None:
                kill_process_tree(child)
                child.wait(timeout=5)
        manager.shutdown(timeout_seconds=2)
