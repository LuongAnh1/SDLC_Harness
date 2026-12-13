"""Phase 2 giúp Designer và các reviewer lập Design từ Requirement đã duyệt.

Designer mô tả từng unit `U-n`, file phụ trách và các unit nó dùng. `self_check.py` cho
Designer kiểm ngay trong lượt viết. `trace.py` kiểm liên kết, chia nhóm để review và đối
chiếu bản JSON với Markdown. Các mẫu giao việc nằm trong `prompts/`.

    `run_markdown_design` → `_draft` → `_frame_loop` → `_review_round`
        → nếu cần sửa: `_revision` → `_rereview` → có thể thêm một lần `_revision`
        → `_convert` → trace cho checkpoint

Reviewer xét thiết kế có đáp ứng `AC-n` hay không. Harness chặn khung hoặc trace sai
và ghi lại các finding còn mở cho owner."""
