"""Nạp cấu hình cho SDLC Harness.

Thiết lập workflow dùng thứ tự ưu tiên: mặc định trong code, `.env` ở thư mục
gốc, cấu hình runtime, môi trường OS thật, rồi override từ invocation/action.
Các trường bootstrap API không bao giờ lấy từ cấu hình runtime vì thay đổi
chúng đòi hỏi khởi động lại server.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from ..profiles import get_project_profile
from .config_schema import (
    PHASE1_LLM_PROFILE_DEFAULTS,
    PHASE2_LLM_PROFILE_DEFAULTS,
    PHASE3_LLM_PROFILE_DEFAULTS,
    PHASE4_LLM_PROFILE_DEFAULTS,
    config_field_index,
    normalize_config_value,
    serialize_config_value,
)
from .runtime_config import RuntimeConfigStore


@dataclass(frozen=True)
class LlmCallProfile:
    """Provider controls for one named LLM call type."""

    model: str
    thinking_effort: str
    max_tokens: int
    timeout_seconds: int
    accepts_images: bool = False


@dataclass(frozen=True)
class Settings:
    """Cấu hình chung cho LLM, runtime state và tool sync."""

    repo_root: Path
    runtime_root: Path
    runtime_config_path: Path
    llm_mode: str
    llm_api_key: str
    llm_base_url: str
    llm_model: str
    llm_thinking_mode: str
    llm_timeout_seconds: int
    llm_structured_max_tokens: int
    llm_context_window_tokens: int
    phase1_llm_profiles: dict[str, LlmCallProfile]
    phase2_llm_profiles: dict[str, LlmCallProfile]
    phase3_llm_profiles: dict[str, LlmCallProfile]
    phase4_llm_profiles: dict[str, LlmCallProfile]
    requirement_max_tool_actions: int
    requirement_max_action_retries: int
    developer_max_actions_per_item: int
    developer_verification_repair_action_reserve: int
    developer_max_action_retries: int
    developer_package_tool_timeout_seconds: int
    developer_working_memory_evidence_chars: int
    requirement_contract_version: str
    design_repair_limit: int
    design_llm_call_budget: int
    designer_partition_action_budget: int
    designer_scenario_repair_action_budget: int
    designer_finalization_action_budget: int
    designer_global_action_hard_cap: int
    design_step_review_enabled: bool
    design_step_review_input_enabled: bool
    design_step_review_output_enabled: bool
    browser_readiness_repair_limit: int
    browser_polish_repair_limit: int
    browser_qa_repair_limit: int
    browser_journey_patch_limit: int
    browser_max_images_per_call: int
    uiux_skill_root: Path | None
    uiux_skill_timeout_seconds: int
    implementation_plan_repair_limit: int
    implementation_plan_step_review_enabled: bool
    implementation_plan_step_review_input_enabled: bool
    implementation_plan_step_review_output_enabled: bool
    implementation_repair_limit: int
    implementation_validation_call_budget: int
    implementation_validation_step_review_enabled: bool
    implementation_validation_step_review_input_enabled: bool
    implementation_validation_step_review_output_enabled: bool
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
    phase1_opencode_model: str = "deepseek/deepseek-flash#high"
    phase_worker: str = "opencode"
    phase_codex_model: str = "gpt-6-luna"
    phase_codex_effort: str = "max"
    phase_codex_reviewer_model: str = "gpt-6-sol"
    phase_codex_reviewer_effort: str = "high"
    phase1_opencode_reviewer_model: str = "deepseek/deepseek-v4-pro#high"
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


def _phase1_llm_profiles(
    merged: dict[str, str],
    *,
    default_model: str,
) -> dict[str, LlmCallProfile]:
    profiles: dict[str, LlmCallProfile] = {}
    for profile_name, defaults in PHASE1_LLM_PROFILE_DEFAULTS.items():
        prefix = f"SDLC_PHASE1_{profile_name.upper()}"
        effort_default = str(defaults["effort"])
        effort = merged.get(f"{prefix}_THINKING_EFFORT", effort_default).strip().lower()
        if effort not in {"none", "low", "high", "max"}:
            effort = effort_default
        profiles[profile_name] = LlmCallProfile(
            model=merged.get(f"{prefix}_MODEL", "").strip() or default_model,
            thinking_effort=effort,
            max_tokens=_int_value(
                merged.get(f"{prefix}_MAX_TOKENS"),
                default=int(defaults["max_tokens"]),
                minimum=1024,
                maximum=384000,
            ),
            timeout_seconds=_int_value(
                merged.get(f"{prefix}_TIMEOUT_SECONDS"),
                default=int(defaults["timeout"]),
                minimum=1,
                maximum=1800,
            ),
        )
    return profiles


def phase1_llm_call_options(
    settings: object,
    profile_name: str,
    *,
    fallback_max_tokens: int = 8192,
) -> dict[str, object]:
    profiles = getattr(settings, "phase1_llm_profiles", {})
    profile = profiles.get(profile_name) if isinstance(profiles, dict) else None
    if not isinstance(profile, LlmCallProfile):
        return {"max_tokens": fallback_max_tokens}
    return {
        "model": profile.model,
        "reasoning_effort": profile.thinking_effort,
        "max_tokens": profile.max_tokens,
        "timeout_seconds": profile.timeout_seconds,
    }


def _phase2_llm_profiles(
    merged: dict[str, str],
    *,
    default_model: str,
) -> dict[str, LlmCallProfile]:
    profiles: dict[str, LlmCallProfile] = {}
    for profile_name, defaults in PHASE2_LLM_PROFILE_DEFAULTS.items():
        prefix = f"SDLC_PHASE2_{profile_name.upper()}"
        effort_default = str(defaults["effort"])
        effort = merged.get(f"{prefix}_THINKING_EFFORT", effort_default).strip().lower()
        if effort not in {"none", "low", "high", "max"}:
            effort = effort_default
        profiles[profile_name] = LlmCallProfile(
            model=merged.get(f"{prefix}_MODEL", "").strip() or default_model,
            thinking_effort=effort,
            max_tokens=_int_value(
                merged.get(f"{prefix}_MAX_TOKENS"),
                default=int(defaults["max_tokens"]),
                minimum=1024,
                maximum=384000,
            ),
            timeout_seconds=_int_value(
                merged.get(f"{prefix}_TIMEOUT_SECONDS"),
                default=int(defaults["timeout"]),
                minimum=1,
                maximum=1800,
            ),
        )
    return profiles


def phase2_llm_call_options(
    settings: object,
    profile_name: str,
    *,
    fallback_max_tokens: int = 8192,
) -> dict[str, object]:
    profiles = getattr(settings, "phase2_llm_profiles", {})
    profile = profiles.get(profile_name) if isinstance(profiles, dict) else None
    if not isinstance(profile, LlmCallProfile):
        return {"max_tokens": fallback_max_tokens}
    return {
        "model": profile.model,
        "reasoning_effort": profile.thinking_effort,
        "max_tokens": profile.max_tokens,
        "timeout_seconds": profile.timeout_seconds,
    }


def _phase3_llm_profiles(
    merged: dict[str, str],
    *,
    default_model: str,
) -> dict[str, LlmCallProfile]:
    profiles: dict[str, LlmCallProfile] = {}
    for profile_name, defaults in PHASE3_LLM_PROFILE_DEFAULTS.items():
        prefix = f"SDLC_PHASE3_{profile_name.upper()}"
        effort_default = str(defaults["effort"])
        effort = merged.get(f"{prefix}_THINKING_EFFORT", effort_default).strip().lower()
        if effort not in {"none", "low", "high", "max"}:
            effort = effort_default
        profiles[profile_name] = LlmCallProfile(
            model=merged.get(f"{prefix}_MODEL", "").strip() or default_model,
            thinking_effort=effort,
            max_tokens=_int_value(
                merged.get(f"{prefix}_MAX_TOKENS"),
                default=int(defaults["max_tokens"]),
                minimum=1024,
                maximum=384000,
            ),
            timeout_seconds=_int_value(
                merged.get(f"{prefix}_TIMEOUT_SECONDS"),
                default=int(defaults["timeout"]),
                minimum=1,
                maximum=1800,
            ),
        )
    return profiles


def phase3_llm_call_options(
    settings: object,
    profile_name: str,
    *,
    fallback_max_tokens: int = 8192,
) -> dict[str, object]:
    profiles = getattr(settings, "phase3_llm_profiles", {})
    profile = profiles.get(profile_name) if isinstance(profiles, dict) else None
    if not isinstance(profile, LlmCallProfile):
        return {"max_tokens": fallback_max_tokens}
    return {
        "model": profile.model,
        "reasoning_effort": profile.thinking_effort,
        "max_tokens": profile.max_tokens,
        "timeout_seconds": profile.timeout_seconds,
    }


def _phase4_llm_profiles(
    merged: dict[str, str],
    *,
    default_model: str,
) -> dict[str, LlmCallProfile]:
    profiles: dict[str, LlmCallProfile] = {}
    for profile_name, defaults in PHASE4_LLM_PROFILE_DEFAULTS.items():
        prefix = f"SDLC_PHASE4_{profile_name.upper()}"
        model_default = str(defaults.get("model") or default_model)
        effort_default = str(defaults["effort"])
        effort = merged.get(f"{prefix}_THINKING_EFFORT", effort_default).strip().lower()
        if effort not in {"none", "low", "high", "max"}:
            effort = effort_default
        profiles[profile_name] = LlmCallProfile(
            model=merged.get(f"{prefix}_MODEL", model_default).strip() or model_default,
            thinking_effort=effort,
            max_tokens=_int_value(
                merged.get(f"{prefix}_MAX_TOKENS"),
                default=int(defaults["max_tokens"]),
                minimum=1024,
                maximum=384000,
            ),
            timeout_seconds=_int_value(
                merged.get(f"{prefix}_TIMEOUT_SECONDS"),
                default=int(defaults["timeout"]),
                minimum=1,
                maximum=1800,
            ),
            accepts_images=bool(defaults.get("accepts_images", False)),
        )
    return profiles


def phase4_llm_call_options(
    settings: object,
    profile_name: str,
    *,
    fallback_max_tokens: int = 8192,
) -> dict[str, object]:
    profiles = getattr(settings, "phase4_llm_profiles", {})
    profile = profiles.get(profile_name) if isinstance(profiles, dict) else None
    if not isinstance(profile, LlmCallProfile):
        return {"max_tokens": fallback_max_tokens}
    options: dict[str, object] = {
        "model": profile.model,
        "reasoning_effort": profile.thinking_effort,
        "max_tokens": profile.max_tokens,
        "timeout_seconds": profile.timeout_seconds,
    }
    if profile.accepts_images:
        options["accepts_images"] = True
    return options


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
    llm_thinking_mode = merged.get("SDLC_LLM_THINKING_MODE", "disabled").strip().lower()
    if llm_thinking_mode not in {"disabled", "enabled"}:
        llm_thinking_mode = "disabled"
    project_profile_raw = merged.get("SDLC_PROJECT_PROFILE", "typescript_fullstack_v1").strip()
    uiux_skill_root_raw = merged.get("SDLC_UIUX_SKILL_ROOT", "").strip()
    uiux_skill_root = Path(uiux_skill_root_raw).expanduser() if uiux_skill_root_raw else None
    if uiux_skill_root is not None and not uiux_skill_root.is_absolute():
        uiux_skill_root = root_path / uiux_skill_root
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
    llm_model = merged.get("SDLC_LLM_MODEL", "deepseek-flash")
    return Settings(
        repo_root=root_path,
        runtime_root=runtime_path,
        runtime_config_path=resolution.runtime_config_path,
        llm_mode=merged.get("SDLC_LLM_MODE", "fake").strip().lower() or "fake",
        llm_api_key=merged.get("SDLC_LLM_API_KEY", ""),
        llm_base_url=merged.get("SDLC_LLM_BASE_URL", "https://api.deepseek.com"),
        llm_model=llm_model,
        phase1_opencode_model=merged["SDLC_PHASE1_OPENCODE_MODEL"].strip() or Settings.phase1_opencode_model,
        phase_worker=str(normalize_config_value(config_field_index()["SDLC_PHASE_WORKER"], merged["SDLC_PHASE_WORKER"])),
        phase_codex_model=merged["SDLC_PHASE_CODEX_MODEL"].strip() or Settings.phase_codex_model,
        phase_codex_effort=merged["SDLC_PHASE_CODEX_EFFORT"].strip() or Settings.phase_codex_effort,
        phase_codex_reviewer_model=merged["SDLC_PHASE_CODEX_REVIEWER_MODEL"].strip() or Settings.phase_codex_reviewer_model,
        phase_codex_reviewer_effort=(merged["SDLC_PHASE_CODEX_REVIEWER_EFFORT"].strip() or Settings.phase_codex_reviewer_effort),
        phase1_opencode_reviewer_model=(
            merged["SDLC_PHASE1_OPENCODE_REVIEWER_MODEL"].strip() or Settings.phase1_opencode_reviewer_model
        ),
        hoc_parallel_agents=_int_value(merged.get("SDLC_HOC_PARALLEL_AGENTS"), default=3, minimum=1, maximum=8),
        hoc_worker=merged.get("SDLC_HOC_WORKER", "").strip() or "codex",
        hoc_codex_model=merged.get("SDLC_HOC_CODEX_MODEL", "").strip() or "gpt-6-luna",
        hoc_codex_effort=merged.get("SDLC_HOC_CODEX_EFFORT", "").strip() or "max",
        hoc_codex_reviewer_model=merged["SDLC_HOC_CODEX_REVIEWER_MODEL"].strip() or Settings.hoc_codex_reviewer_model,
        hoc_codex_reviewer_effort=merged.get("SDLC_HOC_CODEX_REVIEWER_EFFORT", "").strip() or "high",
        hoc_execution_mode=merged.get("SDLC_HOC_EXECUTION_MODE", "").strip() or "b",
        hoc_base_review_pause=bool(normalize_config_value(
            config_field_index()["SDLC_HOC_BASE_REVIEW_PAUSE"], merged["SDLC_HOC_BASE_REVIEW_PAUSE"],
        )),
        llm_thinking_mode=llm_thinking_mode,
        llm_timeout_seconds=_int_value(merged.get("SDLC_LLM_TIMEOUT_SECONDS"), default=90, minimum=1),
        llm_structured_max_tokens=_int_value(merged.get("SDLC_LLM_STRUCTURED_MAX_TOKENS"), default=8192, minimum=1024),
        llm_context_window_tokens=_int_value(merged.get("SDLC_LLM_CONTEXT_WINDOW_TOKENS"), default=128000, minimum=8192),
        phase1_llm_profiles=_phase1_llm_profiles(merged, default_model=llm_model),
        phase2_llm_profiles=_phase2_llm_profiles(merged, default_model=llm_model),
        phase3_llm_profiles=_phase3_llm_profiles(merged, default_model=llm_model),
        phase4_llm_profiles=_phase4_llm_profiles(merged, default_model=llm_model),
        requirement_max_tool_actions=_int_value(merged.get("SDLC_REQUIREMENT_MAX_TOOL_ACTIONS"), default=12, minimum=3),
        requirement_max_action_retries=_int_value(merged.get("SDLC_REQUIREMENT_MAX_ACTION_RETRIES"), default=2, minimum=0),
        developer_max_actions_per_item=_int_value(merged.get("SDLC_DEVELOPER_MAX_ACTIONS_PER_ITEM"), default=24, minimum=1),
        developer_verification_repair_action_reserve=_int_value(
            merged.get("SDLC_DEVELOPER_VERIFICATION_REPAIR_ACTION_RESERVE"),
            default=6,
            minimum=0,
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
        developer_max_action_retries=_int_value(merged.get("SDLC_DEVELOPER_MAX_ACTION_RETRIES"), default=2, minimum=0),
        developer_package_tool_timeout_seconds=_int_value(
            merged.get("SDLC_DEVELOPER_PACKAGE_TOOL_TIMEOUT_SECONDS"),
            default=120,
            minimum=1,
        ),
        developer_working_memory_evidence_chars=_int_value(
            merged.get("SDLC_DEVELOPER_WORKING_MEMORY_EVIDENCE_CHARS"),
            default=96000,
            minimum=8000,
        ),
        requirement_contract_version="v2",
        design_repair_limit=_int_value(merged.get("SDLC_DESIGN_REPAIR_LIMIT"), default=3, minimum=0),
        design_llm_call_budget=_int_value(merged.get("SDLC_DESIGN_LLM_CALL_BUDGET"), default=128, minimum=1),
        designer_partition_action_budget=_int_value(
            merged.get("SDLC_DESIGNER_PARTITION_ACTION_BUDGET"),
            default=12,
            minimum=1,
        ),
        designer_scenario_repair_action_budget=_int_value(
            merged.get("SDLC_DESIGNER_SCENARIO_REPAIR_ACTION_BUDGET"),
            default=4,
            minimum=0,
        ),
        designer_finalization_action_budget=_int_value(
            merged.get("SDLC_DESIGNER_FINALIZATION_ACTION_BUDGET"),
            default=4,
            minimum=0,
        ),
        designer_global_action_hard_cap=_int_value(
            merged.get("SDLC_DESIGNER_GLOBAL_ACTION_HARD_CAP"),
            default=128,
            minimum=1,
        ),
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
        browser_readiness_repair_limit=_int_value(
            merged.get("SDLC_BROWSER_READINESS_REPAIR_LIMIT"), default=2, minimum=0
        ),
        browser_polish_repair_limit=_int_value(
            merged.get("SDLC_BROWSER_POLISH_REPAIR_LIMIT"), default=2, minimum=0
        ),
        browser_qa_repair_limit=_int_value(
            merged.get("SDLC_BROWSER_QA_REPAIR_LIMIT"), default=3, minimum=0
        ),
        browser_journey_patch_limit=_int_value(merged.get("SDLC_BROWSER_JOURNEY_PATCH_LIMIT"), default=2, minimum=0),
        browser_max_images_per_call=_int_value(
            merged.get("SDLC_BROWSER_MAX_IMAGES_PER_CALL"), default=12, minimum=1
        ),
        uiux_skill_root=uiux_skill_root.resolve() if uiux_skill_root is not None else None,
        uiux_skill_timeout_seconds=_int_value(
            merged.get("SDLC_UIUX_SKILL_TIMEOUT_SECONDS"),
            default=30,
            minimum=1,
            maximum=300,
        ),
        implementation_plan_repair_limit=_int_value(merged.get("SDLC_IMPLEMENTATION_PLAN_REPAIR_LIMIT"), default=4, minimum=0),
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
        implementation_repair_limit=_int_value(merged.get("SDLC_IMPLEMENTATION_REPAIR_LIMIT"), default=2, minimum=0),
        implementation_validation_call_budget=_int_value(merged.get("SDLC_IMPLEMENTATION_VALIDATION_CALL_BUDGET"), default=0, minimum=0),
        implementation_validation_step_review_enabled=_bool_value(
            merged.get("SDLC_IMPLEMENTATION_VALIDATION_STEP_REVIEW_ENABLED")
        ),
        implementation_validation_step_review_input_enabled=_bool_value(
            merged.get("SDLC_IMPLEMENTATION_VALIDATION_STEP_REVIEW_INPUT_ENABLED"),
            default=True,
        ),
        implementation_validation_step_review_output_enabled=_bool_value(
            merged.get("SDLC_IMPLEMENTATION_VALIDATION_STEP_REVIEW_OUTPUT_ENABLED"),
            default=True,
        ),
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
