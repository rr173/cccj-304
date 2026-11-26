"""公共依赖：每请求一个 SQLite 连接；用 X-Staff-Id 头模拟本地调用方身份。

不接外部认证系统，仅本地模拟。
"""
from __future__ import annotations

import sqlite3

from fastapi import Depends, Header

from .database import get_connection
from .exceptions import ValidationFailed


def get_db() -> sqlite3.Connection:
    conn = get_connection()
    try:
        yield conn
    finally:
        conn.close()


def current_staff_id(x_staff_id: int | None = Header(default=None)) -> int:
    if x_staff_id is None:
        raise ValidationFailed("缺少 X-Staff-Id 请求头，无法识别操作人")
    return x_staff_id


StaffId = Depends(current_staff_id)
Db = Depends(get_db)
