"""检修许可与服务目录 HTTP 接口。"""
from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter

from .. import catalog
from .. import maintenance_service as svc
from ..deps import Db, StaffId
from ..exceptions import ValidationFailed
from ..models import (
    CancelMaintenanceIn,
    ConfirmMemberIn,
    FaultBasisIn,
    MaintenanceBookingIn,
    StartMaintenanceIn,
)

router = APIRouter(tags=["maintenance"])


# --------------------------------------------------------------------------- #
# 固定目录与当前可用性
# --------------------------------------------------------------------------- #
@router.get("/directory/service-pools")
@router.get("/service-pools")
@router.get("/pools")
@router.get("/catalog/service-pools")
def list_service_pools(conn: sqlite3.Connection = Db) -> list[dict[str, Any]]:
    return svc.service_pools_with_status(conn)


@router.get("/directory/service-pools/{pool_id}")
@router.get("/service-pools/{pool_id}")
@router.get("/pools/{pool_id}")
def get_service_pool(
    pool_id: str, conn: sqlite3.Connection = Db
) -> dict[str, Any]:
    catalog.get_pool(pool_id)  # 不存在则 404
    for pool in svc.service_pools_with_status(conn):
        if str(pool["id"]) == str(pool_id) or pool["code"] == str(pool_id):
            return pool
    raise catalog.NotFound(f"服务池 {pool_id} 不存在")


@router.get("/directory/members/{member_id}/availability")
@router.get("/members/{member_id}/availability")
@router.get("/members/{member_id}")
def get_member_availability(
    member_id: str, conn: sqlite3.Connection = Db
) -> dict[str, Any]:
    return svc.member_availability(conn, member_id)


@router.get("/members/{member_id}/fault-bases")
def get_member_fault_bases(
    member_id: str, conn: sqlite3.Connection = Db
) -> list[dict[str, Any]]:
    return svc.list_fault_bases(conn, member_id)


