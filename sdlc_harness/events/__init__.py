"""Ghi lịch sử sự kiện theo run để CLI, API và workflow theo dõi tiến trình.

    `context.py` cho phép nơi đang xử lý phát sự kiện mà không phải truyền kho qua từng hàm.
    `store.py` lưu lịch sử có thứ tự để máy đọc lại.

Trạng thái nghiệp vụ của run nằm trong `storage`.
"""

from .context import (
    EventDraft,
    bind_current_run,
    current_event_context,
    emit_current,
    emit_for_run,
    event_scope,
    update_current_state,
)
from .store import DEFAULT_EVENT_LIMIT, MAX_EVENT_LIMIT, EventStore

__all__ = [
    "DEFAULT_EVENT_LIMIT",
    "MAX_EVENT_LIMIT",
    "EventDraft",
    "EventStore",
    "bind_current_run",
    "current_event_context",
    "emit_current",
    "emit_for_run",
    "event_scope",
    "update_current_state",
]
