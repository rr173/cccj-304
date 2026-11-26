"""检修许可端到端可复跑示例（不接真实设备或外部监控）。

主线：
  1. 预订 1 个边缘池成员：3 台最低 2 在线，预订成功，状态仅为 booked。
  2. 另一成员已有未结报障；现场申请开工时，故障 + 本次停用导致只剩 1 台在线，
     整笔开工被拒绝，排期仍为 booked。
  3. 报障结案后故障影响消除，再申请开工成功。
  4. 主管逐个确认恢复；最后一个成员确认后排期 completed。
  5. 另用一个 2 秒窗口演示：窗口过期不会自动释放未确认成员，
     新排期会因“其他检修仍在占用”无法开工，人工确认后才放行。

每次运行都重置 runtime/maintenance-demo.db。

运行：python scripts/maintenance_demo.py
"""
from __future__ import annotations

import json
import pathlib
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import database, seed  # noqa: E402
from app.main import app  # noqa: E402

SUPERVISOR, ZHAO = 1, 2
EDGE_1, EDGE_2 = 1, 2
APP_1 = 4


def banner(title: str) -> None:
    print("\n" + "=" * 80)
    print(f"  {title}")
    print("=" * 80)


def show(label: str, data) -> None:
    print(f"-- {label}")
    print(json.dumps(data, ensure_ascii=False, indent=2))


def iso(dt: datetime) -> str:
    return dt.isoformat()


