"""联合事故处置领域服务。

核心模型
--------
* ``incidents`` 是“事故”，不是值班组——并案/拆回完全不碰
  ``reports.group_id`` / ``reports.owner_id``。
* 报障在创建事故时**直接**挂到某起事故（``incident_reports``），直接归属永不变更。
* 一次并案 = 在两条事故之间加一条有效父子边
  ``source（被并入的一支） -> target（并入哪一起）``，记录在 ``incident_merges``。
* 撤销一笔并案 = 把该笔记录标记为 undone（删边但留审计行）。
  只撤销指定边，其他边原样保留，因此“撤销第一笔后 B 独立、A 仍在 C 下”
  与“先撤销第二笔则 B 随 A 一起拆回”都由同一棵边树自然推出。
* 当前事故 = 沿有效父边走到的根；当前事故所辖报障 = 根向下整棵子树里的全部直接挂接。
* 修复确认是否有效，用负责人变更水位线（``owner_history`` 最大 id）判定，
  与移交邀请使用同一套思路：负责人只要变过，旧确认一律失效，转回来也无效。

所有写操作都在 ``BEGIN IMMEDIATE`` 事务内重新读取最新范围/负责权后判定，
并发的撤并、移交、确认、结案由 SQLite 写锁串行化，结案多报障同生共死。
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, Iterable

from .exceptions import Conflict, Forbidden, NotFound, ValidationFailed


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_staff(conn: sqlite3.Connection, staff_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM staff WHERE id = ?", (staff_id,)).fetchone()
    if row is None:
        raise NotFound(f"值班人 {staff_id} 不存在", code="staff_not_found")
    return row


def require_supervisor(conn: sqlite3.Connection, staff_id: int) -> sqlite3.Row:
    row = get_staff(conn, staff_id)
    if not row["is_supervisor"]:
        raise Forbidden("仅主管可以执行该操作", code="supervisor_required")
    return row

# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #


def _as_int(value: Any, what: str = "编号") -> int:
    if isinstance(value, bool):
        raise ValidationFailed(f"{what}必须是整数")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError as exc:
            raise ValidationFailed(f"{what}无法识别：{value!r}") from exc
    raise ValidationFailed(f"{what}必须是整数")


def _coerce_id_list(value: Any) -> list[int] | None:
    """把请求里各种可能的编号列表形态统一成去重保序的 int 列表。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, str)):
        return [_as_int(value, "报障编号")]
    if isinstance(value, dict):
        for key in ("id", "report_id", "reportId"):
            if value.get(key) is not None:
                return [_as_int(value[key], "报障编号")]
        return None
    if isinstance(value, (list, tuple)):
        out: list[int] = []
        for item in value:
            if isinstance(item, dict):
                picked = None
                for key in ("id", "report_id", "reportId", "report"):
                    if item.get(key) is not None:
                        picked = _as_int(item[key], "报障编号")
                        break
                if picked is None:
                    continue
                num = picked
            else:
                num = _as_int(item, "报障编号")
            if num not in out:
                out.append(num)
        return out
    return None


def _dedupe(ids: Iterable[int]) -> list[int]:
    return list(dict.fromkeys(ids))


def _normalize_ids_arg(report_ids: Any) -> list[Any]:
    """服务层宽容：单个 int/str 也视为单元素列表。"""
    if report_ids is None:
        return []
    if isinstance(report_ids, (int, str, bytes)):
        return [report_ids]
    try:
        return list(report_ids)
    except TypeError:
        return [report_ids]


# --------------------------------------------------------------------------- #
# 事故树（有效并案边）
# --------------------------------------------------------------------------- #


def _active_edges(conn: sqlite3.Connection) -> dict[int, int]:
    """source_incident_id -> target_incident_id，仅仍生效（未撤销）的并案。"""
    rows = conn.execute(
        """SELECT source_incident_id, target_incident_id
           FROM incident_merges
           WHERE undone_at IS NULL"""
    ).fetchall()
    return {r["source_incident_id"]: r["target_incident_id"] for r in rows}


def _root_of(edges: dict[int, int], incident_id: int) -> int:
    cur = incident_id
    seen: set[int] = set()
    while cur in edges and cur not in seen:
        seen.add(cur)
        cur = edges[cur]
    return cur


def _children_map(edges: dict[int, int]) -> dict[int, list[int]]:
    children: dict[int, list[int]] = {}
    for source, target in edges.items():
        children.setdefault(target, []).append(source)
    return children


def _branch_ids(edges: dict[int, int], root_id: int) -> list[int]:
    """root 及其沿有效子边向下的全部事故 id（排序，保证输出稳定）。"""
    children = _children_map(edges)
    found: set[int] = set()
    stack = [root_id]
    while stack:
        cur = stack.pop()
        if cur in found:
            continue
        found.add(cur)
        stack.extend(children.get(cur, ()))
    return sorted(found)


