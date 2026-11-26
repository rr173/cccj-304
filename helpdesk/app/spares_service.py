"""检修备料领域服务：备件批次、备料清单承诺与开工领料。

设计要点
========

1. **承诺不绑定具体批次，只做全局可行性。** 备料清单接受时不冻结“某批许给某单”，
   每次登记/调整/预订/领料都在 ``BEGIN IMMEDIATE`` 事务内重新求解一次全局可行性；
   只要存在满足各单的方案就接受，避免“早先选过别的批次”造成无谓拒绝。

2. **可行性 = 多源多汇容量分配，用最大流（Dinic）求解。**

   - 网络：源点 → 清单行（容量=需求件数）→ 合格批次 → 汇点
     （批次→汇点容量 = 该批当前可用总量）。
   - 合格条件：料号在行的可接受料号内，且批次 ``expires_at >= 单窗口终点``
     （批次必须有效到窗口结束）。
   - 行→批次容量 = 批次实收可用量（on-hand）+ 未收量；未收量只在
     ``batch.eta <= 单窗口起点`` 时计入（预计不晚于窗口起点到货才算数）。
   - 批次→汇点容量 = on-hand + 未收量，天然保证同一件料不会许给两份需求。

3. **开工领料只能吃实收库存，且要替别人留足实收件。** 开工事务内做两次
   最大流：① 实收口径——本单与其余未到期未开工单的所有需求行都只能使用
   批次实收余量（批次汇点容量也只有 on-hand），整体不可行即拒绝（缺口在
   本单 = 没有实收件；缺口在别人 = 本单领走会掏空别人的实收件）；
   ② 承诺口径——本单只吃 on-hand，其余单仍按 ETA 规则计入未收量，防止本单
   抽走库存后别人连含未收的承诺方案都凑不出来。求解、状态翻转、库存扣减
   （写领料明细）在同一事务内，失败整体回滚。

4. **到期未开工/已取消的单不参与求解**，自然不再占额度；预计到货不等于实收，
   承诺不等于领走。实际领料逐行逐批落库，重启后仍可查。

不接外部采购或仓库系统：所有数据仅来自主管在本服务内的登记。
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from datetime import datetime
from typing import Any

from .exceptions import Conflict, NotFound, ValidationFailed
from .maintenance_service import (
    _get_order_row,
    _iso,
    _require_supervisor,
    _to_utc,
    immediate_transaction,
    utc_now,
)
from .models import MaterialLineIn, SpareAdjustIn, SpareBatchIn, SpareReceiveIn


# --------------------------------------------------------------------------- #
# 最大流（Dinic）
# --------------------------------------------------------------------------- #
class _Dinic:
    def __init__(self, n: int):
        self.n = n
        self.graph: list[list[dict[str, int]]] = [[] for _ in range(n)]

    def add_edge(self, u: int, v: int, cap: int) -> dict[str, int]:
        forward = {"to": v, "rev": len(self.graph[v]), "cap": cap}
        backward = {"to": u, "rev": len(self.graph[u]), "cap": 0}
        self.graph[u].append(forward)
        self.graph[v].append(backward)
        return forward

    def max_flow(self, s: int, t: int) -> int:
        flow = 0
        while True:
            level = [-1] * self.n
            level[s] = 0
            queue = [s]
            head = 0
            while head < len(queue):
                u = queue[head]
                head += 1
                for edge in self.graph[u]:
                    if edge["cap"] > 0 and level[edge["to"]] < 0:
                        level[edge["to"]] = level[u] + 1
                        queue.append(edge["to"])
            if level[t] < 0:
                return flow
            it = [0] * self.n

            def dfs(u: int, pushed: int) -> int:
                if u == t:
                    return pushed
                while it[u] < len(self.graph[u]):
                    edge = self.graph[u][it[u]]
                    if edge["cap"] > 0 and level[edge["to"]] == level[u] + 1:
                        sent = dfs(edge["to"], min(pushed, edge["cap"]))
                        if sent:
                            edge["cap"] -= sent
                            self.graph[edge["to"]][edge["rev"]]["cap"] += sent
                            return sent
                    it[u] += 1
                return 0

            while True:
                pushed = dfs(s, 10**18)
                if not pushed:
                    break
                flow += pushed


# --------------------------------------------------------------------------- #
# 数据装载
# --------------------------------------------------------------------------- #
def _load_batches(conn: sqlite3.Connection) -> dict[int, dict[str, Any]]:
    issued_rows = conn.execute(
        "SELECT batch_id, COALESCE(SUM(qty), 0) AS n "
        "FROM maintenance_material_issues GROUP BY batch_id"
    ).fetchall()
    issued_map = {row["batch_id"]: row["n"] for row in issued_rows}

    batches: dict[int, dict[str, Any]] = {}
    for row in conn.execute("SELECT * FROM spare_batches ORDER BY id").fetchall():
        received = row["received_qty"]
        issued = issued_map.get(row["id"], 0)
        batches[row["id"]] = {
            "id": row["id"],
            "part_no": row["part_no"],
            "batch_ref": row["batch_ref"],
            "expected_qty": row["expected_qty"],
            "received_qty": received,
            "outstanding_qty": row["expected_qty"] - received,
            "issued_qty": issued,
            "on_hand_qty": received - issued,
            "eta": row["eta"],
            "expires_at": row["expires_at"],
            "created_at": row["created_at"],
        }
    return batches


def _load_lines(
    conn: sqlite3.Connection,
) -> dict[int, list[dict[str, Any]]]:
    """按检修单 id 归集备料清单行。"""
    result: dict[int, list[dict[str, Any]]] = defaultdict(list)
    rows = conn.execute(
        """
        SELECT l.*, m.status AS order_status, m.starts_at, m.ends_at
        FROM maintenance_material_lines l
        JOIN maintenance_orders m ON m.id = l.maintenance_id
        ORDER BY l.maintenance_id, l.line_no
        """
    ).fetchall()
    for row in rows:
        result[row["maintenance_id"]].append(
            {
                "id": row["id"],
                "maintenance_id": row["maintenance_id"],
                "line_no": row["line_no"],
                "qty": row["qty"],
                "accepted_part_nos": json.loads(row["accepted_part_nos"]),
                "order_status": row["order_status"],
                "starts_at": row["starts_at"],
                "ends_at": row["ends_at"],
            }
        )
    return dict(result)


def _active_demands(
    conn: sqlite3.Connection, now: datetime, exclude_order_id: int | None = None
) -> list[dict[str, Any]]:
    """占额度的需求：未到期、尚未开工（booked 且窗口终点仍在未来）的清单行。

    已取消、已开工（in_progress/completed）和到期未开工的单都不再占备料额度。
    """
    lines_by_order = _load_lines(conn)
    demands: list[dict[str, Any]] = []
    for order_id, lines in lines_by_order.items():
        if exclude_order_id is not None and order_id == exclude_order_id:
            continue
        if not lines:
            continue
        order = _get_order_row(conn, order_id)
        if order["status"] != "booked":
            continue
        if now >= _to_utc(order["ends_at"]):  # type: ignore[operator]
            continue  # 到期未开工：不再占额度
        for line in lines:
            demands.append(line)
    return demands


# --------------------------------------------------------------------------- #
# 可行性求解
# --------------------------------------------------------------------------- #
def _batch_eligible(line: dict[str, Any], batch: dict[str, Any]) -> bool:
    if batch["part_no"] not in line["accepted_part_nos"]:
        return False
    # 批次必须有效到该单窗口结束（终点时刻仍未失效）。
    return _to_utc(batch["expires_at"]) >= _to_utc(line["ends_at"])  # type: ignore[operator]


def _promise_capacity(line: dict[str, Any], batch: dict[str, Any]) -> int:
    """常规承诺口径下行→批次的可用容量。"""
    cap = batch["on_hand_qty"]  # 已经实收的余量随时可用
    eta = _to_utc(batch["eta"]) if batch["eta"] else None
    # 未收部分只有预计不晚于该单窗口起点到货时才算数。
    if eta is not None and eta <= _to_utc(line["starts_at"]):
        cap += batch["outstanding_qty"]
    return cap


def _build_feasibility_flow(
    demands: list[dict[str, Any]],
    batches: dict[int, dict[str, Any]],
    *,
    on_hand_only_lines: set[int] | None = None,
    physical_sink: bool = False,
) -> dict[str, Any]:
    """构建并求解最大流。

    demands: 参与求解的清单行（含窗口与可接受料号）。
    on_hand_only_lines: 这些行（开工的本单）只能使用批次实收余量。
    physical_sink: 为 True 时批次→汇点容量只给实收余量（开工时的
        “全部需求只能吃实收件”校验）；否则给实收余量 + 未收量。
    返回可行性、流量、每条边的实际分配与各批次占用。
    """
    on_hand_only_lines = on_hand_only_lines or set()
    line_nodes = {line["id"]: idx + 1 for idx, line in enumerate(demands)}
    batch_nodes = {
        bid: len(demands) + 1 + idx for idx, bid in enumerate(sorted(batches))
    }
    source = 0
    sink = len(demands) + len(batches) + 1
    dinic = _Dinic(sink + 1)

    total_demand = 0
    line_edges: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for line in demands:
        dinic.add_edge(source, line_nodes[line["id"]], line["qty"])
        total_demand += line["qty"]
        for bid, batch in batches.items():
            if not _batch_eligible(line, batch):
                continue
            if physical_sink or line["id"] in on_hand_only_lines:
                cap = batch["on_hand_qty"]
            else:
                cap = _promise_capacity(line, batch)
            if cap <= 0:
                continue
            ref = dinic.add_edge(line_nodes[line["id"]], batch_nodes[bid], cap)
            line_edges[line["id"]].append(
                {"batch_id": bid, "edge": ref, "capacity": cap}
            )

    for bid, batch in batches.items():
        # 批次总量是硬上界：同一件料不能许给两份需求。
        sink_cap = (
            batch["on_hand_qty"]
            if physical_sink
            else batch["on_hand_qty"] + batch["outstanding_qty"]
        )
        dinic.add_edge(batch_nodes[bid], sink, sink_cap)

    flow = dinic.max_flow(source, sink)
    allocations: list[dict[str, Any]] = []
    batch_usage: dict[int, int] = defaultdict(int)
    line_usage: dict[int, int] = defaultdict(int)
    for line in demands:
        for item in line_edges.get(line["id"], []):
            used = item["capacity"] - item["edge"]["cap"]
            if used > 0:
                batch = batches[item["batch_id"]]
                allocations.append(
                    {
                        "maintenance_id": line["maintenance_id"],
                        "line_id": line["id"],
                        "line_no": line["line_no"],
                        "batch_id": item["batch_id"],
                        "part_no": batch["part_no"],
                        "batch_ref": batch["batch_ref"],
                        "qty": used,
                        "from_on_hand": min(used, batch["on_hand_qty"]),
                    }
                )
                batch_usage[item["batch_id"]] += used
                line_usage[line["id"]] += used

    shortfalls = [
        {
            "maintenance_id": line["maintenance_id"],
            "line_id": line["id"],
            "line_no": line["line_no"],
            "needed": line["qty"],
            "covered": line_usage.get(line["id"], 0),
            "short": line["qty"] - line_usage.get(line["id"], 0),
            "accepted_part_nos": line["accepted_part_nos"],
        }
        for line in demands
        if line_usage.get(line["id"], 0) < line["qty"]
    ]
    return {
        "feasible": flow >= total_demand,
        "total_demand": total_demand,
        "total_flow": flow,
        "allocations": allocations,
        "batch_usage": dict(batch_usage),
        "shortfalls": shortfalls,
    }


def evaluate_commitments(
    conn: sqlite3.Connection, now: datetime | None = None
) -> dict[str, Any]:
    """对当前所有占额度的清单做一次全局可行性评估（只读，不锁定批次）。"""
    now = now or utc_now()
    batches = _load_batches(conn)
    demands = _active_demands(conn, now)
    result = _build_feasibility_flow(demands, batches)
    result["active_order_ids"] = sorted({d["maintenance_id"] for d in demands})
    result["evaluated_at"] = _iso(now)
    return result


# --------------------------------------------------------------------------- #
# 批次登记 / 实收 / 调整
# --------------------------------------------------------------------------- #
def _get_batch_row(conn: sqlite3.Connection, batch_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM spare_batches WHERE id = ?", (batch_id,)
    ).fetchone()
    if row is None:
        raise NotFound(f"备件批次 {batch_id} 不存在")
    return row


def register_batch(
    conn: sqlite3.Connection,
    staff_id: int,
    payload: SpareBatchIn | dict[str, Any],
) -> dict[str, Any]:
    data = payload if isinstance(payload, SpareBatchIn) else SpareBatchIn.model_validate(payload)
    expires = _to_utc(data.expires_at)
    eta = _to_utc(data.eta) if data.eta is not None else None
    assert expires is not None
    if eta is not None and expires <= eta:
        raise ValidationFailed("失效时间必须晚于预计到货时间")

    with immediate_transaction(conn):
        _require_supervisor(conn, staff_id)
        duplicate = conn.execute(
            "SELECT id FROM spare_batches WHERE part_no = ? AND batch_ref = ?",
            (data.part_no, data.batch_ref),
        ).fetchone()
        if duplicate is not None:
            raise Conflict(
                f"料号 {data.part_no} 的批次 {data.batch_ref} 已登记（批次 id={duplicate['id']}）",
                code="spare_batch_already_registered",
            )
        now_iso = _iso(utc_now())
        cur = conn.execute(
            """
            INSERT INTO spare_batches
                (part_no, batch_ref, expected_qty, received_qty, eta, expires_at, created_at)
            VALUES (?, ?, ?, 0, ?, ?, ?)
            """,
            (data.part_no, data.batch_ref, data.expected_qty,
             _iso(eta) if eta else None, _iso(expires), now_iso),
        )
        batch_id = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO spare_batch_events
                (batch_id, kind, delta_received, expected_qty, received_qty,
                 eta, staff_id, note, created_at)
            VALUES (?, 'register', 0, ?, 0, ?, ?, ?, ?)
            """,
            (batch_id, data.expected_qty, _iso(eta) if eta else None,
             staff_id, None, now_iso),
        )
    return batch_detail(conn, batch_id)


