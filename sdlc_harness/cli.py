"""Giữ lệnh `python -m sdlc_harness.cli` cho người vận hành và các script tự động.
Bộ phân tích đối số và hàm `main` nằm ở `interfaces/cli.py`.
"""

from __future__ import annotations

from .interfaces.cli import build_parser, main, run

__all__ = ["build_parser", "main", "run"]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
