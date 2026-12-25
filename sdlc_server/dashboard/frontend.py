"""Đọc HTML, CSS và JavaScript của trang ops bằng thư viện chuẩn.
`read_dashboard_asset` chỉ phục vụ các đường dẫn đã khai báo, lấy nội dung từ `templates/` cạnh module."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path


_TEMPLATE_ROOT = Path(__file__).resolve().parent / "templates"
_ASSETS = {
    "/": ("ops/index.html", "text/html; charset=utf-8"),
    "/ops": ("ops/index.html", "text/html; charset=utf-8"),
    "/assets/ops/ops.css": ("ops/ops.css", "text/css; charset=utf-8"),
    "/assets/ops/app.js": ("ops/app.js", "text/javascript; charset=utf-8"),
    "/assets/ops/format.js": ("ops/format.js", "text/javascript; charset=utf-8"),
    "/assets/ops/labels.js": ("ops/labels.js", "text/javascript; charset=utf-8"),
    "/assets/ops/overview.js": ("ops/overview.js", "text/javascript; charset=utf-8"),
    "/assets/ops/runs.js": ("ops/runs.js", "text/javascript; charset=utf-8"),
    "/assets/ops/run.js": ("ops/run.js", "text/javascript; charset=utf-8"),
    "/assets/ops/actions.js": ("ops/actions.js", "text/javascript; charset=utf-8"),
    "/assets/ops/review.js": ("ops/review.js", "text/javascript; charset=utf-8"),
    "/assets/ops/eval.js": ("ops/eval.js", "text/javascript; charset=utf-8"),
    "/assets/ops/prompts.js": ("ops/prompts.js", "text/javascript; charset=utf-8"),
    "/assets/ops/config.js": ("ops/config.js", "text/javascript; charset=utf-8"),
    "/assets/ops/cost.js": ("ops/cost.js", "text/javascript; charset=utf-8"),
    "/assets/ops/journal.js": ("ops/journal.js", "text/javascript; charset=utf-8"),
    "/assets/ops/turns.js": ("ops/turns.js", "text/javascript; charset=utf-8"),
    "/assets/ops/markdown.js": ("ops/markdown.js", "text/javascript; charset=utf-8"),
    "/assets/ops/phases.js": ("ops/phases.js", "text/javascript; charset=utf-8"),
    "/assets/ops/execution.js": ("ops/execution.js", "text/javascript; charset=utf-8"),
    "/assets/ops/artifact.js": ("ops/artifact.js", "text/javascript; charset=utf-8"),
    "/assets/ops/files.js": ("ops/files.js", "text/javascript; charset=utf-8"),
}


@lru_cache(maxsize=len(_ASSETS))
def read_dashboard_asset(path: str) -> tuple[bytes, str] | None:
    """Read one known dashboard asset; arbitrary filesystem paths are impossible."""

    asset = _ASSETS.get(path)
    if asset is None:
        return None
    filename, media_type = asset
    return (_TEMPLATE_ROOT / filename).read_bytes(), media_type
