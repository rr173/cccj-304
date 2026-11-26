"""检修预订、现场开工、恢复确认与报障停机依据。

并发正确性：所有预订/取消/开工/确认/依据登记都在 ``BEGIN IMMEDIATE``
事务中完成读校验和写入。SQLite 的写锁把并发请求串行化，后进入的事务
会在锁释放后读到前一个事务已提交的占用，因此不会基于同一份剩余冗余
同时开工，也不会写入互相冲突的重叠窗口。
"""
from __future__ import annotations

import sqlite3
from collections import defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from . import catalog
from .exceptions import Conflict, NotFound, ValidationFailed
from .models import MaintenanceBookingIn

ACTIVE_BOOKING_STATUSES = ("booked", "in_progress")
TERMINAL_STATUSES = ("completed", "cancelled")

STATUS_LABELS = {
    "booked": "已预订，待现场开工",
    "in_progress": "检修中，待成员恢复确认",
    "completed": "已完成",
    "cancelled": "已取消",
}


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_utc(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValidationFailed(f"无法解析 UTC 时间 {value!r}，请使用 ISO-8601") from exc
    if dt.tzinfo is None:
        # 兼容未写时区的调用；按需求文档，推荐显式发送 Z 或 +00:00。
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(value: datetime | str) -> str:
    dt = _to_utc(value)
    assert dt is not None
    return dt.isoformat(timespec="microseconds")


@contextmanager
def immediate_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    """显式 IMMEDIATE 事务，保证校验期间的写锁与可重复读。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except Exception:
        # 若 COMMIT 本身失败，回滚也可能无效；保持与现有 service 层一致。
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def _get_staff(conn: sqlite3.Connection, staff_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM staff WHERE id = ?", (staff_id,)).fetchone()
    if row is None:
        raise NotFound(f"值班人 {staff_id} 不存在")
    return row


def _require_supervisor(conn: sqlite3.Connection, staff_id: int) -> sqlite3.Row:
    row = _get_staff(conn, staff_id)
    if not row["is_supervisor"]:
        from .exceptions import Forbidden

        raise Forbidden("仅主管可以执行检修许可相关操作")
    return row


def _get_order_row(conn: sqlite3.Connection, maintenance_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM maintenance_orders WHERE id = ?", (maintenance_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"检修排期/许可 {maintenance_id} 不存在")
    return row


def _booking_payload_values(
    payload: MaintenanceBookingIn | dict[str, Any] | None,
    kwargs: dict[str, Any],
) -> tuple[list[Any], Any, Any, str | None]:
    if payload is None:
        data: dict[str, Any] = dict(kwargs)
        member_values = data.get("member_ids") or data.get("members") or []
        start = data.get("starts_at") or data.get("start_at") or data.get("start_time")
        end = data.get("ends_at") or data.get("end_at") or data.get("end_time")
        note = data.get("note")
        return member_values, start, end, note

    if isinstance(payload, MaintenanceBookingIn):
        return (
            list(payload.member_ids),
            payload.starts_at,
            payload.ends_at,
            payload.note,
        )
    if isinstance(payload, dict):
        model = MaintenanceBookingIn.model_validate(payload)
        return (
            list(model.member_ids),
            model.starts_at,
            model.ends_at,
            model.note,
        )
    raise ValidationFailed("预订请求格式不合法")


# --------------------------------------------------------------------------- #
# 故障依据与占用查询
# --------------------------------------------------------------------------- #
def _fault_maps(
    conn: sqlite3.Connection,
) -> tuple[dict[int, list[dict[str, Any]]], dict[int, list[dict[str, Any]]]]:
    """返回 (仍生效依据, 全部依据)，按 member_id 分组。"""
    rows = conn.execute(
        """
        SELECT fb.id AS basis_id, fb.report_id, fb.member_id, fb.note AS basis_note,
               fb.created_at AS basis_created_at, fb.registered_by,
               r.status AS report_status, r.source, r.event_ref, r.content,
               r.group_id, r.owner_id
        FROM member_fault_bases fb
        JOIN reports r ON r.id = fb.report_id
        ORDER BY fb.id
        """
    ).fetchall()

    active: dict[int, list[dict[str, Any]]] = defaultdict(list)
    all_bases: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        item = {
            "id": row["basis_id"],
            "report_id": row["report_id"],
            "member_id": row["member_id"],
            "note": row["basis_note"],
            "created_at": row["basis_created_at"],
            "registered_by": row["registered_by"],
            "report_status": row["report_status"],
            "source": row["source"],
            "event_ref": row["event_ref"],
            "content": row["content"],
            "active": row["report_status"] == "open",
        }
        all_bases[row["member_id"]].append(item)
        if item["active"]:
            active[row["member_id"]].append(item)
    return active, all_bases


def _occupancy_map(
    conn: sqlite3.Connection, exclude_order_id: int | None = None
) -> dict[int, list[dict[str, Any]]]:
    """当前仍被检修许可占用的成员：主单 in_progress 且成员未确认。"""
    sql = """
        SELECT mm.member_id, mm.id AS member_row_id, mm.maintenance_id,
               mm.status AS member_status, mm.confirmed_at,
               m.starts_at, m.ends_at, m.status AS order_status
        FROM maintenance_members mm
        JOIN maintenance_orders m ON m.id = mm.maintenance_id
        WHERE m.status = 'in_progress'
          AND mm.status = 'planned'
    """
    params: list[Any] = []
    if exclude_order_id is not None:
        sql += " AND mm.maintenance_id != ?"
        params.append(exclude_order_id)
    sql += " ORDER BY mm.maintenance_id, mm.id"

    result: dict[int, list[dict[str, Any]]] = defaultdict(list)
    now = utc_now()
    for row in conn.execute(sql, params).fetchall():
        end = _to_utc(row["ends_at"])
        result[row["member_id"]].append(
            {
                "type": "maintenance_occupied",
                "code": "maintenance_in_progress",
                "maintenance_id": row["maintenance_id"],
                "member_row_id": row["member_row_id"],
                "starts_at": row["starts_at"],
                "ends_at": row["ends_at"],
                "window_expired": end is not None and now >= end,
                "message": (
                    f"成员正被检修许可 #{row['maintenance_id']} 占用，尚未完成恢复确认"
                    + ("；原窗口已过，仍不会自动释放" if end is not None and now >= end else "")
                ),
            }
        )
    return result


def _pool_check(pool_id: int, offline_ids: set[int]) -> dict[str, Any]:
    pool = catalog.pool_info(pool_id)
    pool_members = {m["id"] for m in pool["members"]}
    offline = sorted(pool_members & set(offline_ids))
    online = pool["total_members"] - len(offline)
    return {
        "pool_id": pool["id"],
        "pool_code": pool["code"],
        "pool_name": pool["name"],
        "total_members": pool["total_members"],
        "min_online": pool["min_online"],
        "required_online": pool["min_online"],
        "offline_member_ids": offline,
        "offline_count": len(offline),
        "online_count": online,
        "meets_minimum": online >= pool["min_online"],
    }


def _booking_violations(
    conn: sqlite3.Connection,
    new_member_ids: list[int],
    new_start: datetime,
    new_end: datetime,
) -> list[dict[str, Any]]:
    """扫描所有有效已订窗口，在每个区间端点检查池冗余。"""
    rows = conn.execute(
        """
        SELECT mm.member_id, m.starts_at, m.ends_at
        FROM maintenance_members mm
        JOIN maintenance_orders m ON m.id = mm.maintenance_id
        WHERE m.status IN ('booked', 'in_progress')
          -- 已逐人确认恢复的成员不再计入计划停用；未确认者一直保留。
          AND mm.status = 'planned'
        """
    ).fetchall()

    intervals: list[tuple[int, datetime, datetime]] = []
    for row in rows:
        intervals.append(
            (row["member_id"], _to_utc(row["starts_at"]), _to_utc(row["ends_at"]))  # type: ignore[arg-type]
        )
    intervals.extend((mid, new_start, new_end) for mid in new_member_ids)

    violations: list[dict[str, Any]] = []
    affected_pools = {catalog.pool_of_member(mid)["id"] for mid in new_member_ids}
    for pool_id in affected_pools:
        pool_member_ids = {m["id"] for m in catalog.get_pool(pool_id)["members"]}
        pool_intervals = [item for item in intervals if item[0] in pool_member_ids]
        points = sorted(
            {t for _, start, end in pool_intervals for t in (start, end)}
        )
        for moment in points:
            offline = {
                mid
                for mid, start, end in pool_intervals
                if start <= moment < end
            }
            check = _pool_check(pool_id, offline)
            if not check["meets_minimum"]:
                check["at"] = moment.isoformat(timespec="microseconds")
                check["reason"] = "booked_window_redundancy_violation"
                violations.append(check)
                break  # 每个池返回最早的一个违规时刻即可
    return violations


def _double_booked_conflicts(
    conn: sqlite3.Connection,
    member_ids: list[int],
    start_iso: str,
    end_iso: str,
) -> list[dict[str, Any]]:
    placeholders = ",".join("?" for _ in member_ids)
    rows = conn.execute(
        f"""
        SELECT mm.member_id, m.id AS maintenance_id, m.status,
               m.starts_at, m.ends_at
        FROM maintenance_members mm
        JOIN maintenance_orders m ON m.id = mm.maintenance_id
        WHERE m.status IN ('booked', 'in_progress')
          AND mm.member_id IN ({placeholders})
          AND m.starts_at < ?
          AND m.ends_at > ?
        ORDER BY mm.member_id, m.id
        """,
        (*member_ids, end_iso, start_iso),
    ).fetchall()
    return [
        {
            "member_id": row["member_id"],
            "maintenance_id": row["maintenance_id"],
            "status": row["status"],
            "starts_at": row["starts_at"],
            "ends_at": row["ends_at"],
            "message": (
                f"成员 {row['member_id']} 已被有效排期 "
                f"#{row['maintenance_id']} 在重叠窗口预订"
            ),
        }
        for row in rows
    ]


# --------------------------------------------------------------------------- #
# 预订 / 取消
# --------------------------------------------------------------------------- #
def book_maintenance(
    conn: sqlite3.Connection,
    staff_id: int,
    payload: MaintenanceBookingIn | dict[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    member_values, start_value, end_value, note = _booking_payload_values(payload, kwargs)

    with immediate_transaction(conn):
        _require_supervisor(conn, staff_id)
        member_ids = catalog.normalize_member_ids(list(member_values or []))
        start = _to_utc(start_value)
        end = _to_utc(end_value)
        if start is None or end is None:
            raise ValidationFailed("必须提供明确的 starts_at 和 ends_at（建议 UTC，带 Z 后缀）")
        if end <= start:
            raise ValidationFailed("检修窗口终点必须晚于起点；区间为 [starts_at, ends_at)")

        start_iso = _iso(start)
        end_iso = _iso(end)

        conflicts = _double_booked_conflicts(conn, member_ids, start_iso, end_iso)
        if conflicts:
            raise Conflict(
                "预订被整笔拒绝：存在同一成员的重叠有效排期",
                code="member_double_booked",
                details={"conflicts": conflicts},
            )

        violations = _booking_violations(conn, member_ids, start, end)
        if violations:
            raise Conflict(
                "预订被整笔拒绝：按已订窗口停用这些成员后，服务池最低在线数量不足",
                code="booking_redundancy_violation",
                details={"violations": violations},
            )

        now_iso = _iso(utc_now())
        cur = conn.execute(
            """
            INSERT INTO maintenance_orders
                (supervisor_id, starts_at, ends_at, status, note, created_at)
            VALUES (?, ?, ?, 'booked', ?, ?)
            """,
            (staff_id, start_iso, end_iso, note, now_iso),
        )
        order_id = int(cur.lastrowid)
        conn.executemany(
            """
            INSERT INTO maintenance_members (maintenance_id, member_id, status)
            VALUES (?, ?, 'planned')
            """,
            [(order_id, mid) for mid in member_ids],
        )

        # 检修备料：预订可附备料清单。同一事务内做全局可行性校验，
        # 无法与现有未到期未开工单同时备齐时整笔回滚，不写入任何排期。
        material_lines = None
        if isinstance(payload, MaintenanceBookingIn):
            material_lines = payload.material_lines
        elif isinstance(payload, dict):
            material_lines = payload.get("material_lines") or payload.get("materials")
        elif isinstance(kwargs, dict):
            material_lines = kwargs.get("material_lines") or kwargs.get("materials")
        if material_lines:
            from . import spares_service

            spares_service.attach_lines_to_new_booking(
                conn, order_id, material_lines
            )

    return get_maintenance(conn, order_id)


def cancel_maintenance(
    conn: sqlite3.Connection,
    staff_id: int,
    maintenance_id: int,
    reason: str | None = None,
) -> dict[str, Any]:
    with immediate_transaction(conn):
        _require_supervisor(conn, staff_id)
        order = _get_order_row(conn, maintenance_id)
        if order["status"] == "cancelled":
            raise Conflict(
                f"检修排期 #{maintenance_id} 已取消，不能重复取消",
                code="already_cancelled",
            )
        if order["status"] != "booked":
            raise Conflict(
                f"检修排期 #{maintenance_id} 状态为 {order['status']}；"
                "只有尚未开工的排期可以取消，开工后须逐个确认恢复",
                code="cannot_cancel_after_start",
            )
        conn.execute(
            """
            UPDATE maintenance_orders
            SET status = 'cancelled', cancelled_at = ?, cancel_reason = ?
            WHERE id = ?
            """,
            (_iso(utc_now()), reason, maintenance_id),
        )
    return get_maintenance(conn, maintenance_id)


# --------------------------------------------------------------------------- #
# 现场开工与恢复确认
# --------------------------------------------------------------------------- #
def _start_assessment(
    conn: sqlite3.Connection,
    order: sqlite3.Row,
    member_ids: list[int],
    now: datetime,
) -> dict[str, Any]:
    order_id = order["id"]
    blockers: list[dict[str, Any]] = []

    window_active = _to_utc(order["starts_at"]) <= now < _to_utc(order["ends_at"])  # type: ignore[operator]
    if order["status"] == "booked" and not window_active:
        blockers.append(
            {
                "code": "outside_booking_window",
                "message": "当前时间不在预约窗口 [starts_at, ends_at) 内，不能开工",
                "starts_at": order["starts_at"],
                "ends_at": order["ends_at"],
                "now": _iso(now),
            }
        )

    other_occupancy = _occupancy_map(conn, exclude_order_id=order_id)
    occupied_conflicts = sorted(set(member_ids) & set(other_occupancy))
    if occupied_conflicts:
        blockers.append(
            {
                "code": "members_occupied_by_other_maintenance",
                "member_ids": occupied_conflicts,
                "occupancies": [
                    item
                    for mid in occupied_conflicts
                    for item in other_occupancy[mid]
                ],
                "message": "目标批次中有成员正被其他检修占用，不能整批取得",
            }
        )

    active_faults, _ = _fault_maps(conn)
    fault_members = set(active_faults)
    occupied_members = set(other_occupancy)
    proposed_members = set(member_ids)
    combined_offline = fault_members | occupied_members | proposed_members

    pool_checks: list[dict[str, Any]] = []
    for pool_id in sorted({catalog.pool_of_member(mid)["id"] for mid in member_ids}):
        check = _pool_check(pool_id, combined_offline)
        pool_checks.append(check)
        if not check["meets_minimum"]:
            blockers.append(
                {
                    "code": "insufficient_online_redundancy",
                    "pool_id": pool_id,
                    "pool_code": check["pool_code"],
                    "message": (
                        f"服务池 {check['pool_name']} 合并故障、其他检修占用和本次停用后"
                        f"仅在线 {check['online_count']} 个，低于最低 "
                        f"{check['min_online']} 个"
                    ),
                    "pool_check": check,
                }
            )

    return {
        "allowed": order["status"] == "booked" and not blockers,
        "idempotent_replay": order["status"] == "in_progress",
        "window_active": window_active,
        "combined_offline_member_ids": sorted(combined_offline),
        "fault_offline_member_ids": sorted(fault_members),
        "other_occupied_member_ids": sorted(occupied_members),
        "proposed_member_ids": sorted(proposed_members),
        "pool_checks": pool_checks,
        "blockers": blockers,
    }


def start_maintenance(
    conn: sqlite3.Connection,
    staff_id: int,
    maintenance_id: int,
    at: datetime | str | None = None,
) -> dict[str, Any]:
    now = _to_utc(at) if at is not None else utc_now()
    assert now is not None

    with immediate_transaction(conn):
        _require_supervisor(conn, staff_id)
        order = _get_order_row(conn, maintenance_id)

        # 重复调用开工：许可已存在，幂等返回当前状态。
        if order["status"] == "in_progress":
            return get_maintenance(conn, maintenance_id)
        if order["status"] == "cancelled":
            raise Conflict(
                f"检修排期 #{maintenance_id} 已取消，不能开工",
                code="cancelled",
            )
        if order["status"] == "completed":
            raise Conflict(
                f"检修许可 #{maintenance_id} 已完成，不能再次开工",
                code="completed",
            )

        member_rows = conn.execute(
            "SELECT member_id FROM maintenance_members WHERE maintenance_id = ? ORDER BY id",
            (maintenance_id,),
        ).fetchall()
        member_ids = [row["member_id"] for row in member_rows]

        assessment = _start_assessment(conn, order, member_ids, now)
        if not assessment["allowed"]:
            raise Conflict(
                "整笔不开工：现场条件未满足",
                code="start_preconditions_failed",
                details={"assessment": assessment},
            )

        # 检修备料：一次领齐本单所需的实收备件，并保证领走后其余有效承诺仍能兑现。
        # 求解/扣减/落账与开工状态翻转在同一事务内，失败整体回滚、不消耗任何料。
        from . import spares_service

        material_draw = spares_service.draw_for_start(
            conn, staff_id, maintenance_id, now
        )

        conn.execute(
            """
            UPDATE maintenance_orders
            SET status = 'in_progress', started_at = ?
            WHERE id = ?
            """,
            (_iso(now), maintenance_id),
        )

    result = get_maintenance(conn, maintenance_id)
    if material_draw is not None:
        result["material_draw"] = material_draw
    return result


def confirm_member_restored(
    conn: sqlite3.Connection,
    staff_id: int,
    maintenance_id: int,
    member_identifier: Any | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    if member_identifier is None:
        raise ValidationFailed("必须提供要确认恢复的 member_id")
    member_id = catalog.normalize_member_id(member_identifier)

    with immediate_transaction(conn):
        _require_supervisor(conn, staff_id)
        order = _get_order_row(conn, maintenance_id)
        member_row = conn.execute(
            """
            SELECT * FROM maintenance_members
            WHERE maintenance_id = ? AND member_id = ?
            """,
            (maintenance_id, member_id),
        ).fetchone()
        if member_row is None:
            raise NotFound(
                f"检修许可 #{maintenance_id} 不包含成员 {member_id}"
            )

        if order["status"] != "in_progress":
            raise Conflict(
                f"检修许可 #{maintenance_id} 当前状态为 {order['status']}；"
                "只有已开工许可才能做恢复确认",
                code="not_in_progress",
            )

        if member_row["status"] != "confirmed":
            conn.execute(
                """
                UPDATE maintenance_members
                SET status = 'confirmed', confirmed_by = ?,
                    confirmed_at = ?, confirm_note = ?
                WHERE id = ?
                """,
                (staff_id, _iso(utc_now()), note, member_row["id"]),
            )

        remaining = conn.execute(
            """
            SELECT COUNT(*) AS n FROM maintenance_members
            WHERE maintenance_id = ? AND status = 'planned'
            """,
            (maintenance_id,),
        ).fetchone()["n"]
        if remaining == 0 and order["status"] == "in_progress":
            conn.execute(
                """
                UPDATE maintenance_orders
                SET status = 'completed', completed_at = ?
                WHERE id = ?
                """,
                (_iso(utc_now()), maintenance_id),
            )

    return get_maintenance(conn, maintenance_id)


# 更贴近“恢复确认”语义的别名
restore_member = confirm_member_restored
confirm_member = confirm_member_restored


# --------------------------------------------------------------------------- #
# 报障停机依据
# --------------------------------------------------------------------------- #
def register_fault_basis(
    conn: sqlite3.Connection,
    staff_id: int,
    report_id: int | None = None,
    member_identifier: Any | None = None,
    note: str | None = None,
    payload: Any | None = None,
) -> dict[str, Any]:
    # 允许 body 直接传 {"report_id": ..., "member_id": ...}
    if payload is not None and report_id is None and member_identifier is None:
        if hasattr(payload, "model_dump"):
            data = payload.model_dump()
        elif isinstance(payload, dict):
            data = payload
        else:
            data = {}
        report_id = data.get("report_id")
        member_identifier = data.get("member_id") or data.get("member")
        note = note or data.get("note")

    if report_id is None:
        raise ValidationFailed("必须提供 report_id")
    if member_identifier is None:
        raise ValidationFailed("必须提供 member_id")
    member_id = catalog.normalize_member_id(member_identifier)

    with immediate_transaction(conn):
        _require_supervisor(conn, staff_id)
        report = conn.execute(
            "SELECT * FROM reports WHERE id = ?", (report_id,)
        ).fetchone()
        if report is None:
            raise NotFound(f"报障 {report_id} 不存在")
        if report["status"] != "open":
            raise Conflict(
                f"报障 {report_id} 已结案，不能新登记为停机依据；"
                "已有依据会保留但不再视为故障离线",
                code="report_not_open",
            )

        existing = conn.execute(
            "SELECT * FROM member_fault_bases WHERE report_id = ?", (report_id,)
        ).fetchone()
        duplicate = False
        if existing is not None:
            if existing["member_id"] != member_id:
                raise Conflict(
                    f"报障 {report_id} 已指向成员 {existing['member_id']}；"
                    "一份报障只能指向一个成员",
                    code="report_already_assigned_to_member",
                    details={
                        "report_id": report_id,
                        "existing_member_id": existing["member_id"],
                        "requested_member_id": member_id,
                    },
                )
            duplicate = True
            basis_id = existing["id"]
        else:
            cur = conn.execute(
                """
                INSERT INTO member_fault_bases
                    (report_id, member_id, registered_by, note, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (report_id, member_id, staff_id, note, _iso(utc_now())),
            )
            basis_id = cur.lastrowid

        basis = _fault_basis_detail(conn, basis_id)

    return {"duplicate": duplicate, "basis": basis, "fault_basis": basis}


def _fault_basis_detail(conn: sqlite3.Connection, basis_id: int) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT fb.*, r.status AS report_status, r.source, r.event_ref, r.content
        FROM member_fault_bases fb
        JOIN reports r ON r.id = fb.report_id
        WHERE fb.id = ?
        """,
        (basis_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"报障停机依据 {basis_id} 不存在")
    data = {
        "id": row["id"],
        "report_id": row["report_id"],
        "member_id": row["member_id"],
        "registered_by": row["registered_by"],
        "note": row["note"],
        "created_at": row["created_at"],
        "report_status": row["report_status"],
        "source": row["source"],
        "event_ref": row["event_ref"],
        "content": row["content"],
        "active": row["report_status"] == "open",
    }
    data.update(catalog.member_info(row["member_id"]))
    # member_info 也有 id（成员 id）；依据自身 id 单独保留并恢复主 id。
    data["basis_id"] = row["id"]
    data["id"] = row["id"]
    data["member_id"] = row["member_id"]
    return data


def list_fault_bases(
    conn: sqlite3.Connection, member_id: Any | None = None
) -> list[dict[str, Any]]:
    if member_id is None:
        rows = conn.execute(
            "SELECT id FROM member_fault_bases ORDER BY id"
        ).fetchall()
    else:
        mid = catalog.normalize_member_id(member_id)
        rows = conn.execute(
            "SELECT id FROM member_fault_bases WHERE member_id = ? ORDER BY id",
            (mid,),
        ).fetchall()
    return [_fault_basis_detail(conn, row["id"]) for row in rows]


# --------------------------------------------------------------------------- #
# 视图：排期详情 / 目录当前状态 / 成员不可用原因
# --------------------------------------------------------------------------- #
def _reason_objects_for_member(
    member_id: int,
    active_faults: dict[int, list[dict[str, Any]]],
    occupancy: dict[int, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    reasons: list[dict[str, Any]] = []
    for fault in active_faults.get(member_id, []):
        reasons.append(
            {
                "type": "fault_offline",
                "code": "fault_offline",
                "active": True,
                "report_id": fault["report_id"],
                "event_ref": fault["event_ref"],
                "message": (
                    f"未结报障 #{fault['report_id']}（{fault['event_ref']}）"
                    "仍是该成员的停机依据"
                ),
            }
        )
    reasons.extend(occupancy.get(member_id, []))
    return reasons


def service_pools_with_status(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    active_faults, _ = _fault_maps(conn)
    occupancy = _occupancy_map(conn)
    offline = set(active_faults) | set(occupancy)

    result = catalog.all_pool_info()
    for pool in result:
        status = _pool_check(pool["id"], offline)
        pool["status"] = status
        pool["current_status"] = status
        for member in pool["members"]:
            mid = member["id"]
            reasons = _reason_objects_for_member(mid, active_faults, occupancy)
            member["available"] = not reasons
            member["unavailable"] = bool(reasons)
            member["unavailable_reasons"] = reasons
            member["active_fault_basis_ids"] = [
                item["id"] for item in active_faults.get(mid, [])
            ]
            member["occupied_by_maintenance_ids"] = [
                item["maintenance_id"] for item in occupancy.get(mid, [])
            ]
    return result


def member_availability(conn: sqlite3.Connection, identifier: Any) -> dict[str, Any]:
    member_id = catalog.normalize_member_id(identifier)
    active_faults, all_faults = _fault_maps(conn)
    occupancy = _occupancy_map(conn)
    reasons = _reason_objects_for_member(member_id, active_faults, occupancy)

    booking_rows = conn.execute(
        """
        SELECT m.id, m.status, m.starts_at, m.ends_at
        FROM maintenance_members mm
        JOIN maintenance_orders m ON m.id = mm.maintenance_id
        WHERE mm.member_id = ? AND m.status IN ('booked', 'in_progress')
        ORDER BY m.starts_at, m.id
        """,
        (member_id,),
    ).fetchall()
    bookings = [dict(row) for row in booking_rows]

    data = catalog.member_info(member_id)
    pool_status = _pool_check(data["pool_id"], set(active_faults) | set(occupancy))
    data.update(
        {
            "available": not reasons,
            "unavailable": bool(reasons),
            "reasons": reasons,
            "unavailable_reasons": reasons,
            "active_fault_bases": active_faults.get(member_id, []),
            "fault_bases": all_faults.get(member_id, []),
            "maintenance_occupancies": occupancy.get(member_id, []),
            "active_bookings": bookings,
            "pool_status": pool_status,
        }
    )
    return data


def get_maintenance(conn: sqlite3.Connection, maintenance_id: int) -> dict[str, Any]:
    order = _get_order_row(conn, maintenance_id)
    member_rows = conn.execute(
        "SELECT * FROM maintenance_members WHERE maintenance_id = ? ORDER BY id",
        (maintenance_id,),
    ).fetchall()
    member_ids = [row["member_id"] for row in member_rows]
    active_faults, all_faults = _fault_maps(conn)
    occupancy = _occupancy_map(conn)
    now = utc_now()

    members: list[dict[str, Any]] = []
    for row in member_rows:
        mid = row["member_id"]
        reasons = _reason_objects_for_member(mid, active_faults, occupancy)
        item = catalog.member_info(mid)
        item.update(
            {
                "maintenance_member_row_id": row["id"],
                "state": row["status"],
                "status": row["status"],
                "confirmed": row["status"] == "confirmed",
                "confirmed_by": row["confirmed_by"],
                "confirmed_at": row["confirmed_at"],
                "confirm_note": row["confirm_note"],
                "available": not reasons,
                "unavailable": bool(reasons),
                "reasons": reasons,
                "unavailable_reasons": reasons,
                "active_fault_bases": active_faults.get(mid, []),
                "fault_bases": all_faults.get(mid, []),
            }
        )
        members.append(item)

    start_dt = _to_utc(order["starts_at"])
    end_dt = _to_utc(order["ends_at"])
    window_active = start_dt <= now < end_dt  # type: ignore[operator]
    assessment = _start_assessment(conn, order, member_ids, now)

    confirmed_count = sum(1 for row in member_rows if row["status"] == "confirmed")
    supervisor = conn.execute(
        "SELECT name FROM staff WHERE id = ?", (order["supervisor_id"],)
    ).fetchone()
    data = {
        "id": order["id"],
        "maintenance_id": order["id"],
        "permit_id": order["id"],
        "supervisor_id": order["supervisor_id"],
        "supervisor_name": supervisor["name"] if supervisor else None,
        "status": order["status"],
        "state": order["status"],
        "status_label": STATUS_LABELS[order["status"]],
        # 常见近义命名，方便不同调用方/测试断言
        "scheduling_status": "scheduled" if order["status"] == "booked" else order["status"],
        "starts_at": order["starts_at"],
        "ends_at": order["ends_at"],
        "start_at": order["starts_at"],
        "end_at": order["ends_at"],
        "window": {"start": order["starts_at"], "end": order["ends_at"]},
        "window_active": window_active,
        "within_booking_window": window_active,
        "window_expired": now >= end_dt,  # type: ignore[operator]
        "expired": order["status"] == "booked" and now >= end_dt,  # type: ignore[operator]
        "is_expired": order["status"] == "booked" and now >= end_dt,  # type: ignore[operator]
        "timing_state": (
            "upcoming" if order["status"] == "booked" and now < start_dt  # type: ignore[operator]
            else "window_open" if order["status"] == "booked" and window_active
            else "expired_unstarted" if order["status"] == "booked"
            else "window_expired_unconfirmed" if order["status"] == "in_progress" and not window_active
            else "normal"
        ),
        "note": order["note"],
        "created_at": order["created_at"],
        "started_at": order["started_at"],
        "completed_at": order["completed_at"],
        "cancelled_at": order["cancelled_at"],
        "cancel_reason": order["cancel_reason"],
        "member_ids": member_ids,
        "members": members,
        "confirmation_progress": {
            "confirmed": confirmed_count,
            "total": len(member_rows),
            "remaining": len(member_rows) - confirmed_count,
            "all_confirmed": confirmed_count == len(member_rows),
        },
        "start_assessment": assessment,
        "can_start": assessment["allowed"],
    }
    # 检修备料视图（无清单的旧单/未申报备件单仍沿用原规则，has_material_list=false）
    from . import spares_service

    data["materials"] = spares_service.order_material_view(conn, maintenance_id)
    data["has_material_list"] = data["materials"]["has_material_list"]
    return data


def list_maintenances(
    conn: sqlite3.Connection,
    status: str | None = None,
    member_id: Any | None = None,
) -> list[dict[str, Any]]:
    sql = "SELECT DISTINCT m.id FROM maintenance_orders m"
    params: list[Any] = []
    if member_id is not None:
        mid = catalog.normalize_member_id(member_id)
        sql += " JOIN maintenance_members mm ON mm.maintenance_id = m.id WHERE mm.member_id = ?"
        params.append(mid)
        if status is not None:
            sql += " AND m.status = ?"
            params.append(status)
    elif status is not None:
        if status == "active":
            sql += " WHERE m.status IN ('booked', 'in_progress')"
        else:
            sql += " WHERE m.status = ?"
            params.append(status)
    sql += " ORDER BY m.id DESC"
    ids = [row["id"] for row in conn.execute(sql, params).fetchall()]
    return [get_maintenance(conn, oid) for oid in ids]

# 更多调用命名别名，便于不同模块/测试习惯复用同一套事务实现。
create_maintenance_order = book_maintenance
create_maintenance = book_maintenance
schedule_maintenance = book_maintenance
book_maintenance_window = book_maintenance
book_window = book_maintenance
cancel_booking = cancel_maintenance
cancel_maintenance_order = cancel_maintenance
start_work = start_maintenance
apply_to_start = start_maintenance
confirm_restored = confirm_member_restored
confirm_member_completed = confirm_member_restored
add_fault_basis = register_fault_basis
register_fault = register_fault_basis
assign_report_to_member = register_fault_basis
add_downtime_basis = register_fault_basis
