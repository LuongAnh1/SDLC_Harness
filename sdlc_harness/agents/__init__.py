"""Các phase dùng các module này để giao việc cho agent và kiểm tra kết quả từng lượt.

    Requirement → Design → Plan → Execution
    `run_markdown_requirement` → `run_markdown_design` → `run_plan_graph` → `run_hoc_execution`

    requirement/  Refiner và reviewer dùng `source_tools.py`, `answers.py`, `trace.py`.
    design/       Designer và reviewer dùng `trace.py`. Designer tự kiểm qua `self_check.py`.
    plan/         Harness dựng lịch ở `task_graph.py`. Planner trả lời theo `planner.py`.
    execution/    `base`, `agent-i`, `integration` và reviewer nhận việc qua `packets.py`.
                  Harness dùng `merge_queue.py` để ghép commit và `agent_state.py` để đọc journal.
                  `qa_packets.py` phục vụ QA và nghiệm thu. `ux_packets.py` phục vụ UX.

Workflow giữ state và checkpoint. Các module ở đây kiểm cấu trúc và liên kết.
Reviewer đánh giá ý nghĩa của yêu cầu, thiết kế và bằng chứng."""
