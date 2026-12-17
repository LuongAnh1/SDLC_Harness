"""Chạy lệnh con có thời hạn và dừng cây tiến trình cho worker, workflow và verification."""

from __future__ import annotations

import os
import signal
import subprocess
from typing import Callable


_KILL_GRACE_SECONDS = 10


def run_bounded(
    argv: list[str],
    *,
    cwd: str,
    env: dict[str, str],
    timeout: int,
    on_start: Callable[[int], None] | None = None,
) -> subprocess.CompletedProcess[str]:
    """``subprocess.run`` whose timeout also ends the command's descendants.

    npm starts the real tool (Playwright, its webServers, Prisma) as a grandchild. Killing only
    npm leaves that grandchild holding the output pipes, and ``subprocess.run`` then waits for
    them forever after its own kill. Raises ``TimeoutExpired`` with the output read so far.
    """

    process = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        # POSIX: own process group so the whole tree can be signalled at once.
        start_new_session=os.name != "nt",
    )
    try:
        if on_start is not None:
            on_start(process.pid)
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_process_tree(process)
        try:
            stdout, stderr = process.communicate(timeout=_KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            # A descendant outlived the tree kill and still holds the pipes; give up on the output
            # rather than wait: the stage is already over.
            stdout, stderr = "", ""
        raise subprocess.TimeoutExpired(argv, timeout, output=stdout, stderr=stderr) from None
    except BaseException:
        kill_process_tree(process)
        raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def kill_process_group(pid: int) -> None:
    if os.name == "nt":
        # shortcut: taskkill /T follows parent PIDs, so a descendant whose parent already exited
        # escapes it; use a Job Object if verification ever leaks such processes.
        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=_KILL_GRACE_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass


def kill_process_tree(process: subprocess.Popen[str]) -> None:
    kill_process_group(process.pid)
    try:
        process.kill()
    except OSError:
        pass
