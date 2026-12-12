"""Đọc và ghi artifact phân loại khoảng trống Requirement của một run."""

from __future__ import annotations

from ..storage.requirement_gaps import GAP_REPORT_FILENAME, read_requirement_gap_report, write_requirement_gap_report

__all__ = ["GAP_REPORT_FILENAME", "read_requirement_gap_report", "write_requirement_gap_report"]
