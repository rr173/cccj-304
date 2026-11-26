"""领域服务层：所有业务规则集中在此，路由只做参数绑定与鉴权入口。

关键不变量：
1. (source, event_ref) 唯一：同内容重送返回原件，不同内容拒绝。
2. 换组 / 换组接收人都不改 reports.owner_id；新报告的责任人才是当前接收人。
3. 只有当前负责人能写摘要 / 结案 / 发起移交；主管也不能替别人结案。
4. 邀请条目冻结发出时的摘要；接受时按“当前”数据判定，一次只有一个确定结果。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from .exceptions import Conflict, Forbidden, NotFound, ValidationFailed
from .models import InvitationIn, ReportIngestIn


# --------------------------------------------------------------------------- #
# 序列化
# --------------------------------------------------------------------------- #
def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _staff(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    return {
        "id": row["id"],
        "name": row["name"],
        "is_supervisor": bool(row["is_supervisor"]),
    }


def _group(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    return {"id": row["id"], "name": row["name"], "receiver_id": row["receiver_id"]}


def _report(row: sqlite3.Row) -> dict:
    return {
        "id": row["id"],
        "source": row["source"],
        "event_ref": row["event_ref"],
        "content": row["content"],
        "group_id": row["group_id"],
        "group_name": row["group_name"],
        "owner_id": row["owner_id"],
        "owner_name": row["owner_name"],
        "status": row["status"],
        "summary": row["summary"],
        "created_at": row["created_at"],
        "closed_at": row["closed_at"],
        # 直接加入的事故 id（未经并案根解析）；未加入事故时为 None
        "incident_id": row["incident_id"] if "incident_id" in row.keys() else None,
    }


_REPORT_SELECT = """
SELECT r.*, g.name AS group_name, s.name AS owner_name,
       ir.incident_id AS incident_id
