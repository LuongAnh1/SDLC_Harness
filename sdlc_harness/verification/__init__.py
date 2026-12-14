"""Chạy các bước kiểm chứng đã ghim cho run.

Runner thực hiện các bước chuẩn bị và các stage theo cấu hình, gồm kiểm tra kiểu,
unit test, database và end-to-end, rồi ghi kết quả vào báo cáo.
`seed_spec.py` chạy một spec Playwright với dữ liệu riêng cho từng case."""

from .registry import (
    BROWSER_CAPTURE_SPEC_PATH,
    RUNTIME_PROBE_SPEC_PATH,
    VerificationPreparationSpec,
    VerificationStageSpec,
    resolve_verification_preparation_specs,
    resolve_verification_stage_specs,
)
from .runner import (
    VerificationResult,
    VerificationRunner,
    VerificationStageResult,
)

__all__ = [
    "BROWSER_CAPTURE_SPEC_PATH",
    "RUNTIME_PROBE_SPEC_PATH",
    "VerificationResult",
    "VerificationRunner",
    "VerificationStageResult",
    "VerificationPreparationSpec",
    "VerificationStageSpec",
    "resolve_verification_preparation_specs",
    "resolve_verification_stage_specs",
]
