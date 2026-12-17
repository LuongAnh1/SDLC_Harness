"""Khai báo các trường cấu hình của Harness và kiểm giá trị theo kiểu của từng trường.

Cấu hình runtime và trang quản trị dùng chung tên trường, giá trị mặc định,
các lựa chọn hợp lệ và giới hạn số.

    `config_field_index` → tra quy tắc theo tên trường
    `typed_config_value` → `normalize_config_value` → giá trị theo kiểu của trường"""

from __future__ import annotations


from ..profiles import list_project_profile_ids
from .errors import HarnessError


MASKED_SECRET_VALUE = "********"
_PROJECT_PROFILE_OPTIONS = list_project_profile_ids()


def _field(
    name: str,
    label: str,
    kind: str,
    default: object,
    help_text: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
    options: tuple[str, ...] = (),
    secret: bool = False,
    editable: bool = True,
    restart_required: bool = False,
    bootstrap: bool = False,
) -> dict[str, object]:
    value: dict[str, object] = {
        "name": name,
        "label": label,
        "kind": kind,
        "default": default,
        "help": help_text,
        "secret": secret,
        "editable": editable,
        "restart_required": restart_required,
        "bootstrap": bootstrap,
    }
    if minimum is not None:
        value["minimum"] = minimum
    if maximum is not None:
        value["maximum"] = maximum
    if options:
        value["options"] = list(options)
    return value


