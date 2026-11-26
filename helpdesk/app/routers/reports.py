"""报告接口：接入、主管移动、负责人摘要/结案、各类视图。"""
from __future__ import annotations

import sqlite3

from fastapi import APIRouter

from .. import service
from ..deps import Db, StaffId
from ..models import MoveReportIn, ReportIngestIn, SummaryIn

router = APIRouter(prefix="/reports", tags=["reports"])


@router.post("")
def post_report(body: ReportIngestIn, conn: sqlite3.Connection = Db) -> dict:
    report, duplicate = service.ingest_report(conn, body)
    return {
        "duplicate": duplicate,  # True = 同内容重送，返回的是原件
        "report": report,
    }


@router.get("")
def query_reports(
    group_id: int | None = None,
    conn: sqlite3.Connection = Db,
) -> dict:
    """各组现在看得到的未结报告（可按组过滤）。"""
    return {"open_reports": service.open_reports_by_group(conn, group_id)}


@router.get("/mine")
def my_reports(staff_id: int = StaffId, conn: sqlite3.Connection = Db) -> dict:
    """负责人视角：我实际承担的未结案 + 这些案件当前所在的组。"""
    return service.my_open_reports(conn, staff_id)


@router.get("/{report_id}")
def report_detail(report_id: int, conn: sqlite3.Connection = Db) -> dict:
    return service.report_detail(conn, report_id)


@router.post("/{report_id}/move")
def move_report(
    report_id: int,
    body: MoveReportIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict:
    return service.move_report(conn, staff_id, report_id, body.group_id)


@router.post("/{report_id}/summary")
def add_summary(
    report_id: int,
    body: SummaryIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict:
    result = service.add_summary(conn, staff_id, report_id, body.note)
    # 兼容“写摘要时一并确认修复就绪”的调用约定：仅在显式带真值标记时追加确认。
    if any((body.fix_ready, body.confirmed, body.ready, body.confirm)):
        from .. import incident_service

        confirmation = incident_service.confirm_fix_ready(
            conn, staff_id, report_id, body.note
        )
        if isinstance(result, dict):
            result["fix_confirmation"] = confirmation
            result["fix_ready"] = True
            result["confirmed"] = True
    return result


@router.post("/{report_id}/close")
def close_report(
    report_id: int,
    body: SummaryIn,
    staff_id: int = StaffId,
    conn: sqlite3.Connection = Db,
) -> dict:
    return service.close_report(conn, staff_id, report_id, body.note)
