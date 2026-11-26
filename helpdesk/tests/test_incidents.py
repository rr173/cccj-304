"""联合事故处置：并案/拆回树、修复确认水位线、统一结案与并发安全。"""
from __future__ import annotations

import threading

import pytest

from app import database, incident_service, service
from app.exceptions import Conflict, Forbidden
from tests.conftest import NET_GROUP, QIAN, SUN, SUPERVISOR, SYS_GROUP, ZHAO, h


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #
def _open_report(client, ref: str, group: int = NET_GROUP):
    return client.post(
        "/reports",
        json={
            "source": "local-monitor",
            "event_ref": ref,
            "content": "同一故障的值班组上报",
            "group_id": group,
        },
    ).json()["report"]


def _incident(client, *report_ids, actor=SUPERVISOR, path="/incidents", **extra):
    body = {"report_ids": list(report_ids)}
    body.update(extra)
    return client.post(path, json=body, headers=h(actor))


def _confirm(client, report_id: int, actor: int, note: str = "修复就绪"):
    return client.post(
        f"/reports/{report_id}/confirm-fix",
        json={"note": note},
        headers=h(actor),
    )


def _merge(client, source: int, target: int, actor=SUPERVISOR, **extra):
    body = {"target_incident_id": target}
    body.update(extra)
    return client.post(f"/incidents/{source}/merge", json=body, headers=h(actor))


# --------------------------------------------------------------------------- #
# 创建事故 / 加入约束
# --------------------------------------------------------------------------- #
def test_create_incident_from_open_unassigned_reports(client):
    r1 = _open_report(client, "I-1")
    r2 = _open_report(client, "I-2", SYS_GROUP)
    resp = _incident(client, r1["id"], r2["id"])
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["id"] >= 1
    assert data["status"] == "open"
    assert data["independent"] is True
    assert data["report_ids"] == [r1["id"], r2["id"]]
    # 事故不是组：报障分组与负责人原封不动
    first = data["reports"][0]
    assert first["group_id"] == NET_GROUP and first["owner_id"] == ZHAO
    second = data["reports"][1]
    assert second["group_id"] == SYS_GROUP and second["owner_id"] == QIAN


def test_non_supervisor_cannot_create_incident(client):
    r1 = _open_report(client, "I-3")
    assert _incident(client, r1["id"], actor=ZHAO).status_code == 403


def test_cannot_create_with_closed_or_already_assigned_report(client):
    r1 = _open_report(client, "I-4")
    r2 = _open_report(client, "I-5")
    # r2 先被赵衡正常结案（未加入事故的报障可照常结案）
    client.post(f"/reports/{r2['id']}/close", json={"note": "ok"}, headers=h(ZHAO))

    assert _incident(client, r2["id"]).status_code == 409
    ok = _incident(client, r1["id"])
    assert ok.status_code == 200
    # 同一条报障不能再次创建事故
    again = _incident(client, r1["id"])
    assert again.status_code == 409
    assert again.json().get("code") == "report_already_in_incident"


def test_incident_reports_keep_moving_summary_and_transfer(client):
    r1 = _open_report(client, "I-6")
    inc = _incident(client, r1["id"]).json()
    # 主管仍可移组（不动负责人）
    moved = client.post(
        f"/reports/{r1['id']}/move",
        json={"group_id": SYS_GROUP},
        headers=h(SUPERVISOR),
    )
    assert moved.status_code == 200 and moved.json()["owner_id"] == ZHAO
    # 负责人仍可写摘要
    assert client.post(
        f"/reports/{r1['id']}/summary", json={"note": "排查中"}, headers=h(ZHAO)
    ).status_code == 200
    # 可以发起并完成移交
    inv = client.post(
        "/invitations",
        json={"to_owner_id": SUN, "report_ids": [r1["id"]]},
        headers=h(ZHAO),
    ).json()
    out = client.post(
        f"/invitations/{inv['id']}/respond",
        json={"accept": True},
        headers=h(SUN),
    )
    assert out.status_code == 200
    assert client.get(f"/reports/{r1['id']}").json()["owner_id"] == SUN
    # 事故仍在，报障仍属同一事故
    detail = client.get(f"/incidents/{inc['id']}").json()
    assert detail["report_ids"] == [r1["id"]]
    assert detail["reports"][0]["owner_id"] == SUN


