"""Điều phối Phase 4 từ Plan đã duyệt tới báo cáo thực thi.

`workflow.py` nhận lệnh owner, ghim cấu hình và quản lý checkpoint. `flow.py`
ghép các mixin và chọn công đoạn kế tiếp dựa trên journal và mốc của run.

    S0–S2 `base.py` → checkpoint base nếu bật → S3 `wave.py`
        → S4 `integration.py` → S5 `final_review.py`
        → SA ở `../acceptance/stage.py` hoặc SQ ở `qa/stage.py` theo cấu hình
        → SU ở `ux/stage.py` nếu bật UX ở mode B → S6 `checkpoint.py` → owner duyệt

`engine/` chứa kiểu dùng chung, journal, bộ gọi agent, khóa test và dịch vụ trình duyệt.
`engine/agent_state.py` dựng tiến độ từng agent. `engine/merge_queue.py` ghép commit
với gate do `engine/merge_gate.py` tạo.
`agent_tools/` chứa các công cụ Harness cấp cho agent dùng trong worktree.
`qa/resources.py` đo RAM và điều phối chỗ chạy trình duyệt. `report.py` tổng hợp số liệu.
Khi gate trượt, workflow xử lý theo ngân sách sửa của run và ghi lý do nếu phải dừng."""