CONFIG_SECTIONS: tuple[dict[str, object], ...] = (
    {
        "id": "api",
        "label": "Server và trang ops",
        "description": "Địa chỉ, quyền truy cập, runtime root và hàng đợi được áp dụng khi khởi động server.",
        "fields": (
            _field("SDLC_API_HOST", "API host", "string", "127.0.0.1", "Địa chỉ bind khi khởi động API.", editable=False, restart_required=True, bootstrap=True),
            _field("SDLC_API_PORT", "API port", "integer", 7788, "Cổng HTTP khi khởi động API.", minimum=1, maximum=65535, editable=False, restart_required=True, bootstrap=True),
            _field("SDLC_API_TOKEN", "API token", "secret", "", "Bearer token bảo vệ API.", secret=True, editable=False, restart_required=True, bootstrap=True),
            _field("SDLC_RUNTIME_CONFIG_FILE", "Runtime config file", "path", ".runtime/config.json", "Vị trí file cấu hình runtime.", editable=False, restart_required=True, bootstrap=True),
            _field("SDLC_OPS_RUNTIME_ROOTS", "Ops runtime roots", "string", "",
                   "Các runtime root cho trang ops, cách nhau bằng dấu chấm phẩy. Đường dẫn tương đối tính từ repo Harness.",
                   restart_required=True),
            _field("SDLC_API_QUEUE_LIMIT", "Queue limit", "integer", 32, "Số operation tối đa đang chờ.", minimum=1, restart_required=True),
            _field("SDLC_API_SHUTDOWN_TIMEOUT_SECONDS", "Shutdown timeout", "integer", 30, "Số giây tối đa chờ worker dừng.", minimum=1, restart_required=True),
        ),
    },
    {
        "id": "phases",
        "label": "Phase 1–3",
        "description": "Cấu hình các lượt Codex của Requirement, Design và Plan, với worker Phase 1–3 được ghim khi tạo run.",
        "fields": (
            _field("SDLC_PHASE_WORKER", "H-OC Phase 1–3 worker", "enum", "codex",
                   "Worker Requirement, Design và Plan của H-OC, ghim khi tạo run.", options=("codex",)),
            _field("SDLC_PHASE_CODEX_MODEL", "Phase 1–3 Codex model", "string", "gpt-6-luna", "Model viết Requirement, Design và Plan."),
            _field("SDLC_PHASE_CODEX_EFFORT", "Phase 1–3 Codex effort", "string", "max", "Mức reasoning của vai viết."),
            _field("SDLC_PHASE_CODEX_REVIEWER_MODEL", "Phase 1–2 Codex reviewer model", "string", "gpt-6-sol", "Model review Requirement và Design."),
            _field("SDLC_PHASE_CODEX_REVIEWER_EFFORT", "Phase 1–2 Codex reviewer effort", "string", "high", "Mức reasoning của vai review."),
            _field("SDLC_PHASE1_REFINER_SYNTHESIS_TIMEOUT_SECONDS", "Phase 1 Refiner turn timeout", "integer", 300,
                   "Số giây cho mỗi lượt Codex của Refiner khi viết nháp, sửa khung hoặc sửa theo review, áp dụng câu trả lời, tạo câu hỏi và chuyển Requirement sang JSON trace.", minimum=1, maximum=1800),
            _field("SDLC_PHASE1_COVERAGE_TIMEOUT_SECONDS", "Phase 1 Reviewer turn timeout", "integer", 300,
                   "Số giây cho mỗi lượt Codex của Reviewer khi kiểm bản nháp hoặc bản Requirement đã có câu trả lời.", minimum=1, maximum=1800),
            _field("SDLC_DESIGN_STEP_REVIEW_ENABLED", "Pause Design Codex turns", "boolean", False, "Khi bật, run dừng trước hoặc sau từng lượt Codex theo hai tùy chọn input và output ở trạng thái design_paused và tiếp tục bằng continue-run. Trang ops chưa hỗ trợ duyệt từng lượt (owner 01-12)."),
            _field("SDLC_DESIGN_STEP_REVIEW_INPUT_ENABLED", "Review Design Codex input", "boolean", True, "Khi bật duyệt từng lượt, dừng trước khi gửi input tới Codex ở trạng thái design_paused và tiếp tục bằng continue-run. Trang ops chưa hỗ trợ duyệt từng lượt (owner 01-12)."),
            _field("SDLC_DESIGN_STEP_REVIEW_OUTPUT_ENABLED", "Review Design Codex output", "boolean", True, "Khi bật duyệt từng lượt, dừng sau khi nhận output của Codex ở trạng thái design_paused và tiếp tục bằng continue-run. Trang ops chưa hỗ trợ duyệt từng lượt (owner 01-12)."),
            _field(
                "SDLC_HOC_PARALLEL_AGENTS",
                "H-OC parallel agents (k)",
                "integer",
                3,
                "Số agent chạy song song mà Plan H-OC (Phase 3) lập lịch cho chế độ B; chế độ A dùng cùng nền và nhóm với k = 1.",
                minimum=1,
                maximum=8,
            ),
            _field("SDLC_IMPLEMENTATION_PLAN_STEP_REVIEW_ENABLED", "Pause Plan Codex turns", "boolean", False, "Khi bật, run dừng trước hoặc sau từng lượt Codex theo hai tùy chọn input và output ở trạng thái implementation_plan_step_review_required và tiếp tục bằng continue-run. Trang ops chưa hỗ trợ duyệt từng lượt (owner 01-12)."),
            _field("SDLC_IMPLEMENTATION_PLAN_STEP_REVIEW_INPUT_ENABLED", "Review Plan Codex input", "boolean", True, "Khi bật duyệt từng lượt, dừng trước khi gửi input tới Codex ở trạng thái implementation_plan_step_review_required và tiếp tục bằng continue-run. Trang ops chưa hỗ trợ duyệt từng lượt (owner 01-12)."),
            _field("SDLC_IMPLEMENTATION_PLAN_STEP_REVIEW_OUTPUT_ENABLED", "Review Plan Codex output", "boolean", True, "Khi bật duyệt từng lượt, dừng sau khi nhận output của Codex ở trạng thái implementation_plan_step_review_required và tiếp tục bằng continue-run. Trang ops chưa hỗ trợ duyệt từng lượt (owner 01-12)."),
        ),
    },
    {
        "id": "execution",
        "label": "Phase 4 · thực thi",
        "description": "Worker, chế độ thực thi và giới hạn lượt Codex của Phase 4 được ghim khi duyệt Plan.",
        "fields": (
            _field("SDLC_HOC_WORKER", "H-OC worker", "enum", "codex", "Worker thực thi H-OC.", options=("codex",)),
            _field("SDLC_HOC_CODEX_MODEL", "H-OC Codex model", "string", "gpt-6-luna", "Model dùng cho lượt H-OC có quyền ghi."),
            _field("SDLC_HOC_CODEX_EFFORT", "H-OC Codex effort", "string", "max", "Mức reasoning dùng cho lượt H-OC có quyền ghi."),
            _field("SDLC_HOC_CODEX_REVIEWER_MODEL", "H-OC Codex reviewer model", "string", "gpt-6-sol", "Model dùng cho lượt review H-OC chỉ đọc."),
            _field("SDLC_HOC_CODEX_REVIEWER_EFFORT", "H-OC Codex reviewer effort", "string", "high", "Mức reasoning dùng cho lượt review H-OC chỉ đọc."),
            _field("SDLC_HOC_EXECUTION_MODE", "H-OC execution mode", "enum", "b", "Mode a dùng một agent, mode b dùng lịch song song.", options=("a", "b")),
            _field("SDLC_HOC_BASE_REVIEW_PAUSE", "Pause after H-OC base review", "boolean", True, "Dừng để owner duyệt base trước khi chạy agent."),
            _field("SDLC_HOC_TEST_FIRST", "H-OC test first", "boolean", True, "Chạy unit test trước khi viết code ở S1 và S3."),
            _field(
                "SDLC_HOC_TURN_TIMEOUT", "H-OC Codex turn timeout", "integer", 2700,
                "Số giây tối đa của một lượt Codex H-OC (ghim lúc duyệt Plan); lượt hết giờ được chạy tiếp ở cùng phiên.",
                minimum=300,
            ),
        ),
    },
    {
        "id": "qa_ux",
        "label": "Phase 4 · QA và UX",
        "description": "Các tùy chọn QA, UX, bản sao ứng dụng và giới hạn RAM được ghim khi duyệt Plan.",
        "fields": (
            _field("SDLC_HOC_QA_ENABLED", "H-OC scenario QA", "boolean", True, "Chạy QA theo kịch bản sau review S5."),
            _field(
                "SDLC_HOC_QA_PARALLEL", "H-OC QA parallel groups", "integer", 3,
                "Số nhóm SC mà stage QA chạy cùng lúc (viết journey và sửa); reviewer-qa chấm mọi nhóm cùng lúc khi > 1.",
                minimum=1,
            ),
            _field(
                "SDLC_HOC_QA_COPIES", "H-OC QA app copies", "boolean", True,
                "Khi QA chạy song song: mỗi nhóm một bản sao DB + API + web riêng (theo profile); tắt thì các nhóm dùng chung một bộ service.",
            ),
            _field(
                "SDLC_HOC_RAM_RESERVE_PERCENT", "H-OC RAM reserve (%)", "integer", 15,
                "Phần RAM dự phòng khi QA chạy song song (vạch của chế độ safe); 0 = tắt việc canh RAM và chia nhóm theo RAM.",
                minimum=0,
            ),
            _field(
                "SDLC_HOC_RAM_FLOOR_PERCENT", "H-OC RAM floor (%)", "integer", 4,
                "Sàn RAM cứng: dưới mức này liên tục 15 giây thì tạm dừng nhóm mở sau cùng, chạy tiếp khi RAM hồi lại.",
                minimum=0,
            ),
            _field(
                "SDLC_HOC_QA_RAM_MODE", "H-OC QA RAM mode", "enum", "risky",
                "Vạch RAM khi chia nhóm QA và cấp suất Playwright: safe = mức dự phòng; risky = sàn + một lần chạy trình duyệt (cho nhiều nhóm hơn, hàng đợi Playwright và sàn cứng vẫn canh).",
                options=("safe", "risky"),
            ),
            _field("SDLC_HOC_UX_ENABLED", "H-OC UX review", "boolean", False,
                   "Mode b bật SU mặc định khi run ghim SA. Đặt 0 để tắt hoặc 1 để bật SU cho run dùng SQ."),
        ),
    },
    {
        "id": "acceptance",
        "label": "Luồng nghiệm thu (SA)",
        "description": "Cấu hình model, reviewer và thời gian cho luồng nghiệm thu được ghim khi duyệt Requirement.",
        "fields": (
            _field("SDLC_ACCEPTANCE_LANE", "H-OC acceptance lane", "boolean", False, "Chạy luồng nghiệm thu sau khi duyệt Requirement."),
            _field("SDLC_ACCEPTANCE_CODEX_MODEL", "Acceptance Codex model", "string", "gpt-6-luna", "Model viết check nghiệm thu."),
            _field("SDLC_ACCEPTANCE_CODEX_EFFORT", "Acceptance Codex effort", "string", "max", "Mức reasoning khi viết check nghiệm thu."),
            _field("SDLC_ACCEPTANCE_REVIEWER_MODEL", "Acceptance reviewer model", "string", "gpt-6-sol", "Model review check nghiệm thu."),
            _field("SDLC_ACCEPTANCE_REVIEWER_EFFORT", "Acceptance reviewer effort", "string", "high", "Mức reasoning khi review check nghiệm thu."),
            _field("SDLC_ACCEPTANCE_TURN_TIMEOUT", "Acceptance turn timeout", "integer", 3600,
                   "Số giây tối đa cho mỗi lượt Codex của lane, ghim khi duyệt Requirement.", minimum=600, maximum=7200),
        ),
    },
    {
        "id": "target",
        "label": "Repo đích",
        "description": "Chọn profile, repo đích, worktree và quy ước nhánh cho run.",
        "fields": (
            _field(
                "SDLC_PROJECT_PROFILE",
                "Project profile",
                "enum",
                "typescript_fullstack_v1",
                "Profile bắt buộc cho run mới; TypeScript full-stack là target hiện tại.",
                options=_PROJECT_PROFILE_OPTIONS,
            ),
            _field("SDLC_TARGET_REPO_PATH", "Repository path", "path", "../SDLC_Target_TypeScript", "Đường dẫn repository nhận code."),
            _field("SDLC_TARGET_WORKTREE_ROOT", "Worktree root", "path", "", "Để trống để dùng thư mục sibling mặc định."),
            _field("SDLC_TARGET_REPO_REMOTE", "Remote URL", "string", "https://github.com/LuongAnh1/SDLC_Target_TypeScript.git", "Remote dùng để chuẩn bị và kiểm tra repository."),
            _field("SDLC_TARGET_BASE_BRANCH", "Base branch", "string", "main", "Nhánh gốc tạo worktree."),
            _field("SDLC_IMPLEMENTATION_BRANCH_PREFIX", "Branch prefix", "string", "feature", "Prefix của branch triển khai."),
        ),
    },
    {
        "id": "sync",
        "label": "Sync",
        "description": "Cấu hình đồng bộ checkpoint lên Jira và Confluence cho run H-API cũ.",
        "fields": (
            _field("SDLC_SYNC_ENABLED", "Enable checkpoint sync", "boolean", True,
                   "Bật đồng bộ checkpoint. Khi tắt, sync_run trả sync_disabled."),
            _field("SDLC_SYNC_MODE", "Default sync mode", "enum", "mock", "Mặc định an toàn cho CLI; API action vẫn mặc định mock.", options=("mock", "real", "both")),
            _field("ATLASSIAN_BASE_URL", "Atlassian base URL", "string", "", "URL gốc Atlassian Cloud."),
            _field("ATLASSIAN_EMAIL", "Atlassian email", "string", "", "Email của tài khoản API."),
            _field("ATLASSIAN_API_TOKEN", "Atlassian API token", "secret", "", "Secret dùng cho Jira và Confluence.", secret=True),
            _field("JIRA_SYNC_ENABLED", "Enable Jira sync", "boolean", False, "Cho phép adapter Jira chạy khi sync mode yêu cầu."),
            _field("JIRA_SYNC_ISSUE_KEY", "Jira issue key", "string", "", "Issue nhận comment/checkpoint mặc định."),
            _field("CONFLUENCE_SYNC_ENABLED", "Enable Confluence sync", "boolean", False, "Cho phép adapter Confluence chạy khi sync mode yêu cầu."),
            _field("CONFLUENCE_SYNC_SPACE_ID", "Confluence space ID", "string", "", "ID của space đích."),
            _field("CONFLUENCE_SYNC_PARENT_PAGE_ID", "Confluence parent page ID", "string", "", "Page ID cha chứa artifact."),
        ),
    },
)


