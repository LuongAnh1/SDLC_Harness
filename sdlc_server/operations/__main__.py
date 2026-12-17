"""Execute a persisted ops job in this interpreter."""
import json
import os
from pathlib import Path
import sys
import time

from sdlc_harness.application import ApplicationCommand, ApplicationService
from sdlc_harness.core.errors import HarnessError
from sdlc_harness.events import event_scope
from sdlc_harness.storage.locks import RuntimeActionLock
import sdlc_sync
from .store import OperationStore, utc_now_iso


def run_job(path):
    job = json.loads(path.read_bytes())
    runtime = Path(job["runtime_root"])
    store = OperationStore(runtime_root=runtime)
    command = ApplicationCommand(**job["command"], runtime_root=runtime)
    run_id = command.arguments["run_id"]
    with RuntimeActionLock(path.with_name("alive.lock"), run_id=run_id):
        try:
            # Do not start a command that the parent died before registering.
            deadline = time.monotonic() + 15
            while (store.read_operation(job["operation_id"]).get("process") or {}).get("pid") != os.getpid():
                if time.monotonic() >= deadline:
                    raise HarnessError("operation_process_lost", "Server did not register the process.")
                time.sleep(0.025)
            with event_scope(runtime_root=runtime, command=command.name, operation_id=job["operation_id"], run_id=run_id):
                result = ApplicationService(root=Path(job["root"]), commands=sdlc_sync.COMMANDS).execute(command)
            terminal = {"exit_code": 0, "result": result}
        except HarnessError as exc:
            terminal = {"exit_code": 1, "error": exc.to_response()}
        except Exception as exc:
            terminal = {"exit_code": 1, "error": {"ok": False, "error_code": "internal_error", "message": str(exc)}}
        store._write_json(path.with_name("result.json"), {**terminal, "finished_at": utc_now_iso()})
    return terminal["exit_code"]


if __name__ == "__main__":
    sys.exit(run_job(Path(sys.argv[1])))
