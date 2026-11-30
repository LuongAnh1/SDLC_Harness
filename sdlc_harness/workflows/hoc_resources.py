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


def browser_slots(groups: int, share: float, *, risk: float = 0.05) -> int:
    """Browser runs to budget for `groups` agents that each run Playwright a `share` of the time (owner 2026-11-30):
    the least k >= 1 with P(X > k) <= `risk` for X ~ Binomial(groups, share). The rarer overlaps queue."""

    from math import comb

    tail = 1.0
    for k in range(groups + 1):
        tail -= comb(groups, k) * share ** k * (1 - share) ** (groups - k)
        if k >= 1 and tail <= risk + 1e-12:
            return k
    return max(1, groups)


class BrowserQueue:
    """First come, first served Playwright runs of parallel QA groups (owner 2026-11-30: a run waits for RAM instead of
    the whole agent turn being killed). A run starts when none runs or when free RAM minus one browser run stays at or
    above `line`; until `configure`, every run starts at once. Each finished run is kept in `runs` (for the share)."""

    def __init__(self, *, probe=free_ram_mb, interval: float = 1.0, max_hold: float = 1800.0, clock=time.monotonic):
        self.probe, self.interval, self.max_hold, self.clock = probe, interval, max_hold, clock
        self.browser_mb: int | None = None
        self.line_mb: int | None = None
        self.runs: list[dict] = []
        self._held: dict[str, tuple[str, float, float]] = {}  # lease -> (holder, asked, granted)
        self._waiting: list[str] = []
        self._next = 0
        self._closed = False
        self._cond = threading.Condition()

    def close(self) -> None:
        """The batch is over: a run still waiting gets no lease, every held lease ends."""

        with self._cond:
            self._closed = True
            for lease in list(self._held):
                self._finish(lease, self.clock())
            self._cond.notify_all()

    def configure(self, *, browser_mb: int, line_mb: int) -> None:
        with self._cond:
            self.browser_mb, self.line_mb = browser_mb, line_mb
            self._cond.notify_all()

    def _room(self) -> bool:
        if not self._held or self.line_mb is None or self.browser_mb is None:
            return True
        free = self.probe()
        return free is None or free - self.browser_mb >= self.line_mb

    def acquire(self, holder: str, *, alive=lambda: True, beat: float = 20.0) -> str | None:
        """A lease once this run may start, keeping its place in the queue; every `beat` seconds `alive()` is asked
        (it keeps the caller's connection open) and a False gives the place up (None)."""

        asked = last = self.clock()
        with self._cond:
            self._next += 1
            ticket = f"{holder}#{self._next}"
            self._waiting.append(ticket)
            try:
                while not self._closed:
                    now = self.clock()
                    for lease, (_who, _asked, granted) in list(self._held.items()):
                        if now - granted > self.max_hold:  # a run that never said it ended
                            self._finish(lease, now)
                    if self._waiting[0] == ticket and self._room():
                        self._held[ticket] = (holder, asked, now)
                        return ticket
                    if now - last >= beat:
                        last = now
                        if not alive():
                            return None
                    self._cond.wait(self.interval)
            finally:
                self._waiting.remove(ticket)
                self._cond.notify_all()

    def _finish(self, lease: str, now: float) -> None:
        holder, asked, granted = self._held.pop(lease)
        self.runs.append({"holder": holder, "waited_seconds": round(granted - asked, 1),
                          "held_seconds": round(now - granted, 1)})

    def release(self, lease: str) -> None:
        with self._cond:
            if lease in self._held:
                self._finish(lease, self.clock())
            self._cond.notify_all()

    def release_holder(self, holder: str) -> None:
        """End every run of `holder` (its turn ended; a killed Playwright never says it ended)."""

        with self._cond:
            for lease, (who, _asked, _granted) in list(self._held.items()):
                if who == holder:
                    self._finish(lease, self.clock())
            self._cond.notify_all()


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
