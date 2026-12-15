"""Chạy các bước chuẩn bị và kiểm chứng đã ghim cho run, rồi ghi kết quả vào báo cáo.

`policy.py` xác định định danh và thứ tự các stage theo profile của run.
`registry.py` ánh xạ stage và bước chuẩn bị sang lệnh, thư mục, môi trường và thời gian chờ.
`runner.py` chạy các bước đã ghim, gồm kiểm tra kiểu, unit test, database và end-to-end.
`parallel_services.py` khai báo cách cấp dịch vụ riêng theo profile cho các nhóm QA chạy song song.
`seed_spec.py` chạy một spec Playwright với dữ liệu riêng của từng case."""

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
