"""Thử lại thao tác file mà Windows từ chối vì tiến trình khác đang mở file."""

from __future__ import annotations

import time


def retry_sharing(call):
    """Gọi `call`; gặp `PermissionError` thì chờ 10, 20, 40 ... ms rồi gọi lại, tổng khoảng 2,5 giây.

    Trên Windows, thay hay mở một file đang được tiến trình khác mở sẽ bị từ chối. Lần mở đầu sau mỗi lần ghi bị
    Defender quét giữ 11–63 ms, có lần 155 ms (đo 17-12-2026), nên cửa sổ chờ phải dài hơn thế.
    """

    for attempt in range(9):
        try:
            return call()
        except PermissionError:
            if attempt == 8:
                raise
            time.sleep(0.01 * 2 ** attempt)
