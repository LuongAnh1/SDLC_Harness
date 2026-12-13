"""Điều phối Phase 2 từ Requirement đã duyệt tới checkpoint Design.

`workflow.py` kiểm checkpoint nguồn, khởi động Design và ghi state. `flow.py`
điều phối Designer, các reviewer và lượt sửa theo finding.

    `approve_checkpoint` → `design_investigating` → `run_markdown_design`
        → `_finish_hoc_design` → `waiting_design_approval`

Owner có thể xem lại từng lượt nếu bật step review. Workflow ghi `design_blocked`
khi Design không đủ điều kiện đi tiếp."""
