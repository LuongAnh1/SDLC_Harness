"""Cung cấp HTTP API cho Niko và trang ops của Harness.

    `__main__.py` khởi động server bằng `python -m sdlc_server`.
    `http.py` nhận yêu cầu, kiểm quyền và gọi dịch vụ ứng dụng hoặc hàng đợi thao tác.
    `operations/` quản lý hàng đợi bền vững và kết quả của các thao tác ghi.
    `dashboard/` phục vụ trang ops (`/` và `/ops`) cho run H-OC.

Giữa hai package, chỉ server được import `sdlc_harness`. Engine độc lập với `sdlc_server`."""
