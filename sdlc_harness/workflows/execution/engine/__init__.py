"""Chứa các phần dùng chung cho các stage thực thi.

`shared.py` định nghĩa kiểu và hằng mà các stage dùng chung.
`journal.py` ghi sự kiện, dựng lại trạng thái và xử lý lệnh phục hồi của owner.
`turns.py` gọi agent và kiểm kết quả từng lượt bằng gate.
`agent_state.py` dựng lại tiến độ của từng agent từ lịch và journal.
`merge_queue.py` kiểm commit và ghép lần lượt vào worktree tích hợp.
`merge_gate.py` kiểm commit trước khi ghép và lưu bằng chứng cho hàng đợi.
`locked_tests.py` kiểm các test đã khóa khi agent sửa code hoặc ghép commit.
`e2e.py` mở dịch vụ và chạy test trình duyệt trên worktree của run."""
