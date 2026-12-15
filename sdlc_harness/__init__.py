"""Điều khiển các phase của một run SDLC, từ nạp use case đến kiểm chứng mã nguồn.

Niko dùng HTTP để tạo run, đọc trạng thái và gửi lệnh. Người vận hành dùng `cli.py`.
Harness nạp nguồn, xử lý Requirement, lưu artifact và đồng bộ kết quả.

    `interfaces` (CLI) → `application` (lệnh và truy vấn) → `workflows` (điều phối run)
    `workflows` → `agents` (công việc của từng vai), `workers` (chạy Codex)
    Các tầng trên dùng các package sau:
        `verification` chạy các bước kiểm chứng đã ghim.
        `workspaces` tạo và dọn worktree của run và agent.
        `repo_context` đọc dữ kiện mã nguồn từ worktree.
        `profiles` mô tả ngôn ngữ, dự án đích và bản ghim của run.
        `sync` gửi kết quả ra công cụ cộng tác.
        `sources` nạp use case từ dataset hoặc Jira.
    Tầng lưu trữ và quan sát: `storage` (trạng thái, artifact), `events` (lịch sử sự kiện) → `core`.

Package `sdlc_server` cùng repo phục vụ HTTP cho Niko, giữ hàng đợi thao tác và trang quản trị cũ.
"""

__all__ = ["__version__"]

__version__ = "0.1.0"