def receive_batch(
    conn: sqlite3.Connection,
    staff_id: int,
    batch_id: int,
    payload: SpareReceiveIn | dict[str, Any],
) -> dict[str, Any]:
    data = payload if isinstance(payload, SpareReceiveIn) else SpareReceiveIn.model_validate(payload)

    with immediate_transaction(conn):
        _require_supervisor(conn, staff_id)
        row = _get_batch_row(conn, batch_id)
        outstanding = row["expected_qty"] - row["received_qty"]
        if data.received_qty > outstanding:
            raise Conflict(
                f"批次 {batch_id} 未收数量仅 {outstanding} 件，"
                f"不能实收 {data.received_qty} 件（实收不能超出未收数量）",
                code="spare_receive_exceeds_outstanding",
                details={
                    "batch_id": batch_id,
                    "outstanding_qty": outstanding,
                    "requested_qty": data.received_qty,
                },
            )
        new_received = row["received_qty"] + data.received_qty
        now_iso = _iso(utc_now())
        conn.execute(
            "UPDATE spare_batches SET received_qty = ? WHERE id = ?",
            (new_received, batch_id),
        )
        conn.execute(
            """
            INSERT INTO spare_batch_events
                (batch_id, kind, delta_received, expected_qty, received_qty,
                 eta, staff_id, note, created_at)
            VALUES (?, 'receive', ?, ?, ?, ?, ?, ?, ?)
            """,
            (batch_id, data.received_qty, row["expected_qty"], new_received,
             row["eta"], staff_id, data.note, now_iso),
        )
    return batch_detail(conn, batch_id)


