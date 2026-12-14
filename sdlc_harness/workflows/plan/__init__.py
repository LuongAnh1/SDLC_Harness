"""Điều phối Phase 3 để owner duyệt Plan và lịch thực thi.

`workflow.py` nhận quyết định duyệt Design, quản lý checkpoint và lệnh làm lại Plan.
`flow.py` lấy dữ kiện repo, gọi Planner và kiểm phương án Planner chọn.

    `approve_design_checkpoint` → `implementation_planning` → `run_plan_graph`
        → `_finish_hoc_plan` → `waiting_implementation_plan_review`

Nếu có yêu cầu xem lại lượt Planner, workflow dừng ở
`implementation_plan_step_review_required` trước khi lập checkpoint."""
