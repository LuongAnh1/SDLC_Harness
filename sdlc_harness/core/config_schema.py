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
    advanced: bool = False,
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
        "advanced": advanced,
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
        "label": "Server và dữ liệu",
        "description": "Địa chỉ, quyền truy cập và các thư mục dữ liệu. Áp dụng khi bật server.",
        "fields": (
            _field("SDLC_API_HOST", "Địa chỉ server", "string", "127.0.0.1", "Địa chỉ mà server lắng nghe.", editable=False, restart_required=True, bootstrap=True),
            _field("SDLC_API_PORT", "Cổng", "integer", 7788, "Cổng HTTP của server.", minimum=1, maximum=65535, editable=False, restart_required=True, bootstrap=True),
            _field("SDLC_API_TOKEN", "Token truy cập", "secret", "", "Mã cần nhập để dùng trang này.", secret=True, editable=False, restart_required=True, bootstrap=True),
            _field("SDLC_RUNTIME_CONFIG_FILE", "Tệp cấu hình", "path", ".runtime/config.json", "Nơi lưu các giá trị sửa trên trang này.", editable=False, restart_required=True, bootstrap=True),
            _field("SDLC_OPS_RUNTIME_ROOTS", "Thư mục dữ liệu đang xem", "string", "",
                   "Các thư mục chứa lần chạy, cách nhau bằng dấu chấm phẩy. Đường dẫn tương đối tính từ kho mã Harness.",
                   restart_required=True),
            _field("SDLC_API_QUEUE_LIMIT", "Số thao tác chờ tối đa", "integer", 32, "Quá số này thì server từ chối thao tác mới.", advanced=True, minimum=1, restart_required=True),
            _field("SDLC_API_SHUTDOWN_TIMEOUT_SECONDS", "Thời gian chờ khi tắt server (giây)", "integer", 30, "Số giây tối đa chờ việc đang làm dừng lại.", advanced=True, minimum=1, restart_required=True),
        ),
    },
    {
        "id": "phases",
        "label": "Giai đoạn 1–3",
        "description": "Agent làm rõ yêu cầu, thiết kế và lập kế hoạch. Mô hình và mức suy luận được giữ cố định từ lúc tạo lần chạy.",
        "fields": (
            _field("SDLC_PHASE_WORKER", "Công cụ chạy agent", "enum", "codex",
                   "Hiện chỉ hỗ trợ Codex CLI.", advanced=True, options=("codex",)),
            _field("SDLC_PHASE_CODEX_MODEL", "Mô hình viết", "string", "gpt-6-luna", "Dùng khi viết bản yêu cầu, bản thiết kế và lập kế hoạch."),
            _field("SDLC_PHASE_CODEX_EFFORT", "Mức suy luận khi viết", "string", "max", "Mức effort của mô hình viết. Cao hơn thì kỹ hơn nhưng lâu hơn."),
            _field("SDLC_PHASE_CODEX_REVIEWER_MODEL", "Mô hình đánh giá", "string", "gpt-6-sol", "Dùng khi đánh giá bản yêu cầu và bản thiết kế."),
            _field("SDLC_PHASE_CODEX_REVIEWER_EFFORT", "Mức suy luận khi đánh giá", "string", "high", "Mức effort của mô hình đánh giá."),
            _field("SDLC_PHASE1_REFINER_SYNTHESIS_TIMEOUT_SECONDS", "Thời hạn một lượt soạn yêu cầu (giây)", "integer", 300,
                   "Áp dụng cho lượt viết, sửa, soạn câu hỏi, đưa câu trả lời vào và chuyển thành dữ liệu truy vết.", advanced=True, minimum=1, maximum=1800),
            _field("SDLC_PHASE1_COVERAGE_TIMEOUT_SECONDS", "Thời hạn một lượt đánh giá yêu cầu (giây)", "integer", 300,
                   "Áp dụng cho mỗi lượt đánh giá bản yêu cầu.", advanced=True, minimum=1, maximum=1800),
            _field("SDLC_DESIGN_STEP_REVIEW_ENABLED", "Dừng ở từng lượt Thiết kế", "boolean", False, "Dừng trước hoặc sau mỗi lượt agent theo hai lựa chọn dưới, chạy tiếp bằng lệnh continue-run. Trang này chưa hỗ trợ duyệt từng lượt.", advanced=True),
            _field("SDLC_DESIGN_STEP_REVIEW_INPUT_ENABLED", "Thiết kế: dừng trước khi gửi cho agent", "boolean", True, "Dừng để xem nội dung sắp gửi. Chỉ có tác dụng khi bật dừng ở từng lượt.", advanced=True),
            _field("SDLC_DESIGN_STEP_REVIEW_OUTPUT_ENABLED", "Thiết kế: dừng sau khi agent trả lời", "boolean", True, "Dừng để xem câu trả lời. Chỉ có tác dụng khi bật dừng ở từng lượt.", advanced=True),
            _field(
                "SDLC_HOC_PARALLEL_AGENTS",
                "Số agent viết mã song song",
                "integer",
                3,
                "Kế hoạch chia việc cho bấy nhiêu agent. Chế độ một agent luôn dùng 1.",
                minimum=1,
                maximum=8,
            ),
            _field("SDLC_IMPLEMENTATION_PLAN_STEP_REVIEW_ENABLED", "Dừng ở từng lượt Lập kế hoạch", "boolean", False, "Dừng trước hoặc sau mỗi lượt agent theo hai lựa chọn dưới, chạy tiếp bằng lệnh continue-run. Trang này chưa hỗ trợ duyệt từng lượt.", advanced=True),
            _field("SDLC_IMPLEMENTATION_PLAN_STEP_REVIEW_INPUT_ENABLED", "Kế hoạch: dừng trước khi gửi cho agent", "boolean", True, "Dừng để xem nội dung sắp gửi. Chỉ có tác dụng khi bật dừng ở từng lượt.", advanced=True),
            _field("SDLC_IMPLEMENTATION_PLAN_STEP_REVIEW_OUTPUT_ENABLED", "Kế hoạch: dừng sau khi agent trả lời", "boolean", True, "Dừng để xem câu trả lời. Chỉ có tác dụng khi bật dừng ở từng lượt.", advanced=True),
        ),
    },
    {
        "id": "execution",
        "label": "Giai đoạn 4: viết mã",
        "description": "Agent viết mã và agent đánh giá mã. Giá trị được giữ cố định từ lúc duyệt kế hoạch.",
        "fields": (
            _field("SDLC_HOC_WORKER", "Công cụ chạy agent", "enum", "codex", "Hiện chỉ hỗ trợ Codex CLI.", advanced=True, options=("codex",)),
            _field("SDLC_HOC_CODEX_MODEL", "Mô hình viết mã", "string", "gpt-6-luna", "Dùng cho mọi agent được sửa tệp ở giai đoạn 4."),
            _field("SDLC_HOC_CODEX_EFFORT", "Mức suy luận khi viết mã", "string", "max", "Mức effort của mô hình viết mã."),
            _field("SDLC_HOC_CODEX_REVIEWER_MODEL", "Mô hình đánh giá mã", "string", "gpt-6-sol", "Dùng cho các agent chỉ đọc và đánh giá."),
            _field("SDLC_HOC_CODEX_REVIEWER_EFFORT", "Mức suy luận khi đánh giá mã", "string", "high", "Mức effort của mô hình đánh giá mã."),
            _field("SDLC_HOC_EXECUTION_MODE", "Chế độ thực thi", "enum", "b", "a: một agent làm lần lượt. b: nhiều agent làm song song.", options=("a", "b")),
            _field("SDLC_HOC_BASE_REVIEW_PAUSE", "Dừng để duyệt phần nền", "boolean", True, "Chủ dự án duyệt phần nền trước khi các agent viết mã song song."),
            _field("SDLC_HOC_TEST_FIRST", "Viết kiểm thử trước", "boolean", True, "Agent viết và chạy kiểm thử đơn vị trước khi viết mã."),
            _field(
                "SDLC_HOC_TURN_TIMEOUT", "Thời hạn một lượt agent (giây)", "integer", 2700,
                "Lượt hết giờ được chạy tiếp trong cùng phiên.", advanced=True,
                minimum=300,
            ),
        ),
    },
    {
        "id": "qa_ux",
        "label": "Giai đoạn 4: kiểm thử",
        "description": "Kiểm thử theo tiêu chí, xem lại giao diện và giới hạn bộ nhớ. Giá trị được giữ cố định từ lúc duyệt kế hoạch.",
        "fields": (
            _field("SDLC_HOC_QA_ENABLED", "Kiểm thử theo tiêu chí", "boolean", True, "Chạy sau khi đánh giá toàn bộ thay đổi. Khi bật nghiệm thu độc lập thì dùng nghiệm thu thay phần này."),
            _field(
                "SDLC_HOC_QA_PARALLEL", "Số nhóm kiểm thử song song", "integer", 3,
                "Số nhóm tình huống được kiểm thử cùng lúc.",
                minimum=1,
            ),
            _field(
                "SDLC_HOC_QA_COPIES", "Mỗi nhóm một bản sao ứng dụng", "boolean", True,
                "Mỗi nhóm có cơ sở dữ liệu, API và web riêng. Tắt thì các nhóm dùng chung.", advanced=True,
            ),
            _field(
                "SDLC_HOC_RAM_RESERVE_PERCENT", "Bộ nhớ dự phòng (%)", "integer", 15,
                "Phần bộ nhớ chừa lại khi kiểm thử song song. 0 là không theo dõi bộ nhớ.", advanced=True,
                minimum=0,
            ),
            _field(
                "SDLC_HOC_RAM_FLOOR_PERCENT", "Mức bộ nhớ tối thiểu (%)", "integer", 4,
                "Dưới mức này liên tục 15 giây thì tạm dừng nhóm mở sau cùng, bộ nhớ hồi lại thì chạy tiếp.", advanced=True,
                minimum=0,
            ),
            _field(
                "SDLC_HOC_QA_RAM_MODE", "Cách chia nhóm theo bộ nhớ", "enum", "risky",
                "safe: chừa đủ mức dự phòng. risky: chạy nhiều nhóm hơn, chỉ chừa mức tối thiểu và một lần chạy trình duyệt.", advanced=True,
                options=("safe", "risky"),
            ),
            _field("SDLC_HOC_UX_ENABLED", "Xem lại giao diện", "boolean", False,
                   "Agent xem và chỉnh giao diện sau khi kiểm thử, chỉ có ở chế độ b. Nếu không đặt, phần này tự bật khi dùng nghiệm thu độc lập."),
        ),
    },
    {
        "id": "acceptance",
        "label": "Nghiệm thu độc lập",
        "description": "Bộ kiểm thử viết riêng từ yêu cầu và khóa trước khi viết mã. Giá trị được giữ cố định từ lúc duyệt yêu cầu.",
        "fields": (
            _field("SDLC_ACCEPTANCE_LANE", "Bật nghiệm thu độc lập", "boolean", False, "Bắt đầu viết bộ kiểm thử nghiệm thu ngay sau khi duyệt yêu cầu."),
            _field("SDLC_ACCEPTANCE_CODEX_MODEL", "Mô hình viết kiểm thử nghiệm thu", "string", "gpt-6-luna", "Dùng khi viết bộ kiểm thử nghiệm thu."),
            _field("SDLC_ACCEPTANCE_CODEX_EFFORT", "Mức suy luận khi viết", "string", "max", "Mức effort của mô hình viết kiểm thử nghiệm thu."),
            _field("SDLC_ACCEPTANCE_REVIEWER_MODEL", "Mô hình đánh giá bộ kiểm thử", "string", "gpt-6-sol", "Dùng khi đánh giá bộ kiểm thử nghiệm thu."),
            _field("SDLC_ACCEPTANCE_REVIEWER_EFFORT", "Mức suy luận khi đánh giá", "string", "high", "Mức effort của mô hình đánh giá bộ kiểm thử."),
            _field("SDLC_ACCEPTANCE_TURN_TIMEOUT", "Thời hạn một lượt agent (giây)", "integer", 3600,
                   "Áp dụng cho mỗi lượt của phần nghiệm thu.", advanced=True, minimum=600, maximum=7200),
        ),
    },
    {
        "id": "target",
        "label": "Dự án nhận mã",
        "description": "Kho mã mà agent sửa và cách đặt nhánh.",
        "fields": (
            _field(
                "SDLC_PROJECT_PROFILE",
                "Loại dự án",
                "enum",
                "typescript_fullstack_v1",
                "Cách Harness đọc, kiểm tra và chạy kho mã.",
                options=_PROJECT_PROFILE_OPTIONS,
            ),
            _field("SDLC_TARGET_REPO_PATH", "Thư mục kho mã", "path", "../SDLC_Target_TypeScript", "Đường dẫn tới kho mã nhận thay đổi."),
            _field("SDLC_TARGET_WORKTREE_ROOT", "Thư mục làm việc của các lần chạy", "path", "", "Để trống thì dùng thư mục cạnh kho mã.", advanced=True),
            _field("SDLC_TARGET_REPO_REMOTE", "Địa chỉ kho mã từ xa", "string", "https://github.com/LuongAnh1/SDLC_Target_TypeScript.git", "Dùng để chuẩn bị và kiểm tra kho mã."),
            _field("SDLC_TARGET_BASE_BRANCH", "Nhánh gốc", "string", "main", "Mỗi lần chạy bắt đầu từ nhánh này."),
            _field("SDLC_IMPLEMENTATION_BRANCH_PREFIX", "Tiền tố tên nhánh", "string", "feature", "Đặt trước tên nhánh của mỗi lần chạy.", advanced=True),
        ),
    },
    {
        "id": "sync",
        "label": "Đồng bộ Jira, Confluence",
        "description": "Chỉ dùng cho các lần chạy kiểu cũ (H-API).",
        "fields": (
            _field("SDLC_SYNC_ENABLED", "Cho phép đồng bộ", "boolean", True,
                   "Tắt thì lệnh đồng bộ bị từ chối."),
            _field("SDLC_SYNC_MODE", "Chế độ đồng bộ mặc định", "enum", "mock", "mock: chỉ mô phỏng. real: gửi thật. both: cả hai.", options=("mock", "real", "both")),
            _field("ATLASSIAN_BASE_URL", "Địa chỉ Atlassian", "string", "", "Địa chỉ gốc của Atlassian Cloud."),
            _field("ATLASSIAN_EMAIL", "Email Atlassian", "string", "", "Email của tài khoản dùng API."),
            _field("ATLASSIAN_API_TOKEN", "Token Atlassian", "secret", "", "Dùng cho Jira và Confluence.", secret=True),
            _field("JIRA_SYNC_ENABLED", "Đồng bộ Jira", "boolean", False, "Cho phép gửi sang Jira khi chế độ đồng bộ yêu cầu."),
            _field("JIRA_SYNC_ISSUE_KEY", "Mã issue Jira", "string", "", "Issue mặc định nhận bình luận."),
            _field("CONFLUENCE_SYNC_ENABLED", "Đồng bộ Confluence", "boolean", False, "Cho phép gửi sang Confluence khi chế độ đồng bộ yêu cầu."),
            _field("CONFLUENCE_SYNC_SPACE_ID", "Mã không gian Confluence", "string", "", "Không gian nhận tài liệu."),
            _field("CONFLUENCE_SYNC_PARENT_PAGE_ID", "Mã trang cha Confluence", "string", "", "Trang chứa các tài liệu được gửi."),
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
