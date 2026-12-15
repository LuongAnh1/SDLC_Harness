"""Lưu state, artifact và khóa cục bộ của từng run.

`runtime.py` quản lý bố cục `.runtime`, chỉ mục run đang hoạt động và thao tác ghi an toàn.
`locks.py` cấp khóa để các thao tác sửa cùng source, run hoặc workspace chạy lần lượt.
`artifact_index.py` ghi nguồn gốc artifact và các đầu vào đã dùng khi có thông tin.
`runtime_readme.py` cung cấp tài liệu có phiên bản cho bố cục runtime.

State đã lưu là nguồn trạng thái chính. Workflow quyết định khi nào chuyển phase."""

from .locks import RuntimeActionLock
from .runtime import RuntimeStore, TERMINAL_STATUSES, utc_now_iso
from .runtime_readme import RUNTIME_LAYOUT_VERSION, RUNTIME_README, ensure_runtime_readme

__all__ = [
    "RuntimeActionLock",
    "RuntimeStore",
    "TERMINAL_STATUSES",
    "RUNTIME_LAYOUT_VERSION",
    "RUNTIME_README",
    "ensure_runtime_readme",
    "utc_now_iso",
]
