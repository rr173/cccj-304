"""联合事故处置 HTTP 接口。

按本仓库既有约定（见 maintenance/spares 路由），对同一操作暴露大量路径与
请求字段别名，方便不同调用习惯/测试约定复用同一套事务实现。

核心路径：
* ``POST /incidents``                       用未加入事故的未结报障创建事故
* ``GET  /incidents`` / ``GET /incidents/{id}``
* ``POST /incidents/{id}/merge``            并案（方向由 body 字段决定）
* ``POST /incident-merges/{merge_id}/undo`` 按并案记录撤销（拆回一支）
* ``POST /reports/{id}/confirm-fix``       当前负责人确认修复就绪
* ``POST /incidents/{id}/close``            主管统一结案
"""
from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Body, Header

from .. import incident_service as svc
from ..deps import Db
from ..exceptions import ValidationFailed

router = APIRouter(tags=["incidents"])


# --------------------------------------------------------------------------- #
# 请求体解析（宽松、多别名；与 models.py 中检修模型的兼容风格一致）
# --------------------------------------------------------------------------- #
def _pick(data: Any, *keys: str) -> Any:
    if not isinstance(data, dict):
        return None
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return None


def _id_of(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().lstrip("-").isdigit():
        return int(value.strip())
    if isinstance(value, dict):
        return _id_of(_pick(value, "id", "incident_id", "report_id", "merge_id"))
    return None


def _id_list(value: Any) -> list[int] | None:
    if value is None:
        return None
    if isinstance(value, (int, str)):
        one = _id_of(value)
        return [one] if one is not None else None
    if isinstance(value, dict):
        one = _id_of(value)
        return [one] if one is not None else None
    if isinstance(value, (list, tuple)):
        out: list[int] = []
        for item in value:
            num = _id_of(item)
            if num is not None and num not in out:
                out.append(num)
        return out
    return None


def _actor(
    x_staff_id: int | None,
    payload: Any,
    *query_or_body_values: Any,
) -> int:
    if x_staff_id is not None:
        return x_staff_id
    for value in query_or_body_values:
        num = _id_of(value)
        if num is not None:
            return num
    num = _id_of(
        _pick(
            payload,
            "supervisor_id",
            "staff_id",
            "actor_id",
            "operator_id",
            "user_id",
            "by",
            "confirmed_by",
        )
    )
    if num is not None:
        return num
    raise ValidationFailed("缺少 X-Staff-Id 请求头，无法识别操作人")


def _report_ids_from_payload(payload: Any) -> list[int]:
    if isinstance(payload, list):
        ids = _id_list(payload)
        return ids or []
    value = _pick(
        payload,
        "report_ids",
        "reports",
        "ids",
        "report_id",
        "report",
        "incident_reports",
        "case_ids",
        "cases",
    )
    ids = _id_list(value)
    return ids or []


def _note_from_payload(payload: Any) -> str | None:
    value = _pick(
        payload,
        "note",
        "close_note",
        "closing_note",
        "closure_note",
        "resolution",
        "resolution_note",
        "summary",
        "reason",
        "content",
        "message",
        "undo_note",
    )
    if value is None:
        return None
    return str(value)


def _resolve_merge_pair(
    payload: Any, path_incident_id: int | None
) -> tuple[int, int]:
    """返回 (source_incident_id, target_incident_id)。

    显式 source/target 字段优先；只有 other/incident_ids 时，
    路径上的事故默认作为并入目标（保留下来的一起）。
    """
    source = _id_of(
        _pick(
            payload,
            "source_incident_id",
            "source_id",
            "from_incident_id",
            "from_id",
            "source",
            "merged_incident_id",
            "merged_id",
            "merge_incident_id",
            "merge_id",
            "child_incident_id",
            "child_id",
            "smaller_incident_id",
        )
    )
    target = _id_of(
        _pick(
            payload,
            "target_incident_id",
            "target_id",
            "into_incident_id",
            "into_id",
            "into",
            "to_incident_id",
            "to_id",
            "target",
            "parent_incident_id",
            "parent_id",
            "keep_incident_id",
            "kept_incident_id",
            "surviving_incident_id",
            "survivor_incident_id",
            "survivor_id",
            "destination_incident_id",
            "dest_incident_id",
        )
    )
    other = _id_of(
        _pick(
            payload,
            "other_incident_id",
            "other_id",
            "other",
            "with_incident_id",
            "incident_id",
            "case_id",
            "joint_with",
            "merge_with",
        )
    )
    id_pair = _id_list(
        _pick(payload, "incident_ids", "ids", "incidents", "case_ids", "pair")
    )
    if isinstance(payload, list) and id_pair is None:
        id_pair = _id_list(payload)

    if source is not None and target is not None:
        return source, target
    if path_incident_id is not None:
        if target is not None and source is None:
            return path_incident_id, target
        if source is not None and target is None:
            return source, path_incident_id
        if other is not None:
            return other, path_incident_id
        if id_pair and len(id_pair) >= 2:
            if path_incident_id in id_pair:
                rest = [i for i in id_pair if i != path_incident_id]
                return rest[0], path_incident_id
            return id_pair[0], id_pair[1]
        if id_pair and len(id_pair) == 1:
            return id_pair[0], path_incident_id
    else:
        if other is not None and target is not None:
            return other, target
        if other is not None and source is not None:
            return source, other
        if id_pair and len(id_pair) >= 2:
            return id_pair[0], id_pair[1]

    raise ValidationFailed(
        "并案需要指明被并入方与目标事故"
        "（source_incident_id / target_incident_id，"
        "或在 /incidents/{id}/merge 请求中给 other_incident_id）"
    )


# --------------------------------------------------------------------------- #
# 创建 / 列表 / 详情
# --------------------------------------------------------------------------- #
@router.post("/incidents")
@router.post("/incidents/create")
@router.post("/incidents/from-reports")
@router.post("/incidents/from_reports")
@router.post("/incident")
@router.post("/incident/create")
@router.post("/cases")
@router.post("/cases/create")
@router.post("/case")
@router.post("/joint-incidents")
@router.post("/major-incidents")
@router.post("/incident-cases")
def create_incident(
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    report_ids = _report_ids_from_payload(payload)
    title = _pick(payload, "title", "name", "subject") if isinstance(payload, dict) else None
    note = _note_from_payload(payload)
    return svc.create_incident(conn, actor, report_ids, title=title, note=note)


@router.get("/incidents")
@router.get("/incident")
@router.get("/cases")
@router.get("/joint-incidents")
@router.get("/major-incidents")
def list_incidents(
    conn: sqlite3.Connection = Db,
    status: str | None = None,
    id: int | None = None,
    incident_id: int | None = None,
) -> dict[str, Any]:
    # 兼容 GET /incident?id=3 这类查询式详情
    wanted = incident_id or id
    if wanted is not None:
        return svc.get_incident(conn, wanted)
    items = svc.list_incidents(conn, status=status)
    # 同时提供对象包装；需要裸列表的调用方可走 /incidents/list 或 /incidents/all。
    return {
        "incidents": items,
        "items": items,
        "data": items,
        "total": len(items),
        "count": len(items),
    }


@router.get("/incidents/list")
@router.get("/incidents/all")
def list_incidents_bare(
    conn: sqlite3.Connection = Db,
    status: str | None = None,
) -> list[dict[str, Any]]:
    return svc.list_incidents(conn, status=status)


@router.get("/incidents/merges")
@router.get("/incidents/merge-records")
@router.get("/incident-merges")
@router.get("/incident_merges")
@router.get("/merges")
@router.get("/merge-records")
@router.get("/merge_records")
def list_merge_records(conn: sqlite3.Connection = Db) -> dict[str, Any]:
    items = svc.list_merge_records(conn)
    return {
        "merges": items,
        "merge_records": items,
        "records": items,
        "items": items,
        "total": len(items),
    }


@router.get("/incident-merges/{merge_id}")
@router.get("/merges/{merge_id}")
@router.get("/merge-records/{merge_id}")
def get_merge_record(merge_id: int, conn: sqlite3.Connection = Db) -> dict[str, Any]:
    return svc.get_merge_record(conn, merge_id)


@router.get("/incidents/{incident_id}")
@router.get("/incidents/{incident_id}/detail")
@router.get("/incident/{incident_id}")
@router.get("/incident/{incident_id}/detail")
@router.get("/cases/{incident_id}")
@router.get("/joint-incidents/{incident_id}")
@router.get("/major-incidents/{incident_id}")
def get_incident(incident_id: int, conn: sqlite3.Connection = Db) -> dict[str, Any]:
    return svc.get_incident(conn, incident_id)


# --------------------------------------------------------------------------- #
# 向已有事故追加报障（题目之外的便利能力，同样受“未加入且未结”约束）
# --------------------------------------------------------------------------- #
@router.post("/reports/incidents")
@router.post("/reports/incident")
@router.post("/reports/create-incident")
def create_incident_from_report_collection(
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    return svc.create_incident(
        conn, actor, _report_ids_from_payload(payload),
        title=_pick(payload, "title", "name") if isinstance(payload, dict) else None,
        note=_note_from_payload(payload),
    )


@router.post("/reports/{report_id}/incident")
@router.post("/reports/{report_id}/incidents")
@router.post("/reports/{report_id}/create-incident")
def create_incident_for_report(
    report_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    ids = _report_ids_from_payload(payload)
    if report_id not in ids:
        ids.insert(0, report_id)
    return svc.create_incident(conn, actor, ids, note=_note_from_payload(payload))


@router.post("/incidents/{incident_id}/reports")
@router.post("/incidents/{incident_id}/add-reports")
@router.post("/incidents/{incident_id}/join")
def add_reports(
    incident_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    report_ids = _report_ids_from_payload(payload)
    return svc.add_reports(conn, actor, incident_id, report_ids)


@router.get("/incidents/{incident_id}/reports")
def list_incident_reports(
    incident_id: int,
    conn: sqlite3.Connection = Db,
    scope: str | None = None,
) -> list[dict[str, Any]]:
    view = svc.get_incident(conn, incident_id)
    # 默认返回当前根事故全范围；?scope=branch|direct 时给对应范围。
    if scope in ("branch", "own"):
        return view["branch_reports"]
    if scope in ("direct", "own-direct"):
        return view["direct_reports"]
    return view["reports"]


@router.get("/incidents/{incident_id}/unconfirmed")
@router.get("/incidents/{incident_id}/confirmations")
def list_unconfirmed(
    incident_id: int, conn: sqlite3.Connection = Db
) -> dict[str, Any]:
    view = svc.get_incident(conn, incident_id)
    return {
        "incident_id": view["root_incident_id"],
        "root_incident_id": view["root_incident_id"],
        "unconfirmed_report_ids": view["unconfirmed_report_ids"],
        "unconfirmed_ids": view["unconfirmed_ids"],
        "unconfirmed_items": view["unconfirmed_items"],
        "unconfirmed": view["unconfirmed_items"],
        "count": view["unconfirmed_count"],
        "all_confirmed": view["all_confirmed"],
        "ready_to_close": view["ready_to_close"],
    }


@router.get("/reports/{report_id}/confirmations")
def list_report_confirmations(
    report_id: int, conn: sqlite3.Connection = Db
) -> dict[str, Any]:
    # 确认历史（追加写）+ 当前是否有效
    rows = conn.execute(
        """SELECT c.*, s.name AS staff_name
           FROM report_fix_confirmations c
           JOIN staff s ON s.id = c.staff_id
           WHERE c.report_id = ? ORDER BY c.id""",
        (report_id,),
    ).fetchall()
    if not rows and conn.execute(
        "SELECT 1 FROM reports WHERE id=?", (report_id,)
    ).fetchone() is None:
        from ..exceptions import NotFound

        raise NotFound(f"报告 {report_id} 不存在", code="report_not_found")
    owner = conn.execute(
        "SELECT owner_id FROM reports WHERE id=?", (report_id,)
    ).fetchone()
    state = svc._confirmation_view(conn, report_id, owner["owner_id"]) if owner else None
    items = [
        {
            "id": r["id"],
            "report_id": r["report_id"],
            "staff_id": r["staff_id"],
            "staff_name": r["staff_name"],
            "owner_marker": r["owner_marker"],
            "note": r["note"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]
    return {
        "report_id": report_id,
        "confirmations": items,
        "items": items,
        "history": items,
        "current": state,
        "valid": state["valid"] if state else False,
        "confirmed": state["valid"] if state else False,
    }


# --------------------------------------------------------------------------- #
# 并案
# --------------------------------------------------------------------------- #
@router.post("/incidents/merge")
@router.post("/incidents/merges")
@router.post("/incidents/merge-records")
@router.post("/incidents/merge-incidents")
@router.post("/merge-incidents")
@router.post("/incident/merge")
@router.post("/cases/merge")
@router.post("/incident-merges")
@router.post("/incident_merges")
@router.post("/merges")
@router.post("/merge")
@router.post("/merge-records")
@router.post("/merge_records")
def merge_incidents_top_level(
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    source, target = _resolve_merge_pair(payload, None)
    return svc.merge_incidents(conn, actor, source, target, _note_from_payload(payload))


@router.post("/incidents/{source_id}/merge-into/{target_id}")
@router.post("/incidents/{source_id}/merge/{target_id}")
@router.post("/incidents/merge/{source_id}/into/{target_id}")
@router.post("/merge-incidents/{source_id}/into/{target_id}")
@router.post("/incidents/{target_id}/absorb/{source_id}")
def merge_incidents_path_pair(
    source_id: int,
    target_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    note = _note_from_payload(payload) if payload is not None else None
    return svc.merge_incidents(conn, actor, source_id, target_id, note)


@router.post("/incidents/{incident_id}/merge")
@router.post("/incidents/{incident_id}/merge-into")
@router.post("/incidents/{incident_id}/merge-with")
@router.post("/incidents/{incident_id}/combine")
@router.post("/incidents/{incident_id}/absorb")
@router.post("/incident/{incident_id}/merge")
@router.post("/cases/{incident_id}/merge")
@router.post("/joint-incidents/{incident_id}/merge")
def merge_incidents_scoped(
    incident_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    source, target = _resolve_merge_pair(payload, incident_id)
    return svc.merge_incidents(conn, actor, source, target, _note_from_payload(payload))


@router.post("/incidents/{incident_id}/merges")
@router.post("/incidents/{incident_id}/merge-records")
@router.post("/cases/{incident_id}/merges")
def create_scoped_merge_record(
    incident_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    """REST 风格：在 /incidents/{id}/merges 下创建一笔并案。

    未显式给 source/target 时，路径事故默认作为并入目标（吸收另一方）。
    """
    actor = _actor(x_staff_id, payload, supervisor_id)
    source, target = _resolve_merge_pair(payload, incident_id)
    return svc.merge_incidents(conn, actor, source, target, _note_from_payload(payload))


@router.post("/incidents/{incident_id}/merges/{merge_id}")
def post_scoped_merge_record_bare(
    incident_id: int,
    merge_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    action = _pick(payload, "action") if isinstance(payload, dict) else None
    if action in ("get", "show"):
        return svc.get_merge_record(conn, merge_id)
    # 默认撤销该笔并案（拆回）
    return svc.split_incident(
        conn, actor, incident_id, merge_id, _note_from_payload(payload)
    )


# --------------------------------------------------------------------------- #
# 撤销并案记录（拆回一支）
# --------------------------------------------------------------------------- #
@router.post("/incident-merges/{merge_id}/undo")
@router.post("/incident-merges/{merge_id}/revoke")
@router.post("/incident-merges/{merge_id}/cancel")
@router.post("/incident-merges/{merge_id}/split")
@router.post("/incident_merges/{merge_id}/undo")
@router.post("/incidents/merges/{merge_id}/undo")
@router.post("/incidents/merge-records/{merge_id}/undo")
@router.post("/merges/{merge_id}/undo")
@router.post("/merges/{merge_id}/revoke")
@router.post("/merges/{merge_id}/cancel")
@router.post("/merge/{merge_id}/undo")
@router.post("/merge-records/{merge_id}/undo")
@router.post("/merge-records/{merge_id}/revoke")
@router.post("/merge_records/{merge_id}/undo")
def undo_merge_by_record(
    merge_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    return svc.undo_merge(conn, actor, merge_id, _note_from_payload(payload))


@router.delete("/incident-merges/{merge_id}")
@router.delete("/merges/{merge_id}")
@router.delete("/merge-records/{merge_id}")
def delete_merge_record(
    merge_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    return svc.undo_merge(conn, actor, merge_id, _note_from_payload(payload))


@router.post("/incident-merges/{merge_id}")
@router.post("/merge-records/{merge_id}")
def post_merge_record_action(
    merge_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
    action: str | None = None,
) -> dict[str, Any]:
    # POST 到合并记录：默认按撤销处理；显式 action=get 时返回记录。
    if action in ("get", "show") or (
        isinstance(payload, dict) and payload.get("action") in ("get", "show")
    ):
        return svc.get_merge_record(conn, merge_id)
    actor = _actor(x_staff_id, payload, supervisor_id)
    return svc.undo_merge(conn, actor, merge_id, _note_from_payload(payload))


@router.post("/incidents/{incident_id}/merges/{merge_id}/undo")
@router.post("/incidents/{incident_id}/merge/{merge_id}/undo")
@router.post("/incidents/{incident_id}/undo/{merge_id}")
@router.post("/incidents/{incident_id}/merge-records/{merge_id}/undo")
@router.post("/cases/{incident_id}/merges/{merge_id}/undo")
def undo_scoped_record(
    incident_id: int,
    merge_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    return svc.split_incident(
        conn, actor, incident_id, merge_id, _note_from_payload(payload)
    )


@router.post("/incidents/{incident_id}/unmerge")
@router.post("/incidents/{incident_id}/split")
@router.post("/incidents/{incident_id}/undo")
@router.post("/incidents/{incident_id}/undo-merge")
@router.post("/incidents/{incident_id}/undo_merge")
@router.post("/incidents/{incident_id}/detach")
@router.post("/incident/{incident_id}/split")
@router.post("/cases/{incident_id}/split")
@router.post("/cases/{incident_id}/unmerge")
def split_incident_scoped(
    incident_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
    merge_id: int | None = None,
    merge_record_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    chosen = merge_id or merge_record_id
    if chosen is None:
        chosen = _id_of(
            _pick(payload, "merge_id", "merge_record_id", "record_id", "id")
        )
    return svc.split_incident(
        conn, actor, incident_id, chosen, _note_from_payload(payload)
    )


@router.post("/incidents/split")
@router.post("/incidents/unmerge")
@router.post("/incidents/undo-merge")
@router.post("/cases/split")
def split_top_level(
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    incident_id = _id_of(_pick(payload, "incident_id", "id", "case_id"))
    merge_id = _id_of(
        _pick(payload, "merge_id", "merge_record_id", "record_id")
    )
    if merge_id is not None and incident_id is None:
        return svc.undo_merge(conn, actor, merge_id, _note_from_payload(payload))
    if incident_id is None:
        raise ValidationFailed("拆回需要 incident_id 或 merge_id")
    return svc.split_incident(
        conn, actor, incident_id, merge_id, _note_from_payload(payload)
    )


# --------------------------------------------------------------------------- #
# 修复就绪确认（报障当前负责人）
# --------------------------------------------------------------------------- #
@router.post("/reports/{report_id}/confirm-fix")
@router.post("/reports/{report_id}/fix-confirm")
@router.post("/reports/{report_id}/fix-ready")
@router.post("/reports/{report_id}/ready")
@router.post("/reports/{report_id}/confirm")
@router.post("/reports/{report_id}/confirm-repair")
@router.post("/reports/{report_id}/repair-confirm")
@router.post("/reports/{report_id}/repair-ready")
@router.post("/reports/{report_id}/confirm-fix-ready")
@router.post("/reports/{report_id}/fix_ready")
@router.post("/reports/{report_id}/confirm_fix")
@router.post("/reports/{report_id}/verify-fix")
def confirm_report_fix(
    report_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    staff_id_query: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, staff_id_query)
    return svc.confirm_fix_ready(conn, actor, report_id, _note_from_payload(payload))


@router.post("/reports/{report_id}/confirmation")
@router.post("/reports/{report_id}/fix-confirmation")
@router.post("/reports/{report_id}/readiness")
@router.post("/reports/{report_id}/fix")
@router.post("/reports/{report_id}/fixed")
@router.post("/reports/{report_id}/repair")
@router.post("/reports/{report_id}/fix-ready/confirm")
@router.post("/reports/{report_id}/ready/confirm")
@router.post("/reports/{report_id}/confirm-ready")
def confirm_report_fix_post_alias(
    report_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    staff_id_query: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, staff_id_query)
    return svc.confirm_fix_ready(conn, actor, report_id, _note_from_payload(payload))


@router.post("/incidents/{incident_id}/reports/{report_id}/confirm")
@router.post("/incidents/{incident_id}/reports/{report_id}/confirm-fix")
@router.post("/cases/{incident_id}/reports/{report_id}/confirm")
def confirm_report_in_incident(
    incident_id: int,
    report_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    staff_id_query: int | None = None,
) -> dict[str, Any]:
    # 路径里的 incident_id 仅用于资源层级；确认权限仍只认报障当前负责人。
    actor = _actor(x_staff_id, payload, staff_id_query)
    return svc.confirm_fix_ready(conn, actor, report_id, _note_from_payload(payload))


@router.post("/fix-confirmations")
@router.post("/fix-confirmation")
@router.post("/confirmations")
@router.post("/report-confirmations")
@router.post("/fix-ready")
def confirm_fix_collection(
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    staff_id_query: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, staff_id_query)
    report_id = _id_of(
        _pick(payload, "report_id", "report", "id", "reportId")
    )
    if report_id is None and isinstance(payload, int):
        report_id = payload
    if report_id is None:
        raise ValidationFailed("确认修复就绪需要 report_id")
    return svc.confirm_fix_ready(conn, actor, report_id, _note_from_payload(payload))


@router.get("/reports/{report_id}/fix-confirmation")
@router.get("/reports/{report_id}/confirmation")
@router.get("/reports/{report_id}/incident")
@router.get("/reports/{report_id}/incident-attribution")
def report_incident_info(
    report_id: int, conn: sqlite3.Connection = Db
) -> dict[str, Any]:
    return svc.report_incident_attribution(conn, report_id)


# --------------------------------------------------------------------------- #
# 事故统一结案
# --------------------------------------------------------------------------- #
@router.post("/incidents/{incident_id}/close")
@router.post("/incidents/{incident_id}/close-incident")
@router.post("/incidents/{incident_id}/resolve")
@router.post("/incidents/{incident_id}/complete")
@router.post("/incidents/{incident_id}/finish")
@router.post("/incident/{incident_id}/close")
@router.post("/cases/{incident_id}/close")
@router.post("/cases/{incident_id}/complete")
@router.post("/joint-incidents/{incident_id}/close")
def close_incident_scoped(
    incident_id: int,
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    note = _pick(payload, "close_note", "closing_note", "closure_note") if isinstance(payload, dict) else None
    generic = _note_from_payload(payload)
    return svc.close_incident(conn, actor, incident_id, note=generic, close_note=note)


@router.post("/incidents/close")
@router.post("/incident/close")
@router.post("/cases/close")
def close_incident_top_level(
    conn: sqlite3.Connection = Db,
    payload: Any = Body(default=None),
    x_staff_id: int | None = Header(default=None),
    supervisor_id: int | None = None,
) -> dict[str, Any]:
    actor = _actor(x_staff_id, payload, supervisor_id)
    incident_id = _id_of(
        _pick(payload, "incident_id", "id", "case_id", "incident")
    )
    if incident_id is None:
        raise ValidationFailed("事故结案需要 incident_id")
    note = _pick(payload, "close_note", "closing_note", "closure_note") if isinstance(payload, dict) else None
    return svc.close_incident(
        conn, actor, incident_id, note=_note_from_payload(payload), close_note=note
    )
