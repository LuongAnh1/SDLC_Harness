"""Nạp cấu hình có hiệu lực cho từng lần gọi Harness.

Nguồn sau ghi đè nguồn trước. Trường dùng khi khởi động API chỉ đổi sau khi khởi động
lại server, nên cấu hình runtime chỉ được đặt các trường còn lại.

    Mặc định → `.env` ở gốc repo → cấu hình runtime → môi trường hệ điều hành → giá trị của lệnh
    `load_settings` → `resolve_config` → `Settings`
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path

from ..profiles import get_project_profile
from .config_schema import (
    config_field_index,
    normalize_config_value,
    serialize_config_value,
)
from .runtime_config import RuntimeConfigStore


@dataclass(frozen=True)
class Settings:
    """Cấu hình chung cho LLM, runtime state và tool sync."""

    repo_root: Path
    runtime_root: Path
    runtime_config_path: Path
    refiner_synthesis_timeout_seconds: int
    coverage_timeout_seconds: int
    requirement_contract_version: str
    design_step_review_enabled: bool
    design_step_review_input_enabled: bool
    design_step_review_output_enabled: bool
    implementation_plan_step_review_enabled: bool
    implementation_plan_step_review_input_enabled: bool
    implementation_plan_step_review_output_enabled: bool
    sync_mode: str
    atlassian_base_url: str
    atlassian_email: str
    atlassian_api_token: str
    jira_sync_enabled: bool
    jira_sync_issue_key: str
    confluence_sync_enabled: bool
    confluence_sync_space_id: str
    confluence_sync_parent_page_id: str
    project_profile_id: str | None
    target_repo_path: Path
    target_worktree_root: Path
    target_repo_remote: str
    target_base_branch: str
    implementation_branch_prefix: str
    api_host: str
    api_port: int
    api_token: str
    api_queue_limit: int
    api_shutdown_timeout_seconds: int
    phase_worker: str = "codex"
    phase_codex_model: str = "gpt-6-luna"
    phase_codex_effort: str = "max"
    phase_codex_reviewer_model: str = "gpt-6-sol"
    phase_codex_reviewer_effort: str = "high"
    hoc_parallel_agents: int = 3
    hoc_worker: str = "codex"
    hoc_codex_model: str = "gpt-6-luna"
    hoc_codex_effort: str = "max"
    hoc_codex_reviewer_model: str = "gpt-6-sol"
    hoc_codex_reviewer_effort: str = "high"
    hoc_execution_mode: str = "b"
    hoc_base_review_pause: bool = True
    hoc_qa_enabled: bool = True
    hoc_ux_enabled: bool = False
    hoc_ux_enabled_explicit: bool = False
    hoc_test_first: bool = True
    acceptance_lane: bool = False
    acceptance_codex_model: str = "gpt-6-luna"
    acceptance_codex_effort: str = "max"
    acceptance_reviewer_model: str = "gpt-6-sol"
    acceptance_reviewer_effort: str = "high"
    acceptance_turn_timeout: int = 3600
    hoc_qa_parallel: int = 3
    hoc_turn_timeout: int = 2700
    hoc_ram_reserve_percent: int = 15
    hoc_ram_floor_percent: int = 4
    hoc_qa_copies: bool = True
    hoc_qa_ram_mode: str = "risky"
    config_values: dict[str, str] = field(default_factory=dict, hash=False, repr=False, kw_only=True)
    config_sources: dict[str, str] = field(default_factory=dict, hash=False, repr=False, kw_only=True)
    sync_enabled: bool = True


@dataclass(frozen=True)
class ConfigResolution:
    values: dict[str, str]
    sources: dict[str, str]
    runtime_values: dict[str, object]
    runtime_config_path: Path
    runtime_config_label: str


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _read_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _bool_value(raw: str | None, *, default: bool = False) -> bool:
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int_value(
    raw: str | None,
    *,
    default: int,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    if raw is None:
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    normalized = max(minimum, value)
    return min(maximum, normalized) if maximum is not None else normalized


def resolve_config(
    *,
    root: Path | None = None,
    runtime_root: Path | None = None,
    overrides: dict[str, str] | None = None,
) -> ConfigResolution:
    root_path = (root or repo_root()).resolve()
    runtime_path = (runtime_root or root_path / ".runtime").resolve()
    fields = config_field_index()
    dotenv = _read_dotenv(root_path / ".env")

    locator_raw = os.environ.get(
        "SDLC_RUNTIME_CONFIG_FILE",
        dotenv.get("SDLC_RUNTIME_CONFIG_FILE", ""),
    ).strip()
    if locator_raw:
        config_path = Path(locator_raw).expanduser()
        if not config_path.is_absolute():
            config_path = root_path / config_path
        config_label = locator_raw.replace("\\", "/")
    else:
        config_path = runtime_path / "config.json"
        try:
            config_label = str(config_path.relative_to(root_path)).replace("\\", "/")
        except ValueError:
            config_label = ".runtime/config.json"
    config_path = config_path.resolve()
    runtime_values = RuntimeConfigStore(config_path).read()

    values = {name: serialize_config_value(field.get("default", "")) for name, field in fields.items()}
    sources = {name: "default" for name in fields}

    def apply(source_values: dict[str, object], source: str, *, allow_bootstrap: bool) -> None:
        for name, value in source_values.items():
            field = fields.get(name)
            if field is None or (field.get("bootstrap") and not allow_bootstrap):
                continue
            values[name] = serialize_config_value(value)
            sources[name] = source

    apply(dotenv, ".env", allow_bootstrap=True)
    apply(runtime_values, "runtime", allow_bootstrap=False)
    apply({name: os.environ[name] for name in fields if name in os.environ}, "os", allow_bootstrap=True)
    if overrides:
        apply({name: value for name, value in overrides.items() if value is not None}, "override", allow_bootstrap=True)

    # A4 cutover treats the retired blank profile value as the current default.
    # Keep the reported source so operators can still see where the stale value lives.
    if not values["SDLC_PROJECT_PROFILE"].strip():
        values["SDLC_PROJECT_PROFILE"] = "typescript_fullstack_v1"

    # The implicit location follows runtime_root in tests and alternate local runtimes.
    if not locator_raw:
        values["SDLC_RUNTIME_CONFIG_FILE"] = config_label
        sources["SDLC_RUNTIME_CONFIG_FILE"] = "default"
    return ConfigResolution(
        values=values,
        sources=sources,
        runtime_values=runtime_values,
        runtime_config_path=config_path,
        runtime_config_label=config_label,
    )


def load_settings(
    *,
    root: Path | None = None,
    runtime_root: Path | None = None,
    overrides: dict[str, str] | None = None,
) -> Settings:
    """Resolve settings without mutating process environment."""

    resolution = resolve_config(root=root, runtime_root=runtime_root, overrides=overrides)
    merged = resolution.values
    root_path = (root or repo_root()).resolve()
    runtime_path = (runtime_root or root_path / ".runtime").resolve()
    sync_mode = merged.get("SDLC_SYNC_MODE", "mock").strip().lower() or "mock"
    if sync_mode not in {"mock", "real", "both"}:
        sync_mode = "mock"
    project_profile_raw = merged.get("SDLC_PROJECT_PROFILE", "typescript_fullstack_v1").strip()
    project_profile_id = get_project_profile(
        project_profile_raw or "typescript_fullstack_v1"
    ).profile_id
    target_repo_path = Path(merged.get("SDLC_TARGET_REPO_PATH", str(root_path.parent / "SDLC_Target_TypeScript")))
    if not target_repo_path.is_absolute():
        target_repo_path = root_path / target_repo_path
    target_repo_path = target_repo_path.resolve()
    worktree_root_raw = merged.get("SDLC_TARGET_WORKTREE_ROOT", "").strip()
    target_worktree_root = Path(worktree_root_raw) if worktree_root_raw else target_repo_path.parent / f"{target_repo_path.name}-worktrees"
    if not target_worktree_root.is_absolute():
        target_worktree_root = root_path / target_worktree_root
    public = [key for key, spec in config_field_index().items() if not spec.get("secret")]
    return Settings(
        config_values={k: merged[k] for k in public},
        config_sources={k: resolution.sources[k] for k in public},
        repo_root=root_path,
        runtime_root=runtime_path,
        runtime_config_path=resolution.runtime_config_path,
        phase_worker=str(normalize_config_value(config_field_index()["SDLC_PHASE_WORKER"], merged["SDLC_PHASE_WORKER"])),
        phase_codex_model=merged["SDLC_PHASE_CODEX_MODEL"].strip() or Settings.phase_codex_model,
        phase_codex_effort=merged["SDLC_PHASE_CODEX_EFFORT"].strip() or Settings.phase_codex_effort,
        phase_codex_reviewer_model=merged["SDLC_PHASE_CODEX_REVIEWER_MODEL"].strip() or Settings.phase_codex_reviewer_model,
        phase_codex_reviewer_effort=(merged["SDLC_PHASE_CODEX_REVIEWER_EFFORT"].strip() or Settings.phase_codex_reviewer_effort),
        hoc_parallel_agents=_int_value(merged.get("SDLC_HOC_PARALLEL_AGENTS"), default=3, minimum=1, maximum=8),
        hoc_worker=str(normalize_config_value(config_field_index()["SDLC_HOC_WORKER"], merged["SDLC_HOC_WORKER"])),
        hoc_codex_model=merged.get("SDLC_HOC_CODEX_MODEL", "").strip() or "gpt-6-luna",
        hoc_codex_effort=merged.get("SDLC_HOC_CODEX_EFFORT", "").strip() or "max",
        hoc_codex_reviewer_model=merged["SDLC_HOC_CODEX_REVIEWER_MODEL"].strip() or Settings.hoc_codex_reviewer_model,
        hoc_codex_reviewer_effort=merged.get("SDLC_HOC_CODEX_REVIEWER_EFFORT", "").strip() or "high",
        hoc_execution_mode=merged.get("SDLC_HOC_EXECUTION_MODE", "").strip() or "b",
        hoc_base_review_pause=bool(normalize_config_value(
            config_field_index()["SDLC_HOC_BASE_REVIEW_PAUSE"], merged["SDLC_HOC_BASE_REVIEW_PAUSE"],
        )),
        refiner_synthesis_timeout_seconds=_int_value(
            merged["SDLC_PHASE1_REFINER_SYNTHESIS_TIMEOUT_SECONDS"], default=300, minimum=1, maximum=1800,
        ),
        coverage_timeout_seconds=_int_value(
            merged["SDLC_PHASE1_COVERAGE_TIMEOUT_SECONDS"], default=300, minimum=1, maximum=1800,
        ),
        hoc_qa_enabled=bool(normalize_config_value(
            config_field_index()["SDLC_HOC_QA_ENABLED"], merged["SDLC_HOC_QA_ENABLED"],
        )),
        hoc_ux_enabled=bool(normalize_config_value(
            config_field_index()["SDLC_HOC_UX_ENABLED"], merged["SDLC_HOC_UX_ENABLED"],
        )),
        hoc_ux_enabled_explicit=resolution.sources["SDLC_HOC_UX_ENABLED"] != "default",
        hoc_test_first=bool(normalize_config_value(
            config_field_index()["SDLC_HOC_TEST_FIRST"], merged["SDLC_HOC_TEST_FIRST"],
        )),
        acceptance_lane=bool(normalize_config_value(
            config_field_index()["SDLC_ACCEPTANCE_LANE"], merged["SDLC_ACCEPTANCE_LANE"],
        )),
        acceptance_codex_model=merged["SDLC_ACCEPTANCE_CODEX_MODEL"].strip() or "gpt-6-luna",
        acceptance_codex_effort=merged["SDLC_ACCEPTANCE_CODEX_EFFORT"].strip() or "max",
        acceptance_reviewer_model=merged["SDLC_ACCEPTANCE_REVIEWER_MODEL"].strip() or "gpt-6-sol",
        acceptance_reviewer_effort=merged["SDLC_ACCEPTANCE_REVIEWER_EFFORT"].strip() or "high",
        acceptance_turn_timeout=int(normalize_config_value(
            config_field_index()["SDLC_ACCEPTANCE_TURN_TIMEOUT"], merged["SDLC_ACCEPTANCE_TURN_TIMEOUT"],
        )),
        hoc_qa_parallel=_int_value(merged.get("SDLC_HOC_QA_PARALLEL"), default=3, minimum=1, maximum=8),
        hoc_turn_timeout=_int_value(merged.get("SDLC_HOC_TURN_TIMEOUT"), default=2700, minimum=300, maximum=7200),
        hoc_ram_reserve_percent=_int_value(merged.get("SDLC_HOC_RAM_RESERVE_PERCENT"), default=15, minimum=0, maximum=50),
        hoc_ram_floor_percent=_int_value(merged.get("SDLC_HOC_RAM_FLOOR_PERCENT"), default=4, minimum=0, maximum=25),
        hoc_qa_copies=bool(normalize_config_value(
            config_field_index()["SDLC_HOC_QA_COPIES"], merged["SDLC_HOC_QA_COPIES"],
        )),
        hoc_qa_ram_mode=str(normalize_config_value(
            config_field_index()["SDLC_HOC_QA_RAM_MODE"], merged["SDLC_HOC_QA_RAM_MODE"],
        )),
        requirement_contract_version="v2",
        design_step_review_enabled=_bool_value(
            merged.get("SDLC_DESIGN_STEP_REVIEW_ENABLED")
        ),
        design_step_review_input_enabled=_bool_value(
            merged.get("SDLC_DESIGN_STEP_REVIEW_INPUT_ENABLED"),
            default=True,
        ),
        design_step_review_output_enabled=_bool_value(
            merged.get("SDLC_DESIGN_STEP_REVIEW_OUTPUT_ENABLED"),
            default=True,
        ),
        implementation_plan_step_review_enabled=_bool_value(
            merged.get("SDLC_IMPLEMENTATION_PLAN_STEP_REVIEW_ENABLED")
        ),
        implementation_plan_step_review_input_enabled=_bool_value(
            merged.get("SDLC_IMPLEMENTATION_PLAN_STEP_REVIEW_INPUT_ENABLED"),
            default=True,
        ),
        implementation_plan_step_review_output_enabled=_bool_value(
            merged.get("SDLC_IMPLEMENTATION_PLAN_STEP_REVIEW_OUTPUT_ENABLED"),
            default=True,
        ),
        sync_enabled=_bool_value(merged.get("SDLC_SYNC_ENABLED"), default=True),
        sync_mode=sync_mode,
        atlassian_base_url=merged.get("ATLASSIAN_BASE_URL", "").rstrip("/"),
        atlassian_email=merged.get("ATLASSIAN_EMAIL", ""),
        atlassian_api_token=merged.get("ATLASSIAN_API_TOKEN", ""),
        jira_sync_enabled=_bool_value(merged.get("JIRA_SYNC_ENABLED")),
        jira_sync_issue_key=merged.get("JIRA_SYNC_ISSUE_KEY", ""),
        confluence_sync_enabled=_bool_value(merged.get("CONFLUENCE_SYNC_ENABLED")),
        confluence_sync_space_id=merged.get("CONFLUENCE_SYNC_SPACE_ID", ""),
        confluence_sync_parent_page_id=merged.get("CONFLUENCE_SYNC_PARENT_PAGE_ID", ""),
        project_profile_id=project_profile_id,
        target_repo_path=target_repo_path,
        target_worktree_root=target_worktree_root.resolve(),
        target_repo_remote=merged.get("SDLC_TARGET_REPO_REMOTE", "https://github.com/LuongAnh1/SDLC_Target_TypeScript.git"),
        target_base_branch=merged.get("SDLC_TARGET_BASE_BRANCH", "main").strip() or "main",
        implementation_branch_prefix=(merged.get("SDLC_IMPLEMENTATION_BRANCH_PREFIX", "feature").strip().strip("/") or "feature"),
        api_host=merged.get("SDLC_API_HOST", "127.0.0.1").strip() or "127.0.0.1",
        api_port=_int_value(merged.get("SDLC_API_PORT"), default=7788, minimum=1),
        api_token=merged.get("SDLC_API_TOKEN", ""),
        api_queue_limit=_int_value(merged.get("SDLC_API_QUEUE_LIMIT"), default=32, minimum=1),
        api_shutdown_timeout_seconds=_int_value(merged.get("SDLC_API_SHUTDOWN_TIMEOUT_SECONDS"), default=30, minimum=1),
    )