def test_report_in_incident_cannot_close_individually(client):
    r1 = _open_report(client, "I-7")
    _incident(client, r1["id"])
    resp = client.post(
        f"/reports/{r1['id']}/close", json={"note": "想单独结案"}, headers=h(ZHAO)
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "report_in_incident_cannot_close_separately"
    # 主管也不能通过普通结案接口代结
    assert client.post(
        f"/reports/{r1['id']}/close", json={"note": "x"}, headers=h(SUPERVISOR)
    ).status_code == 403
    detail = client.get(f"/reports/{r1['id']}").json()
    assert detail["status"] == "open"


# --------------------------------------------------------------------------- #
# 修复就绪确认
# --------------------------------------------------------------------------- #
def test_only_current_owner_confirms_and_confirmation_survives_move(client):
    r1 = _open_report(client, "C-1")
    inc = _incident(client, r1["id"]).json()

    assert _confirm(client, r1["id"], SUPERVISOR).status_code == 403
    assert _confirm(client, r1["id"], QIAN).status_code == 403
    assert _confirm(client, r1["id"], ZHAO).status_code == 200

    # 主管改组不抹掉确认
    client.post(
        f"/reports/{r1['id']}/move",
        json={"group_id": SYS_GROUP},
        headers=h(SUPERVISOR),
    )
    detail = client.get(f"/incidents/{inc['id']}").json()
    assert detail["all_confirmed"] is True
    assert detail["unconfirmed_report_ids"] == []


def test_owner_change_invalidates_even_if_transferred_back(client):
    r1 = _open_report(client, "C-2")
    inc = _incident(client, r1["id"]).json()

    # 赵衡先确认
    assert _confirm(client, r1["id"], ZHAO).status_code == 200
    assert client.get(f"/incidents/{inc['id']}").json()["all_confirmed"]

    # 赵衡 -> 孙澈
    inv = client.post(
        "/invitations",
        json={"to_owner_id": SUN, "report_ids": [r1["id"]]},
        headers=h(ZHAO),
    ).json()
    client.post(
        f"/invitations/{inv['id']}/respond",
        json={"accept": True},
        headers=h(SUN),
    )
    detail = client.get(f"/incidents/{inc['id']}").json()
    assert detail["unconfirmed_report_ids"] == [r1["id"]]
    item = detail["unconfirmed_items"][0]
    assert item["reason"] == "owner_changed_since_confirmation"

    # 孙澈交回赵衡
    back = client.post(
        "/invitations",
        json={"to_owner_id": ZHAO, "report_ids": [r1["id"]]},
        headers=h(SUN),
    ).json()
    client.post(
        f"/invitations/{back['id']}/respond",
        json={"accept": True},
        headers=h(ZHAO),
    )
    # 即使转回原人，赵衡此前的确认仍然失效，必须重新确认
    detail = client.get(f"/incidents/{inc['id']}").json()
    assert detail["unconfirmed_report_ids"] == [r1["id"]]
    assert _confirm(client, r1["id"], ZHAO).status_code == 200
    assert client.get(f"/incidents/{inc['id']}").json()["all_confirmed"]


# --------------------------------------------------------------------------- #
# 统一结案
# --------------------------------------------------------------------------- #
def test_close_requires_every_report_confirmed_and_closes_atomically(client):
    r1 = _open_report(client, "X-1")  # 赵衡
    r2 = _open_report(client, "X-2", SYS_GROUP)  # 钱雯
    inc = _incident(client, r1["id"], r2["id"]).json()

    blocked = client.post(
        f"/incidents/{inc['id']}/close",
        json={"note": "尝试结案"},
        headers=h(SUPERVISOR),
    )
    assert blocked.status_code == 409
    body = blocked.json()
    assert body["code"] == "incident_not_all_confirmed"
    assert set(body["details"]["unconfirmed_report_ids"]) == {r1["id"], r2["id"]}

    _confirm(client, r1["id"], ZHAO)
    # 仍缺钱雯的确认
    blocked2 = client.post(
        f"/incidents/{inc['id']}/close", json={"note": "再试"}, headers=h(SUPERVISOR)
    )
    assert blocked2.status_code == 409
    assert blocked2.json()["details"]["unconfirmed_report_ids"] == [r2["id"]]

    _confirm(client, r2["id"], QIAN)
    ok = client.post(
        f"/incidents/{inc['id']}/close",
        json={"note": "两路均已恢复，统一结案"},
        headers=h(SUPERVISOR),
    )
    assert ok.status_code == 200, ok.text
    data = ok.json()
    assert sorted(data["closed_report_ids"]) == sorted([r1["id"], r2["id"]])

    # 每条报障都有自己的 closure 记录，且状态 closed
    for rid in (r1["id"], r2["id"]):
        detail = client.get(f"/reports/{rid}").json()
        assert detail["status"] == "closed"
        closures = [n for n in detail["notes"] if n["kind"] == "closure"]
        assert len(closures) == 1
        assert closures[0]["note"] == "两路均已恢复，统一结案"

    # 组视图 / 个人视图都不再看到这些报障
    assert all(
        x["id"] != r1["id"]
        for x in client.get("/reports", params={"group_id": NET_GROUP})
        .json()["open_reports"]
    )
    mine = client.get("/reports/mine", headers=h(ZHAO)).json()
    assert all(x["id"] != r1["id"] for x in mine["open_reports"])

    # 事故已结：重复结案 / 并案 / 拆回都不允许
    assert client.post(
        f"/incidents/{inc['id']}/close", json={"note": "重复"}, headers=h(SUPERVISOR)
    ).status_code == 409


def test_incident_closure_recognized_by_fault_basis_and_invitation(client):
    r1 = _open_report(client, "F-1")
    inc = _incident(client, r1["id"]).json()
    # 登记为成员 1 的停机依据
    fb = client.post(
        "/fault-bases",
        json={"report_id": r1["id"], "member_id": 1},
        headers=h(SUPERVISOR),
    )
    assert fb.status_code == 200, fb.text
    # 未结报障作为停机依据：成员 1 因 fault_offline 不可用
    avail_before = client.get("/members/1/availability").json()
    assert avail_before["unavailable"] is True
    assert any(r["code"] == "fault_offline" for r in avail_before["unavailable_reasons"])

    # 邀请必须在结案前发出；事故统一结案后再接受：该报障算 skipped
    inv = client.post(
        "/invitations",
        json={"to_owner_id": SUN, "report_ids": [r1["id"]]},
        headers=h(ZHAO),
    ).json()
    assert "id" in inv

    # 未确认不能结案；确认后统一结案
    _confirm(client, r1["id"], ZHAO)
    assert client.post(
        f"/incidents/{inc['id']}/close", json={"note": "恢复"}, headers=h(SUPERVISOR)
    ).status_code == 200

    # 结案后基于未结报障的停机判断解除：成员恢复可用
    avail_after = client.get("/members/1/availability").json()
    assert avail_after["available"] is True
    assert all(r["code"] != "fault_offline" for r in avail_after["unavailable_reasons"])

    # 依据实时变为失效（基于 reports.status='open' 的 join 判断）
    detail = client.get(f"/reports/{r1['id']}").json()
    assert detail["downtime_basis"]["active"] is False
    bases = client.get("/fault-bases").json()
    basis_list = bases["fault_bases"] if isinstance(bases, dict) and "fault_bases" in bases else bases
    mine_basis = [b for b in basis_list if b["report_id"] == r1["id"]][0]
    assert mine_basis["active"] is False

    resp = client.post(
        f"/invitations/{inv['id']}/respond",
        json={"accept": True},
        headers=h(SUN),
    ).json()
    assert resp["outcome"]["skipped_ids"] == [r1["id"]]
    assert resp["outcome"]["accepted_ids"] == []


# --------------------------------------------------------------------------- #
# 并案 / 任意撤销一笔
# --------------------------------------------------------------------------- #
@pytest.fixture()
def chain(client):
    """B(rB) 并入 A(rA)，A 再并入 C(rC)。返回各种 id。"""
    ra = _open_report(client, "M-A")
    rb = _open_report(client, "M-B", SYS_GROUP)
    rc = _open_report(client, "M-C")
    A = _incident(client, ra["id"]).json()["id"]
    B = _incident(client, rb["id"]).json()["id"]
    C = _incident(client, rc["id"]).json()["id"]
    m1 = _merge(client, B, A).json()
    m2 = _merge(client, A, C).json()
    return {
        "ra": ra["id"],
        "rb": rb["id"],
        "rc": rc["id"],
        "A": A,
        "B": B,
        "C": C,
        "m1": m1["id"],
        "m2": m2["id"],
    }


def test_merge_chain_attribution_and_query_by_merged_id(client, chain):
    p = chain
    b = client.get(f"/incidents/{p['B']}").json()
    # B -> A -> C：按 B 编号可指出当前在 C 下
    assert b["current_incident_id"] == p["C"]
    assert [x["id"] for x in b["chain"]] == [p["C"], p["A"], p["B"]]
    assert set(b["report_ids"]) == {p["ra"], p["rb"], p["rc"]}
    # 被并入编号仍可查询，且记录了两笔并案
    assert {m["id"] for m in b["merge_records"]} == {p["m1"], p["m2"]}
    # 报障编号、分组、负责人均未变
    rb_detail = client.get(f"/reports/{p['rb']}").json()
    assert rb_detail["group_id"] == SYS_GROUP
    assert rb_detail["owner_id"] == QIAN
    assert rb_detail["current_incident_id"] == p["C"]


def test_merge_requires_two_independent_open_incidents(client):
    r1 = _open_report(client, "MM-1")
    r2 = _open_report(client, "MM-2")
    r3 = _open_report(client, "MM-3")
    A = _incident(client, r1["id"]).json()["id"]
    B = _incident(client, r2["id"]).json()["id"]
    C = _incident(client, r3["id"]).json()["id"]
    assert _merge(client, B, A).status_code == 200
    # B 已不独立，不能再作为 source 并入 C
    again = _merge(client, B, C)
    assert again.status_code == 409
    assert again.json()["code"] == "incident_not_independent"
    # 自己并不了自己
    assert _merge(client, A, A).status_code == 422


def test_undo_first_merge_restores_B_only_while_A_stays_under_C(client, chain):
    p = chain
    resp = client.post(
        f"/incident-merges/{p['m1']}/undo",
        json={"note": "误并，拆回 B"},
        headers=h(SUPERVISOR),
    )
    assert resp.status_code == 200, resp.text

    B = client.get(f"/incidents/{p['B']}").json()
    A = client.get(f"/incidents/{p['A']}").json()
    C = client.get(f"/incidents/{p['C']}").json()
    assert B["root_incident_id"] == p["B"] and B["independent"] is True
    assert [x["id"] for x in B["reports"]] == [p["rb"]]
    # A 仍在 C 下，第二笔合并保持生效
    assert A["root_incident_id"] == p["C"]
    assert C["root_incident_id"] == p["C"]
    assert set(C["report_ids"]) == {p["ra"], p["rc"]}

    # 同一笔不能撤销两次
    twice = client.post(
        f"/incident-merges/{p['m1']}/undo", headers=h(SUPERVISOR)
    )
    assert twice.status_code == 409
    assert twice.json()["code"] == "merge_already_undone"


def test_undo_second_merge_brings_B_back_together_with_A(client, chain):
    p = chain
    resp = client.post(
        f"/merges/{p['m2']}/undo", json={"note": "先拆 A<-C"}, headers=h(SUPERVISOR)
    )
    assert resp.status_code == 200
    A = client.get(f"/incidents/{p['A']}").json()
    B = client.get(f"/incidents/{p['B']}").json()
    C = client.get(f"/incidents/{p['C']}").json()
    # A 恢复独立，B 仍在 A 下，随 A 一起拆回
    assert A["root_incident_id"] == p["A"]
    assert set(A["report_ids"]) == {p["ra"], p["rb"]}
    assert B["root_incident_id"] == p["A"]
    assert C["root_incident_id"] == p["C"] and C["report_ids"] == [p["rc"]]


def test_split_wrong_branch_then_one_incident_closes_other_lacks_confirmation(
    client, chain
):
    """题目要求的可复跑判断：拆回误并的 B 后，C(含 A) 可结，B 还缺确认。"""
    p = chain
    # ra(rA,赵衡) 与 rc(rC,赵衡) 确认；rb(rB,钱雯) 未确认
    assert _confirm(client, p["ra"], ZHAO).status_code == 200
    assert _confirm(client, p["rc"], ZHAO).status_code == 200

    # 撤销第一笔（B 并入 A）：B 独立，A 仍在 C 下
    assert (
        client.post(
            f"/incident-merges/{p['m1']}/undo", headers=h(SUPERVISOR)
        ).status_code
        == 200
    )

    C = client.get(f"/incidents/{p['C']}").json()
    B = client.get(f"/incidents/{p['B']}").json()
    assert C["ready_to_close"] is True
    assert C["unconfirmed_report_ids"] == []
    assert B["ready_to_close"] is False
    assert B["unconfirmed_report_ids"] == [p["rb"]]

    # B 不能结案；C 可以一次结清 ra+rc
    assert (
        client.post(
            f"/incidents/{p['B']}/close", json={"note": "b"}, headers=h(SUPERVISOR)
        ).status_code
        == 409
    )
    ok = client.post(
        f"/incidents/{p['C']}/close", json={"note": "C 修复确认齐全"}, headers=h(SUPERVISOR)
    )
    assert ok.status_code == 200
    assert sorted(ok.json()["closed_report_ids"]) == sorted([p["ra"], p["rc"]])

    # 钱雯补确认 rb 后 B 才可结
    assert _confirm(client, p["rb"], QIAN).status_code == 200
    assert (
        client.post(
            f"/incidents/{p['B']}/close", json={"note": "B 也恢复"}, headers=h(SUPERVISOR)
        ).status_code
        == 200
    )


def test_closed_incident_cannot_merge_or_split(client, chain):
    p = chain
    _confirm(client, p["ra"], ZHAO)
    _confirm(client, p["rb"], QIAN)
    _confirm(client, p["rc"], ZHAO)
    assert (
        client.post(
            f"/incidents/{p['C']}/close", json={"note": "all"}, headers=h(SUPERVISOR)
        ).status_code
        == 200
    )
    # 已结事故不能再并案
    r_open = _open_report(client, "M-LATE")
    D = _incident(client, r_open["id"]).json()["id"]
    assert _merge(client, D, p["C"]).status_code == 409
    assert _merge(client, p["C"], D).status_code == 409
    # 已结事故不能拆回（两笔合并都随整棵树结案）
    assert (
        client.post(
            f"/incident-merges/{p['m1']}/undo", headers=h(SUPERVISOR)
        ).status_code
        == 409
    )
    assert (
        client.post(f"/merges/{p['m2']}/undo", headers=h(SUPERVISOR)).status_code
        == 409
    )


def test_merge_and_split_do_not_erase_confirmations(client):
    ra = _open_report(client, "K-1")
    rb = _open_report(client, "K-2", SYS_GROUP)
    A = _incident(client, ra["id"]).json()["id"]
    B = _incident(client, rb["id"]).json()["id"]
    _confirm(client, ra["id"], ZHAO)
    _confirm(client, rb["id"], QIAN)

    m = _merge(client, B, A).json()
    # 并案后两份确认都还在，合并范围 all_confirmed
    merged = client.get(f"/incidents/{A}").json()
    assert merged["all_confirmed"] is True
    assert set(merged["confirmed_report_ids"]) == {ra["id"], rb["id"]}

    # 拆回 B：确认不被抹掉，两起各自仍 ready
    client.post(f"/incident-merges/{m['id']}/undo", headers=h(SUPERVISOR))
    assert client.get(f"/incidents/{A}").json()["all_confirmed"] is True
    assert client.get(f"/incidents/{B}").json()["all_confirmed"] is True


def test_merged_scope_gating_then_split_restores_independent_readiness(client):
    ra = _open_report(client, "G-1")
    rb = _open_report(client, "G-2", SYS_GROUP)
    A = _incident(client, ra["id"]).json()["id"]
    B = _incident(client, rb["id"]).json()["id"]
    _confirm(client, ra["id"], ZHAO)  # 只确认 A 的

    m = _merge(client, B, A).json()
    merged = client.get(f"/incidents/{A}").json()
    # 合并后根范围缺钱雯对 rb 的确认 -> 整起不能结
    assert merged["ready_to_close"] is False
    assert merged["unconfirmed_report_ids"] == [rb["id"]]
    assert (
        client.post(
            f"/incidents/{A}/close", json={"note": "x"}, headers=h(SUPERVISOR)
        ).status_code
        == 409
    )

    # 拆回误并的 B 后，A 自己的报障确认齐全，可以结案
    client.post(f"/incident-merges/{m['id']}/undo", headers=h(SUPERVISOR))
    Aview = client.get(f"/incidents/{A}").json()
    assert Aview["ready_to_close"] is True
    assert (
        client.post(
            f"/incidents/{A}/close", json={"note": "A 可结"}, headers=h(SUPERVISOR)
        ).status_code
        == 200
    )
    # B 仍缺确认、未结案
    Bview = client.get(f"/incidents/{B}").json()
    assert Bview["status"] == "open" and Bview["unconfirmed_report_ids"] == [rb["id"]]


def test_incident_scoped_split_routes_work_once(client, chain):
    p = chain
    # POST /incidents/{B}/split 不带 merge_id：撤销 B 的 outgoing 合并 m1
    resp = client.post(f"/incidents/{p['B']}/split", headers=h(SUPERVISOR))
    assert resp.status_code == 200, resp.text
    assert client.get(f"/incidents/{p['B']}").json()["root_incident_id"] == p["B"]
    assert client.get(f"/incidents/{p['A']}").json()["root_incident_id"] == p["C"]
    # 再次拆 B：已经独立 -> 409，而不是重复撤销之类的 500
    again = client.post(f"/incidents/{p['B']}/split", headers=h(SUPERVISOR))
    assert again.status_code == 409
    # 独立事故没有 outgoing/incoming 生效边时，目标视角也无可撤
    assert (
        client.post(f"/incidents/{p['B']}/unmerge", headers=h(SUPERVISOR)).status_code
        == 409
    )


def test_target_scoped_undo_falls_back_to_incoming_merge(client):
    ra = _open_report(client, "T-1")
    rb = _open_report(client, "T-2", SYS_GROUP)
    A = _incident(client, ra["id"]).json()["id"]
    B = _incident(client, rb["id"]).json()["id"]
    assert _merge(client, B, A).status_code == 200
    # 从吸收方 A 的视角 /undo（无 outgoing，回退最近 incoming = B->A）
    resp = client.post(f"/incidents/{A}/undo", headers=h(SUPERVISOR))
    assert resp.status_code == 200, resp.text
    assert client.get(f"/incidents/{B}").json()["root_incident_id"] == B
    assert client.get(f"/incidents/{A}").json()["root_incident_id"] == A


def test_incident_ids_are_not_reused(client):
    r1 = _open_report(client, "ID-1")
    first = _incident(client, r1["id"]).json()
    # 结案后再建新事故，编号必须更大、不复用
    _confirm(client, r1["id"], ZHAO)
    client.post(
        f"/incidents/{first['id']}/close", json={"note": "done"}, headers=h(SUPERVISOR)
    )
    r2 = _open_report(client, "ID-2")
    second = _incident(client, r2["id"]).json()
    assert second["id"] > first["id"]


# --------------------------------------------------------------------------- #
# 重启持久化
# --------------------------------------------------------------------------- #
def test_state_survives_reopen_and_reinit(client, tmp_db):
    r1 = _open_report(client, "P-1")
    inc = _incident(client, r1["id"]).json()
    _confirm(client, r1["id"], ZHAO)

    # 模拟重启：重新执行建表（IF NOT EXISTS）并开新连接，数据仍在
    database.init_db(tmp_db)
    conn = database.get_connection(tmp_db)
    try:
        data = incident_service.get_incident(conn, inc["id"])
        assert data["report_ids"] == [r1["id"]]
        assert data["all_confirmed"] is True
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 并发：重复结案 / 移交对确认的竞争
# --------------------------------------------------------------------------- #
def test_concurrent_double_close_closes_each_report_exactly_once(tmp_db, client):
    r1 = _open_report(client, "CC-1")
    r2 = _open_report(client, "CC-2", SYS_GROUP)
    inc_id = _incident(client, r1["id"], r2["id"]).json()["id"]
    _confirm(client, r1["id"], ZHAO)
    _confirm(client, r2["id"], QIAN)

    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def worker():
        conn = database.get_connection(tmp_db)
        try:
            barrier.wait()
            incident_service.close_incident(conn, SUPERVISOR, inc_id, "并发统一结案")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # 恰好一次成功，另一次 409（已结案），不能留下半套或重复结案记录
    successes = 2 - len(errors)
    assert successes == 1
    assert len(errors) == 1
    assert isinstance(errors[0], Conflict)
    assert errors[0].code == "incident_already_closed"

    for rid in (r1["id"], r2["id"]):
        detail = client.get(f"/reports/{rid}").json()
        assert detail["status"] == "closed"
        assert len([n for n in detail["notes"] if n["kind"] == "closure"]) == 1


def test_concurrent_transfer_and_close_never_uses_stale_ownership(
    tmp_db, client
):
    r1 = _open_report(client, "CT-1")
    inc_id = _incident(client, r1["id"]).json()["id"]
    _confirm(client, r1["id"], ZHAO)

    inv = client.post(
        "/invitations",
        json={"to_owner_id": SUN, "report_ids": [r1["id"]]},
        headers=h(ZHAO),
    ).json()

    close_errors: list[Exception] = []
    close_success: list[dict] = []
    barrier = threading.Barrier(2)

    def transfer_worker():
        conn = database.get_connection(tmp_db)
        try:
            barrier.wait()
            service.respond_invitation(conn, SUN, inv["id"], True)
        finally:
            conn.close()

    def close_worker():
        conn = database.get_connection(tmp_db)
        try:
            barrier.wait()
            result = incident_service.close_incident(
                conn, SUPERVISOR, inc_id, "竞争结案"
            )
            close_success.append(result)
        except Exception as exc:  # noqa: BLE001
            close_errors.append(exc)
        finally:
            conn.close()

    t1 = threading.Thread(target=transfer_worker)
    t2 = threading.Thread(target=close_worker)
    t1.start(); t2.start(); t1.join(); t2.join()

    detail = client.get(f"/reports/{r1['id']}").json()
    if close_success:
        # 结案先拿到写锁：确认仍有效，整起事故结清；随后移交只能 skip
        assert not close_errors
        assert detail["status"] == "closed"
        closures = [n for n in detail["notes"] if n["kind"] == "closure"]
        assert len(closures) == 1
        out = client.get(f"/invitations/{inv['id']}", headers=h(SUN)).json()
        assert out["status"] == "accepted"
        assert out["outcome"]["skipped_ids"] == [r1["id"]]
        assert out["outcome"]["accepted_ids"] == []
    else:
        # 移交先提交：负责人已变，旧确认失效，结案必须以 409 拒绝且不留半套
        assert len(close_errors) == 1
        assert isinstance(close_errors[0], Conflict)
        assert close_errors[0].code == "incident_not_all_confirmed"
        assert detail["status"] == "open"
        assert detail["owner_id"] == SUN
        inc = client.get(f"/incidents/{inc_id}").json()
        assert inc["unconfirmed_report_ids"] == [r1["id"]]
        # 新负责人孙澈重新确认后才能结案
        assert _confirm(client, r1["id"], SUN).status_code == 200
        assert (
            client.post(
                f"/incidents/{inc_id}/close",
                json={"note": "新负责人确认后结案"},
                headers=h(SUPERVISOR),
            ).status_code
            == 200
        )


def test_concurrent_undo_and_close_do_not_break_tree(tmp_db, client):
    """撤并与结案并发：写锁串行，最终树与结案集合必须自洽。"""
    ra = _open_report(client, "CU-A")
    rb = _open_report(client, "CU-B", SYS_GROUP)
    A = _incident(client, ra["id"]).json()["id"]
    B = _incident(client, rb["id"]).json()["id"]
    m1 = _merge(client, B, A).json()["id"]
    _confirm(client, ra["id"], ZHAO)
    _confirm(client, rb["id"], QIAN)

    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def undo_worker():
        conn = database.get_connection(tmp_db)
        try:
            barrier.wait()
            incident_service.undo_merge(conn, SUPERVISOR, m1, "并发拆回")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    def close_worker():
        conn = database.get_connection(tmp_db)
        try:
            barrier.wait()
            incident_service.close_incident(conn, SUPERVISOR, A, "并发结案 A")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    t1 = threading.Thread(target=undo_worker)
    t2 = threading.Thread(target=close_worker)
    t1.start(); t2.start(); t1.join(); t2.join()

    # 不允许出现未预期异常（两者各自的 409 是合法结果）
    for exc in errors:
        assert isinstance(exc, Conflict), repr(exc)

    a = client.get(f"/incidents/{A}").json()
    b = client.get(f"/incidents/{B}").json()
    ra_status = client.get(f"/reports/{ra['id']}").json()["status"]
    rb_status = client.get(f"/reports/{rb['id']}").json()["status"]

    if b["status"] == "closed":
        # 结案先拿到写锁：整棵树（A+B）一次结清，随后撤销被 409 拒绝
        assert a["status"] == "closed"
        assert ra_status == rb_status == "closed"
        assert any(
            getattr(e, "code", None) == "incident_closed_cannot_split"
            for e in errors
        )
    else:
        # 撤销先提交：B 恢复独立且仍未结案；随后 close(A) 只结 A 自己的 ra
        assert b["root_incident_id"] == B
        assert b["status"] == "open"
        assert a["status"] == "closed"
        assert ra_status == "closed"
        assert rb_status == "open"
        assert errors == []
