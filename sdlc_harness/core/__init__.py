"""Cung cấp `HarnessError` và các tiện ích nền của Harness.

    `errors.py` định nghĩa lỗi nghiệp vụ dùng chung cho CLI và HTTP.
    `coerce.py` đọc đối tượng và danh sách từ dữ liệu JSON.
    `console.py` đặt mã hóa đầu ra cho công cụ tự kiểm.
    `run_state.py` quản lý phiên bản trạng thái và các khóa ghim của Phase 4.
    `process.py` chạy lệnh có thời hạn và dừng cây tiến trình.
    `files.py` thử lại thao tác file mà Windows từ chối khi tiến trình khác đang mở file.
    `config.py` xác định cấu hình có hiệu lực cho mỗi lời gọi.
    `config_schema.py` khai báo và kiểm giá trị từng trường cấu hình.
    `runtime_config.py` đọc và ghi các giá trị cấu hình riêng của runtime.

Sáu module đầu chỉ dùng thư viện chuẩn hoặc module cùng package.
Nhóm cấu hình dùng `profiles` để kiểm profile.
"""

from .errors import HarnessError

__all__ = ["HarnessError"]
