"""Khai báo kiểu dữ liệu và hằng dùng chung trong các stage của Phase 4.

`HocExecutionContext` mang cấu hình đã ghim, worktree và các công cụ của run.
`_Actor` nhận diện agent. `_Checked` và `_TestFirstChecked` mang kết quả kiểm lượt.
Các stage dùng cùng kiểu khi bàn giao công việc qua hàng đợi.

`_qa_writer` và `_qa_role` nhận diện vai QA. Các stage dùng `_Stopped` và
`_Interrupted` để báo điểm dừng hoặc gián đoạn về nơi điều phối.
`HocExecutionResult` mang trạng thái và tham chiếu artifact về workflow."""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
import re
from typing import Protocol

from ....agents.execution import merge_queue as git
from ....core.config import Settings
from ....workers.codex import CodexMcp, CodexTurn
from ....verification.policy import VerificationStagePolicy
from ....storage.runtime import RuntimeStore
from ....verification.runner import VerificationRunner
from ....workspaces.agent_worktrees import AgentWorktrees
from .e2e import SelectedTestRunner, run_selected_tests
from ..qa import resources as hoc_resources
from ..qa.runtime import check_sources as check_qa_sources, run_evidence as run_qa_evidence

_FIX_BUDGET = 2
_S5_SCOPE_REVIEW_LIMIT = 4
_MEMORY_WAIT_SAMPLES = 360  # a paused QA turn waits at most this many guard samples (30 min at 5 s), then the run stops
_INTERRUPT = "Your previous turn was interrupted; the worktree may already hold part of the work."
_QA_BUDGET_EXHAUSTED = "QA repair budget exhausted"
_UX_BUDGET_EXHAUSTED = "UX repair budget exhausted"
_QA_BUDGET = "qa_repairs"
_UX_BUDGET = "ux_repairs"


class _Worker(Protocol):
    def turn(self, *, role: str, root: Path, task: str, timeout: int, read_only: bool = False,
             env: dict[str, str] | None = None, mcp: CodexMcp | None = None) -> CodexTurn: ...


@dataclass(frozen=True)
class HocExecutionContext:
    settings: Settings
    store: RuntimeStore
    run_id: str
    plan: Mapping[str, object]
    mode: str
    requirement_markdown: str
    design_markdown: str
    known_ids: Collection[str]
    barrels: Collection[str]
    verification_policy: VerificationStagePolicy
    worker: _Worker
    worktrees: AgentWorktrees
    gate_factory: Callable[..., Callable[[Path], git.GateResult]]
    timeout: int = 1800
    pause_after_base: bool = False
    new_design_files: Collection[str] = ()
    integration_facts: str = ""
    plan_report: str = ""
    pipeline_runner: VerificationRunner | None = None
    # Recreates the run database before each full pipeline (owner 2026-12-01); None uses e2e.fresh_run_database
    # with the real pipeline and nothing with a stand-in `pipeline_runner`.
    database_reset: Callable[[Path], None] | None = None
    selected_test_runner: SelectedTestRunner = run_selected_tests
    approval_commit: str | None = None
    # Opens the run's services for one integration turn and yields the turn's extra environment (e2e.py).
    e2e_session: Callable[[Path], AbstractContextManager[dict[str, str]]] | None = None
    seed_test_session: Callable[[Path], AbstractContextManager[dict[str, str]]] | None = None
    qa_enabled: bool = False
    requirement_trace: Mapping[str, object] = field(default_factory=dict)
    design_trace: Mapping[str, object] = field(default_factory=dict)
    qa_session: Callable[[Path], AbstractContextManager[dict[str, str]]] | None = None
    # One app copy per parallel QA slot, {name: env} (qa.runtime.qa_group_session); None shares one service.
    qa_group_session: Callable[[Path, list[str]], AbstractContextManager[dict[str, dict[str, str]]]] | None = None
    qa_parallel: int = 1
    # Real-time RAM guard of parallel QA batches (owner 2026-11-29): reserve and hard floor as % of the machine's RAM;
    # 0 turns it off. The probes are injectable for tests.
    ram_reserve_percent: int = 0
    ram_floor_percent: int = 0
    memory_total: Callable[[], int | None] | None = hoc_resources.total_ram_mb
    memory_probe: Callable[[], int | None] | None = None
    memory_interval: float | None = None
    # Measures the RAM one browser run takes on an app copy, (root, env, probe=...) -> {"browser_mb", "exit_code", ...}
    # (qa.runtime.calibrate_browser). With the reserve and the copy cost measured as copies start it sets how many
    # QA groups run at once (owner 2026-11-30: measured, never a fixed guess). None keeps the configured width.
    qa_calibrate: Callable[..., dict] | None = None
    # The line free RAM must stay above when groups start and browser runs get a slot: "safe" = the reserve,
    # "risky" = the floor plus one browser run (owner 2026-11-30, SDLC_HOC_QA_RAM_MODE).
    qa_ram_mode: str = "safe"
    qa_source_checker: Callable[[Path, list[str]], dict[str, list[dict[str, str]]]] = check_qa_sources
    qa_runner: Callable[..., tuple[dict, int]] = run_qa_evidence
    ux_enabled: bool = False
    ux_session: Callable[[Path], AbstractContextManager[dict]] | None = None
    ux_web_package: str | None = None
    test_first: bool = False
    acceptance_target: int | None = None
    acceptance_runner: Callable[..., dict] | None = None
    acceptance_typecheck: Callable[..., None] | None = None
    acceptance_browser: Callable[..., AbstractContextManager[CodexMcp | None]] | None = None


@dataclass(frozen=True)
class HocExecutionResult:
    status: str
    reason: str
    artifacts: dict[str, str]
    agent: str | None = None


@dataclass(frozen=True)
class _Actor:
    id: str
    number: int | None
    branch: str
    turns: tuple[tuple[str, ...], ...]
    units: dict[str, list[str]]


@dataclass(frozen=True)
class _Checked:
    result: git.QueueResult
    answer: str
    session_id: str
    causes: tuple[dict[str, str], ...] = ()
    details: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class _TestFirstChecked:
    files: list[dict[str, str]]
    session_id: str


class _Stopped(RuntimeError):
    pass


class _Interrupted(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


_QA_WRITER = re.compile(r"qa(-g[1-9][0-9]*)?")
_QA_ROLE = re.compile(r"(reviewer-)?qa(-g[1-9][0-9]*)?")


def _qa_writer(role: str) -> bool:
    return _QA_WRITER.fullmatch(role) is not None


def _qa_role(role: str) -> bool:
    return _QA_ROLE.fullmatch(role) is not None
