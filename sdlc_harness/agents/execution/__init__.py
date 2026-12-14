"""Phase 4 giao task theo Plan, ghép commit và thu bằng chứng để owner duyệt.

    `base` → reviewer-base → checkpoint base → `agent-i` → `integration` → reviewer-final
      → QA hoặc nghiệm thu → UX nếu bật → báo cáo cuối

    Mỗi lượt code: `turn_packet` → `parse_turn_end` → `check_turn`
    Commit của agent: `MergeQueue.submit` → `MergeQueue.take` → `merge_commit` → `MergeQueue.finish`

`packets.py` phục vụ các vai viết code và review. `merge_queue.py` kiểm commit trên
worktree, còn `agent_state.py` dựng lại tiến độ từ journal. `qa_packets.py` quy định
đầu ra của QA và reviewer nghiệm thu. `ux_packets.py` phục vụ `reviewer-ux` và `ux`.

Gate kiểm phạm vi file, kết quả test và cấu trúc bảng. Reviewer kết luận về hành vi
sản phẩm dựa trên yêu cầu và bằng chứng."""