def adjust_batch(
    conn: sqlite3.Connection,
    staff_id: int,
    batch_id: int,
    payload: SpareAdjustIn | dict[str, Any],
) -> dict[str, Any]:
    """调整未收部分：可改预计数量（不得低于已实收）与预计到货时间。

    已实收数量、已领走事实都不会被改动；若调整后当前所有承诺不再可行，
    整笔拒绝并回滚。
    """
    data = payload if isinstance(payload, SpareAdjustIn) else SpareAdjustIn.model_validate(payload)
    eta = _to_utc(data.eta) if data.eta is not None else None

    with immediate_transaction(conn):
        _require_supervisor(conn, staff_id)
        row = _get_batch_row(conn, batch_id)
        if data.expected_qty < row["received_qty"]:
            raise Conflict(
                f"批次 {batch_id} 已实收 {row['received_qty']} 件，"
                f"预计数量不能调到 {data.expected_qty}（调整不能改动已实收事实）",
                code="spare_adjust_below_received",
                details={
                    "batch_id": batch_id,
                    "received_qty": row["received_qty"],
                    "requested_expected_qty": data.expected_qty,
                },
            )
        expires = _to_utc(row["expires_at"])
        if eta is not None and expires <= eta:
            raise ValidationFailed("失效时间必须晚于调整后的预计到货时间")

        conn.execute(
            "UPDATE spare_batches SET expected_qty = ?, eta = ? WHERE id = ?",
            (data.expected_qty, _iso(eta) if eta else None, batch_id),
        )
        # 在同一锁内重新评估全部既有承诺；不可行则抛错，事务回滚，批次不变。
        evaluation = evaluate_commitments(conn)
        if not evaluation["feasible"]:
            raise Conflict(
                "调整被整笔拒绝：按新的供货数量/预计到货时间，现有备料承诺无法同时备齐",
                code="spare_adjust_breaks_commitments",
                details={"shortfalls": evaluation["shortfalls"]},
            )
        now_iso = _iso(utc_now())
        conn.execute(
            """
            INSERT INTO spare_batch_events
                (batch_id, kind, delta_received, expected_qty, received_qty,
                 eta, staff_id, note, created_at)
            VALUES (?, 'adjust', 0, ?, ?, ?, ?, ?, ?)
            """,
            (batch_id, data.expected_qty, row["received_qty"],
             _iso(eta) if eta else None, staff_id, data.note, now_iso),
        )
    return batch_detail(conn, batch_id)


