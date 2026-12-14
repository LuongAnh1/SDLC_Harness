"""Thu thập và trình bày bằng chứng cho công đoạn UX tùy chọn.

`stage.py` điều phối các vòng review, sửa và kiểm lại giao diện.
`dossier.py` nối bằng chứng theo trang với phạm vi sửa web. `runtime.py` mở môi trường
cho agent quan sát giao diện. `report.py` trình bày kết quả trước và sau khi sửa.

    `dossier` → lượt reviewer → lượt sửa trong `ux_session`
        → chạy lại journey → kiểm lại finding → `evidence_html`

Phase 4 chỉ đi vào SU khi bật UX ở mode B. Reviewer quyết định finding nào đã
được giải quyết dựa trên bằng chứng của lần chạy lại."""
