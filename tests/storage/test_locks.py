"""A lock probe holds the lock for a moment; it must not make a real lock attempt fail."""
import threading
import time

import pytest

from sdlc_harness.core.errors import HarnessError
from sdlc_harness.storage.locks import RuntimeActionLock


def test_lock_waits_for_a_probe_to_let_go(tmp_path):
    path = tmp_path / "run.lock"
    probe = RuntimeActionLock(path, run_id="probe")
    probe.__enter__()
    threading.Timer(0.05, probe.__exit__, (None, None, None)).start()
    with RuntimeActionLock(path, run_id="run_x"):
        pass


def test_lock_still_refuses_a_real_holder_quickly(tmp_path):
    path = tmp_path / "run.lock"
    with RuntimeActionLock(path, run_id="run_x"):
        started = time.monotonic()
        with pytest.raises(HarnessError) as exc:
            with RuntimeActionLock(path, run_id="run_x"):
                pass
        assert exc.value.error_code == "run_action_locked"
        assert time.monotonic() - started < 1
