"""Cung cấp các file tĩnh của trang quản trị cũ, sẽ được viết lại cho H-OC.

    `frontend.py` ánh xạ các đường dẫn được phép sang HTML, CSS và JavaScript trong `templates/`.

Trang đọc dữ liệu và gửi thao tác qua HTTP API để dùng cùng quy tắc của Harness.
"""

from .frontend import read_dashboard_asset

__all__ = ["read_dashboard_asset"]
