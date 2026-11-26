"""检修备料 HTTP 接口：备件批次、备料清单、承诺视图与实际领料。

全部写操作仅主管可执行，且与检修许可共用同一套 ``BEGIN IMMEDIATE`` 事务约定。
不接外部采购或仓库系统。
"""
from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter

from .. import spares_service as svc
from ..deps import Db, StaffId
from ..models import (
    MaterialListIn,
    SpareAdjustIn,
    SpareBatchIn,
    SpareReceiveIn,
)

router = APIRouter(tags=["maintenance-spares"])


# --------------------------------------------------------------------------- #
# 备件批次登记 / 实收 / 调整 / 查询
# --------------------------------------------------------------------------- #
@router.post("/spare-batches")
@router.post("/spares/batches")
@router.post("/maintenance/spare-batches")
def register_spare_batch(
    body: SpareBatchIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    return svc.register_batch(conn, staff_id, body)


@router.post("/spare-batches/{batch_id}/receive")
@router.post("/spares/batches/{batch_id}/receive")
def receive_spare_batch(
    batch_id: int,
    body: SpareReceiveIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    return svc.receive_batch(conn, staff_id, batch_id, body)


@router.post("/spare-batches/{batch_id}/adjust")
@router.post("/spares/batches/{batch_id}/adjust")
def adjust_spare_batch(
    batch_id: int,
    body: SpareAdjustIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    return svc.adjust_batch(conn, staff_id, batch_id, body)


@router.get("/spare-batches")
@router.get("/spares/batches")
def list_spare_batches(
    part_no: str | None = None,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    return svc.list_batches(conn, part_no=part_no)


@router.get("/spare-batches/{batch_id}")
@router.get("/spares/batches/{batch_id}")
def get_spare_batch(
    batch_id: int, conn: sqlite3.Connection = Db
) -> dict[str, Any]:
    return svc.batch_detail(conn, batch_id)


# --------------------------------------------------------------------------- #
# 备料清单 / 承诺 / 实际领料
# --------------------------------------------------------------------------- #
@router.put("/maintenances/{maintenance_id}/materials")
@router.post("/maintenances/{maintenance_id}/materials")
@router.put("/bookings/{maintenance_id}/materials")
def replace_material_list(
    maintenance_id: int,
    body: MaterialListIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    return svc.replace_material_lines(
        conn, staff_id, maintenance_id, body.lines
    )


@router.get("/maintenances/{maintenance_id}/materials")
@router.get("/bookings/{maintenance_id}/materials")
def get_material_list(
    maintenance_id: int, conn: sqlite3.Connection = Db
) -> dict[str, Any]:
    return svc.order_material_view(conn, maintenance_id)


@router.get("/material-commitments")
@router.get("/spares/commitments")
@router.get("/maintenance/material-commitments")
def material_commitments(conn: sqlite3.Connection = Db) -> dict[str, Any]:
    return svc.commitments_overview(conn)


@router.get("/material-issues")
@router.get("/spares/issues")
@router.get("/maintenance/material-issues")
def list_material_issues(
    maintenance_id: int | None = None,
    conn: sqlite3.Connection = Db,
) -> list[dict[str, Any]]:
    return svc.list_issues(conn, maintenance_id=maintenance_id)


@router.get("/maintenances/{maintenance_id}/issues")
@router.get("/bookings/{maintenance_id}/issues")
def list_order_issues(
    maintenance_id: int, conn: sqlite3.Connection = Db
) -> list[dict[str, Any]]:
    return svc.list_issues(conn, maintenance_id=maintenance_id)
