"""Chứa các công cụ Harness cấp cho agent gọi trong phiên hoặc chép sang worktree H.

`turn_selfcheck.py` tạo launcher để agent tự kiểm câu trả lời trước khi kết thúc lượt.
`finding_edits.py` kiểm vùng được phép sửa trong test tái hiện finding.
`seed_tool.py` cấp API và database riêng cho test của finding, đồng thời chép
`verification/seed_spec.py` sang worktree để agent chạy spec."""
