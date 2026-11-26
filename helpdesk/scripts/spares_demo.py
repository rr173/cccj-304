"""检修备料端到端可复跑示例（不接外部采购或仓库系统）。

主线
====

1. 主管登记两个备件批次（料号 / 预计数量 / UTC 到货时间 / 失效时间），
   分批实收，并演示“实收不能超出未收数量”“调整不能改动已实收事实”。
2. 两笔检修预订各附备料清单：
   - 单 A（边缘成员 edge-1）只接受料号 P-A，离不开批次 B1；
   - 单 B（应用成员 app-1）同时接受 P-A / P-B，**本来也可以领用 B1**。
3. 全局承诺视图展示：同一件料不许给两份需求；方案动态求解、不硬锁批次。
4. **核心场景**：单 B 开工一次领齐实收件时，求解器主动避开单 A 离不开的
   B1，改从 B2 领料；B1 一件未动，单 A 的承诺仍可兑现。
5. 只有预计到货、没有实收库存的单不能开工，拒绝不消耗任何料。
6. 取消的单不再占额度；恢复确认不退回已领用耗材；重启后实际领料仍可查。

每次运行都重置 runtime/spares-demo.db。

运行：python scripts/spares_demo.py
"""
from __future__ import annotations

import json
import pathlib
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import database, seed  # noqa: E402
from app.main import app  # noqa: E402

SUPERVISOR = 1
EDGE_1, APP_1, APP_2 = 1, 4, 5


def banner(title: str) -> None:
    print("\n" + "=" * 84)
    print(f"  {title}")
    print("=" * 84)


def show(label: str, data) -> None:
    print(f"-- {label}")
    print(json.dumps(data, ensure_ascii=False, indent=2))


def iso(dt: datetime) -> str:
    return dt.isoformat()


