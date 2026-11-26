"""演示用基础数据：2 个值班组、4 位值班人（含 1 位主管）。"""
from __future__ import annotations

import sqlite3

from .database import get_connection, init_db

# id 固定，方便演示脚本直接使用 X-Staff-Id
STAFF = [
    (1, "林岚", 1),    # 主管
    (2, "赵衡", 0),    # 网络组接收人
    (3, "钱雯", 0),    # 系统组接收人
    (4, "孙澈", 0),    # 系统组值班人（受邀人）
]
GROUPS = [
    (1, "网络组", 2),
    (2, "系统组", 3),
]


def seed(db_path: str | None = None, *, reset: bool = False) -> None:
    if reset:
        from pathlib import Path

        from .database import DB_PATH

        target = Path(db_path) if db_path else DB_PATH
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(target) + suffix)
            if p.exists():
                p.unlink()
    conn: sqlite3.Connection = get_connection(db_path)
    try:
        init_db(db_path)
        conn.executemany(
            "INSERT OR IGNORE INTO staff (id, name, is_supervisor) VALUES (?, ?, ?)",
            STAFF,
        )
        conn.executemany(
            "INSERT OR IGNORE INTO groups (id, name, receiver_id) VALUES (?, ?, ?)",
            GROUPS,
        )
    finally:
        conn.close()


if __name__ == "__main__":
    seed(reset=True)
    print("已重置数据库并写入演示目录数据")
