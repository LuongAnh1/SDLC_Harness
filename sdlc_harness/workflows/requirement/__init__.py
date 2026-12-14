"""Điều phối Phase 1 từ nguồn đã ghim tới checkpoint Requirement.

`workflow.py` quản lý worktree, câu trả lời của owner và trạng thái run. `flow.py`
giao Refiner viết và sửa Markdown, giao reviewer chấm rồi chuyển tài liệu thành trace.

    `run_markdown_requirement` → có câu chặn → `waiting_requirement_clarification`
        → `answer_markdown_questions` → tiếp tục bản nháp đã lưu
    `_finish_markdown_requirement` → `waiting_requirement_approval`

Các câu cần owner trả lời được gom thành một lượt. Trace đã kiểm là đầu vào cho
checkpoint và cho Design sau khi owner duyệt."""
