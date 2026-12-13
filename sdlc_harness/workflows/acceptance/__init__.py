"""Điều phối luồng nghiệm thu độc lập từ Requirement đã duyệt đến công đoạn SA.

Người viết test nhận AC và các check đã duyệt. Người viết adapter nhận Design.
`lane.py` giữ journal, các mốc commit và bản khóa test trong repo riêng của run.

    `pin_lane` → `run_lane`
        → bước 0: `_draft_checks` viết check và ghi quyết định bổ sung
        → bước 1: `_draft_tests` viết test từ check và khai báo adapter
        → bước 2: chờ Design được duyệt (`waiting_design`), rồi `_run_adapter` nối API/data
                  và chạy đối chứng trên code trước use case
        → `_lock_and_commit` khóa bộ test → `waiting_sa`
        → `run_acceptance` chạy trên bản tích hợp và chấm bằng chứng

`checks.py` và `self_check.py` kiểm hợp đồng. `runtime.py` chạy các phép thử,
`repair_check.py` và `tester_report.py` đối chiếu bằng chứng khi cần sửa.
`stage.py` điều phối SA. Luồng ghi nguyên nhân khi bị chặn."""