def main() -> None:
    demo_db = (
        pathlib.Path(__file__).resolve().parent.parent
        / "runtime"
        / "maintenance-demo.db"
    )
    database.DB_PATH = demo_db
    seed.seed(str(demo_db), reset=True)

    with TestClient(app) as client:
        def request(method: str, path: str, actor: int | None = SUPERVISOR, **kwargs):
            headers = kwargs.pop("headers", {})
            if actor is not None:
                headers["X-Staff-Id"] = str(actor)
            return client.request(method, path, headers=headers, **kwargs)

        def must_ok(resp, context: str):
            if resp.status_code >= 400:
                raise AssertionError(f"{context} -> {resp.status_code}: {resp.text}")
            return resp.json()

        # ----------------------------------------------------------- 主场景
        banner("1. 预订窗口成功：排期成功 ≠ 已获准停用机器")
        now = datetime.now(timezone.utc)
        booking_resp = request(
            "POST",
            "/maintenances",
            json={
                "member_ids": [EDGE_1],
                "starts_at": iso(now - timedelta(minutes=5)),
                "ends_at": iso(now + timedelta(hours=2)),
                "note": "更换 edge-1 电源模块",
            },
        )
        booking = must_ok(booking_resp, "预订 edge-1")
        show(
            "预订结果（status=booked；can_start 目前只表示现场预检）",
            {
                "id": booking["id"],
                "status": booking["status"],
                "status_label": booking["status_label"],
                "member_ids": booking["member_ids"],
                "window": booking["window"],
            },
        )

        banner("2. 一份未结报障登记为 edge-2 的停机依据")
        report = must_ok(
            request(
                "POST",
                "/reports",
                actor=None,
                json={
                    "source": "local-demo",
                    "event_ref": "HW-EDGE-2-POWER",
                    "content": "edge-2 电源模块告警，当前离线待修",
                    "group_id": 1,
                },
            ),
            "接入报障",
        )["report"]
        basis = must_ok(
            request(
                "POST",
                "/fault-bases",
                json={"report_id": report["id"], "member_id": EDGE_2},
            ),
            "登记停机依据",
        )
        show(
            "报障依据（一份报障只指向一个成员；未结时视为故障离线）",
            {
                "basis_id": basis["basis"]["id"],
                "report_id": basis["basis"]["report_id"],
                "member_id": basis["basis"]["member_id"],
                "active": basis["basis"]["active"],
            },
        )

        banner("3. 现场申请开工：故障 + 本次拟停用导致冗余不足，整笔拒绝")
        rejected = request("POST", f"/maintenances/{booking['id']}/start")
        print(f"-- POST /maintenances/{booking['id']}/start -> HTTP {rejected.status_code}")
        rejected_body = rejected.json()
        show(
            "拒绝原因（同一成员只扣一次；这里影响 edge 池）",
            {
                "code": rejected_body.get("code"),
                "detail": rejected_body.get("detail"),
                "blockers": rejected_body["details"]["assessment"]["blockers"],
            },
        )
        still_booked = must_ok(
            request("GET", f"/maintenances/{booking['id']}"), "查询排期"
        )
        print(f"-- 排期状态仍为：{still_booked['status']}（没有部分开工或部分占用）")
        edge2 = must_ok(request("GET", f"/members/{EDGE_2}/availability"), "edge-2 可用性")
        show(
            "edge-2 仍不可用的原因",
            [
                {"code": r["code"], "report_id": r.get("report_id"), "message": r["message"]}
                for r in edge2["unavailable_reasons"]
            ],
        )

        banner("4. 报障结案，条件恢复后重新申请开工")
        closed = must_ok(
            request(
                "POST",
                f"/reports/{report['id']}/close",
                actor=ZHAO,
                json={"note": "edge-2 电源已恢复"},
            ),
            "负责人结案",
        )
        print(f"-- 报障状态：{closed['status']}（只消除此案影响，不删除依据登记）")
        edge2 = must_ok(request("GET", f"/members/{EDGE_2}/availability"), "edge-2 可用性")
        print(f"-- edge-2 available={edge2['available']}")

        started = must_ok(
            request("POST", f"/maintenances/{booking['id']}/start"),
            "条件恢复后开工",
        )
        show(
            "开工成功（status=in_progress，edge-1 现在被本许可占用）",
            {
                "id": started["id"],
                "status": started["status"],
                "started_at": started["started_at"],
                "combined_offline_member_ids": started["start_assessment"][
                    "combined_offline_member_ids"
                ],
            },
        )

        banner("5. 主管确认 edge-1 恢复，整笔许可完成")
        completed = must_ok(
            request(
                "POST",
                f"/maintenances/{booking['id']}/members/{EDGE_1}/confirm",
                json={"note": "电源更换完成，流量与健康检查恢复"},
            ),
            "确认恢复",
        )
        show(
            "确认结果",
            {
                "status": completed["status"],
                "progress": completed["confirmation_progress"],
            },
        )
        basis_view = must_ok(request("GET", "/fault-bases"), "依据列表")
        show(
            "独立报障依据仍保留，但因报告已结案而 active=false",
            [
                {
                    "id": b["id"],
                    "report_id": b["report_id"],
                    "member_id": b["member_id"],
                    "report_status": b["report_status"],
                    "active": b["active"],
                }
                for b in basis_view
            ],
        )

        # ----------------------------------------------------------- 过期占用
        banner("6. 窗口过期不自动释放：新排期仍不能取得未确认成员")
        short_now = datetime.now(timezone.utc)
        short_order = must_ok(
            request(
                "POST",
                "/maintenances",
                json={
                    "member_ids": [APP_1],
                    "starts_at": iso(short_now - timedelta(seconds=1)),
                    "ends_at": iso(short_now + timedelta(seconds=2)),
                },
            ),
            "预订短窗口",
        )
        must_ok(
            request("POST", f"/maintenances/{short_order['id']}/start"),
            "短窗口开工",
        )
        print("-- 已开工；等待 2.5 秒越过原窗口终点 ...")
        time.sleep(2.5)
        expired_view = must_ok(
            request("GET", f"/maintenances/{short_order['id']}"), "查询过期排期"
        )
        print(
            f"-- 窗口已过 window_expired={expired_view['window_expired']}，"
            f"状态仍为 {expired_view['status']}，未确认成员不释放"
        )

        # 新窗口起点正好等于旧窗口终点：半开区间端点不重叠。
        successor = must_ok(
            request(
                "POST",
                "/maintenances",
                json={
                    "member_ids": [APP_1],
                    "starts_at": expired_view["ends_at"],
                    "ends_at": iso(datetime.now(timezone.utc) + timedelta(hours=2)),
                },
            ),
            "预订后续窗口",
        )
        blocked = request("POST", f"/maintenances/{successor['id']}/start")
        print(f"-- 未确认前新许可开工 -> HTTP {blocked.status_code}")
        print(
            "   blockers:",
            [b["code"] for b in blocked.json()["details"]["assessment"]["blockers"]],
        )

        must_ok(
            request(
                "POST",
                f"/maintenances/{short_order['id']}/members/{APP_1}/confirm",
                json={"note": "旧检修实际完成并恢复"},
            ),
            "确认旧检修成员",
        )
        successor_started = must_ok(
            request("POST", f"/maintenances/{successor['id']}/start"),
            "旧许可释放后新许可开工",
        )
        print(f"-- 人工确认后新许可开工 -> status={successor_started['status']}")
        must_ok(
            request(
                "POST",
                f"/maintenances/{successor['id']}/members/{APP_1}/confirm",
                json={"note": "后续检修完成"},
            ),
            "确认新检修",
        )

        print("\n演示完成。可复跑数据库已重置：", demo_db)


if __name__ == "__main__":
    main()
