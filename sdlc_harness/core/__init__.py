"""Cung cấp lỗi và các tiện ích nền tảng của Harness.

Các module lá `errors`, `coerce`, `console`, `run_state` và `process` chỉ phụ thuộc
thư viện chuẩn hoặc module cùng package. `config`, `config_schema` và `runtime_config`
đọc `profiles` để kiểm cấu hình profile.
"""

from .errors import HarnessError

__all__ = ["HarnessError"]
