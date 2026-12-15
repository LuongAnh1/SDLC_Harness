"""Đọc thông tin repository đích để các workflow H-OC dùng trong Design, Plan và thực thi.

`codegraph.py` chuẩn bị chỉ mục CodeGraph cho worktree của run.
`landscape.py` tìm chỗ đăng ký route và thứ tự middleware.
`manifests.py` đọc các package và dependency từ manifest của npm workspace.
`plan_facts.py` thu thập các dữ kiện của repository và profile để lập đồ thị task.
`providers.py` phân giải import và các file tái xuất tên trong mã TypeScript."""

from .codegraph import CodeGraphContextProvider

__all__ = ["CodeGraphContextProvider"]
