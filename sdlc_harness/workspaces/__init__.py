"""Quản lý nhánh và worktree Git riêng để mỗi run sửa đúng bản mã nguồn của mình.

    `model.py` đặt tên nhánh và biểu diễn thông tin nhận diện workspace.
    `manager.py` giữ khóa khi tạo, xác minh và dọn worktree của run.
    `github.py` đọc thông tin pull request khi dọn workspace.
    `agent_worktrees.py` quản lý các worktree của từng agent trong Phase 4.

Workflow và agent quyết định nội dung sửa. Việc hợp nhất pull request thuộc người quản lý repo.
"""

from .manager import RunWorkspaceManager
from .model import RunWorkspaceRecord, branch_name_for_run, source_slug_for_workspace

__all__ = [
    "RunWorkspaceManager",
    "RunWorkspaceRecord",
    "branch_name_for_run",
    "source_slug_for_workspace",
]
