"""Phase 3 chia các unit của Design thành task và xếp lịch cho các agent thực thi.

`task_graph.py` dùng file và quan hệ trong repo để tính các phương án base, nhóm song song
và task tích hợp. `planner.py` giao Planner quyết định các phụ thuộc hành vi, chọn base
và xác định test. Mẫu giao việc là `prompts/hoc_planner.md`.

    `run_plan_graph` → `build_plan_graph` với các cạnh ứng viên
        → `planner_prompt` → `parse_planner` → `planner_issues`
        → `build_plan_graph` với lựa chọn đã kiểm → báo cáo cho owner

Planner giải thích lựa chọn. Harness kiểm ID, liên kết và lịch trước checkpoint."""
