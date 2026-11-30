"""Machine resources during parallel H-OC turns (owner 2026-11-29: the number of parallel agents depends on the
machine; r4's 5-slot SQ ran with ~2.5 GB of 15.7 GB RAM free). Standard library only."""

from __future__ import annotations

from collections import deque
import ctypes
import os
import threading
import time


def _windows_memory() -> tuple[int, int] | None:
    class _Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [
            (name, ctypes.c_ulonglong) for name in (
                "total_phys", "avail_phys", "total_page", "avail_page", "total_virtual", "avail_virtual",
                "avail_extended")]

    status = _Status()
    status.length = ctypes.sizeof(_Status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
        return None
    return int(status.total_phys // 2**20), int(status.avail_phys // 2**20)


def free_ram_mb() -> int | None:
    """Available physical memory in MB, or None when the platform does not tell."""

    try:
        if os.name == "nt":
            memory = _windows_memory()
            return memory[1] if memory else None
        return int(os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**20)
    except (AttributeError, OSError, ValueError):
        return None


class Sampler:
    """Samples free RAM every `interval` seconds while a parallel batch runs (a daemon thread)."""

    def __init__(self, interval: float = 10.0, probe=free_ram_mb):
        self.interval, self.probe = interval, probe
        self.min_free_mb: int | None = None
        self.samples = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _sample(self) -> None:
        value = self.probe()
        if value is not None:
            self.samples += 1
            self.min_free_mb = value if self.min_free_mb is None else min(self.min_free_mb, value)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self._sample()

    def __enter__(self) -> "Sampler":
        self._sample()
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self._sample()


def total_ram_mb() -> int | None:
    """Physical memory the system can use, in MB, or None."""

    try:
        if os.name == "nt":
            memory = _windows_memory()
            return memory[0] if memory else None
        return int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2**20)
    except (AttributeError, OSError, ValueError):
        return None


class MemoryGuard:
    """Real-time free-RAM watch over one parallel batch (owner 2026-11-29: Chrome's appetite changes from minute to
    minute, so measure all along, keep a reserve and handle an overflow).

    soft: free RAM is below the reserve (start nothing new, hold back new browser runs);
    hard: free RAM stayed below the floor for `hold` samples in a row; `on_hard` runs (from the sampler thread) at
    most once per `cooldown` seconds, so one pause can free memory before the next is considered;
    steady: `claim` grants one load increase (a paused turn resuming, one more app copy) per run of samples at a level.
    """

    def __init__(self, *, reserve_mb: int, floor_mb: int, interval: float = 5.0, hold: int = 3, cooldown: float = 60.0,
                 probe=free_ram_mb, on_hard=None, clock=time.monotonic):
        self.reserve_mb, self.floor_mb = reserve_mb, floor_mb
        self.interval, self.hold, self.cooldown = interval, hold, cooldown
        self.probe, self.on_hard, self.clock = probe, on_hard, clock
        self.free_mb: int | None = None
        self.min_free_mb: int | None = None
        self.samples = self.soft_samples = self.hard_calls = 0
        self._below = 0
        self._last_hard: float | None = None
        self._history: deque[tuple[int, int]] = deque(maxlen=64)  # (sample number, free MB)
        self._claimed = 0  # the last sample a claim used
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    @property
    def soft(self) -> bool:
        return self.free_mb is not None and self.free_mb < self.reserve_mb

    def sample(self) -> None:
        value = self.probe()
        if value is None:
            return
        self.free_mb = value
        with self._lock:
            self.samples += 1
            self._history.append((self.samples, value))
        self.min_free_mb = value if self.min_free_mb is None else min(self.min_free_mb, value)
        self.soft_samples += int(self.soft)
        self._below = self._below + 1 if value < self.floor_mb else 0
        now = self.clock()
        if self._below >= self.hold and self.on_hard and (self._last_hard is None or now - self._last_hard >= self.cooldown):
            self._last_hard = now
            self.hard_calls += 1
            self.on_hard()

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            self.sample()

    def claim(self, level: int, samples: int) -> bool:
        """True when the last `samples` samples were all at least `level` MB and no earlier claim used any of them;
        so one paused turn resumes, or one app copy is added, per window (owner 2026-11-30: wait for stable RAM)."""

        with self._lock:
            recent = list(self._history)[-samples:]
            if len(recent) < samples or recent[0][0] <= self._claimed or any(value < level for _, value in recent):
                return False
            self._claimed = recent[-1][0]
            return True

    def wait_steady(self, level, *, limit: float, sleep=time.sleep) -> float | None:
        """Wait for a claim at `level()` MB over `hold` samples (the sampler thread measures); the seconds waited, or
        None when `limit` seconds passed first."""

        waited = 0.0
        while not self.claim(level(), self.hold):
            if waited >= limit:
                return None
            sleep(self.interval)
            waited += self.interval
        return waited

    def wait_until_ok(self, alone, *, limit: float = 1800.0, sleep=time.sleep, held=lambda: False) -> float:
        """Wait while the reserve is broken and another turn still runs (one turn always may run), and while
        `held()` (a paused turn still waits for memory); the seconds waited."""

        waited = 0.0
        while (held() or (self.soft and not alone())) and waited < limit:
            sleep(self.interval)
            waited += self.interval
            self.sample()
        return waited

    def __enter__(self) -> "MemoryGuard":
        self.sample()
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        self._thread.join(timeout=self.interval + 5)


def wait_for_ram(min_free_mb: int, *, limit: float = 600.0, interval: float = 5.0, probe=free_ram_mb,
                 sleep=time.sleep) -> float:
    """Wait until `min_free_mb` MB are free (at most `limit` seconds); the seconds waited. 0 disables the gate."""

    waited = 0.0
    while min_free_mb > 0 and waited < limit:
        free = probe()
        if free is None or free >= min_free_mb:
            break
        sleep(interval)
        waited += interval
    return waited
