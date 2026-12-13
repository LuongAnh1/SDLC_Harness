"""Phase 1 giúp Refiner biến use case thành Requirement để owner duyệt.

`source_tools.py` cung cấp bản nguồn đã xác minh. Refiner và reviewer dùng các mẫu trong
`prompts/`. Khi owner chọn đáp án, `answers.py` lấy nội dung để Refiner cập nhật bản nháp.
`trace.py` đối chiếu trích dẫn và liên kết trên cả Markdown lẫn JSON.

    `run_markdown_requirement`
        → `_draft` → `_review_loop` → `_questions`
        → nếu có câu trả lời hoặc phương án mặc định → `_apply_answers` → `_review_loop`
        → `_convert` → trace cho checkpoint

Reviewer đánh giá hành vi và câu hỏi còn thiếu. Workflow chỉ chuyển tiếp khi bản nháp
và trace qua các phép kiểm bắt buộc."""
