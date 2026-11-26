"""目录接口：值班人、值班组（含主管更换接收人）。"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter

from .. import service
from ..deps import Db, StaffId
from ..models import GroupReceiverIn

router = APIRouter(prefix="/directory", tags=["directory"])


@router.get("/staff")
def get_staff(conn: sqlite3.Connection = Db) -> list[dict]:
    return service.list_staff(conn)


@router.get("/groups")
def get_groups(conn: sqlite3.Connection = Db) -> list[dict]:
    return service.list_groups(conn)


@router.put("/groups/{group_id}/receiver")
def put_receiver(
    group_id: int,
    body: GroupReceiverIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict:
    return service.change_receiver(conn, staff_id, group_id, body.receiver_id)
