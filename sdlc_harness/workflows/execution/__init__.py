"""Điều phối Phase 4 từ Plan đã duyệt tới báo cáo thực thi.

`workflow.py` nhận lệnh owner, ghim cấu hình và quản lý checkpoint. `flow.py`
dùng journal để xác định công đoạn tiếp theo của `run_hoc_execution`.

    S0 chuẩn bị → S1 xây base → S2 review base → checkpoint base nếu bật
        → S3 `_wave` chạy các agent và ghép commit → S4 `_integration`
        → S5 `_final_review` → SA nếu dùng nghiệm thu, hoặc SQ nếu bật QA
        → SU nếu bật UX ở mode B → S6 `_checkpoint` → owner duyệt

`qa/` thu bằng chứng theo kịch bản, `ux/` chuẩn bị bằng chứng giao diện và
`report.py` tổng hợp số liệu. Khi gate trượt, workflow xử lý theo ngân sách sửa
của run và ghi lý do nếu phải dừng."""
