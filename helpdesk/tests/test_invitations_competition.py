"""重叠邀请的真实竞争、交还原负责人仍拒绝、并发接受与跨组移动。"""
from __future__ import annotations

import threading

from app import database, service
from tests.conftest import NET_GROUP, QIAN, SUN, SUPERVISOR, SYS_GROUP, ZHAO, h


def _open_report(client, ref: str, content: str = "存储阵列告警"):
    return client.post(
        "/reports",
        json={
            "source": "local-monitor",
            "event_ref": ref,
            "content": content,
            "group_id": NET_GROUP,  # 新报告归网络组接收人赵衡
        },
    ).json()["report"]


def _invite(client, to_owner: int, ids: list[int], actor=ZHAO):
    return client.post(
        "/invitations",
        json={"to_owner_id": to_owner, "report_ids": ids},
        headers=h(actor),
    ).json()


def test_same_report_sits_in_two_pending_invitations(client):
    r1 = _open_report(client, "E-4001")
    inv_a = _invite(client, SUN, [r1["id"]])
    inv_b = _invite(client, QIAN, [r1["id"]])
    assert inv_a["status"] == inv_b["status"] == "pending"
    sent = client.get("/invitations/sent", headers=h(ZHAO)).json()
    assert {i["id"] for i in sent} == {inv_a["id"], inv_b["id"]}
    # 邀请挂起不改变责任
    assert client.get(f"/reports/{r1['id']}").json()["owner_id"] == ZHAO


def test_overlapping_invitations_first_accept_wins_other_fully_rejected(client):
    r1 = _open_report(client, "E-4002", "共享报告")
    r2 = _open_report(client, "E-4003", "仅给孙澈")
    r3 = _open_report(client, "E-4004", "仅给钱雯")
    inv_a = _invite(client, SUN, [r1["id"], r2["id"]])
    inv_b = _invite(client, QIAN, [r1["id"], r3["id"]])

    # 孙澈先接受 A：r1、r2 归孙澈
    out_a = client.post(
        f"/invitations/{inv_a['id']}/respond", json={"accept": True}, headers=h(SUN)
    ).json()
    assert out_a["outcome"]["accepted_ids"] == [r1["id"], r2["id"]]

    # 钱雯再接受 B：r1 在邀请发出后已交给别人 -> 整个剩余移交拒绝
    out_b = client.post(
        f"/invitations/{inv_b['id']}/respond", json={"accept": True}, headers=h(QIAN)
    ).json()
    assert out_b["status"] == "rejected"
    assert out_b["outcome"]["rejected_ids"] == [r1["id"], r3["id"]]
    assert out_b["outcome"]["accepted_ids"] == []
    assert out_b["outcome"]["skipped_ids"] == []

    # 责任归属：r1/r2 -> 孙澈；r3 仍在赵衡名下，没有流到钱雯
    assert client.get(f"/reports/{r1['id']}").json()["owner_id"] == SUN
    assert client.get(f"/reports/{r2['id']}").json()["owner_id"] == SUN
    assert client.get(f"/reports/{r3['id']}").json()["owner_id"] == ZHAO


def test_handed_away_and_back_still_rejects_whole_remaining(client):
    r1 = _open_report(client, "E-4005", "会被交回的报告")
    r2 = _open_report(client, "E-4006", "连带受影响的报告")
    original = _invite(client, SUN, [r1["id"], r2["id"]])

    # 赵衡通过第二份邀请把 r1 给钱雯，钱雯接受
    detour = _invite(client, QIAN, [r1["id"]])
    client.post(f"/invitations/{detour['id']}/respond", json={"accept": True}, headers=h(QIAN))
    assert client.get(f"/reports/{r1['id']}").json()["owner_id"] == QIAN

    # 钱雯再把 r1 交回赵衡
    back = client.post(
        "/invitations",
        json={"to_owner_id": ZHAO, "report_ids": [r1["id"]]},
        headers=h(QIAN),
    ).json()
    client.post(f"/invitations/{back['id']}/respond", json={"accept": True}, headers=h(ZHAO))
    assert client.get(f"/reports/{r1['id']}").json()["owner_id"] == ZHAO

    # 孙澈此时接受原始邀请：即使 r1 已交还原负责人，整个剩余移交仍必须拒绝
    out = client.post(
        f"/invitations/{original['id']}/respond", json={"accept": True}, headers=h(SUN)
    ).json()
    assert out["status"] == "rejected"
    assert out["outcome"]["rejected_ids"] == [r1["id"], r2["id"]]
    assert client.get(f"/reports/{r1['id']}").json()["owner_id"] == ZHAO
    assert client.get(f"/reports/{r2['id']}").json()["owner_id"] == ZHAO


