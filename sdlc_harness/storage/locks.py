"""Khóa file bằng cơ chế của hệ điều hành để các thao tác trên cùng tài nguyên chạy lần lượt.
`RuntimeActionLock` chờ khoảng 0,2 giây (phép thử khóa chỉ giữ khóa một thoáng) rồi báo lỗi nếu vẫn không lấy được.
`WorkspaceFileLock` dùng mã lỗi riêng cho workspace."""

from __future__ import annotations

import errno
import os
from pathlib import Path
import time
from types import TracebackType
from typing import BinaryIO

from ..core.errors import HarnessError

BUSY_ERRNOS = {errno.EACCES, errno.EAGAIN, errno.EDEADLK}


class RuntimeActionLock:
    """Non-blocking OS lock used to serialize mutations for one run."""

    def __init__(
        self,
        path: Path,
        *,
        run_id: str | None,
        error_code: str = "run_action_locked",
        locked_message: str | None = None,
    ):
        self.path = path
        self.run_id = run_id
        self.error_code = error_code
        self.locked_message = locked_message
        self._handle: BinaryIO | None = None

    def __enter__(self) -> "RuntimeActionLock":
        handle: BinaryIO | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle = self.path.open("a+b")
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            for attempt in range(10):
                try:
                    self._acquire(handle)
                    break
                except OSError as exc:
                    # A probe (`hoc_read._lock_held`) holds the lock for a moment; a real holder keeps it.
                    if exc.errno not in BUSY_ERRNOS or attempt == 9:
                        raise
                    time.sleep(0.02)
            self._handle = handle
            return self
        except OSError as exc:
            if handle is not None:
                handle.close()
            raise HarnessError(
                self.error_code,
                self.locked_message or f"Another action is already mutating run {self.run_id}.",
                run_id=self.run_id,
            ) from exc

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        handle = self._handle
        if handle is None:
            return
        try:
            self._release(handle)
        finally:
            handle.close()
            self._handle = None

    @staticmethod
    def _release(handle: BinaryIO) -> None:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _acquire(handle: BinaryIO) -> None:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


class WorkspaceFileLock(RuntimeActionLock):
    """Khóa workspace bằng cơ chế của RuntimeActionLock với mã lỗi riêng."""

    def __init__(self, path: Path, *, run_id: str | None = None):
        super().__init__(path, run_id=run_id, error_code="run_workspace_locked",
                         locked_message=f"Workspace lock is already held: {path.name}")
