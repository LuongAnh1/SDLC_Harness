"""Điều phối một run từ lúc nhận use case đến khi owner duyệt kết quả thực thi.

`run_intake.py` nhận use case, ghim nguồn và trả trạng thái của run. `graph.py` ánh xạ trạng thái sang lệnh có thể gọi.
Trong `requirement/`, `design/`, `plan/` và `execution/`, `workflow.py` xử lý lệnh
owner và checkpoint, còn `flow.py` điều phối thực thi. Riêng `execution/flow.py` chọn
stage, mỗi stage nằm trong module riêng của `execution/`. `acceptance/` chạy luồng
nghiệm thu song song khi được bật. Các script dùng chung nằm trong `assets/`.
`retirement.py` giới hạn lệnh cho run dùng hợp đồng đã ngừng hỗ trợ.
`requirement/gaps.py` lập và lưu báo cáo khoảng trống của Requirement.
`requirement/legacy_session.py` đọc session cho get-status của run H-API cũ.

    `requirement_drafting` → [`waiting_requirement_clarification`] → `waiting_requirement_approval`
        → `design_investigating` → `waiting_design_approval`
        → `implementation_planning` → `waiting_implementation_plan_review`
        → `hoc_executing` → [`waiting_hoc_base_review` → `hoc_executing`]
        → `waiting_hoc_execution_review` → `hoc_execution_approved`

Các bước trong ngoặc vuông phụ thuộc vào câu hỏi hoặc cấu hình run. Chỉ lệnh duyệt
của owner mới thông qua checkpoint. Workflow ghi nguyên nhân khi phải dừng."""

from pathlib import Path

ASSETS = Path(__file__).resolve().parent / "assets"
