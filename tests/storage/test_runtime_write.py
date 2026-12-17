"""Writing state.json waits for a reader in another process instead of failing (WinError 5 on Windows)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

from sdlc_harness.application import hoc_read
from sdlc_harness.storage.runtime import RuntimeStore

RUN_ID = "run_20261217_000000_abcdef12"
_HOLD = "import sys, time\nwith open(sys.argv[1], 'rb'):\n    print('open', flush=True)\n    time.sleep(0.3)\n"


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to replace a file another process has open")
def test_write_state_waits_for_a_reader_that_holds_the_file(tmp_path: Path) -> None:
    store = RuntimeStore(repo_root=tmp_path, runtime_root=tmp_path / ".runtime")
    store.ensure_layout()
    path = store.state_path(RUN_ID)
    path.parent.mkdir(parents=True)
    path.write_text("{}", encoding="utf-8")
    reader = subprocess.Popen([sys.executable, "-c", _HOLD, str(path)], stdout=subprocess.PIPE, text=True)
    try:
        assert reader.stdout.readline().strip() == "open"
        started = time.monotonic()
        store._write_json(path, {"status": "after"})
        assert time.monotonic() - started > 0.05  # it really had to wait for the reader
    finally:
        reader.wait(timeout=30)
    assert '"after"' in path.read_text(encoding="utf-8")


def test_ops_read_retries_while_the_file_is_being_replaced(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "state.json"
    path.write_bytes(b'{"status": "ok"}')
    real_open, refusals = Path.open, []

    def refuse_twice(self, *args, **kwargs):
        if self == path and len(refusals) < 2:
            refusals.append(1)
            raise PermissionError(13, "Access is denied")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refuse_twice)
    assert hoc_read._bytes(path) == b'{"status": "ok"}'
    assert len(refusals) == 2