def test_new_reports_during_pending_stay_with_original_owner(client):
    r1 = _open_report(client, "E-4007", "邀请内的报告")
    inv = _invite(client, SUN, [r1["id"]])

    # 等待期间新进来的报告仍归原负责人（赵衡是网络组接收人）
    r2 = _open_report(client, "E-4008", "等待期间新来的报告")
    assert client.get(f"/reports/{r2['id']}").json()["owner_id"] == ZHAO

    out = client.post(
        f"/invitations/{inv['id']}/respond", json={"accept": True}, headers=h(SUN)
    ).json()
    assert out["outcome"]["accepted_ids"] == [r1["id"]]
    assert client.get(f"/reports/{r1['id']}").json()["owner_id"] == SUN
    assert client.get(f"/reports/{r2['id']}").json()["owner_id"] == ZHAO


def test_concurrent_overlapping_acceptances_are_serialized(tmp_db, client):
    """两个重叠邀请被各自受邀人同时接受：IMMEDIATE 事务串行化，恰好一个成功。"""
    r1 = _open_report(client, "E-4009", "竞争标的")
    r2 = _open_report(client, "E-4010", "A 独有")
    r3 = _open_report(client, "E-4011", "B 独有")
    inv_a = _invite(client, SUN, [r1["id"], r2["id"]])
    inv_b = _invite(client, QIAN, [r1["id"], r3["id"]])

    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def worker(staff_id: int, inv_id: int):
        conn = database.get_connection(tmp_db)
        try:
            barrier.wait()
            service.respond_invitation(conn, staff_id, inv_id, True)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    t1 = threading.Thread(target=worker, args=(SUN, inv_a["id"]))
    t2 = threading.Thread(target=worker, args=(QIAN, inv_b["id"]))
    t1.start(); t2.start()
    t1.join(); t2.join()
    assert errors == []

    a = client.get(f"/invitations/{inv_a['id']}", headers=h(SUN)).json()
    b = client.get(f"/invitations/{inv_b['id']}", headers=h(QIAN)).json()
    statuses = sorted([a["status"], b["status"]])
    assert statuses == ["accepted", "rejected"]

    winner, loser = (a, b) if a["status"] == "accepted" else (b, a)
    # 输家的全部未结案条目都被列为 rejected，不会有部分移交
    assert loser["outcome"]["accepted_ids"] == []
    assert set(loser["outcome"]["rejected_ids"]) == {
        it["report_id"] for it in loser["items"]
    }
    # r1 只能有一个新主人
    r1_owner = client.get(f"/reports/{r1['id']}").json()["owner_id"]
    assert r1_owner in (SUN, QIAN)
    if winner["id"] == inv_a["id"]:
        assert r1_owner == SUN
        assert client.get(f"/reports/{r2['id']}").json()["owner_id"] == SUN
        assert client.get(f"/reports/{r3['id']}").json()["owner_id"] == ZHAO
    else:
        assert r1_owner == QIAN
        assert client.get(f"/reports/{r3['id']}").json()["owner_id"] == QIAN
        assert client.get(f"/reports/{r2['id']}").json()["owner_id"] == ZHAO


def test_group_move_after_transfer_keeps_new_owner_responsible(client):
    r1 = _open_report(client, "E-4012")
    inv = _invite(client, SUN, [r1["id"]])
    client.post(f"/invitations/{inv['id']}/respond", json={"accept": True}, headers=h(SUN))

    # 主管把已归孙澈的报告移到系统组
    moved = client.post(
        f"/reports/{r1['id']}/move",
        json={"group_id": SYS_GROUP},
        headers=h(SUPERVISOR),
    ).json()
    assert moved["group_id"] == SYS_GROUP
    assert moved["owner_id"] == SUN  # 移动组不改变负责人

    # 系统组视图看得到它，但实际承担人仍是孙澈；孙澈能在自己的未结案件里看到
    sys_view = client.get("/reports", params={"group_id": SYS_GROUP}).json()["open_reports"]
    assert any(x["id"] == r1["id"] and x["owner_id"] == SUN for x in sys_view)
    mine = client.get("/reports/mine", headers=h(SUN)).json()
    assert any(x["id"] == r1["id"] for x in mine["open_reports"])
    # 孙澈可以正常结案
    assert client.post(
        f"/reports/{r1['id']}/close", json={"note": "跨组后由实际负责人结案"}, headers=h(SUN)
    ).status_code == 200
