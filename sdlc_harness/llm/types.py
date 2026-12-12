"""Shared LLM completion data and response text helpers."""

from __future__ import annotations

from dataclasses import dataclass, field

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
