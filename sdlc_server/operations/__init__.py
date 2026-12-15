"""Quản lý các thao tác ghi bất đồng bộ của HTTP API.

    `manager.py` điều phối hàng đợi và vòng đời của từng thao tác.
    `store.py` lưu trạng thái, khóa chống lặp và kết quả trên đĩa.

Client có thể hỏi lại kết quả sau khi hết thời gian chờ. Gửi lại cùng yêu cầu
với cùng khóa sẽ dùng lại thao tác đã tạo. Workflow giữ trạng thái riêng của run.
"""

from .manager import OperationManager, canonical_json_hash, sha256_text
from .store import OperationStore

__all__ = ["OperationManager", "OperationStore", "canonical_json_hash", "sha256_text"]
