"""Soạn nhiệm vụ và đọc câu trả lời của các vai trong Phase 4.

    `turn.py` giao lượt viết code hoặc sửa cho `base`, `agent-i` và `integration`.
    `answers.py` đọc phần kết lượt và các bảng Markdown dùng chung.
    `scope.py` cắt Plan theo lượt và giao reviewer xét file ngoài phạm vi.
    `findings.py` gắn test với finding và đọc kết quả sửa hoặc từ chối.
    `review.py` giao lượt review base, final và kiểm lại finding.
    `qa.py` quy định bảng trả lời của QA và reviewer nghiệm thu.
    `ux.py` giao việc cho `reviewer-ux` và `ux`.

    Base → checkpoint base → các agent → tích hợp → review final
        → QA hoặc nghiệm thu → UX nếu bật → báo cáo cuối

Harness kiểm phạm vi file, kết quả test và cấu trúc bảng. Reviewer đánh giá hành vi
sản phẩm theo yêu cầu và bằng chứng."""
