"""Đổi lựa chọn của owner thành nội dung trả lời câu hỏi Requirement.

`resolve_clarification_answer` nhận cả mã như `A)` lẫn câu trả lời tự viết. Nếu mã
khớp, hàm lấy nội dung `answer` hoặc `label` của phương án. Nếu không tìm được
nội dung tương ứng, Refiner nhận nguyên câu trả lời đã bỏ khoảng trắng ở hai đầu."""

def resolve_clarification_answer(question: dict[str, object], answer: str) -> str:
    """Đổi lựa chọn A/B/... thành nội dung đáp án trước khi đưa vào update loop."""

    normalized = answer.strip()
    options = question.get("options")
    if not isinstance(options, list) or not options:
        return normalized
    key = normalized.rstrip(".)").strip().upper()
    for option in options:
        if not isinstance(option, dict) or str(option.get("key") or "").upper() != key:
            continue
        value = str(option.get("answer") or option.get("label") or "").strip()
        if value:
            return value
    return normalized