FROM reports r
JOIN groups g ON g.id = r.group_id
JOIN staff s ON s.id = r.owner_id
LEFT JOIN incident_reports ir ON ir.report_id = r.id
"""


def _outcome(row: sqlite3.Row | None) -> dict | None:
    if row is None:
        return None
    return {
        "id": row["id"],
        "invitation_id": row["invitation_id"],
        "accepted_ids": json.loads(row["accepted_ids"]),
        "skipped_ids": json.loads(row["skipped_ids"]),
        "rejected_ids": json.loads(row["rejected_ids"]),
        "note": row["note"],
        "created_at": row["created_at"],
    }


def _invitation(conn: sqlite3.Connection, inv_id: int) -> dict:
    inv = conn.execute(
        """SELECT i.*, fs.name AS from_name, ts.name AS to_name
           FROM invitations i
           JOIN staff fs ON fs.id = i.from_owner_id
           JOIN staff ts ON ts.id = i.to_owner_id
           WHERE i.id = ?""",
        (inv_id,),
    ).fetchone()
    if inv is None:
        raise NotFound(f"邀请 {inv_id} 不存在")
    items = conn.execute(
        """SELECT ii.report_id, ii.snapshot_summary, ii.snapshot_status,
                  r.source, r.event_ref
           FROM invitation_items ii
           JOIN reports r ON r.id = ii.report_id
           WHERE ii.invitation_id = ?
           ORDER BY ii.id""",
        (inv_id,),
    ).fetchall()
    outcome = conn.execute(
        "SELECT * FROM transfer_outcomes WHERE invitation_id = ?", (inv_id,)
    ).fetchone()
    return {
        "id": inv["id"],
        "from_owner_id": inv["from_owner_id"],
        "from_owner_name": inv["from_name"],
        "to_owner_id": inv["to_owner_id"],
        "to_owner_name": inv["to_name"],
        "status": inv["status"],
        "created_at": inv["created_at"],
        "decided_at": inv["decided_at"],
        "items": [
            {
                "report_id": it["report_id"],
                "source": it["source"],
                "event_ref": it["event_ref"],
                "snapshot_status": it["snapshot_status"],
                "snapshot_summary": it["snapshot_summary"],
            }
            for it in items
        ],
        "outcome": _outcome(outcome),
    }


# --------------------------------------------------------------------------- #
# 基础查询 / 鉴权
# --------------------------------------------------------------------------- #
def get_staff(conn: sqlite3.Connection, staff_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM staff WHERE id = ?", (staff_id,)).fetchone()
    if row is None:
        raise NotFound(f"值班人 {staff_id} 不存在")
    return row


def require_supervisor(conn: sqlite3.Connection, staff_id: int) -> sqlite3.Row:
    row = get_staff(conn, staff_id)
    if not row["is_supervisor"]:
        raise Forbidden("仅主管可以执行该操作")
    return row


def _get_report(conn: sqlite3.Connection, report_id: int) -> sqlite3.Row:
    row = conn.execute(
        _REPORT_SELECT + " WHERE r.id = ?", (report_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"报告 {report_id} 不存在")
    return row


def _require_owner(
    conn: sqlite3.Connection, report_id: int, staff_id: int
) -> sqlite3.Row:
    row = _get_report(conn, report_id)
    if row["owner_id"] != staff_id:
        raise Forbidden(
            f"报告 {report_id} 当前由值班人 {row['owner_name']} 负责，"
            "只有当前负责人可以执行该操作"
        )
    return row


def _require_open(row: sqlite3.Row, action: str = "操作") -> None:
    if row["status"] != "open":
        raise Conflict(f"报告 {row['id']} 已结案，无法{action}")


# --------------------------------------------------------------------------- #
# 目录：值班人 / 值班组
# --------------------------------------------------------------------------- #
def list_staff(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM staff ORDER BY id").fetchall()
    return [_staff(r) for r in rows]


def list_groups(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("SELECT * FROM groups ORDER BY id").fetchall()
    return [_group(r) for r in rows]


def change_receiver(
    conn: sqlite3.Connection, supervisor_id: int, group_id: int, receiver_id: int
) -> dict:
    """主管更换某组接收人：只影响之后的新报告，不动任何已有报告。"""
    require_supervisor(conn, supervisor_id)
    group = conn.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
    if group is None:
        raise NotFound(f"值班组 {group_id} 不存在")
    get_staff(conn, receiver_id)  # 不存在则 404
    if group["receiver_id"] == receiver_id:
        raise Conflict("该值班人已经是这个组的接收人")
    conn.execute(
        "UPDATE groups SET receiver_id = ? WHERE id = ?", (receiver_id, group_id)
    )
    row = conn.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
    return _group(row)


# --------------------------------------------------------------------------- #
# 报告接入（幂等）
# --------------------------------------------------------------------------- #
def ingest_report(conn: sqlite3.Connection, payload: ReportIngestIn) -> tuple[dict, bool]:
    group = conn.execute(
        "SELECT * FROM groups WHERE id = ?", (payload.group_id,)
    ).fetchone()
    if group is None:
        raise NotFound(f"值班组 {payload.group_id} 不存在")

    existing = conn.execute(
        "SELECT * FROM reports WHERE source = ? AND event_ref = ?",
        (payload.source, payload.event_ref),
    ).fetchone()
    if existing is not None:
        if existing["content"] != payload.content:
            raise Conflict(
                f"来源 {payload.source} 的事件 {payload.event_ref} 已存在且内容不同，"
                f"已拒收（原报告 id={existing['id']}）"
            )
        # 同内容重送：原样返回，不产生任何新数据
        row = conn.execute(
            _REPORT_SELECT + " WHERE r.id = ?", (existing["id"],)
        ).fetchone()
        return _report(row), True

    cur = conn.execute(
        """INSERT INTO reports
               (source, event_ref, content, group_id, owner_id)
           VALUES (?, ?, ?, ?, ?)""",
        (
            payload.source,
            payload.event_ref,
            payload.content,
            group["id"],
            group["receiver_id"],
        ),
    )
    row = conn.execute(_REPORT_SELECT + " WHERE r.id = ?", (cur.lastrowid,)).fetchone()
    return _report(row), False


def move_report(
    conn: sqlite3.Connection, supervisor_id: int, report_id: int, new_group_id: int
) -> dict:
    """主管移动未结案报告到另一组：只改分组，负责人保持不变。"""
    require_supervisor(conn, supervisor_id)
    report = _get_report(conn, report_id)
    _require_open(report, "移动分组")
    new_group = conn.execute(
        "SELECT * FROM groups WHERE id = ?", (new_group_id,)
    ).fetchone()
    if new_group is None:
        raise NotFound(f"值班组 {new_group_id} 不存在")
    if report["group_id"] == new_group_id:
        raise Conflict(f"报告 {report_id} 已经在组 {new_group['name']} 中")

    conn.execute(
        "UPDATE reports SET group_id = ? WHERE id = ?",
        (new_group_id, report_id),
    )
    conn.execute(
        """INSERT INTO group_history (report_id, old_group_id, new_group_id, staff_id)
           VALUES (?, ?, ?, ?)""",
        (report_id, report["group_id"], new_group_id, supervisor_id),
    )
    return _report(_get_report(conn, report_id))


def add_summary(
    conn: sqlite3.Connection, staff_id: int, report_id: int, note: str
) -> dict:
    """负责人留下公开处置摘要。"""
    report = _require_owner(conn, report_id, staff_id)
    _require_open(report, "添加摘要")
    conn.execute(
        """INSERT INTO report_notes (report_id, staff_id, kind, note)
           VALUES (?, ?, 'summary', ?)""",
        (report_id, staff_id, note),
    )
    conn.execute("UPDATE reports SET summary = ? WHERE id = ?", (note, report_id))
    return _report(_get_report(conn, report_id))


def close_report(
    conn: sqlite3.Connection, staff_id: int, report_id: int, note: str
) -> dict:
    """负责人结案。移交后旧负责人不再是 owner，自然失去结案权限。

    已加入事故的报障不能单独结案：必须等事故内全部报障都有有效确认后，
    由主管通过事故结案一次性结清。整个判定+写入在 IMMEDIATE 事务内复核，
    与并发的移交/事故结案串行，不会出现重复或半套结案。
    """
    report = _require_owner(conn, report_id, staff_id)
    _require_open(report, "结案")

    conn.execute("BEGIN IMMEDIATE")
    try:
        current = conn.execute(
            "SELECT status, owner_id FROM reports WHERE id = ?", (report_id,)
        ).fetchone()
        if current is None:
            raise NotFound(f"报告 {report_id} 不存在")
        if current["owner_id"] != staff_id:
            raise Forbidden(
                f"报告 {report_id} 已不由值班人 {staff_id} 负责，"
                "只有当前负责人可以结案"
            )
        if current["status"] != "open":
            raise Conflict(f"报告 {report_id} 已结案，无法结案")

        link = conn.execute(
            "SELECT incident_id FROM incident_reports WHERE report_id = ?",
            (report_id,),
        ).fetchone()
        if link is not None:
            # 锁内解析当前事故归属，给出可操作的错误信息。
            from . import incident_service as inc

            edges = inc._active_edges(conn)
            current_incident = inc._root_of(edges, link["incident_id"])
            raise Conflict(
                f"报告 {report_id} 已加入事故 {link['incident_id']}"
                f"（当前归属事故 {current_incident}），事故中的报障不能单独结案；"
                "请由主管在全部报障确认修复就绪后统一结案",
                code="report_in_incident_cannot_close_separately",
                details={
                    "report_id": report_id,
                    "incident_id": link["incident_id"],
                    "current_incident_id": current_incident,
                },
            )

        conn.execute(
            """INSERT INTO report_notes (report_id, staff_id, kind, note)
               VALUES (?, ?, 'closure', ?)""",
            (report_id, staff_id, note),
        )
        conn.execute(
            """UPDATE reports
               SET status = 'closed', closed_at = ?, summary = COALESCE(summary, ?)
               WHERE id = ?""",
            (_now(), note, report_id),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return _report(_get_report(conn, report_id))


# --------------------------------------------------------------------------- #
# 视图：组看得到的未结报告 / 每人实际承担的报告
# --------------------------------------------------------------------------- #
def _attach_current_incidents(
    conn: sqlite3.Connection, items: list[dict]
) -> list[dict]:
    """把直接事故 id 经有效并案边解析成“当前归属事故”，补到列表项上。"""
    if not items:
        return items
    from . import incident_service as inc

    edges = inc._active_edges(conn)
    for item in items:
        direct = item.get("incident_id")
        current = inc._root_of(edges, direct) if direct is not None else None
        item["current_incident_id"] = current
        item["root_incident_id"] = current
        item["in_incident"] = direct is not None
    return items


def open_reports_by_group(
    conn: sqlite3.Connection, group_id: int | None = None
) -> list[dict]:
    if group_id is not None:
        if conn.execute(
            "SELECT 1 FROM groups WHERE id = ?", (group_id,)
        ).fetchone() is None:
            raise NotFound(f"值班组 {group_id} 不存在")
        rows = conn.execute(
            _REPORT_SELECT
            + " WHERE r.status = 'open' AND r.group_id = ? ORDER BY r.id",
            (group_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            _REPORT_SELECT + " WHERE r.status = 'open' ORDER BY r.group_id, r.id"
        ).fetchall()
    return _attach_current_incidents(conn, [_report(r) for r in rows])


def my_open_reports(conn: sqlite3.Connection, staff_id: int) -> dict:
    get_staff(conn, staff_id)
    rows = conn.execute(
        _REPORT_SELECT
        + " WHERE r.status = 'open' AND r.owner_id = ? ORDER BY r.id",
        (staff_id,),
    ).fetchall()
    # 当前分组随报告一起返回，体现“移动组不改负责人”
    groups = conn.execute(
        """SELECT DISTINCT g.* FROM groups g
           JOIN reports r ON r.group_id = g.id
           WHERE r.status = 'open' AND r.owner_id = ?
           ORDER BY g.id""",
        (staff_id,),
    ).fetchall()
    return {
        "staff": _staff(
            conn.execute("SELECT * FROM staff WHERE id = ?", (staff_id,)).fetchone()
        ),
        "current_groups": [_group(g) for g in groups],
        "open_reports": _attach_current_incidents(
            conn, [_report(r) for r in rows]
        ),
    }


def report_detail(conn: sqlite3.Connection, report_id: int) -> dict:
    row = _get_report(conn, report_id)
    notes = conn.execute(
        """SELECT n.*, s.name AS staff_name FROM report_notes n
           JOIN staff s ON s.id = n.staff_id
           WHERE n.report_id = ? ORDER BY n.id""",
        (report_id,),
    ).fetchall()
    owners = conn.execute(
        """SELECT h.*, s.name AS new_owner_name, os.name AS old_owner_name
           FROM owner_history h
           JOIN staff s ON s.id = h.new_owner_id
           LEFT JOIN staff os ON os.id = h.old_owner_id
           WHERE h.report_id = ? ORDER BY h.id""",
        (report_id,),
    ).fetchall()
    data = _report(row)
    data["notes"] = [
        {
            "id": n["id"],
            "kind": n["kind"],
            "note": n["note"],
            "staff_id": n["staff_id"],
            "staff_name": n["staff_name"],
            "created_at": n["created_at"],
        }
        for n in notes
    ]
    data["owner_history"] = [
        {
            "old_owner_id": h["old_owner_id"],
            "old_owner_name": h["old_owner_name"],
            "new_owner_id": h["new_owner_id"],
            "new_owner_name": h["new_owner_name"],
            "reason": h["reason"],
            "created_at": h["created_at"],
        }
        for h in owners
    ]
    basis = conn.execute(
        "SELECT id, member_id, created_at FROM member_fault_bases WHERE report_id = ?",
        (report_id,),
    ).fetchone()
    if basis is None:
        data["downtime_basis"] = None
        data["downtime_member_id"] = None
    else:
        data["downtime_basis"] = {
            "id": basis["id"],
            "member_id": basis["member_id"],
            "active": row["status"] == "open",
            "created_at": basis["created_at"],
        }
        data["downtime_member_id"] = basis["member_id"]

    # 事故归属与当前修复确认状态（未加入事故时 incident 为 None）
    from . import incident_service as inc

    attribution = inc.report_incident_attribution(conn, report_id)
    data["incident"] = None if attribution["incident_id"] is None else attribution
    data["current_incident_id"] = attribution["current_incident_id"]
    data["root_incident_id"] = attribution["root_incident_id"]
    data["in_incident"] = attribution["in_incident"]
    data["fix_confirmation"] = inc._confirmation_view(
        conn, report_id, row["owner_id"]
    )
    data["fix_confirmed"] = data["fix_confirmation"]["valid"]
    # 常见布尔/对象别名
    data["fix_ready"] = data["fix_confirmation"]["valid"]
    data["ready_to_close"] = data["fix_confirmation"]["valid"]
    data["confirmed"] = data["fix_confirmation"]["valid"]
    data["confirmation"] = data["fix_confirmation"].get("confirmation")
    return data


# --------------------------------------------------------------------------- #
# 移交邀请
# --------------------------------------------------------------------------- #
def create_invitation(
    conn: sqlite3.Connection, staff_id: int, payload: InvitationIn
) -> dict:
    """当前负责人挑选自己的未结案，向另一位值班人发出邀请。

    同一报告允许同时出现在多份尚未接受的邀请中；条目冻结发出时的摘要。
    """
    inviter = get_staff(conn, staff_id)
    invitee = conn.execute(
        "SELECT * FROM staff WHERE id = ?", (payload.to_owner_id,)
    ).fetchone()
    if invitee is None:
        raise NotFound(f"受邀值班人 {payload.to_owner_id} 不存在")
    if invitee["id"] == inviter["id"]:
        raise ValidationFailed("不能向自己发出移交邀请")

    report_ids = list(dict.fromkeys(payload.report_ids))  # 去重但保序
    if len(report_ids) != len(payload.report_ids):
        raise ValidationFailed("邀请列表中存在重复报告编号")

    snapshots: list[tuple[int, str | None, str, int]] = []
    for rid in report_ids:
        report = _get_report(conn, rid)
        if report["owner_id"] != staff_id:
            raise Forbidden(
                f"报告 {rid} 不由你负责，不能放进移交邀请"
            )
        _require_open(report, "发起移交")
        marker_row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) AS marker FROM owner_history WHERE report_id = ?",
            (rid,),
        ).fetchone()
        snapshots.append(
            (rid, report["summary"], report["status"], marker_row["marker"])
        )

    cur = conn.execute(
        """INSERT INTO invitations (from_owner_id, to_owner_id)
           VALUES (?, ?)""",
        (staff_id, payload.to_owner_id),
    )
    inv_id = cur.lastrowid
    conn.executemany(
        """INSERT INTO invitation_items
               (invitation_id, report_id, snapshot_summary, snapshot_status,
                owner_history_marker)
           VALUES (?, ?, ?, ?, ?)""",
        [(inv_id, rid, summary, status, marker)
         for rid, summary, status, marker in snapshots],
    )
    return _invitation(conn, inv_id)


def list_invitations(
    conn: sqlite3.Connection, staff_id: int, direction: str
) -> list[dict]:
    get_staff(conn, staff_id)
    column = "from_owner_id" if direction == "sent" else "to_owner_id"
    rows = conn.execute(
        f"SELECT id FROM invitations WHERE {column} = ? ORDER BY id", (staff_id,)
    ).fetchall()
    return [_invitation(conn, r["id"]) for r in rows]


def get_invitation(conn: sqlite3.Connection, staff_id: int, inv_id: int) -> dict:
    inv = _invitation(conn, inv_id)
    if staff_id not in (inv["from_owner_id"], inv["to_owner_id"]):
        raise Forbidden("只能查看与自己相关的移交邀请")
    return inv


def respond_invitation(
    conn: sqlite3.Connection, staff_id: int, inv_id: int, accept: bool
) -> dict:
    """受邀人回应邀请。整个判定在一个 IMMEDIATE 事务内完成。

    规则：
    - 已结案的条目 -> skipped；
    - 仍未结案但已不在原邀请人名下（哪怕后来又交回）-> 整体拒绝剩余移交；
    - 全部条目都已结案 -> 空交接，不改变任何责任；
    - 一份邀请只有一次确定结果，重复请求返回同一份结果。
    """
    get_staff(conn, staff_id)
    inv = conn.execute("SELECT * FROM invitations WHERE id = ?", (inv_id,)).fetchone()
    if inv is None:
        raise NotFound(f"邀请 {inv_id} 不存在")
    if inv["to_owner_id"] != staff_id:
        raise Forbidden("只有受邀人可以回应这份邀请")

    # 已有确定结果：幂等返回（重试看到同一次结果）
    if inv["status"] != "pending":
        return _invitation(conn, inv_id)

    conn.execute("BEGIN IMMEDIATE")
    try:
        items = conn.execute(
            "SELECT * FROM invitation_items WHERE invitation_id = ? ORDER BY id",
            (inv_id,),
        ).fetchall()

        skipped_ids: list[int] = []
        open_items: list[sqlite3.Row] = []
        for item in items:
            report = conn.execute(
                "SELECT id, status, owner_id FROM reports WHERE id = ?",
                (item["report_id"],),
            ).fetchone()
            if report is None or report["status"] == "closed":
                skipped_ids.append(item["report_id"])
            else:
                open_items.append(item)

        if not accept:
            rejected_ids = [it["report_id"] for it in open_items]
            status = "rejected"
            note = "受邀人拒绝移交"
            accepted_ids: list[int] = []
        else:
            # 邀请发出后只要出现过任何一次负责人变更（哪怕又交还原负责人），
            # 该未结案条目即触发整体拒绝，而不是只比对当前负责人。
            moved_away = [
                it["report_id"]
                for it in open_items
                if conn.execute(
                    """SELECT 1 FROM owner_history
                       WHERE report_id = ? AND id > ? LIMIT 1""",
                    (it["report_id"], it["owner_history_marker"]),
                ).fetchone()
                is not None
            ]
            if moved_away:
                # 任一未结案条目曾交给别人：整个剩余移交拒绝（结案条目仍只算跳过）
                rejected_ids = [it["report_id"] for it in open_items]
                status = "rejected"
                note = (
                    "剩余移交被拒绝：报告 "
                    + ", ".join(str(i) for i in moved_away)
                    + " 在邀请发出后已交给过别人（即使交还原负责人也不接受）"
                )
                accepted_ids = []
            else:
                accepted_ids = [it["report_id"] for it in open_items]
                rejected_ids = []
                for rid in accepted_ids:
                    conn.execute(
                        "UPDATE reports SET owner_id = ? WHERE id = ?",
                        (inv["to_owner_id"], rid),
                    )
                    conn.execute(
                        """INSERT INTO owner_history
                               (report_id, old_owner_id, new_owner_id, reason)
                           VALUES (?, ?, ?, ?)""",
                        (rid, inv["from_owner_id"], inv["to_owner_id"],
                         f"接受移交邀请 #{inv_id}"),
                    )
                status = "accepted"
                if accepted_ids:
                    note = f"接手 {len(accepted_ids)} 份未结案报告"
                else:
                    note = "空交接：邀请中的报告均已结案，未改变任何责任"

        conn.execute(
            """UPDATE invitations
               SET status = ?, decided_at = ? WHERE id = ?""",
            (status, _now(), inv_id),
        )
        conn.execute(
            """INSERT INTO transfer_outcomes
                   (invitation_id, accepted_ids, skipped_ids, rejected_ids, note)
               VALUES (?, ?, ?, ?, ?)""",
            (
                inv_id,
                json.dumps(accepted_ids),
                json.dumps(skipped_ids),
                json.dumps(rejected_ids),
                note,
            ),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return _invitation(conn, inv_id)

# --------------------------------------------------------------------------- #
# 检修许可能力（实现拆分在 maintenance_service，这里保留 app.service 入口）
# --------------------------------------------------------------------------- #
from . import maintenance_service as maintenance  # noqa: E402
from .maintenance_service import (  # noqa: E402
    book_maintenance,
    cancel_maintenance,
    confirm_member_restored,
    get_maintenance,
    list_maintenances,
    member_availability,
    register_fault_basis,
    service_pools_with_status,
    start_maintenance,
)

# 常见命名别名
create_maintenance = book_maintenance
create_booking = book_maintenance
create_maintenance_order = book_maintenance
schedule_maintenance = book_maintenance
cancel_booking = cancel_maintenance
confirm_member = confirm_member_restored
restore_member = confirm_member_restored
confirm_restored = confirm_member_restored
register_fault_report = register_fault_basis
register_fault = register_fault_basis

# 检修备料（备件批次 / 备料清单 / 承诺 / 开工领料），实现见 app.spares_service
from . import spares_service as spares  # noqa: E402
from .spares_service import (  # noqa: E402
    adjust_batch,
    batch_detail,
    commitments_overview,
    draw_for_start,
    list_batches,
    list_issues,
    order_material_view,
    receive_batch,
    register_batch,
    replace_material_lines,
)

# --------------------------------------------------------------------------- #
# 联合事故处置（实现见 app.incident_service，这里同时挂到 app.service 命名空间，
# 与 create_maintenance 等别名一样方便不同测试/模块习惯直接调用）
# --------------------------------------------------------------------------- #
from . import incident_service as incidents  # noqa: E402
from .incident_service import (  # noqa: E402
    add_reports as add_incident_reports,
)
from .incident_service import (  # noqa: E402
    close_incident,
    confirm_fix_ready,
    create_incident,
    get_incident,
    list_incidents,
    merge_incident_into,
    merge_incidents,
    split_incident,
    undo_merge,
)

# 更多语义化别名
merge_cases = merge_incidents
merge_incident = merge_incidents
absorb_incident = merge_incident_into
merge_into = merge_incident_into
undo_incident_merge = undo_merge
revoke_incident_merge = undo_merge
unmerge_incident = split_incident
split_incident_branch = split_incident
confirm_ready = confirm_fix_ready
confirm_report_fix = confirm_fix_ready
mark_report_fix_ready = confirm_fix_ready
close_joint_incident = close_incident
create_joint_incident = create_incident
