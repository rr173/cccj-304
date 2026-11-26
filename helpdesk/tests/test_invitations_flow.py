"""移交邀请：创建条件、快照冻结、接受/拒绝、幂等结果。"""
from __future__ import annotations

from tests.conftest import NET_GROUP, QIAN, SUN, SUPERVISOR, SYS_GROUP, ZHAO, h


def _open_report(client, ref: str, content: str = "机房空调告警", owner=ZHAO):
    # 网络组接收人是赵衡；系统组新报告归钱雯
    group = NET_GROUP if owner == ZHAO else SYS_GROUP
    return client.post(
        "/reports",
        json={
            "source": "local-monitor",
            "event_ref": ref,
            "content": content,
            "group_id": group,
        },
    ).json()["report"]


def _invite(client, to_owner: int, ids: list[int], actor=ZHAO):
    return client.post(
        "/invitations",
        json={"to_owner_id": to_owner, "report_ids": ids},
        headers=h(actor),
    )


def test_create_invitation_rules(client):
    r1 = _open_report(client, "E-3001")
    # 非负责人不能发起
    assert _invite(client, SUN, [r1["id"]], actor=QIAN).status_code == 403
    # 不能邀请自己
    assert _invite(client, ZHAO, [r1["id"]]).status_code == 422
    # 重复编号
    assert _invite(client, SUN, [r1["id"], r1["id"]]).status_code == 422
    # 不存在的报告
    assert _invite(client, SUN, [99999]).status_code == 404

    ok = _invite(client, SUN, [r1["id"]])
    assert ok.status_code == 200
    body = ok.json()
    assert body["status"] == "pending"
    assert body["items"][0]["report_id"] == r1["id"]
    assert body["items"][0]["snapshot_status"] == "open"


def test_snapshot_summary_is_frozen_and_still_shown_after_live_update(client):
    r1 = _open_report(client, "E-3002")
    client.post(
        f"/reports/{r1['id']}/summary",
        json={"note": "初判：压缩机故障"},
        headers=h(ZHAO),
    )
    inv = _invite(client, SUN, [r1["id"]]).json()
    assert inv["items"][0]["snapshot_summary"] == "初判：压缩机故障"

    # 邀请发出后更新摘要，邀请仍展示发出时的摘要
    client.post(
        f"/reports/{r1['id']}/summary",
        json={"note": "复检：实为温度传感器漂移"},
        headers=h(ZHAO),
    )
    shown = client.get(f"/invitations/{inv['id']}", headers=h(SUN)).json()
    assert shown["items"][0]["snapshot_summary"] == "初判：压缩机故障"
    assert client.get(f"/reports/{r1['id']}").json()["summary"] == "复检：实为温度传感器漂移"


def test_only_invitee_may_respond_and_retry_sees_same_outcome(client):
    r1 = _open_report(client, "E-3003")
    inv = _invite(client, SUN, [r1["id"]]).json()

    # 发出方不能替对方接受
    r = client.post(f"/invitations/{inv['id']}/respond", json={"accept": True}, headers=h(ZHAO))
    assert r.status_code == 403
    # 无关第三方也不行
    r = client.post(f"/invitations/{inv['id']}/respond", json={"accept": True}, headers=h(QIAN))
    assert r.status_code == 403

    first = client.post(
        f"/invitations/{inv['id']}/respond", json={"accept": True}, headers=h(SUN)
    )
    assert first.status_code == 200
    outcome = first.json()["outcome"]
    assert outcome["accepted_ids"] == [r1["id"]]
    assert outcome["skipped_ids"] == [] and outcome["rejected_ids"] == []

    # 同一受邀人重试：看到同一次确定结果，状态不再变化
    retry = client.post(
        f"/invitations/{inv['id']}/respond", json={"accept": True}, headers=h(SUN)
    )
    assert retry.status_code == 200
    again = retry.json()
    assert again["status"] == "accepted"
    assert again["outcome"]["id"] == outcome["id"]
    # 即便改成拒绝重试，也不能推翻结果
    retry_reject = client.post(
        f"/invitations/{inv['id']}/respond", json={"accept": False}, headers=h(SUN)
    ).json()
    assert retry_reject["status"] == "accepted"