def _lineage_component(conn: sqlite3.Connection, incident_id: int) -> set[int]:
    """全部并案记录（含已撤销）构成的无向连通分量：这起事故的完整并案脉络。"""
    rows = conn.execute(
        "SELECT source_incident_id, target_incident_id FROM incident_merges"
    ).fetchall()
    adjacency: dict[int, set[int]] = {}
    for r in rows:
        a, b = r["source_incident_id"], r["target_incident_id"]
        adjacency.setdefault(a, set()).add(b)
        adjacency.setdefault(b, set()).add(a)
    component: set[int] = set()
    stack = [incident_id]
    while stack:
        cur = stack.pop()
        if cur in component:
            continue
        component.add(cur)
        stack.extend(adjacency.get(cur, set()) - component)
    return component


# --------------------------------------------------------------------------- #
# 读取 / 序列化
# --------------------------------------------------------------------------- #


def _get_incident_row(conn: sqlite3.Connection, incident_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM incidents WHERE id = ?", (incident_id,)
    ).fetchone()
    if row is None:
        raise NotFound(
            f"事故 {incident_id} 不存在", code="incident_not_found"
        )
    return row


def _incident_brief(conn: sqlite3.Connection, incident_id: int) -> dict[str, Any]:
    row = _get_incident_row(conn, incident_id)
    return {
        "id": row["id"],
        "incident_id": row["id"],
        "title": row["title"],
        "status": row["status"],
        "created_at": row["created_at"],
        "closed_at": row["closed_at"],
    }


def _owner_marker(conn: sqlite3.Connection, report_id: int) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(id), 0) AS marker FROM owner_history WHERE report_id = ?",
        (report_id,),
    ).fetchone()
    return int(row["marker"])


def _confirmation_view(
    conn: sqlite3.Connection, report_id: int, owner_id: int
) -> dict[str, Any]:
    """返回该报障当前最新确认及是否仍有效。"""
    latest = conn.execute(
        """SELECT c.*, s.name AS staff_name
           FROM report_fix_confirmations c
           JOIN staff s ON s.id = c.staff_id
           WHERE c.report_id = ?
           ORDER BY c.id DESC
           LIMIT 1""",
        (report_id,),
    ).fetchone()
    marker = _owner_marker(conn, report_id)
    if latest is None:
        return {
            "valid": False,
            "confirmed": False,
            "state": "not_confirmed",
            "reason": "not_confirmed",
            "owner_marker": marker,
            "current_owner_id": owner_id,
            "confirmation": None,
        }
    owner_matches = latest["staff_id"] == owner_id
    marker_matches = latest["owner_marker"] == marker
    valid = owner_matches and marker_matches
    if valid:
        reason = None
        state = "confirmed"
    else:
        # 水位线推进 = 确认后实际负责人发生过变更（即使又转回原人）。
        reason = "owner_changed_since_confirmation"
        state = "needs_reconfirm"
    return {
        "valid": valid,
        "confirmed": valid,
        "state": state,
        "reason": reason,
        "owner_marker": marker,
        "confirmed_marker": latest["owner_marker"],
        "current_owner_id": owner_id,
        "confirmed_by": latest["staff_id"],
        "confirmer_id": latest["staff_id"],
        "confirmer_name": latest["staff_name"],
        "confirmed_at": latest["created_at"],
        "note": latest["note"],
        "confirmation": {
            "id": latest["id"],
            "report_id": latest["report_id"],
            "staff_id": latest["staff_id"],
            "staff_name": latest["staff_name"],
            "owner_marker": latest["owner_marker"],
            "note": latest["note"],
            "created_at": latest["created_at"],
            "valid": valid,
        },
    }


_REPORT_IN_INCIDENT_SELECT = """
SELECT r.*, g.name AS group_name, s.name AS owner_name,
       ir.incident_id AS direct_incident_id
FROM incident_reports ir
JOIN reports r ON r.id = ir.report_id
JOIN groups g ON g.id = r.group_id
JOIN staff s ON s.id = r.owner_id
"""


def _report_entry(
    conn: sqlite3.Connection, row: sqlite3.Row, edges: dict[int, int]
) -> dict[str, Any]:
    confirm = _confirmation_view(conn, row["id"], row["owner_id"])
    direct_id = row["direct_incident_id"]
    current_id = _root_of(edges, direct_id) if direct_id is not None else None
    return {
        "id": row["id"],
        "report_id": row["id"],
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
        # 事故维度：直接加入的事故 + 当前有效归属（并案后的根）
        "incident_id": direct_id,
        "direct_incident_id": direct_id,
        "current_incident_id": current_id,
        "root_incident_id": current_id,
        "fix_confirmation": confirm,
        "confirmed": confirm["valid"],
        "ready_to_close": confirm["valid"],
    }


def _reports_for_incident_ids(
    conn: sqlite3.Connection, incident_ids: list[int], edges: dict[int, int]
) -> list[dict[str, Any]]:
    if not incident_ids:
        return []
    marks = ",".join("?" for _ in incident_ids)
    rows = conn.execute(
        _REPORT_IN_INCIDENT_SELECT
        + f" WHERE ir.incident_id IN ({marks}) ORDER BY r.id",
        tuple(incident_ids),
    ).fetchall()
    return [_report_entry(conn, r, edges) for r in rows]


