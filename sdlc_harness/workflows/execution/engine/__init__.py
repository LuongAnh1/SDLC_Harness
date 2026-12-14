"""Chứa các phần dùng chung cho các stage thực thi.

`shared.py` định nghĩa kiểu và hằng mà các stage dùng chung.
`journal.py` ghi sự kiện, dựng lại trạng thái và xử lý lệnh phục hồi của owner.
`turns.py` gọi agent và kiểm kết quả từng lượt bằng gate.
`locked_tests.py` kiểm các test đã khóa khi agent sửa code hoặc ghép commit.
`e2e.py` mở dịch vụ và chạy test trình duyệt trên worktree của run."""
