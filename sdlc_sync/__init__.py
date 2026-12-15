"""Đồng bộ checkpoint Requirement, Design và Plan sang Jira và Confluence.

    `runner.py` chọn chế độ `mock`, `real` hoặc `both` cho lệnh `sync-run`.
    `mock.py` ghi bình luận, trang và báo cáo mô phỏng vào thư mục run.
    `atlassian.py` điều phối việc gửi checkpoint thật và lưu báo cáo.
    `atlassian_rendering.py` soạn nội dung bình luận Jira và trang Confluence.
    `atlassian_transport.py` tìm lại đích đồng bộ và gửi yêu cầu HTTP.
    `design_review.py` tóm tắt thiết kế để người duyệt đọc trên trang.
    `command.py` đăng ký lệnh `sync-run` qua `COMMANDS` cho CLI và HTTP.
    `__main__.py` nhận đối số của CLI đồng bộ.

Các bộ đồng bộ checkpoint đọc bộ artifact chỉ còn cho run H-API cũ."""

from .atlassian import (
    real_sync_design_checkpoint,
    real_sync_implementation_plan_checkpoint,
    real_sync_requirement_checkpoint,
)
from .command import COMMANDS
from .mock import (
    mock_sync_design_checkpoint,
    mock_sync_implementation_plan_checkpoint,
    mock_sync_requirement_checkpoint,
)
from .runner import (
    sync_design_checkpoint,
    sync_implementation_plan_checkpoint,
    sync_requirement_checkpoint,
)

__all__ = [
    "COMMANDS",
    "mock_sync_design_checkpoint",
    "mock_sync_implementation_plan_checkpoint",
    "mock_sync_requirement_checkpoint",
    "real_sync_design_checkpoint",
    "real_sync_implementation_plan_checkpoint",
    "real_sync_requirement_checkpoint",
    "sync_design_checkpoint",
    "sync_implementation_plan_checkpoint",
    "sync_requirement_checkpoint",
]