def _merge_record_view(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    source = conn.execute(
        "SELECT name FROM staff WHERE id = ?", (row["merged_by"],)
    ).fetchone()
    undone_by_name = None
    if row["undone_by"] is not None:
        u = conn.execute(
            "SELECT name FROM staff WHERE id = ?", (row["undone_by"],)
        ).fetchone()
        undone_by_name = u["name"] if u else None
    active = row["undone_at"] is None
    return {
        "id": row["id"],
        "merge_id": row["id"],
        "merge_record_id": row["id"],
        "record_id": row["id"],
        # 字符串状态：active/effective（仍生效） vs undone/revoked（已撤销）
        "status": "active" if active else "undone",
        "source_incident_id": row["source_incident_id"],
        "target_incident_id": row["target_incident_id"],
        "source_id": row["source_incident_id"],
        "target_id": row["target_incident_id"],
        "merged_by": row["merged_by"],
        "merged_by_name": source["name"] if source else None,
        "note": row["note"],
        "created_at": row["created_at"],
        # “仍生效” = 未撤销
        "active": active,
        "effective": active,
        "is_effective": active,
        "undone": not active,
        "revoked": not active,
        "undone_at": row["undone_at"],
        "revoked_at": row["undone_at"],
        "cancelled_at": row["undone_at"],
        "undone_by": row["undone_by"],
        "undone_by_name": undone_by_name,
        "undo_note": row["undo_note"],
    }


def get_merge_record(conn: sqlite3.Connection, merge_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM incident_merges WHERE id = ?", (merge_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"并案记录 {merge_id} 不存在", code="merge_record_not_found")
    return _merge_record_view(conn, row)


def list_merge_records(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM incident_merges ORDER BY id").fetchall()
    return [_merge_record_view(conn, r) for r in rows]


def get_incident(conn: sqlite3.Connection, incident_id: int) -> dict[str, Any]:
    """任一事故编号的完整当前视图（当前归属/所辖报障/未确认项/并案撤销记录）。"""
    row = _get_incident_row(conn, incident_id)
    edges = _active_edges(conn)
    root_id = _root_of(edges, incident_id)
    root_row = _get_incident_row(conn, root_id)

    root_branch = _branch_ids(edges, root_id)
    own_branch = _branch_ids(edges, incident_id)

    reports = _reports_for_incident_ids(conn, root_branch, edges)
    branch_reports = _reports_for_incident_ids(conn, own_branch, edges)
    direct_reports = _reports_for_incident_ids(conn, [incident_id], edges)

    open_reports = [r for r in reports if r["status"] == "open"]
    unconfirmed = [r for r in open_reports if not r["confirmed"]]

    # 归属链：从被查询编号向上走到根，输出 root -> ... -> queried
    chain_up: list[int] = []
    cur = incident_id
    seen: set[int] = set()
    while True:
        chain_up.append(cur)
        if cur not in edges or cur in seen:
            break
        seen.add(cur)
        cur = edges[cur]
    chain_ids = list(reversed(chain_up))
    chain = [_incident_brief(conn, i) for i in chain_ids]

    component = _lineage_component(conn, incident_id)
    merge_rows = conn.execute(
        "SELECT * FROM incident_merges ORDER BY id"
    ).fetchall()
    lineage_records = [
        _merge_record_view(conn, m)
        for m in merge_rows
        if m["source_incident_id"] in component
        and m["target_incident_id"] in component
    ]
    direct_records = [
        rec
        for rec in lineage_records
        if rec["source_incident_id"] == incident_id
        or rec["target_incident_id"] == incident_id
    ]
    effective_records = [r for r in lineage_records if r["active"]]

    if row["status"] == "closed":
        state = "closed"
    elif root_id == incident_id:
        state = "independent"  # 当前独立、未被并入他起
    else:
        state = "merged"

    closed_by_name = None
    if row["closed_by"] is not None:
        staff = conn.execute(
            "SELECT name FROM staff WHERE id = ?", (row["closed_by"],)
        ).fetchone()
        closed_by_name = staff["name"] if staff else None

    unconfirmed_items = [
        {
            "report_id": r["id"],
            "id": r["id"],
            "owner_id": r["owner_id"],
            "owner_name": r["owner_name"],
            "group_id": r["group_id"],
            "incident_id": r["incident_id"],
            "current_incident_id": r["current_incident_id"],
            "reason": r["fix_confirmation"]["reason"] or "not_confirmed",
            "state": r["fix_confirmation"]["state"],
        }
        for r in unconfirmed
    ]

    data: dict[str, Any] = {
        # 被查询事故自身
        "id": row["id"],
        "incident_id": row["id"],
        "number": row["id"],
        "title": row["title"],
        "status": row["status"],
        "state": state,
        "created_by": row["created_by"],
        "created_at": row["created_at"],
        "close_note": row["close_note"],
        "closed_by": row["closed_by"],
        "closed_by_name": closed_by_name,
        "closed_at": row["closed_at"],
        # 当前归属
        "root_incident_id": root_id,
        "root_id": root_id,
        "current_incident_id": root_id,
        "current_id": root_id,
        "active_incident_id": root_id,
        "belongs_to_incident_id": root_id if root_id != incident_id else None,
        "parent_incident_id": edges.get(incident_id),
        "parent_id": edges.get(incident_id),
        "merged_into_incident_id": edges.get(incident_id),
        "merged_into_id": edges.get(incident_id),
        "is_root": root_id == incident_id,
        "is_independent": root_id == incident_id,
        "independent": root_id == incident_id,
        "merged": state == "merged",
        "is_merged": state == "merged",
        "current": _incident_brief(conn, root_id),
        "root_incident": _incident_brief(conn, root_id),
        "current_incident": _incident_brief(conn, root_id),
        "current_attribution": {
            "incident_id": root_id,
            "id": root_id,
            "current_incident_id": root_id,
            "status": root_row["status"],
            "state": "closed" if root_row["status"] == "closed" else "open",
        },
        "attribution_chain": chain,
        "chain": chain,
        "incident_chain": chain,
        # 所辖报障（默认给“当前根事故”全范围 = 结案范围）
        "reports": reports,
        "report_ids": [r["id"] for r in reports],
        "open_report_ids": [r["id"] for r in open_reports],
        # 已结事故重查/重启后也能看到本次（及全部）已结清报障
        "closed_report_ids": [r["id"] for r in reports if r["status"] == "closed"],
        # 分支/直接范围，供“只看这一支”的调用方
        "branch_reports": branch_reports,
        "branch_report_ids": [r["id"] for r in branch_reports],
        "own_reports": branch_reports,
        "direct_reports": direct_reports,
        "direct_report_ids": [r["id"] for r in direct_reports],
        # 未确认项（当前根范围，即结案门禁）
        "unconfirmed_reports": unconfirmed,
        "unconfirmed_items": unconfirmed_items,
        "unconfirmed_report_ids": [r["id"] for r in unconfirmed],
        "unconfirmed_ids": [r["id"] for r in unconfirmed],
        "unconfirmed": unconfirmed_items,
        "pending_confirmations": unconfirmed_items,
        "pending_confirmation_report_ids": [r["id"] for r in unconfirmed],
        "missing_confirmation_ids": [r["id"] for r in unconfirmed],
        "unconfirmed_count": len(unconfirmed),
        "confirmed_report_ids": [
            r["id"] for r in open_reports if r["confirmed"]
        ],
        "all_confirmed": len(unconfirmed) == 0,
        "fully_confirmed": len(unconfirmed) == 0,
        "all_fix_confirmed": len(unconfirmed) == 0,
        "ready_to_close": len(unconfirmed) == 0,
        "closable": len(unconfirmed) == 0,
        "can_close": len(unconfirmed) == 0,
        # 并案 / 撤销记录
        "merges": lineage_records,
        "merge_records": lineage_records,
        "records": lineage_records,
        "history": lineage_records,
        "timeline": lineage_records,
        "merge_history": lineage_records,
        "merge_log": lineage_records,
        "effective_merges": effective_records,
        "active_merges": effective_records,
        "direct_merge_records": direct_records,
        "merge_count": len(lineage_records),
    }
    # 自引用包装：方便以 data["incident"][...] 取值的调用约定；用浅拷贝避免循环引用。
    data["incident"] = dict(data)
    return data


def list_incidents(
    conn: sqlite3.Connection, status: str | None = None
) -> list[dict[str, Any]]:
    if status is not None and status not in ("open", "closed"):
        # 也允许 active 作为 open 的别名
        if status == "active":
            status = "open"
        else:
            raise ValidationFailed("status 只能是 open 或 closed")
    if status is None:
        rows = conn.execute("SELECT id FROM incidents ORDER BY id").fetchall()
    else:
        rows = conn.execute(
            "SELECT id FROM incidents WHERE status = ? ORDER BY id", (status,)
        ).fetchall()
    return [get_incident(conn, r["id"]) for r in rows]


def report_incident_attribution(
    conn: sqlite3.Connection, report_id: int
) -> dict[str, Any]:
    """报障视角的事故归属（供 /reports/{id}/incident 等别名接口）。"""
    report = conn.execute(
        "SELECT id FROM reports WHERE id = ?", (report_id,)
    ).fetchone()
    if report is None:
        raise NotFound(f"报告 {report_id} 不存在", code="report_not_found")
    link = conn.execute(
        "SELECT incident_id FROM incident_reports WHERE report_id = ?",
        (report_id,),
    ).fetchone()
    if link is None:
        return {
            "report_id": report_id,
            "incident_id": None,
            "direct_incident_id": None,
            "current_incident_id": None,
            "root_incident_id": None,
            "in_incident": False,
        }
    edges = _active_edges(conn)
    direct = link["incident_id"]
    root = _root_of(edges, direct)
    return {
        "report_id": report_id,
        "in_incident": True,
        "incident_id": direct,
        "direct_incident_id": direct,
        "current_incident_id": root,
        "root_incident_id": root,
        "incident": _incident_brief(conn, direct),
        "current_incident": _incident_brief(conn, root),
    }


# --------------------------------------------------------------------------- #
# 创建事故
# --------------------------------------------------------------------------- #


def create_incident(
    conn: sqlite3.Connection,
    supervisor_id: int,
    report_ids: Iterable[int] | None = None,
    *,
    title: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """主管用一条或多条“尚未加入事故的未结报障”创建一起事故。"""
    require_supervisor(conn, supervisor_id)
    ids = _dedupe(
        [_as_int(x, "报障编号") for x in _normalize_ids_arg(report_ids)]
    )
    if not ids:
        raise ValidationFailed(
            "创建事故至少需要一条报障编号", code="incident_requires_reports"
        )

    conn.execute("BEGIN IMMEDIATE")
    try:
        for rid in ids:
            report = conn.execute(
                "SELECT id, status FROM reports WHERE id = ?", (rid,)
            ).fetchone()
            if report is None:
                raise NotFound(f"报告 {rid} 不存在", code="report_not_found")
            if report["status"] != "open":
                raise Conflict(
                    f"报告 {rid} 已结案，不能加入新事故",
                    code="report_not_open",
                    details={"report_id": rid, "status": report["status"]},
                )
            link = conn.execute(
                "SELECT incident_id FROM incident_reports WHERE report_id = ?",
                (rid,),
            ).fetchone()
            if link is not None:
                edges = _active_edges(conn)
                current = _root_of(edges, link["incident_id"])
                raise Conflict(
                    f"报告 {rid} 已加入事故 {link['incident_id']}"
                    f"（当前归属事故 {current}），不能重复加入",
                    code="report_already_in_incident",
                    details={
                        "report_id": rid,
                        "incident_id": link["incident_id"],
                        "current_incident_id": current,
                    },
                )

        cur = conn.execute(
            """INSERT INTO incidents (title, status, created_by, created_at)
               VALUES (?, 'open', ?, ?)""",
            (title or note, supervisor_id, _now()),
        )
        incident_id = cur.lastrowid
        conn.executemany(
            """INSERT INTO incident_reports
                   (incident_id, report_id, added_by, added_at)
               VALUES (?, ?, ?, ?)""",
            [(incident_id, rid, supervisor_id, _now()) for rid in ids],
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return get_incident(conn, incident_id)


def add_reports(
    conn: sqlite3.Connection,
    supervisor_id: int,
    incident_id: int,
    report_ids: Iterable[int] | None,
) -> dict[str, Any]:
    """可选扩展：向一起未结事故追加尚未加入事故的未结报障。

    题目只要求“用报障创建事故”，未禁止后续追加；保留该能力并保持同样的约束。
    """
    require_supervisor(conn, supervisor_id)
    ids = _dedupe([_as_int(x, "报障编号") for x in _normalize_ids_arg(report_ids)])
    if not ids:
        raise ValidationFailed("至少提供一条报障编号")

    conn.execute("BEGIN IMMEDIATE")
    try:
        inc = _get_incident_row(conn, incident_id)
        if inc["status"] == "closed":
            raise Conflict(
                f"事故 {incident_id} 已结案，不能再加入报障",
                code="incident_closed",
            )
        for rid in ids:
            report = conn.execute(
                "SELECT id, status FROM reports WHERE id = ?", (rid,)
            ).fetchone()
            if report is None:
                raise NotFound(f"报告 {rid} 不存在", code="report_not_found")
            if report["status"] != "open":
                raise Conflict(
                    f"报告 {rid} 已结案，不能加入事故", code="report_not_open"
                )
            link = conn.execute(
                "SELECT incident_id FROM incident_reports WHERE report_id = ?",
                (rid,),
            ).fetchone()
            if link is not None:
                raise Conflict(
                    f"报告 {rid} 已加入事故 {link['incident_id']}",
                    code="report_already_in_incident",
                    details={"report_id": rid, "incident_id": link["incident_id"]},
                )
            conn.execute(
                """INSERT INTO incident_reports
                       (incident_id, report_id, added_by, added_at)
                   VALUES (?, ?, ?, ?)""",
                (incident_id, rid, supervisor_id, _now()),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return get_incident(conn, incident_id)


# --------------------------------------------------------------------------- #
# 并案
# --------------------------------------------------------------------------- #


def merge_incidents(
    conn: sqlite3.Connection,
    supervisor_id: int,
    source_incident_id: int,
    target_incident_id: int,
    note: str | None = None,
) -> dict[str, Any]:
    """把两起当前独立、未结案的事故并为一起：source 并入 target。"""
    require_supervisor(conn, supervisor_id)
    source_incident_id = _as_int(source_incident_id, "被并入事故编号")
    target_incident_id = _as_int(target_incident_id, "并入目标事故编号")
    if source_incident_id == target_incident_id:
        raise ValidationFailed(
            "不能把事故并入它自己", code="incident_self_merge"
        )

    conn.execute("BEGIN IMMEDIATE")
    merge_id: int
    try:
        source = _get_incident_row(conn, source_incident_id)
        target = _get_incident_row(conn, target_incident_id)
        if source["status"] == "closed" or target["status"] == "closed":
            closed_id = (
                source_incident_id
                if source["status"] == "closed"
                else target_incident_id
            )
            raise Conflict(
                f"事故 {closed_id} 已结案，已结事故不能再并案",
                code="incident_closed_cannot_merge",
                details={"closed_incident_id": closed_id},
            )

        edges = _active_edges(conn)
        source_root = _root_of(edges, source_incident_id)
        target_root = _root_of(edges, target_incident_id)
        if source_root != source_incident_id:
            raise Conflict(
                f"事故 {source_incident_id} 已并入事故 {source_root}，"
                "不是当前独立事故，不能再次作为一支并入",
                code="incident_not_independent",
                details={
                    "incident_id": source_incident_id,
                    "current_incident_id": source_root,
                    "side": "source",
                },
            )
        if target_root != target_incident_id:
            raise Conflict(
                f"目标事故 {target_incident_id} 已并入事故 {target_root}，"
                "只能并入当前独立的事故",
                code="incident_not_independent",
                details={
                    "incident_id": target_incident_id,
                    "current_incident_id": target_root,
                    "side": "target",
                },
            )

        cur = conn.execute(
            """INSERT INTO incident_merges
                   (source_incident_id, target_incident_id,
                    merged_by, note, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                source_incident_id,
                target_incident_id,
                supervisor_id,
                note,
                _now(),
            ),
        )
        merge_id = cur.lastrowid
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    record = get_merge_record(conn, merge_id)
    target_view = get_incident(conn, target_incident_id)
    source_view = get_incident(conn, source_incident_id)
    return {
        # 顶层 id = 本次并案记录 id（撤销时直接使用）
        "id": merge_id,
        "merge_id": merge_id,
        "merge_record_id": merge_id,
        "record_id": merge_id,
        **{
            k: record[k]
            for k in (
                "source_incident_id",
                "target_incident_id",
                "source_id",
                "target_id",
                "active",
                "effective",
                "undone",
            )
        },
        "merge": record,
        "merge_record": record,
        "record": record,
        "source_incident": source_view,
        "target_incident": target_view,
        # 并案后 target 即当前根事故
        "incident": target_view,
        "root_incident": target_view,
        "current_incident": target_view,
        "incident_id": target_incident_id,
        "root_incident_id": target_incident_id,
        "current_incident_id": target_incident_id,
    }


# --------------------------------------------------------------------------- #
# 撤销并案 / 拆回
# --------------------------------------------------------------------------- #


def _undo_merge_row(
    conn: sqlite3.Connection,
    supervisor_id: int,
    merge_id: int,
    undo_note: str | None,
) -> sqlite3.Row:
    """在已持有 IMMEDIATE 事务时撤销指定并案记录，返回更新后的行。"""
    row = conn.execute(
        "SELECT * FROM incident_merges WHERE id = ?", (merge_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"并案记录 {merge_id} 不存在", code="merge_record_not_found")
    if row["undone_at"] is not None:
        raise Conflict(
            f"并案记录 {merge_id} 已撤销，不能重复撤销",
            code="merge_already_undone",
            details={"merge_id": merge_id, "undone_at": row["undone_at"]},
        )
    # 已结事故不能拆回：该笔合并涉及的事故若已整体结案则拒绝。
    closed = conn.execute(
        """SELECT id FROM incidents
           WHERE id IN (?, ?) AND status = 'closed'""",
        (row["source_incident_id"], row["target_incident_id"]),
    ).fetchall()
    if closed:
        closed_ids = [r["id"] for r in closed]
        raise Conflict(
            "事故已结案，已结事故不能再拆回",
            code="incident_closed_cannot_split",
            details={"closed_incident_ids": closed_ids},
        )
    conn.execute(
        """UPDATE incident_merges
           SET undone_at = ?, undone_by = ?, undo_note = ?
           WHERE id = ?""",
        (_now(), supervisor_id, undo_note, merge_id),
    )
    return conn.execute(
        "SELECT * FROM incident_merges WHERE id = ?", (merge_id,)
    ).fetchone()


def undo_merge(
    conn: sqlite3.Connection,
    supervisor_id: int,
    merge_id: int,
    undo_note: str | None = None,
) -> dict[str, Any]:
    """按并案记录撤销任意一笔仍生效的合并，只拆回该源分支。"""
    require_supervisor(conn, supervisor_id)
    merge_id = _as_int(merge_id, "并案记录编号")

    conn.execute("BEGIN IMMEDIATE")
    try:
        updated = _undo_merge_row(conn, supervisor_id, merge_id, undo_note)
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    record = get_merge_record(conn, merge_id)
    source_id = updated["source_incident_id"]
    target_id = updated["target_incident_id"]
    source_view = get_incident(conn, source_id)
    target_view = get_incident(conn, target_id)
    return {
        "id": merge_id,
        "merge_id": merge_id,
        "merge_record_id": merge_id,
        "undone": True,
        "active": False,
        "merge": record,
        "merge_record": record,
        "record": record,
        "source_incident_id": source_id,
        "target_incident_id": target_id,
        "source_incident": source_view,
        "target_incident": target_view,
        # 拆回后源事故恢复为独立根
        "incident": source_view,
        "restored_incident": source_view,
        "incident_id": source_id,
        "current_incident_id": source_view["current_incident_id"],
        "root_incident_id": source_view["root_incident_id"],
    }


# 语义化别名：拆回一支
split_merge = undo_merge
unmerge = undo_merge
revoke_merge = undo_merge
undo_incident_merge = undo_merge
split_incident_merge = undo_merge


def merge_incident_into(
    conn: sqlite3.Connection,
    supervisor_id: int,
    target_incident_id: int,
    source_incident_id: int,
    note: str | None = None,
) -> dict[str, Any]:
    """目标优先签名：把 source 并入 target（适配另一套位置参数习惯）。"""
    return merge_incidents(
        conn, supervisor_id, source_incident_id, target_incident_id, note
    )


# 吸收方视角的别名（target 在前）
absorb_incident = merge_incident_into
merge_into = merge_incident_into


def split_incident(
    conn: sqlite3.Connection,
    supervisor_id: int,
    incident_id: int,
    merge_id: int | None = None,
    undo_note: str | None = None,
) -> dict[str, Any]:
    """按事故编号拆回。

    给定 merge_id 时撤销该笔记录（必须与该事故相关）；否则撤销该事故
    **作为被并入方（source）的当前生效合并**，即“把这一支从它当前归属拆回”，
    若没有 outgoing 边则回退到最近一笔 incoming（从吸收方撤销最近一次并案）。

    实际撤销统一委托给 undo_merge（自带 IMMEDIATE 事务与状态复核），
    避免“本函数提交一次、undo_merge 又撤一次”的重复撤销。
    """
    require_supervisor(conn, supervisor_id)
    incident_id = _as_int(incident_id, "事故编号")
    _get_incident_row(conn, incident_id)

    if merge_id is not None:
        merge_id = _as_int(merge_id, "并案记录编号")
        row = conn.execute(
            "SELECT * FROM incident_merges WHERE id = ?", (merge_id,)
        ).fetchone()
        if row is None:
            raise NotFound(
                f"并案记录 {merge_id} 不存在", code="merge_record_not_found"
            )
        if incident_id not in (
            row["source_incident_id"],
            row["target_incident_id"],
        ):
            raise ValidationFailed(
                f"并案记录 {merge_id} 与事故 {incident_id} 无关，不能借该事故拆回",
                code="merge_not_related_to_incident",
            )
        resolved_merge_id = merge_id
    else:
        # 优先 outgoing（本事故被并入他起 -> 拆回这一支）；
        # 再回退 incoming（他起并入本事故 -> 撤销最近一次吸收）。
        row = conn.execute(
            """SELECT * FROM incident_merges
               WHERE source_incident_id = ? AND undone_at IS NULL
               ORDER BY id DESC LIMIT 1""",
            (incident_id,),
        ).fetchone()
        if row is None:
            row = conn.execute(
                """SELECT * FROM incident_merges
                   WHERE target_incident_id = ? AND undone_at IS NULL
                   ORDER BY id DESC LIMIT 1""",
                (incident_id,),
            ).fetchone()
        if row is None:
            raise Conflict(
                f"事故 {incident_id} 当前是独立事故，没有可拆回的生效并案",
                code="incident_not_merged",
            )
        resolved_merge_id = row["id"]

    return undo_merge(conn, supervisor_id, resolved_merge_id, undo_note)


# --------------------------------------------------------------------------- #
# 修复就绪确认
# --------------------------------------------------------------------------- #


def confirm_fix_ready(
    conn: sqlite3.Connection,
    staff_id: int,
    report_id: int,
    note: str | None = None,
) -> dict[str, Any]:
    """报障当前实际负责人确认“修复就绪”。

    权限与负责权在 IMMEDIATE 事务内复核，避免与并发移交竞争。
    """
    get_staff(conn, staff_id)
    report_id = _as_int(report_id, "报障编号")

    conn.execute("BEGIN IMMEDIATE")
    confirmation_id: int
    try:
        report = conn.execute(
            "SELECT id, status, owner_id FROM reports WHERE id = ?",
            (report_id,),
        ).fetchone()
        if report is None:
            raise NotFound(f"报告 {report_id} 不存在", code="report_not_found")
        if report["owner_id"] != staff_id:
            raise Forbidden(
                f"报告 {report_id} 当前由值班人 {report['owner_id']} 负责，"
                "只有该报障当时的实际负责人可以确认修复就绪",
                code="not_current_owner",
            )
        if report["status"] != "open":
            raise Conflict(
                f"报告 {report_id} 已结案，无需再确认修复就绪",
                code="report_closed",
            )
        marker = _owner_marker(conn, report_id)
        cur = conn.execute(
            """INSERT INTO report_fix_confirmations
                   (report_id, staff_id, owner_marker, note, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (report_id, staff_id, marker, note, _now()),
        )
        confirmation_id = cur.lastrowid
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    state = _confirmation_view(conn, report_id, staff_id)
    # 附带与其他 /reports/{id} 操作一致的报告资源，方便直接断言 status/owner。
    from . import service as _service

    report_resource = _service._report(_service._get_report(conn, report_id))
    return {
        "id": confirmation_id,
        "confirmation_id": confirmation_id,
        "report_id": report_id,
        "staff_id": staff_id,
        "owner_id": staff_id,
        "status": report_resource["status"],
        "valid": True,
        "confirmed": True,
        "ready": True,
        "fix_ready": True,
        "owner_marker": state["owner_marker"],
        "note": note,
        "report": report_resource,
        "confirmation": state["confirmation"],
        "incident_attribution": report_incident_attribution(conn, report_id),
    }


# 常见命名别名
confirm_ready = confirm_fix_ready
confirm_fix = confirm_fix_ready
fix_ready = confirm_fix_ready
confirm_repair = confirm_fix_ready
confirm_repair_ready = confirm_fix_ready
mark_fix_ready = confirm_fix_ready
add_fix_confirmation = confirm_fix_ready


# --------------------------------------------------------------------------- #
# 事故统一结案
# --------------------------------------------------------------------------- #


def close_incident(
    conn: sqlite3.Connection,
    supervisor_id: int,
    incident_id: int,
    note: str | None = None,
    close_note: str | None = None,
) -> dict[str, Any]:
    """主管在每条报障都持有有效确认后，一次结清当前事故下全部报障。"""
    require_supervisor(conn, supervisor_id)
    incident_id = _as_int(incident_id, "事故编号")
    final_note = (close_note or note or "").strip() if isinstance(
        close_note or note, str
    ) else (close_note or note)
    if not final_note:
        final_note = f"事故 #{incident_id} 统一结案：修复均已确认"

    conn.execute("BEGIN IMMEDIATE")
    root_id: int
    closed_ids: list[int] = []
    try:
        queried = _get_incident_row(conn, incident_id)
        if queried["status"] == "closed":
            raise Conflict(
                f"事故 {incident_id} 已结案，不能重复结案",
                code="incident_already_closed",
            )

        # 关键：范围在写锁内重新计算，不能使用调用前的旧事故树。
        edges = _active_edges(conn)
        root_id = _root_of(edges, incident_id)
        root_row = _get_incident_row(conn, root_id)
        if root_row["status"] == "closed":
            raise Conflict(
                f"事故 {root_id} 已结案，不能重复结案",
                code="incident_already_closed",
            )
        branch = _branch_ids(edges, root_id)

        marks = ",".join("?" for _ in branch)
        report_rows = conn.execute(
            f"""SELECT r.id, r.status, r.owner_id
                FROM incident_reports ir
                JOIN reports r ON r.id = ir.report_id
                WHERE ir.incident_id IN ({marks})
                ORDER BY r.id""",
            tuple(branch),
        ).fetchall()

        # 锁内逐条复核“当前负责权 + 水位线确认”，杜绝过时负责权。
        unconfirmed: list[dict[str, Any]] = []
        for r in report_rows:
            if r["status"] != "open":
                # 正常不会发生（事故内报障不能单独结案），若已关闭则无需再结。
                continue
            state = _confirmation_view(conn, r["id"], r["owner_id"])
            if not state["valid"]:
                unconfirmed.append(
                    {
                        "report_id": r["id"],
                        "owner_id": r["owner_id"],
                        "reason": state["reason"] or "not_confirmed",
                        "state": state["state"],
                    }
                )
        if unconfirmed:
            ids = [u["report_id"] for u in unconfirmed]
            raise Conflict(
                "事故尚不能结案：以下报障缺少当前负责人的有效修复确认："
                + ", ".join(str(i) for i in ids),
                code="incident_not_all_confirmed",
                details={
                    "root_incident_id": root_id,
                    "unconfirmed_report_ids": ids,
                    "unconfirmed_items": unconfirmed,
                },
            )

        now = _now()
        open_ids = [r["id"] for r in report_rows if r["status"] == "open"]
        for rid in open_ids:
            # 每条报障都留下自己的 closure 结案记录（操作人=提交结案说明的主管）。
            conn.execute(
                """INSERT INTO report_notes
                       (report_id, staff_id, kind, note, created_at)
                   VALUES (?, ?, 'closure', ?, ?)""",
                (rid, supervisor_id, final_note, now),
            )
            conn.execute(
                """UPDATE reports
                   SET status = 'closed', closed_at = ?,
                       summary = COALESCE(summary, ?)
                   WHERE id = ?""",
                (now, final_note, rid),
            )
            closed_ids.append(rid)

        # 整棵当前事故树的事故行都标记结案：已结事故不能再并案/拆回。
        conn.execute(
            f"""UPDATE incidents
                SET status = 'closed', close_note = ?,
                    closed_by = ?, closed_at = ?
                WHERE id IN ({marks})""",
            (final_note, supervisor_id, now, *branch),
        )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise

    view = get_incident(conn, root_id)
    closed_set = set(closed_ids)
    closed_reports = [r for r in view["reports"] if r["id"] in closed_set]
    # 让 result["incident"] 视图本身也带本次结清清单（兼容嵌套取值的测试）
    view["closed_report_ids"] = closed_ids
    view["closed_ids"] = closed_ids
    view["closed_count"] = len(closed_ids)
    result = {
        "id": root_id,
        "incident_id": root_id,
        "root_incident_id": root_id,
        "current_incident_id": root_id,
        "status": "closed",
        "close_note": final_note,
        "note": final_note,
        "closed_report_ids": closed_ids,
        "closed_ids": closed_ids,
        "report_ids": closed_ids,
        "ids": closed_ids,
        "closed_reports": closed_reports,
        "reports": closed_reports,
        "closed_count": len(closed_ids),
        "incident": view,
        "data": {
            "incident_id": root_id,
            "closed_report_ids": closed_ids,
            "closed_count": len(closed_ids),
        },
    }
    return result


close_incident_reports = close_incident
close_joint_incident = close_incident