# --------------------------------------------------------------------------- #
# 备料清单
# --------------------------------------------------------------------------- #
def _normalize_lines(raw_lines: list[Any]) -> list[MaterialLineIn]:
    normalized: list[MaterialLineIn] = []
    for raw in raw_lines:
        if isinstance(raw, MaterialLineIn):
            normalized.append(raw)
        elif isinstance(raw, dict):
            normalized.append(MaterialLineIn.model_validate(raw))
        else:
            raise ValidationFailed("备料清单每行必须是对象，包含 qty 与 accepted_part_nos")
    return normalized


def _replace_lines_in_tx(
    conn: sqlite3.Connection,
    maintenance_id: int,
    lines: list[MaterialLineIn],
) -> None:
    """调用方必须已持有 IMMEDIATE 事务并完成鉴权/状态校验。"""
    conn.execute(
        "DELETE FROM maintenance_material_lines WHERE maintenance_id = ?",
        (maintenance_id,),
    )
    conn.executemany(
        """
        INSERT INTO maintenance_material_lines
            (maintenance_id, line_no, qty, accepted_part_nos)
        VALUES (?, ?, ?, ?)
        """,
        [
            (maintenance_id, idx, line.qty, json.dumps(line.accepted_part_nos))
            for idx, line in enumerate(lines)
        ],
    )


