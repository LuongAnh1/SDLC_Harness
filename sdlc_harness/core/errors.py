"""Biểu diễn lỗi nghiệp vụ bằng mã ổn định để CLI và HTTP trả cùng dạng JSON.
`HarnessError.to_response` đưa `error_code`, thông báo và mã run (nếu có) vào phản hồi.
"""

from __future__ import annotations


class HarnessError(Exception):
    """Lỗi nghiệp vụ/runtime có thể chuyển thẳng thành JSON response."""

    def __init__(self, error_code: str, message: str, *, run_id: str | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.message = message
        self.run_id = run_id

    def to_response(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "ok": False,
            "error_code": self.error_code,
            "message": self.message,
        }
        if self.run_id:
            payload["run_id"] = self.run_id
        return payload
