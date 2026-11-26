"""检修预订、现场开工、恢复确认、故障依据与并发安全测试。"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

from app import database, maintenance_service, service
from tests.conftest import SUPERVISOR, SUN, ZHAO, h

EDGE_1, EDGE_2, EDGE_3 = 1, 2, 3
APP_1, APP_2, APP_3 = 4, 5, 6


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _window(start_offset_min: float = -5, end_offset_min: float = 120):
    now = datetime.now(timezone.utc)
    return {
        "starts_at": _iso(now + timedelta(minutes=start_offset_min)),
        "ends_at": _iso(now + timedelta(minutes=end_offset_min)),
    }


def _report(client, ref: str = "MNT-1", owner_group: int = 1):
    resp = client.post(
        "/reports",
        json={
            "source": "local-test",
            "event_ref": ref,
            "content": "成员硬件告警",
            "group_id": owner_group,
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["report"]


def _book(client, members, window=None, actor=SUPERVISOR):
    return client.post(
        "/maintenances",
        headers=h(actor),
        json={"member_ids": members, **(window or _window())},
    )


def _fault_for_member(client, report_id: int, member_id: int):
    return client.post(
        "/fault-bases",
        headers=h(SUPERVISOR),
        json={"report_id": report_id, "member_id": member_id},
    )


def test_fixed_catalog_pools_are_disjoint_and_expose_status(client):
    pools = client.get("/directory/service-pools").json()
    assert [p["id"] for p in pools] == [1, 2, 3]
    all_members: list[int] = []
    for pool in pools:
        assert pool["min_online"] >= 1
        ids = [m["id"] for m in pool["members"]]
        assert len(ids) == len(set(ids))
        assert pool["status"]["online_count"] == len(ids)
        all_members.extend(ids)
    assert len(all_members) == len(set(all_members))


def test_booking_success_and_overlapping_same_member_rejected(client):
    window = _window(60, 120)
    first = _book(client, [EDGE_1], window)
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "booked"

    overlap = _book(client, [EDGE_1], _window(90, 150))
    assert overlap.status_code == 409
    assert overlap.json()["code"] == "member_double_booked"

    # 起点计入、终点不计：[a,b) 与 [b,c) 不重叠
    touching = _book(client, [EDGE_1], _window(120, 180))
    assert touching.status_code == 200, touching.text


def test_booking_rejects_entire_batch_when_pool_redundancy_violated(client):
    resp = _book(client, [EDGE_1, EDGE_2], _window(60, 120))
    assert resp.status_code == 409
    body = resp.json()
    assert body["code"] == "booking_redundancy_violation"
    violation = body["details"]["violations"][0]
    assert violation["pool_id"] == 1
    assert violation["online_count"] == 1
    assert violation["min_online"] == 2

    # 整笔拒绝：没有产生任何排期或成员行
    assert client.get("/maintenances").json() == []


def test_only_supervisor_can_book_cancel_start_or_register_fault(client):
    assert _book(client, [EDGE_1], actor=ZHAO).status_code == 403
    created = _book(client, [EDGE_1]).json()
    assert client.post(f"/maintenances/{created['id']}/cancel", headers=h(ZHAO)).status_code == 403
    assert client.post(f"/maintenances/{created['id']}/start", headers=h(ZHAO)).status_code == 403

    report = _report(client, "MNT-AUTH")
    resp = client.post(
        "/fault-bases",
        headers=h(ZHAO),
        json={"report_id": report["id"], "member_id": EDGE_2},
    )
    assert resp.status_code == 403


def test_cancel_unstarted_booking_releases_window(client):
    first = _book(client, [EDGE_1]).json()
    canceled = client.post(
        f"/maintenances/{first['id']}/cancel", headers=h(SUPERVISOR), json={}
    )
    assert canceled.status_code == 200
    assert canceled.json()["status"] == "cancelled"

    again = _book(client, [EDGE_1], _window(-5, 120))
    assert again.status_code == 200

    # 已取消不能再开工
    started = client.post(
        f"/maintenances/{first['id']}/start", headers=h(SUPERVISOR)
    )
    assert started.status_code == 409


def test_fault_basis_is_unique_per_report_and_open_status_drives_availability(client):
    report = _report(client, "MNT-FAULT-1")
    first = _fault_for_member(client, report["id"], EDGE_2)
    assert first.status_code == 200, first.text
    assert first.json()["duplicate"] is False

    # 重复登记到同一成员：幂等返回，不新增依据
    repeat = _fault_for_member(client, report["id"], EDGE_2)
    assert repeat.status_code == 200
    assert repeat.json()["duplicate"] is True

    # 一份报障不能指向另一个成员
    changed = _fault_for_member(client, report["id"], EDGE_3)
    assert changed.status_code == 409

    availability = client.get(f"/members/{EDGE_2}/availability").json()
    assert availability["unavailable"] is True
    assert availability["unavailable_reasons"][0]["code"] == "fault_offline"

    # 同一成员可以有多份依据
    report2 = _report(client, "MNT-FAULT-2")
    assert _fault_for_member(client, report2["id"], EDGE_2).status_code == 200

    # 结掉第一份仍有第二份，成员仍离线
    client.post(
        f"/reports/{report['id']}/close",
        headers=h(ZHAO),
        json={"note": "第一份结案"},
    )
    availability = client.get(f"/members/{EDGE_2}/availability").json()
    assert availability["unavailable"] is True

    # 第二份结案后故障影响消除，但依据记录仍保留且标记 inactive
    client.post(
        f"/reports/{report2['id']}/close",
        headers=h(ZHAO),
        json={"note": "第二份结案"},
    )
    availability = client.get(f"/members/{EDGE_2}/availability").json()
    assert availability["available"] is True
    assert all(not b["active"] for b in availability["fault_bases"])
    assert len(availability["fault_bases"]) == 2


def test_group_move_and_owner_handoff_do_not_remove_fault_basis(client):
    report = _report(client, "MNT-MOVE-1")
    _fault_for_member(client, report["id"], EDGE_2)

    moved = client.post(
        f"/reports/{report['id']}/move",
        headers=h(SUPERVISOR),
        json={"group_id": 2},
    )
    assert moved.status_code == 200

    inv = client.post(
        "/invitations",
        headers=h(ZHAO),
        json={"to_owner_id": SUN, "report_ids": [report["id"]]},
    ).json()
    accepted = client.post(
        f"/invitations/{inv['id']}/respond",
        headers=h(SUN),
        json={"accept": True},
    )
    assert accepted.status_code == 200

    detail = client.get(f"/reports/{report['id']}").json()
    assert detail["owner_id"] == SUN
    assert detail["downtime_member_id"] == EDGE_2
    availability = client.get(f"/members/{EDGE_2}/availability").json()
    assert any(r["report_id"] == report["id"] for r in availability["unavailable_reasons"])


def test_booking_succeeds_but_start_rejected_until_fault_closes(client):
    # 3 成员、最低 2 在线：预订 1 个仍满足冗余。
    booked = _book(client, [EDGE_1]).json()

    fault_report = _report(client, "MNT-ONSCENE-1")
    _fault_for_member(client, fault_report["id"], EDGE_2)

    rejected = client.post(
        f"/maintenances/{booked['id']}/start", headers=h(SUPERVISOR)
    )
    assert rejected.status_code == 409
    body = rejected.json()
    assert body["code"] == "start_preconditions_failed"
    blocker_codes = {b["code"] for b in body["details"]["assessment"]["blockers"]}
    assert "insufficient_online_redundancy" in blocker_codes

    # 排期没有因为现场拒绝而变成 in_progress
    detail = client.get(f"/maintenances/{booked['id']}").json()
    assert detail["status"] == "booked"

    # 故障结案后条件恢复，可以按规则开工
    closed = client.post(
        f"/reports/{fault_report['id']}/close",
        headers=h(ZHAO),
        json={"note": "现场恢复"},
    )
    assert closed.status_code == 200
    started = client.post(
        f"/maintenances/{booked['id']}/start", headers=h(SUPERVISOR)
    )
    assert started.status_code == 200, started.text
    assert started.json()["status"] == "in_progress"


def test_fault_on_target_member_is_counted_only_once(client):
    # EDGE_2 已有未结故障；本次也拟停用 EDGE_2。
    # 并集只扣一次：3 台中离线 1 台，仍有 2 台在线，应允许开工。
    booked = _book(client, [EDGE_2]).json()
    fault_report = _report(client, "MNT-TARGET-FAULT")
    _fault_for_member(client, fault_report["id"], EDGE_2)

    started = client.post(
        f"/maintenances/{booked['id']}/start", headers=h(SUPERVISOR)
    )
    assert started.status_code == 200, started.text
    assessment = started.json()["start_assessment"]
    assert assessment["combined_offline_member_ids"] == [EDGE_2]


def test_confirmation_releases_member_and_last_confirm_completes_order(client):
    # 应用池 4 台、最低 2 台：一批 2 台按计划停用后仍恰好满足冗余。
    booked = _book(client, [APP_1, APP_2]).json()
    started_resp = client.post(
        f"/maintenances/{booked['id']}/start", headers=h(SUPERVISOR)
    )
    assert started_resp.status_code == 200, started_resp.text
    started = started_resp.json()
    assert started["confirmation_progress"]["total"] == 2

    first = client.post(
        f"/maintenances/{booked['id']}/members/{APP_1}/confirm",
        headers=h(SUPERVISOR),
        json={"note": "app-1 已恢复"},
    )
    assert first.status_code == 200
    body = first.json()
    assert body["status"] == "in_progress"
    app1 = next(m for m in body["members"] if m["member_id"] == APP_1)
    assert app1["confirmed"] is True
    assert client.get(f"/members/{APP_1}/availability").json()["available"] is True

    last = client.post(
        f"/maintenances/{booked['id']}/confirm",
        headers=h(SUPERVISOR),
        json={"member_id": APP_2, "note": "app-2 已恢复"},
    )
    assert last.status_code == 200
    assert last.json()["status"] == "completed"
    assert all(m["confirmed"] for m in last.json()["members"])


def test_expired_unconfirmed_member_remains_occupied_until_confirmation(tmp_db, client):
    # 先在当前窗口开工。
    order = _book(client, [EDGE_1]).json()
    assert client.post(
        f"/maintenances/{order['id']}/start", headers=h(SUPERVISOR)
    ).status_code == 200

    # 直接把原窗口整体改到过去，模拟窗口过期且服务重启。
    conn = database.get_connection(tmp_db)
    try:
        past_start = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
        past_end = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        conn.execute(
            "UPDATE maintenance_orders SET starts_at=?, ends_at=? WHERE id=?",
            (past_start, past_end, order["id"]),
        )
    finally:
        conn.close()
    database.init_db(tmp_db)  # 重启不会运行任何自动释放逻辑

    persisted = client.get(f"/maintenances/{order['id']}").json()
    assert persisted["status"] == "in_progress"
    assert persisted["window_expired"] is True
    assert persisted["members"][0]["confirmed"] is False
    availability = client.get(f"/members/{EDGE_1}/availability").json()
    assert any(
        r["code"] == "maintenance_in_progress"
        and r["maintenance_id"] == order["id"]
        and r["window_expired"] is True
        for r in availability["unavailable_reasons"]
    )

    # 新排期窗口在旧窗口结束之后，因此预订不重叠；但开工仍不能取得 EDGE_1。
    new_order = _book(client, [EDGE_1], _window(-2, 120)).json()
    blocked = client.post(
        f"/maintenances/{new_order['id']}/start", headers=h(SUPERVISOR)
    )
    assert blocked.status_code == 409
    assert "members_occupied_by_other_maintenance" in {
        b["code"] for b in blocked.json()["details"]["assessment"]["blockers"]
    }

    # 只有逐个确认才释放；之后新许可可按规则开工。
    confirmed = client.post(
        f"/maintenances/{order['id']}/members/{EDGE_1}/restore",
        headers=h(SUPERVISOR),
        json={},
    )
    assert confirmed.status_code == 200
    assert confirmed.json()["status"] == "completed"

    started = client.post(
        f"/maintenances/{new_order['id']}/start", headers=h(SUPERVISOR)
    )
    assert started.status_code == 200, started.text


def test_concurrent_bookings_cannot_both_win_overlapping_window(tmp_db, client):
    window = _window(180, 240)
    errors: list[Exception] = []
    results: list[dict] = []
    barrier = threading.Barrier(2)

    def worker():
        conn = database.get_connection(tmp_db)
        try:
            barrier.wait()
            result = service.book_maintenance(
                conn, SUPERVISOR, {"member_ids": [APP_1], **window}
            )
            results.append(result)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(results) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], service.Conflict)
    assert errors[0].code == "member_double_booked"
    assert len(client.get("/maintenances").json()) == 1


def test_concurrent_starts_cannot_share_same_remaining_redundancy(tmp_db, client):
    # 应用池 4 台、最低 2 在线。两笔预订各停 1 台：计划重叠时仍恰好保留 2 台。
    window = _window(-5, 180)
    a = _book(client, [APP_1], window).json()
    b = _book(client, [APP_2], window).json()

    # 现场又有 APP_3 因未结报障离线。此时若两笔同时开工，只会剩 1 台在线。
    fault = _report(client, "MNT-RACE-FAULT")
    resp = _fault_for_member(client, fault["id"], APP_3)
    assert resp.status_code == 200

    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def worker(order_id: int):
        conn = database.get_connection(tmp_db)
        try:
            barrier.wait()
            service.start_maintenance(conn, SUPERVISOR, order_id)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    t1 = threading.Thread(target=worker, args=(a["id"],))
    t2 = threading.Thread(target=worker, args=(b["id"],))
    t1.start(); t2.start()
    t1.join(); t2.join()

    # 一个开工成功；另一个在 IMMEDIATE 事务后看到前一个的占用并被拒绝。
    assert len(errors) == 1
    assert isinstance(errors[0], service.Conflict)
    details = errors[0].details
    assert details is not None
    assert any(
        b["code"] == "insufficient_online_redundancy"
        for b in details["assessment"]["blockers"]
    )

    a_view = client.get(f"/maintenances/{a['id']}").json()
    b_view = client.get(f"/maintenances/{b['id']}").json()
    assert sorted([a_view["status"], b_view["status"]]) == ["booked", "in_progress"]


def test_start_uses_half_open_window_boundaries(tmp_db):
    conn = database.get_connection(tmp_db)
    try:
        t0 = datetime(2030, 1, 1, tzinfo=timezone.utc)
        t1 = t0 + timedelta(hours=2)
        order = service.book_maintenance(
            conn,
            SUPERVISOR,
            {
                "member_ids": [EDGE_1],
                "starts_at": t0,
                "ends_at": t1,
            },
        )
        # 起点计入
        started = service.start_maintenance(conn, SUPERVISOR, order["id"], at=t0)
        assert started["status"] == "in_progress"
    finally:
        conn.close()

    conn = database.get_connection(tmp_db)
    try:
        t0 = datetime(2031, 1, 1, tzinfo=timezone.utc)
        t1 = t0 + timedelta(hours=2)
        order = service.book_maintenance(
            conn,
            SUPERVISOR,
            {
                "member_ids": [EDGE_2],
                "starts_at": t0,
                "ends_at": t1,
            },
        )
        try:
            service.start_maintenance(conn, SUPERVISOR, order["id"], at=t1)
            raise AssertionError("终点不计入，end 时刻不应允许开工")
        except service.Conflict as exc:
            assert "outside_booking_window" in {
                b["code"] for b in exc.details["assessment"]["blockers"]
            }
    finally:
        conn.close()