def main() -> None:
    demo_db = (
        pathlib.Path(__file__).resolve().parent.parent
        / "runtime"
        / "spares-demo.db"
    )
    database.DB_PATH = demo_db
    seed.seed(str(demo_db), reset=True)

    with TestClient(app) as client:
        def request(method: str, path: str, **kwargs):
            headers = kwargs.pop("headers", {})
            headers["X-Staff-Id"] = str(SUPERVISOR)
            return client.request(method, path, headers=headers, **kwargs)

        def must_ok(resp, context: str):
            if resp.status_code >= 400:
                raise AssertionError(f"{context} -> {resp.status_code}: {resp.text}")
            return resp.json()

        now = datetime.now(timezone.utc)
        active_window = {
            "starts_at": iso(now - timedelta(minutes=5)),
            "ends_at": iso(now + timedelta(hours=2)),
        }
        future_window = {
            "starts_at": iso(now + timedelta(hours=3)),
            "ends_at": iso(now + timedelta(hours=4)),
        }
        expiry = iso(now + timedelta(days=30))

        # ------------------------------------------------------------ 1. 批次
        banner("1. 登记备件批次：料号、预计数量、UTC 到货时间与失效时间")
        b1 = must_ok(
            request(
                "POST",
                "/spare-batches",
                json={
                    "part_no": "P-A",
                    "batch_ref": "B1",
                    "expected_qty": 2,
                    "eta": iso(now - timedelta(minutes=10)),
                    "expires_at": expiry,
                    "note": "P-A 首批，只有单 A 的清单接受",
                },
            ),
            "登记 B1",
        )
        b2 = must_ok(
            request(
                "POST",
                "/spare-batches",
                json={
                    "part_no": "P-B",
                    "batch_ref": "B2",
                    "expected_qty": 5,
                    "eta": iso(now - timedelta(minutes=10)),
                    "expires_at": expiry,
                },
            ),
            "登记 B2",
        )
        show(
            "批次初始数量（expected=2/5，received=0，未收量见 outstanding_qty）",
            [
                {
                    "id": b["id"],
                    "part_no": b["part_no"],
                    "batch_ref": b["batch_ref"],
                    "expected_qty": b["expected_qty"],
                    "received_qty": b["received_qty"],
                    "outstanding_qty": b["outstanding_qty"],
                    "on_hand_qty": b["on_hand_qty"],
                }
                for b in (b1, b2)
            ],
        )

        banner("2. 分批实收：可部分实收，但实收不能超出未收数量")
        must_ok(request("POST", f"/spare-batches/{b2['id']}/receive",
                        json={"received_qty": 3, "note": "首批先到 3 件"}),
                "B2 部分实收 3 件")
        must_ok(request("POST", f"/spare-batches/{b1['id']}/receive",
                        json={"received_qty": 2}),
                "B1 全部实收 2 件")
        over = request(
            "POST", f"/spare-batches/{b1['id']}/receive", json={"received_qty": 1}
        )
        print(f"-- B1 再实收 1 件 -> HTTP {over.status_code} code={over.json()['code']}")
        print("   （未收已为 0，整笔拒绝，已实收事实不变）")

        banner("3. 调整未收部分：只能改预计数量与 ETA，不能动已实收")
        adjusted = must_ok(
            request(
                "POST",
                f"/spare-batches/{b2['id']}/adjust",
                json={
                    "expected_qty": 5,
                    "eta": iso(now + timedelta(minutes=45)),
                    "note": "剩余 2 件延后到货",
                },
            ),
            "B2 调整 ETA",
        )
        show(
            "调整后（received_qty 仍为 3，未收 2 件挂新 ETA）",
            {
                "expected_qty": adjusted["expected_qty"],
                "received_qty": adjusted["received_qty"],
                "outstanding_qty": adjusted["outstanding_qty"],
                "eta": adjusted["eta"],
                "events": [e["kind"] for e in adjusted["events"]],
            },
        )

        # ------------------------------------------------------------ 4. 预订
        banner("4. 两笔检修预订附备料清单（每行写件数与可接受料号）")
        order_a = must_ok(
            request(
                "POST",
                "/maintenances",
                json={
                    "member_ids": [EDGE_1],
                    **active_window,
                    "note": "单 A：只认 P-A，离不开 B1",
                    "material_lines": [
                        {"qty": 2, "accepted_part_nos": ["P-A"]}
                    ],
                },
            ),
            "预订单 A",
        )
        order_b = must_ok(
            request(
                "POST",
                "/maintenances",
                json={
                    "member_ids": [APP_1],
                    **active_window,
                    "note": "单 B：P-A/P-B 都接受，本可以去抢 B1",
                    "material_lines": [
                        {"qty": 3, "accepted_part_nos": ["P-A", "P-B"]}
                    ],
                },
            ),
            "预订单 B",
        )
        print(f"-- 单 A id={order_a['id']}，单 B id={order_b['id']}，均 booked")

        commitments = must_ok(request("GET", "/material-commitments"), "承诺视图")
        show(
            "全局备料承诺（动态可行方案，未对具体批次硬锁定）",
            {
                "feasible": commitments["feasible"],
                "orders": [
                    {
                        "maintenance_id": o["maintenance_id"],
                        "window": [o["starts_at"], o["ends_at"]],
                        "lines": [
                            {
                                "line_no": ln["line_no"],
                                "qty": ln["qty"],
                                "accepted_part_nos": ln["accepted_part_nos"],
                                "plan": ln["plan"],
                            }
                            for ln in o["lines"]
                        ],
                    }
                    for o in commitments["orders"]
                ],
            },
        )

        # ------------------------------------------------- 5. 核心：避让场景
        banner("5. 核心场景：单 B 开工领料，必须避开单 A 离不开的 B1")
        started_b = must_ok(
            request("POST", f"/maintenances/{order_b['id']}/start"),
            "单 B 开工",
        )
        picks_b = started_b["material_draw"]["picks"]
        show(
            "单 B 的实际领料明细（按清单行 × 批次落账）",
            picks_b,
        )
        assert all(p["batch_ref"] != "B1" for p in picks_b), "领料方案碰到了 B1！"
        b1_view = must_ok(request("GET", f"/spare-batches/{b1['id']}"), "查 B1")
        show(
            "B1 库存（一件未动，完整留给单 A）",
            {
                "received_qty": b1_view["received_qty"],
                "issued_qty": b1_view["issued_qty"],
                "on_hand_qty": b1_view["on_hand_qty"],
            },
        )
        remaining = must_ok(request("GET", "/material-commitments"), "剩余承诺")
        print(f"-- 单 B 开工后剩余占额度单：{remaining['active_order_ids']}（单 A 仍在）")
        print(f"-- 剩余承诺可行：{remaining['feasible']}")

        # 单 A 随后也能开工，领走留给它的 B1
        started_a = must_ok(
            request("POST", f"/maintenances/{order_a['id']}/start"),
            "单 A 开工",
        )
        show("单 A 的实际领料（B1 两件）", started_a["material_draw"]["picks"])

        # 重复申请开工不再次扣料
        replay = must_ok(
            request("POST", f"/maintenances/{order_a['id']}/start"), "重复开工"
        )
        assert "material_draw" not in replay
        issue_count = len(must_ok(request("GET", "/material-issues"), "领料列表"))
        print(f"-- 重复开工幂等，material_issues 仍为 {issue_count} 行，未重复扣料")

        # 恢复确认不退回耗材
        must_ok(
            request(
                "POST",
                f"/maintenances/{order_a['id']}/members/{EDGE_1}/confirm",
                json={"note": "恢复确认"},
            ),
            "单 A 恢复确认",
        )
        b1_after = must_ok(request("GET", f"/spare-batches/{b1['id']}"), "再查 B1")
        print(
            "-- 恢复确认后 B1 已领用量不变："
            f"issued_qty={b1_after['issued_qty']} on_hand_qty={b1_after['on_hand_qty']}"
        )

        # ------------------------------------------------- 6. 预计到货不可开工
        banner("6. 只有预计到货、没有实收库存时不能开工，且不消耗任何料")
        b3 = must_ok(
            request(
                "POST",
                "/spare-batches",
                json={
                    "part_no": "P-C",
                    "batch_ref": "B3",
                    "expected_qty": 2,
                    "eta": iso(now + timedelta(minutes=20)),
                    "expires_at": expiry,
                },
            ),
            "登记 B3（未收）",
        )
        order_c = must_ok(
            request(
                "POST",
                "/maintenances",
                json={
                    "member_ids": [APP_2],
                    **future_window,
                    "material_lines": [
                        {"qty": 2, "accepted_part_nos": ["P-C"]}
                    ],
                },
            ),
            "预订单 C（承诺靠预计到货成立）",
        )
        # 把窗口挪到当前，使现场许可条件满足，只剩备件条件拦截
        conn = database.get_connection(demo_db)
        try:
            conn.execute(
                "UPDATE maintenance_orders SET starts_at=?, ends_at=? WHERE id=?",
                (active_window["starts_at"], active_window["ends_at"], order_c["id"]),
            )
        finally:
            conn.close()
        rejected = request("POST", f"/maintenances/{order_c['id']}/start")
        print(f"-- 单 C 开工 -> HTTP {rejected.status_code} code={rejected.json()['code']}")
        assert rejected.status_code == 409
        c_view = must_ok(request("GET", f"/maintenances/{order_c['id']}"), "查单 C")
        print(f"-- 单 C 状态仍为 {c_view['status']}，material-issues 无新增")
        b3_view = must_ok(request("GET", f"/spare-batches/{b3['id']}"), "查 B3")
        assert b3_view["issued_qty"] == 0

        # 取消后不再占额度
        must_ok(
            request("POST", f"/maintenances/{order_c['id']}/cancel", json={}),
            "取消单 C",
        )
        overview = must_ok(request("GET", "/material-commitments"), "承诺总览")
        print(f"-- 取消后占额度单：{overview['active_order_ids']}（单 C 已退出）")

        # ------------------------------------------------- 7. 重启可查
        banner("7. 重启后实际领料明细仍可查")
        database.init_db(demo_db)  # 仅建表，无自动释放/回退
        issues = must_ok(request("GET", "/material-issues"), "重启后查领料")
        show(
            "持久化的实际领料（逐行逐批）",
            [
                {
                    "maintenance_id": i["maintenance_id"],
                    "line_no": i["line_no"],
                    "batch_id": i["batch_id"],
                    "part_no": i["part_no"],
                    "qty": i["qty"],
                }
                for i in issues
            ],
        )

        print("\n演示完成。可复跑数据库已重置：", demo_db)


if __name__ == "__main__":
    main()
