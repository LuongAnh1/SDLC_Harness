"""Cung cấp môi trường và bằng chứng cho công đoạn QA theo kịch bản.

`stage.py` chia nhóm, điều phối lượt viết journey và chuyển bằng chứng cho reviewer.
`evidence.py` ghép kịch bản với AC. `runtime.py` chuẩn bị fixture và dịch vụ.
`copies.py` tách môi trường cho các nhóm chạy song song. `control.py` phục vụ yêu cầu
nạp lại dữ liệu của fixture, còn `self_check.py` kiểm câu trả lời ngay trong lượt.

    `build_scenarios` → `qa_group_session` cho các nhóm viết journey
        → `run_evidence` → `build_evidence` → bằng chứng cho reviewer

Reviewer chấm theo từng AC. Workflow thực thi quyết định sửa hay dừng dựa trên
bằng chứng, verdict và ngân sách còn lại."""
