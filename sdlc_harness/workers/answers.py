"""Định nghĩa kết quả một lượt worker và đọc nội dung trả về cho các workflow.

Provider có thể bọc JSON trong Markdown hoặc văn xuôi. Câu trả lời bị cắt cũng có
thể làm `json.loads()` thất bại dù phần đầu chứa một object hoàn chỉnh. Các hàm
tách văn bản cuối và tìm object có các khóa cần thiết để workflow có thể kiểm
kiểu object/list theo schema và dừng khi lỗi phân tích, tránh ghi sai state."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from typing import Any

@dataclass(frozen=True)
class LlmCompletion:
    """Nội dung cùng metadata cần để chẩn đoán output bị cắt hoặc sai schema."""

    content: str
    finish_reason: str = ""
    usage: dict[str, object] = field(default_factory=dict)
    reasoning_content: str = ""


def strip_code_fence(text: str) -> str:
    """Bỏ markdown code fence nếu model bọc toàn bộ output trong fence."""

    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if len(lines) >= 2 and lines[-1].strip() == "```":
        return "\n".join(lines[1:-1]).strip()
    return stripped


_THINKING_END_MARKERS = ("</think>", "<｜end▁of▁thinking｜>")


def final_response_text(raw: str) -> str:
    """Return only the provider's final answer after any thinking prefix."""

    text = strip_code_fence(raw).strip()
    cutoff = 0
    for marker in _THINKING_END_MARKERS:
        index = text.rfind(marker)
        if index >= 0:
            cutoff = max(cutoff, index + len(marker))
    return text[cutoff:].strip()


def parse_first_json_object(raw: str, *, expected_keys: set[str] | None = None) -> dict[str, Any]:
    """Tìm JSON object đầu tiên có key mong đợi trong raw LLM response."""

    text = strip_code_fence(raw).strip()
    decoder = json.JSONDecoder()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and _matches_keys(parsed, expected_keys):
        return parsed
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            candidate, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict) and _matches_keys(candidate, expected_keys):
            return candidate
    raise json.JSONDecodeError("No matching JSON object found", text, 0)


def _matches_keys(parsed: dict[str, Any], expected_keys: set[str] | None) -> bool:
    if not expected_keys:
        return True
    return expected_keys.issubset(parsed.keys())