def attach_lines_to_new_booking(
    conn: sqlite3.Connection, maintenance_id: int, raw_lines: list[Any] | None
) -> None:
    """预订事务内挂清单并做全局可行性校验；不可行则抛错，整笔预订回滚。

    调用方已在 immediate_transaction 中。
    """
    if not raw_lines:
        return
    lines = _normalize_lines(raw_lines)
    _replace_lines_in_tx(conn, maintenance_id, lines)
    evaluation = evaluate_commitments(conn)
    if not evaluation["feasible"]:
        raise Conflict(
            "预订被整笔拒绝：备料清单无法与现有未到期未开工单同时备齐",
            code="spare_commitment_infeasible",
            details={"shortfalls": evaluation["shortfalls"]},
        )


def replace_material_lines(
    conn: sqlite3.Connection,
    staff_id: int,
    maintenance_id: int,
    raw_lines: list[Any],
) -> dict[str, Any]:
    lines = _normalize_lines(raw_lines)
    with immediate_transaction(conn):
        _require_supervisor(conn, staff_id)
        order = _get_order_row(conn, maintenance_id)
        if order["status"] != "booked":
            raise Conflict(
                f"检修排期 #{maintenance_id} 状态为 {order['status']}；"
                "只有尚未开工的排期可以调整备料清单",
                code="material_list_locked_after_start",
            )
        _replace_lines_in_tx(conn, maintenance_id, lines)
        evaluation = evaluate_commitments(conn)
        if not evaluation["feasible"]:
            raise Conflict(
                "备料清单调整被整笔拒绝：新清单无法与现有未到期未开工单同时备齐",
                code="spare_commitment_infeasible",
                details={"shortfalls": evaluation["shortfalls"]},
            )
    return order_material_view(conn, maintenance_id)