def config_field_index() -> dict[str, dict[str, object]]:
    return {
        str(field["name"]): field
        for section in CONFIG_SECTIONS
        for field in section["fields"]  # type: ignore[index]
    }


def config_section_index() -> dict[str, dict[str, object]]:
    return {str(section["id"]): section for section in CONFIG_SECTIONS}


def serialize_config_value(value: object) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    return str(value)


def normalize_config_value(field: dict[str, object], value: object) -> object:
    name = str(field["name"])
    kind = str(field["kind"])
    if kind == "integer":
        if isinstance(value, bool):
            raise HarnessError("config_invalid", f"{name} must be an integer.")
        try:
            normalized = int(str(value).strip())
        except (TypeError, ValueError) as exc:
            raise HarnessError("config_invalid", f"{name} must be an integer.") from exc
        minimum = field.get("minimum")
        maximum = field.get("maximum")
        if minimum is not None and normalized < int(minimum):
            raise HarnessError("config_invalid", f"{name} must be >= {minimum}.")
        if maximum is not None and normalized > int(maximum):
            raise HarnessError("config_invalid", f"{name} must be <= {maximum}.")
        return normalized
    if kind == "boolean":
        if isinstance(value, bool):
            return value
        normalized = str(value).strip().lower()
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
        raise HarnessError("config_invalid", f"{name} must be a boolean.")
    if value is None:
        raise HarnessError("config_invalid", f"{name} must be a string.")
    normalized = str(value).strip()
    if kind == "enum":
        options = tuple(str(item) for item in field.get("options", ()))
        normalized = normalized.lower()
        if normalized not in options:
            raise HarnessError("config_invalid", f"{name} must be one of: {', '.join(options)}.")
    return normalized


def typed_config_value(field: dict[str, object], value: str) -> object:
    return normalize_config_value(field, value)