def test_acceptance_transfers_ownership_and_revokes_old_owner_power(client):
    r1 = _open_report(client, "E-3004")
    inv = _invite(client, SUN, [r1["id"]]).json()
    client.post(f"/invitations/{inv['id']}/respond", json={"accept": True}, headers=h(SUN))

    detail = client.get(f"/reports/{r1['id']}").json()
    assert detail["owner_id"] == SUN
    assert detail["owner_history"][-1]["new_owner_id"] == SUN
    assert detail["owner_history"][-1]["old_owner_id"] == ZHAO

    # 旧负责人不能再按旧权限结案 / 写摘要
    assert client.post(
        f"/reports/{r1['id']}/close", json={"note": "旧负责人尝试结案"}, headers=h(ZHAO)
    ).status_code == 403
    assert client.post(
        f"/reports/{r1['id']}/summary", json={"note": "旧负责人尝试摘要"}, headers=h(ZHAO)
    ).status_code == 403
    # 新负责人可以
    assert client.post(
        f"/reports/{r1['id']}/close", json={"note": "新负责人结案"}, headers=h(SUN)
    ).status_code == 200

    # 个人视图同步变化
    assert all(x["id"] != r1["id"] for x in client.get("/reports/mine", headers=h(ZHAO)).json()["open_reports"])
    assert any(x["id"] == r1["id"] for x in client.get("/reports/mine", headers=h(SUN)).json()["open_reports"]) is False  # 已结案


def test_explicit_reject_changes_nothing(client):
    r1 = _open_report(client, "E-3005")
    inv = _invite(client, SUN, [r1["id"]]).json()
    out = client.post(
        f"/invitations/{inv['id']}/respond", json={"accept": False}, headers=h(SUN)
    ).json()
    assert out["status"] == "rejected"
    assert out["outcome"]["rejected_ids"] == [r1["id"]]
    assert client.get(f"/reports/{r1['id']}").json()["owner_id"] == ZHAO


def test_closed_item_is_skipped_and_remaining_still_transfers(client):
    r1 = _open_report(client, "E-3006", "告警一")
    r2 = _open_report(client, "E-3007", "告警二")
    inv = _invite(client, SUN, [r1["id"], r2["id"]]).json()

    # 邀请发出后，r1 被原负责人结案
    client.post(f"/reports/{r1['id']}/close", json={"note": "已自行修复"}, headers=h(ZHAO))

    out = client.post(
        f"/invitations/{inv['id']}/respond", json={"accept": True}, headers=h(SUN)
    ).json()
    assert out["status"] == "accepted"
    assert out["outcome"]["skipped_ids"] == [r1["id"]]
    assert out["outcome"]["accepted_ids"] == [r2["id"]]
    assert client.get(f"/reports/{r1['id']}").json()["owner_id"] == ZHAO
    assert client.get(f"/reports/{r2['id']}").json()["owner_id"] == SUN


def test_all_closed_acceptance_is_empty_handover(client):
    r1 = _open_report(client, "E-3008")
    inv = _invite(client, SUN, [r1["id"]]).json()
    client.post(f"/reports/{r1['id']}/close", json={"note": "修复结案"}, headers=h(ZHAO))

    out = client.post(
        f"/invitations/{inv['id']}/respond", json={"accept": True}, headers=h(SUN)
    ).json()
    assert out["status"] == "accepted"
    assert out["outcome"]["accepted_ids"] == []
    assert out["outcome"]["skipped_ids"] == [r1["id"]]
    assert "空交接" in out["outcome"]["note"]
    # 不改变任何责任
    assert client.get(f"/reports/{r1['id']}").json()["owner_id"] == ZHAO


def test_group_move_and_summary_do_not_block_acceptance(client):
    r1 = _open_report(client, "E-3009")
    inv = _invite(client, SUN, [r1["id"]]).json()

    client.post(
        f"/reports/{r1['id']}/move", json={"group_id": SYS_GROUP}, headers=h(SUPERVISOR)
    )
    client.post(
        f"/reports/{r1['id']}/summary", json={"note": "等待备件"}, headers=h(ZHAO)
    )
    out = client.post(
        f"/invitations/{inv['id']}/respond", json={"accept": True}, headers=h(SUN)
    ).json()
    assert out["status"] == "accepted" and out["outcome"]["accepted_ids"] == [r1["id"]]
    detail = client.get(f"/reports/{r1['id']}").json()
    assert detail["owner_id"] == SUN
    assert detail["group_id"] == SYS_GROUP  # 跨组移动的结果保留
