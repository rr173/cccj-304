"""移动分组、摘要、结案的权限与副作用。"""
from __future__ import annotations

from tests.conftest import NET_GROUP, QIAN, SUN, SUPERVISOR, SYS_GROUP, ZHAO, h


def _open_report(client, ref: str = "E-2001", group: int = NET_GROUP):
    return client.post(
        "/reports",
        json={
            "source": "local-monitor",
            "event_ref": ref,
            "content": "核心交换机端口抖动",
            "group_id": group,
        },
    ).json()["report"]


def test_supervisor_moves_open_report_without_changing_owner(client):
    report = _open_report(client, "E-2001")
    assert report["group_id"] == NET_GROUP and report["owner_id"] == ZHAO

    r = client.post(
        f"/reports/{report['id']}/move",
        json={"group_id": SYS_GROUP},
        headers=h(SUPERVISOR),
    )
    assert r.status_code == 200
    moved = r.json()
    assert moved["group_id"] == SYS_GROUP
    assert moved["owner_id"] == ZHAO  # 移动到另一组 ≠ 有人接手

    # 组视图：新组看得到，旧组看不到
    assert all(
        x["id"] != report["id"] for x in client.get("/reports", params={"group_id": NET_GROUP}).json()["open_reports"]
    )
    sys_view = client.get("/reports", params={"group_id": SYS_GROUP}).json()["open_reports"]
    assert any(x["id"] == report["id"] for x in sys_view)

    # 个人视图：原负责人仍实际承担，且能看到当前所在组
    mine = client.get("/reports/mine", headers=h(ZHAO)).json()
    ids = [x["id"] for x in mine["open_reports"]]
    assert report["id"] in ids
    assert any(g["id"] == SYS_GROUP for g in mine["current_groups"])


def test_non_supervisor_cannot_move(client):
    report = _open_report(client, "E-2002")
    r = client.post(
        f"/reports/{report['id']}/move",
        json={"group_id": SYS_GROUP},
        headers=h(ZHAO),
    )
    assert r.status_code == 403


def test_cannot_move_closed_report(client):
    report = _open_report(client, "E-2003")
    client.post(f"/reports/{report['id']}/close", json={"note": "处理完毕"}, headers=h(ZHAO))
    r = client.post(
        f"/reports/{report['id']}/move",
        json={"group_id": SYS_GROUP},
        headers=h(SUPERVISOR),
    )
    assert r.status_code == 409


def test_summary_and_close_require_current_owner(client):
    report = _open_report(client, "E-2004")
    # 同组其他人、主管都不能写摘要
    assert client.post(
        f"/reports/{report['id']}/summary", json={"note": "尝试代写"}, headers=h(QIAN)
    ).status_code == 403
    assert client.post(
        f"/reports/{report['id']}/summary", json={"note": "主管代写"}, headers=h(SUPERVISOR)
    ).status_code == 403

    r = client.post(
        f"/reports/{report['id']}/summary",
        json={"note": "已重启端口，观察中"},
        headers=h(ZHAO),
    )
    assert r.status_code == 200 and r.json()["summary"] == "已重启端口，观察中"

    r = client.post(
        f"/reports/{report['id']}/close",
        json={"note": "链路恢复，结案"},
        headers=h(ZHAO),
    )
    assert r.status_code == 200 and r.json()["status"] == "closed"

    # 已结案不能再写摘要 / 再结案
    assert client.post(
        f"/reports/{report['id']}/summary", json={"note": "x"}, headers=h(ZHAO)
    ).status_code == 409

    detail = client.get(f"/reports/{report['id']}").json()
    kinds = [n["kind"] for n in detail["notes"]]
    assert kinds == ["summary", "closure"]
    # 结案后不再出现在任何未结视图
    assert all(x["id"] != report["id"] for x in client.get("/reports").json()["open_reports"])
    assert all(
        x["id"] != report["id"] for x in client.get("/reports/mine", headers=h(ZHAO)).json()["open_reports"]
    )
