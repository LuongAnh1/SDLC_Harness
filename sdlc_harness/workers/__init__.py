"""Cung cấp Codex worker và các công cụ Harness dùng trong một lượt agent.

`codex.py` gọi Codex CLI và thu kết quả cùng dấu vết lệnh của lượt.
`phase.py` ghim worker và quản lý file trao đổi với agent ở Phase 1–3.
`command_rules.py` áp dụng luật G15 cho lệnh shell.
`step_review.py` lưu lượt trao đổi và tạm dừng khi cần duyệt.
`answers.py` định nghĩa kiểu kết quả, tách câu trả lời và đọc JSON."""