# --------------------------------------------------------------------------- #
# 预订 / 查询 / 取消
# --------------------------------------------------------------------------- #
@router.post("/maintenances")
@router.post("/maintenance")
@router.post("/maintenance-windows")
@router.post("/maintenance-orders")
@router.post("/maintenance-permits")
@router.post("/permits")
@router.post("/bookings")
@router.post("/maintenance/bookings")
def book_maintenance(
    body: MaintenanceBookingIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    return svc.book_maintenance(conn, staff_id, body)


@router.post("/service-pools/{pool_id}/maintenances")
@router.post("/service-pools/{pool_id}/bookings")
@router.post("/pools/{pool_id}/maintenances")
@router.post("/pools/{pool_id}/bookings")
def book_pool_maintenance(
    pool_id: str,
    body: MaintenanceBookingIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    pool = catalog.get_pool(pool_id)
    requested = catalog.normalize_member_ids(body.member_ids)
    pool_member_ids = {m["id"] for m in pool["members"]}
    outside = sorted(set(requested) - pool_member_ids)
    if outside:
        raise ValidationFailed(
            f"成员 {outside} 不属于服务池 {pool['name']}（id={pool['id']}）"
        )
    return svc.book_maintenance(conn, staff_id, body)


@router.get("/maintenances")
@router.get("/maintenance")
@router.get("/maintenance-windows")
@router.get("/maintenance-orders")
@router.get("/maintenance-permits")
@router.get("/permits")
@router.get("/bookings")
@router.get("/maintenance/bookings")
def list_maintenances(
    status: str | None = None,
    member_id: str | None = None,
    conn: sqlite3.Connection = Db,
) -> list[dict[str, Any]]:
    return svc.list_maintenances(conn, status=status, member_id=member_id)


@router.get("/maintenances/{maintenance_id}")
@router.get("/maintenance-windows/{maintenance_id}")
@router.get("/maintenance-orders/{maintenance_id}")
@router.get("/maintenance-permits/{maintenance_id}")
@router.get("/permits/{maintenance_id}")
@router.get("/bookings/{maintenance_id}")
def get_maintenance(
    maintenance_id: int, conn: sqlite3.Connection = Db
) -> dict[str, Any]:
    return svc.get_maintenance(conn, maintenance_id)


@router.post("/maintenances/{maintenance_id}/cancel")
@router.post("/maintenance-windows/{maintenance_id}/cancel")
@router.post("/permits/{maintenance_id}/cancel")
@router.post("/bookings/{maintenance_id}/cancel")
def cancel_maintenance(
    maintenance_id: int,
    body: CancelMaintenanceIn | None = None,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    reason = body.reason if body is not None else None
    return svc.cancel_maintenance(conn, staff_id, maintenance_id, reason)


# --------------------------------------------------------------------------- #
# 开工与逐个恢复确认
# --------------------------------------------------------------------------- #
@router.post("/maintenances/{maintenance_id}/start")
@router.post("/maintenances/{maintenance_id}/begin")
@router.post("/maintenance-windows/{maintenance_id}/start")
@router.post("/permits/{maintenance_id}/start")
@router.post("/bookings/{maintenance_id}/start")
def start_maintenance(
    maintenance_id: int,
    body: StartMaintenanceIn | None = None,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    return svc.start_maintenance(conn, staff_id, maintenance_id)


def _confirm(
    maintenance_id: int,
    staff_id: int,
    conn: sqlite3.Connection,
    body: ConfirmMemberIn | None,
    member_id: str | int | None,
) -> dict[str, Any]:
    target = member_id
    note = None
    if body is not None:
        target = target if target is not None else body.member_id
        note = body.note
    return svc.confirm_member_restored(conn, staff_id, maintenance_id, target, note)


@router.post("/maintenances/{maintenance_id}/confirm")
@router.post("/maintenances/{maintenance_id}/restore")
@router.post("/maintenances/{maintenance_id}/recover")
@router.post("/maintenances/{maintenance_id}/recovery")
@router.post("/maintenance-windows/{maintenance_id}/confirm")
@router.post("/permits/{maintenance_id}/confirm")
@router.post("/bookings/{maintenance_id}/confirm")
def confirm_maintenance(
    maintenance_id: int,
    body: ConfirmMemberIn | None = None,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    return _confirm(maintenance_id, staff_id, conn, body, None)


@router.post("/maintenances/{maintenance_id}/members/{member_id}/confirm")
@router.post("/maintenances/{maintenance_id}/members/{member_id}/restore")
@router.post("/maintenances/{maintenance_id}/members/{member_id}/recover")
@router.post("/maintenances/{maintenance_id}/restore/{member_id}")
@router.post("/maintenances/{maintenance_id}/recover/{member_id}")
@router.post("/bookings/{maintenance_id}/members/{member_id}/confirm")
def confirm_named_member(
    maintenance_id: int,
    member_id: str,
    body: ConfirmMemberIn | None = None,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    return _confirm(maintenance_id, staff_id, conn, body, member_id)


# --------------------------------------------------------------------------- #
# 报障停机依据
# --------------------------------------------------------------------------- #
@router.post("/fault-bases")
@router.post("/fault-reports")
@router.post("/member-fault-bases")
@router.post("/member-outages")
@router.post("/outages")
@router.post("/maintenance/fault-bases")
def register_fault_basis(
    body: FaultBasisIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    return svc.register_fault_basis(
        conn,
        staff_id,
        report_id=body.report_id,
        member_identifier=body.member_id,
        note=body.note,
    )


@router.post("/reports/{report_id}/fault-basis")
@router.post("/reports/{report_id}/fault-basis/{member_id}")
@router.post("/reports/{report_id}/downtime-basis")
@router.post("/reports/{report_id}/downtime-basis/{member_id}")
def register_report_fault_basis(
    report_id: int,
    body: FaultBasisIn | None = None,
    member_id: str | None = None,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict[str, Any]:
    target_member = member_id if member_id is not None else (body.member_id if body else None)
    note = body.note if body else None
    return svc.register_fault_basis(
        conn,
        staff_id,
        report_id=report_id,
        member_identifier=target_member,
        note=note,
    )


@router.get("/fault-bases")
@router.get("/fault-reports")
@router.get("/member-outages")
@router.get("/outages")
def list_fault_bases(conn: sqlite3.Connection = Db) -> list[dict[str, Any]]:
    return svc.list_fault_bases(conn)
