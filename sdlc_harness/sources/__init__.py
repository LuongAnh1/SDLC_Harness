"""Nạp use case và giữ định danh nguồn ổn định để các yêu cầu lặp lại tìm được cùng run.

    `fixtures.py` đọc use case trong dataset và định nghĩa `UseCaseSource`.
    `jira.py` đóng gói nội dung issue theo cùng kiểu dữ liệu.
    `snapshot.py` ghim nguồn vào run để Requirement đọc lại đúng đầu vào.

Workflow phụ trách xử lý Requirement, còn dịch vụ đồng bộ gửi kết quả ra công cụ cộng tác.
"""

from .fixtures import UseCaseSource, load_use_case, source_provenance_entry, source_ref_for
from .jira import jira_source_ref_for, load_jira_issue_source

__all__ = [
    "UseCaseSource",
    "load_use_case",
    "source_provenance_entry",
    "source_ref_for",
    "jira_source_ref_for",
    "load_jira_issue_source",
]