# --------------------------------------------------------------------------- #
# 开工领料（在 start_maintenance 的同一事务内调用）
# --------------------------------------------------------------------------- #
def draw_for_start(
    conn: sqlite3.Connection,
    staff_id: int,
    maintenance_id: int,
    now: datetime,
) -> dict[str, Any] | None:
    """开工事务内：一次领齐本单实收备件，并保证其余有效承诺仍可兑现。

    调用方已持有 IMMEDIATE 写锁。无清单的旧单/未申报备件单返回 None，
    沿用原有开工规则；有清单但无法领齐时抛 Conflict，整个开工事务回滚，
    不消耗任何备件。

    两道校验都必须通过：

    1. **实收口径**（physical_sink）：本单 + 其余未到期未开工单全部只能
       使用批次实收余量。整体不可行时，若缺口在本单 → 没有足够实收件
       （预计到货不能用于开工）；若缺口只在别的单 → 本单领走后别人将来
       无实收件可领，两种情况都拒绝。
    2. **承诺口径**：本单只吃实收余量，其余单仍可按 ETA 规则使用未收量，
       防止本单抽走库存后别人连含未收的承诺方案都凑不出来。

    实际领料按实收口径的分配落账，保证每批扣减不超过其实收余量。
    """
    own_rows = conn.execute(
        "SELECT id FROM maintenance_material_lines WHERE maintenance_id = ? ORDER BY line_no",
        (maintenance_id,),
    ).fetchall()
    if not own_rows:
        return None

    own_line_ids = {row["id"] for row in own_rows}
    batches = _load_batches(conn)
    own_lines = _load_lines(conn)[maintenance_id]
    other_demands = _active_demands(conn, now, exclude_order_id=maintenance_id)
    all_demands = own_lines + other_demands

    # 1) 实收口径：所有需求行、所有批次汇点都只给 on-hand 容量。
    physical = _build_feasibility_flow(
        all_demands,
        batches,
        on_hand_only_lines={line["id"] for line in all_demands},
        physical_sink=True,
    )
    if not physical["feasible"]:
        own_shortfalls = [
            item for item in physical["shortfalls"]
            if item["maintenance_id"] == maintenance_id
        ]
        if own_shortfalls:
            raise Conflict(
                "不能开工：本单所需备件没有足够的实收库存（预计到货不能用于开工领料）",
                code="spares_not_physically_available",
                details={"shortfalls": own_shortfalls},
            )
        raise Conflict(
            "不能开工：本单领走实收备件后，其余检修单将没有足够实收库存兑现备料承诺",
            code="spares_cannot_cover_without_breaking_promises",
            details={"shortfalls": physical["shortfalls"]},
        )

    # 2) 承诺口径：本单 on-hand only，其余单按常规承诺容量（可含未收量）。
    promised = _build_feasibility_flow(
        all_demands, batches, on_hand_only_lines=set(own_line_ids)
    )
    if not promised["feasible"]:
        raise Conflict(
            "不能开工：领走后其余检修单的有效备料承诺将无法兑现",
            code="spares_cannot_cover_without_breaking_promises",
            details={"shortfalls": promised["shortfalls"]},
        )

    now_iso = _iso(now)
    # 领料分配取自实收口径方案，逐批扣减都不超过实收余量。
    picks = [
        alloc for alloc in physical["allocations"]
        if alloc["maintenance_id"] == maintenance_id
    ]
    conn.executemany(
        """
        INSERT INTO maintenance_material_issues
            (maintenance_id, line_id, batch_id, part_no, qty, issued_by, issued_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (maintenance_id, pick["line_id"], pick["batch_id"],
             pick["part_no"], pick["qty"], staff_id, now_iso)
            for pick in picks
        ],
    )
    return {
        "drawn": True,
        "picks": [
            {
                "line_id": pick["line_id"],
                "line_no": pick["line_no"],
                "batch_id": pick["batch_id"],
                "part_no": pick["part_no"],
                "batch_ref": pick["batch_ref"],
                "qty": pick["qty"],
            }
            for pick in picks
        ],
        "issued_at": now_iso,
    }


# --------------------------------------------------------------------------- #
# 视图
# --------------------------------------------------------------------------- #
def _batch_events(conn: sqlite3.Connection, batch_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM spare_batch_events WHERE batch_id = ? ORDER BY id",
        (batch_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _batch_issues(conn: sqlite3.Connection, batch_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT i.*, m.status AS order_status
        FROM maintenance_material_issues i
        JOIN maintenance_orders m ON m.id = i.maintenance_id
        WHERE i.batch_id = ?
        ORDER BY i.id
        """,
        (batch_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def _batch_view(
    conn: sqlite3.Connection,
    batch: dict[str, Any],
    now: datetime,
    evaluation: dict[str, Any],
) -> dict[str, Any]:
    committed = evaluation["batch_usage"].get(batch["id"], 0)
    on_hand_committed = min(committed, batch["on_hand_qty"])
    outstanding_committed = max(0, committed - batch["on_hand_qty"])
    return {
        "id": batch["id"],
        "part_no": batch["part_no"],
        "batch_ref": batch["batch_ref"],
        "expected_qty": batch["expected_qty"],
        "received_qty": batch["received_qty"],
        "outstanding_qty": batch["outstanding_qty"],
        "issued_qty": batch["issued_qty"],
        "on_hand_qty": batch["on_hand_qty"],
        "eta": batch["eta"],
        "expires_at": batch["expires_at"],
        "expired": now >= _to_utc(batch["expires_at"]),  # type: ignore[operator]
        "created_at": batch["created_at"],
        # 当前可行方案下的占用（动态计算，不是对具体单子的硬锁定）
        "committed_qty": committed,
        "committed_on_hand_qty": on_hand_committed,
        "committed_outstanding_qty": outstanding_committed,
        "available_on_hand_qty": batch["on_hand_qty"] - on_hand_committed,
        "available_total_qty": batch["on_hand_qty"] + batch["outstanding_qty"] - committed,
    }


def list_batches(
    conn: sqlite3.Connection, part_no: str | None = None
) -> dict[str, Any]:
    now = utc_now()
    evaluation = evaluate_commitments(conn, now)
    batches = _load_batches(conn)
    items = [
        _batch_view(conn, batch, now, evaluation)
        for bid, batch in sorted(batches.items())
        if part_no is None or batch["part_no"] == part_no
    ]
    return {
        "evaluated_at": evaluation["evaluated_at"],
        "commitments_feasible": evaluation["feasible"],
        "active_order_ids": evaluation["active_order_ids"],
        "batches": items,
    }


def batch_detail(conn: sqlite3.Connection, batch_id: int) -> dict[str, Any]:
    now = utc_now()
    row = _get_batch_row(conn, batch_id)
    batches = _load_batches(conn)
    evaluation = evaluate_commitments(conn, now)
    data = _batch_view(conn, batches[batch_id], now, evaluation)
    data["events"] = _batch_events(conn, batch_id)
    data["issues"] = _batch_issues(conn, batch_id)
    data["part_no"] = row["part_no"]
    return data


def list_issues(conn: sqlite3.Connection, maintenance_id: int | None = None) -> list[dict[str, Any]]:
    sql = (
        """
        SELECT i.*, l.line_no, l.accepted_part_nos,
               m.starts_at AS order_starts_at, m.ends_at AS order_ends_at,
               m.status AS order_status
        FROM maintenance_material_issues i
        JOIN maintenance_material_lines l ON l.id = i.line_id
        JOIN maintenance_orders m ON m.id = i.maintenance_id
        """
    )
    params: list[Any] = []
    if maintenance_id is not None:
        sql += " WHERE i.maintenance_id = ?"
        params.append(maintenance_id)
    sql += " ORDER BY i.id"
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def commitments_overview(conn: sqlite3.Connection) -> dict[str, Any]:
    now = utc_now()
    evaluation = evaluate_commitments(conn, now)
    lines_by_order = _load_lines(conn)
    plan_by_order: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for alloc in evaluation["allocations"]:
        plan_by_order[alloc["maintenance_id"]].append(alloc)

    orders: list[dict[str, Any]] = []
    for order_id in evaluation["active_order_ids"]:
        order = _get_order_row(conn, order_id)
        lines = []
        for line in lines_by_order.get(order_id, []):
            covered = sum(
                a["qty"] for a in plan_by_order.get(order_id, [])
                if a["line_id"] == line["id"]
            )
            lines.append(
                {
                    "line_id": line["id"],
                    "line_no": line["line_no"],
                    "qty": line["qty"],
                    "accepted_part_nos": line["accepted_part_nos"],
                    "covered_qty": covered,
                    "satisfied": covered >= line["qty"],
                    "plan": [
                        {
                            "batch_id": a["batch_id"],
                            "part_no": a["part_no"],
                            "batch_ref": a["batch_ref"],
                            "qty": a["qty"],
                        }
                        for a in plan_by_order.get(order_id, [])
                        if a["line_id"] == line["id"]
                    ],
                }
            )
        orders.append(
            {
                "maintenance_id": order_id,
                "starts_at": order["starts_at"],
                "ends_at": order["ends_at"],
                "lines": lines,
            }
        )
    return {
        "evaluated_at": evaluation["evaluated_at"],
        "feasible": evaluation["feasible"],
        "total_demand": evaluation["total_demand"],
        "total_flow": evaluation["total_flow"],
        "active_order_ids": evaluation["active_order_ids"],
        "shortfalls": evaluation["shortfalls"],
        "orders": orders,
        "note": "方案按当前数据动态求解，未对具体批次做硬锁定；任何写入都会重新评估。",
    }


def order_material_view(conn: sqlite3.Connection, maintenance_id: int) -> dict[str, Any]:
    _get_order_row(conn, maintenance_id)  # 不存在则 404
    now = utc_now()
    rows = conn.execute(
        "SELECT * FROM maintenance_material_lines WHERE maintenance_id = ? ORDER BY line_no",
        (maintenance_id,),
    ).fetchall()
    issues = list_issues(conn, maintenance_id)
    evaluation = evaluate_commitments(conn, now)
    plan_by_line: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for alloc in evaluation["allocations"]:
        if alloc["maintenance_id"] == maintenance_id:
            plan_by_line[alloc["line_id"]].append(alloc)

    lines = []
    for row in rows:
        part_nos = json.loads(row["accepted_part_nos"])
        issued_qty = sum(
            item["qty"] for item in issues if item["line_id"] == row["id"]
        )
        lines.append(
            {
                "line_id": row["id"],
                "line_no": row["line_no"],
                "qty": row["qty"],
                "accepted_part_nos": part_nos,
                "committed_plan": [
                    {
                        "batch_id": a["batch_id"],
                        "part_no": a["part_no"],
                        "batch_ref": a["batch_ref"],
                        "qty": a["qty"],
                    }
                    for a in plan_by_line.get(row["id"], [])
                ],
                "issued_qty": issued_qty,
                "fully_issued": issued_qty >= row["qty"],
            }
        )

    active = maintenance_id in evaluation["active_order_ids"]
    return {
        "maintenance_id": maintenance_id,
        "has_material_list": bool(rows),
        "occupies_quota": active,
        "quota_note": (
            "未到期且未开工，当前占备料额度"
            if active
            else "已取消/已开工/到期未开工，不占备料额度（或清单为空）"
        ),
        "lines": lines,
        "issues": issues,
    }


# 别名，贴近不同调用习惯
register_spare_batch = register_batch
receive_spare_batch = receive_batch
adjust_spare_batch = adjust_batch
set_material_lines = replace_material_lines
material_commitments = commitments_overview
