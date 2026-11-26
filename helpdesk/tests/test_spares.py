"""检修备料测试：批次登记/实收/调整、备料承诺可行性、开工领料与并发安全。"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

from app import database, service, spares_service
from tests.conftest import SUPERVISOR, ZHAO, h

EDGE_1 = 1


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _window(start_min: float = -5, end_min: float = 120) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "starts_at": _iso(now + timedelta(minutes=start_min)),
        "ends_at": _iso(now + timedelta(minutes=end_min)),
    }


def _book(client, members=(EDGE_1,), window=None, material_lines=None, actor=SUPERVISOR):
    payload = {"member_ids": list(members), **(window or _window())}
    if material_lines is not None:
        payload["material_lines"] = material_lines
    return client.post("/maintenances", headers=h(actor), json=payload)


def _batch(
    client,
    part_no: str,
    batch_ref: str,
    expected_qty: int,
    *,
    eta_min: float | None = None,
    expire_hours: float = 24,
):
    now = datetime.now(timezone.utc)
    body = {
        "part_no": part_no,
        "batch_ref": batch_ref,
        "expected_qty": expected_qty,
        "expires_at": _iso(now + timedelta(hours=expire_hours)),
    }
    if eta_min is not None:
        body["eta"] = _iso(now + timedelta(minutes=eta_min))
    return client.post("/spare-batches", headers=h(SUPERVISOR), json=body)


def _receive(client, batch_id: int, qty: int):
    return client.post(
        f"/spare-batches/{batch_id}/receive",
        headers=h(SUPERVISOR),
        json={"received_qty": qty},
    )


def _adjust(client, batch_id: int, expected_qty: int, eta_min: float | None = None):
    now = datetime.now(timezone.utc)
    body = {"expected_qty": expected_qty}
    if eta_min is not None:
        body["eta"] = _iso(now + timedelta(minutes=eta_min))
    return client.post(
        f"/spare-batches/{batch_id}/adjust", headers=h(SUPERVISOR), json=body
    )


def _set_lines(client, order_id: int, lines: list[dict]):
    return client.put(
        f"/maintenances/{order_id}/materials",
        headers=h(SUPERVISOR),
        json={"lines": lines},
    )


# --------------------------------------------------------------------------- #
# 批次登记 / 实收 / 调整
# --------------------------------------------------------------------------- #
def test_register_batch_and_view_quantities(client):
    resp = _batch(client, "P-A", "B1", 10, eta_min=30)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["expected_qty"] == 10
    assert data["received_qty"] == 0
    assert data["outstanding_qty"] == 10
    assert data["on_hand_qty"] == 0
    assert data["expired"] is False
    assert [e["kind"] for e in data["events"]] == ["register"]

    listing = client.get("/spare-batches").json()
    assert listing["commitments_feasible"] is True
    assert listing["batches"][0]["part_no"] == "P-A"
    filtered = client.get("/spare-batches", params={"part_no": "P-A"}).json()
    assert len(filtered["batches"]) == 1


def test_duplicate_batch_ref_same_part_rejected(client):
    assert _batch(client, "P-A", "B1", 5).status_code == 200
    dup = _batch(client, "P-A", "B1", 5)
    assert dup.status_code == 409
    assert dup.json()["code"] == "spare_batch_already_registered"


def test_receive_partial_then_full_and_cannot_exceed_outstanding(client):
    batch = _batch(client, "P-A", "B1", 10).json()
    assert _receive(client, batch["id"], 4).json()["received_qty"] == 4
    assert _receive(client, batch["id"], 6).json()["received_qty"] == 10

    over = _receive(client, batch["id"], 1)
    assert over.status_code == 409
    assert over.json()["code"] == "spare_receive_exceeds_outstanding"
    detail = client.get(f"/spare-batches/{batch['id']}").json()
    assert detail["received_qty"] == 10
    assert [e["kind"] for e in detail["events"]] == ["register", "receive", "receive"]


def test_adjust_cannot_reduce_below_received_but_can_reschedule(client):
    batch = _batch(client, "P-A", "B1", 10, eta_min=60).json()
    _receive(client, batch["id"], 6)

    blocked = _adjust(client, batch["id"], 5)
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "spare_adjust_below_received"

    ok = _adjust(client, batch["id"], 8, eta_min=120)
    assert ok.status_code == 200, ok.text
    view = ok.json()
    assert view["expected_qty"] == 8
    assert view["received_qty"] == 6  # 已实收事实不变
    assert view["outstanding_qty"] == 2


def test_non_supervisor_cannot_touch_spares(client):
    resp = client.post(
        "/spare-batches",
        headers=h(ZHAO),
        json={
            "part_no": "P-A",
            "batch_ref": "B1",
            "expected_qty": 1,
            "expires_at": _iso(datetime.now(timezone.utc) + timedelta(hours=1)),
        },
    )
    assert resp.status_code == 403


# --------------------------------------------------------------------------- #
# 备料清单与全局可行性
# --------------------------------------------------------------------------- #
def test_material_line_mix_eligible_batches_and_eta_and_expiry_rules(tmp_db, client):
    # 窗口：30 分钟后开始，2 小时后结束。
    window = _window(30, 120)
    # B1：5 件，ETA 在窗口起点之后 → 未收部分不算数；
    # B2：5 件，ETA 在窗口起点之前，失效时间晚于窗口终点 → 全部算数。
    _batch(client, "P-A", "B1", 5, eta_min=60)
    _batch(client, "P-A", "B2", 5, eta_min=10)
    order = _book(
        client,
        window=window,
        material_lines=[{"qty": 5, "accepted_part_nos": ["P-A"]}],
    ).json()

    commitments = client.get("/material-commitments").json()
    assert commitments["feasible"] is True
    plan = commitments["orders"][0]["lines"][0]["plan"]
    # 只有 B2 的未收量算数，5 件全部落在 B2
    assert {p["batch_ref"]: p["qty"] for p in plan} == {"B2": 5}

    # B2 失效时间改到窗口终点之前 → 无合格批次，清单调整应被拒绝。
    conn = database.get_connection(tmp_db)
    try:
        b2 = conn.execute(
            "SELECT id FROM spare_batches WHERE batch_ref='B2'"
        ).fetchone()["id"]
        conn.execute(
            "UPDATE spare_batches SET expires_at=? WHERE id=?",
            (_iso(datetime.now(timezone.utc) + timedelta(minutes=45)), b2),
        )
    finally:
        conn.close()
    blocked = _set_lines(
        client, order["id"], [{"qty": 5, "accepted_part_nos": ["P-A"]}]
    )
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "spare_commitment_infeasible"


def test_same_part_cannot_be_promised_to_two_demands_even_windows_disjoint(client):
    # 两个不重叠窗口，但同一件料只有 3 件，两单各要 2 件 → 总量不足。
    _batch(client, "P-A", "B1", 3, eta_min=5)
    first = _book(
        client,
        window=_window(10, 60),
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    )
    assert first.status_code == 200, first.text

    second = _book(
        client,
        window=_window(120, 180),
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    )
    assert second.status_code == 409
    assert second.json()["code"] == "spare_commitment_infeasible"
    detail = second.json()["details"]
    assert detail["shortfalls"][0]["short"] == 1
    # 整笔拒绝：没有产生第二张排期
    assert len(client.get("/maintenances").json()) == 1


def test_feasible_reallocation_not_blocked_by_earlier_choice(client):
    # 承诺不锁定批次：B1（P-A）两单都接受，B2（P-B）只有单 2 的料号清单接受。
    # 单 1 先订时求解器可能“选过”B1 之外的方案，但单 2 进入后必须能重新分配，
    # 把 B1 留给只认 P-A 的单 1。
    _batch(client, "P-A", "B1", 3, eta_min=5)
    _batch(client, "P-B", "B2", 3, eta_min=5)
    order1 = _book(
        client,
        window=_window(10, 60),
        material_lines=[{"qty": 3, "accepted_part_nos": ["P-A"]}],
    ).json()
    order2 = _book(
        client,
        window=_window(120, 180),
        material_lines=[{"qty": 3, "accepted_part_nos": ["P-A", "P-B"]}],
    )
    assert order2.status_code == 200, order2.text
    overview = client.get("/material-commitments").json()
    assert overview["feasible"] is True
    plans = {o["maintenance_id"]: o["lines"][0]["plan"] for o in overview["orders"]}
    # 单 1 只能用 P-A → B1 全部 3 件归单 1；单 2 改由 B2 满足，不与单 1 争抢。
    assert {p["batch_ref"]: p["qty"] for p in plans[order1["id"]]} == {"B1": 3}
    assert {p["batch_ref"]: p["qty"] for p in plans[order2.json()["id"]]} == {"B2": 3}


def test_cancelled_and_expired_orders_release_quota(tmp_db, client):
    _batch(client, "P-A", "B1", 2, eta_min=-10)
    first = _book(
        client,
        window=_window(10, 60),
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    ).json()

    # 额度被占：再要 1 件也放不下
    blocked = _book(
        client,
        window=_window(120, 180),
        material_lines=[{"qty": 1, "accepted_part_nos": ["P-A"]}],
    )
    assert blocked.status_code == 409

    # 取消第一单 → 额度释放
    assert client.post(
        f"/maintenances/{first['id']}/cancel", headers=h(SUPERVISOR), json={}
    ).status_code == 200
    second = _book(
        client,
        window=_window(120, 180),
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    )
    assert second.status_code == 200, second.text

    # 到期未开工的单也不占额度：把第二单窗口挪到过去
    conn = database.get_connection(tmp_db)
    try:
        conn.execute(
            "UPDATE maintenance_orders SET starts_at=?, ends_at=? WHERE id=?",
            (
                _iso(datetime.now(timezone.utc) - timedelta(hours=2)),
                _iso(datetime.now(timezone.utc) - timedelta(hours=1)),
                second.json()["id"],
            ),
        )
    finally:
        conn.close()
    third = _book(
        client,
        window=_window(120, 180),
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    )
    assert third.status_code == 200, third.text
    view = client.get(
        f"/maintenances/{second.json()['id']}/materials"
    ).json()
    assert view["occupies_quota"] is False


def test_material_list_replace_only_when_booked(client):
    # 没有批次时挂清单不可行 → 预订被拒绝
    no_stock = _book(
        client,
        material_lines=[{"qty": 1, "accepted_part_nos": ["P-A"]}],
    )
    assert no_stock.status_code == 409

    created = _batch(client, "P-A", "B1", 2, eta_min=-10)
    _receive(client, created.json()["id"], 2)  # 开工只能用实收库存
    order = _book(
        client,
        material_lines=[{"qty": 1, "accepted_part_nos": ["P-A"]}],
    ).json()
    assert client.post(
        f"/maintenances/{order['id']}/start", headers=h(SUPERVISOR)
    ).status_code == 200

    locked = _set_lines(
        client, order["id"], [{"qty": 1, "accepted_part_nos": ["P-A"]}]
    )
    assert locked.status_code == 409
    assert locked.json()["code"] == "material_list_locked_after_start"


def test_line_accepts_multiple_part_numbers_and_splits_across_batches(client):
    _batch(client, "P-A", "B1", 2, eta_min=-10)
    _batch(client, "P-B", "B2", 3, eta_min=-10)
    order = _book(
        client,
        material_lines=[{"qty": 4, "accepted_part_nos": ["P-A", "P-B"]}],
    )
    assert order.status_code == 200, order.text
    overview = client.get("/material-commitments").json()
    plan = overview["orders"][0]["lines"][0]["plan"]
    totals: dict[str, int] = {}
    for p in plan:
        totals[p["part_no"]] = totals.get(p["part_no"], 0) + p["qty"]
    assert totals == {"P-A": 2, "P-B": 2}


def test_adjust_supply_down_rejected_when_commitments_break(client):
    created = _batch(client, "P-A", "B1", 5, eta_min=-10)
    batch_id = created.json()["id"]
    order = _book(
        client,
        material_lines=[{"qty": 4, "accepted_part_nos": ["P-A"]}],
    ).json()

    blocked = _adjust(client, batch_id, 3)
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "spare_adjust_breaks_commitments"
    # 回滚：批次数据不变，承诺仍可行
    view = client.get(f"/spare-batches/{batch_id}").json()
    assert view["expected_qty"] == 5
    assert client.get("/material-commitments").json()["feasible"] is True
    assert client.get(f"/maintenances/{order['id']}").json()["status"] == "booked"


# --------------------------------------------------------------------------- #
# 开工领料
# --------------------------------------------------------------------------- #
def test_start_without_physical_stock_rejected_and_consumes_nothing(client):
    created = _batch(client, "P-A", "B1", 5, eta_min=-10)  # 只有预计到货，实收为 0
    batch_id = created.json()["id"]
    order = _book(
        client,
        material_lines=[{"qty": 3, "accepted_part_nos": ["P-A"]}],
    ).json()
    rejected = client.post(
        f"/maintenances/{order['id']}/start", headers=h(SUPERVISOR)
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] == "spares_not_physically_available"

    view = client.get(f"/maintenances/{order['id']}").json()
    assert view["status"] == "booked"  # 没有开工
    batch = client.get(f"/spare-batches/{batch_id}").json()
    assert batch["on_hand_qty"] == 0
    assert client.get("/material-issues").json() == []  # 没有扣任何料


def test_successful_start_draws_and_records_actual_batches(client):
    created = _batch(client, "P-A", "B1", 5)
    batch = created.json()
    _receive(client, batch["id"], 5)
    order = _book(
        client,
        material_lines=[{"qty": 3, "accepted_part_nos": ["P-A"]}],
    ).json()

    started = client.post(
        f"/maintenances/{order['id']}/start", headers=h(SUPERVISOR)
    )
    assert started.status_code == 200, started.text
    body = started.json()
    assert body["status"] == "in_progress"
    picks = body["material_draw"]["picks"]
    assert picks == [
        {
            "line_id": picks[0]["line_id"],
            "line_no": 0,
            "batch_id": batch["id"],
            "part_no": "P-A",
            "batch_ref": "B1",
            "qty": 3,
        }
    ]

    view = client.get(f"/spare-batches/{batch['id']}").json()
    assert view["received_qty"] == 5
    assert view["issued_qty"] == 3
    assert view["on_hand_qty"] == 2

    issues = client.get(f"/maintenances/{order['id']}/issues").json()
    assert len(issues) == 1
    assert issues[0]["qty"] == 3 and issues[0]["batch_id"] == batch["id"]


def test_start_must_avoid_batch_other_order_depends_on(client):
    """可复跑核心场景：本单也能用 B1，但 B1 是另一单离不开的备件，
    可行领法存在（本单改领 B2）时允许开工，且实际领料避开 B1。"""
    b1 = _batch(client, "P-A", "B1", 2).json()       # 只有单 1 接受 P-A
    b2 = _batch(client, "P-B", "B2", 5).json()       # 两单都接受 P-B
    _receive(client, b1["id"], 2)
    _receive(client, b2["id"], 5)

    active = _window(-5, 120)
    # 单 1：只要 P-A，离不开 B1（用边缘成员）
    order1 = _book(
        client,
        members=(1,),
        window=active,
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    ).json()
    # 单 2：P-A / P-B 都可，本可以去抢 B1，但 B1 必须留给单 1（用应用成员，
    # 与单 1 不重叠，两单窗口可同时处于可开工状态）
    order2 = _book(
        client,
        members=(4,),
        window=active,
        material_lines=[{"qty": 3, "accepted_part_nos": ["P-A", "P-B"]}],
    ).json()
    assert client.get("/material-commitments").json()["feasible"] is True

    started = client.post(
        f"/maintenances/{order2['id']}/start", headers=h(SUPERVISOR)
    )
    assert started.status_code == 200, started.text
    picks = started.json()["material_draw"]["picks"]
    assert all(p["batch_ref"] != "B1" for p in picks)
    assert {p["batch_ref"]: p["qty"] for p in picks} == {"B2": 3}

    # B1 一件未动，单 1 的承诺仍可兑现
    b1_view = client.get(f"/spare-batches/{b1['id']}").json()
    assert b1_view["issued_qty"] == 0
    assert b1_view["on_hand_qty"] == 2
    overview = client.get("/material-commitments").json()
    assert overview["feasible"] is True
    assert overview["active_order_ids"] == [order1["id"]]


def test_start_rejected_when_drawing_would_break_other_promise(client):
    active = _window(-5, 120)
    # 单 1 要 3 件 P-A：B1 实收 3 件（唯一实收盘），B9 未收 3 件只补承诺。
    b1 = _batch(client, "P-A", "B1", 3).json()
    _receive(client, b1["id"], 3)
    _batch(client, "P-A", "B9", 3, eta_min=-10)
    order1 = _book(
        client,
        members=(1,),
        window=active,
        material_lines=[{"qty": 3, "accepted_part_nos": ["P-A"]}],
    ).json()

    # 单 2 也要 2 件 P-A：承诺阶段靠 B9 未收量仍可行（总量 6 >= 5）；
    # 但开工时 B9 没有实收，单 2 只能抢 B1。若领走 2 件，单 1 开工时
    # B1 仅剩 1 件、B9 仍无实收 → 单 1 无法领齐，因此单 2 必须被拒绝。
    order2 = _book(
        client,
        members=(4,),
        window=active,
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    )
    assert order2.status_code == 200, order2.text
    rejected = client.post(
        f"/maintenances/{order2.json()['id']}/start", headers=h(SUPERVISOR)
    )
    assert rejected.status_code == 409
    assert rejected.json()["code"] in {
        "spares_not_physically_available",
        "spares_cannot_cover_without_breaking_promises",
    }
    assert client.get("/material-issues").json() == []
    assert client.get(f"/maintenances/{order1['id']}").json()["status"] == "booked"


def test_repeated_start_does_not_draw_again_and_restore_keeps_consumables(client):
    batch = _batch(client, "P-A", "B1", 5).json()
    _receive(client, batch["id"], 5)
    order = _book(
        client,
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    ).json()
    first = client.post(
        f"/maintenances/{order['id']}/start", headers=h(SUPERVISOR)
    )
    assert first.status_code == 200

    # 重复申请开工：幂等，不再次扣料
    replay = client.post(
        f"/maintenances/{order['id']}/start", headers=h(SUPERVISOR)
    )
    assert replay.status_code == 200
    assert "material_draw" not in replay.json()
    assert len(client.get("/material-issues").json()) == 1
    view = client.get(f"/spare-batches/{batch['id']}").json()
    assert view["issued_qty"] == 2

    # 恢复确认不退回已领用耗材
    client.post(
        f"/maintenances/{order['id']}/members/{EDGE_1}/confirm",
        headers=h(SUPERVISOR),
        json={"note": "完成"},
    )
    view = client.get(f"/spare-batches/{batch['id']}").json()
    assert view["issued_qty"] == 2
    assert view["on_hand_qty"] == 3


def test_legacy_order_without_material_list_keeps_old_rules(client):
    # 未申报备件的单：无批次也能预订、开工，行为与旧规则完全一致
    order = _book(client).json()
    started = client.post(
        f"/maintenances/{order['id']}/start", headers=h(SUPERVISOR)
    )
    assert started.status_code == 200
    assert "material_draw" not in started.json()
    assert started.json()["materials"]["has_material_list"] is False


def test_actual_issues_survive_restart(tmp_db, client):
    batch = _batch(client, "P-A", "B1", 4).json()
    _receive(client, batch["id"], 4)
    order = _book(
        client,
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    ).json()
    client.post(f"/maintenances/{order['id']}/start", headers=h(SUPERVISOR))

    database.init_db(tmp_db)  # 重启：仅建表，无任何自动释放/回退
    issues = client.get(f"/maintenances/{order['id']}/issues").json()
    assert len(issues) == 1
    assert issues[0]["qty"] == 2 and issues[0]["part_no"] == "P-A"
    view = client.get(f"/spare-batches/{batch['id']}").json()
    assert view["issued_qty"] == 2 and view["on_hand_qty"] == 2


# --------------------------------------------------------------------------- #
# 并发
# --------------------------------------------------------------------------- #
def test_concurrent_receives_cannot_overshoot_batch(tmp_db, client):
    batch = _batch(client, "P-A", "B1", 5).json()
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def worker():
        conn = database.get_connection(tmp_db)
        try:
            barrier.wait()
            spares_service.receive_batch(
                conn, SUPERVISOR, batch["id"], {"received_qty": 3}
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # 两笔各收 3、未收仅 5：恰好一笔成功
    assert len(errors) == 1
    assert errors[0].code == "spare_receive_exceeds_outstanding"
    view = client.get(f"/spare-batches/{batch['id']}").json()
    assert view["received_qty"] == 3


def test_concurrent_bookings_cannot_over_promise_same_stock(tmp_db, client):
    # 两个并发预订使用不同成员、互不重叠的窗口，隔离成员排期规则，
    # 只验证备件额度：同一批 3 件，两单各要 2 件，只能赢一个。
    _batch(client, "P-A", "B1", 3, eta_min=-10)
    base = datetime.now(timezone.utc)
    window_1 = {
        "starts_at": _iso(base + timedelta(minutes=30)),
        "ends_at": _iso(base + timedelta(minutes=90)),
    }
    window_2 = {
        "starts_at": _iso(base + timedelta(minutes=120)),
        "ends_at": _iso(base + timedelta(minutes=180)),
    }
    payloads = [
        {"member_ids": [1], **window_1,
         "material_lines": [{"qty": 2, "accepted_part_nos": ["P-A"]}]},
        {"member_ids": [4], **window_2,
         "material_lines": [{"qty": 2, "accepted_part_nos": ["P-A"]}]},
    ]
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def worker(payload: dict):
        conn = database.get_connection(tmp_db)
        try:
            barrier.wait()
            service.book_maintenance(conn, SUPERVISOR, payload)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(p,)) for p in payloads]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(errors) == 1
    assert errors[0].code == "spare_commitment_infeasible"
    view = client.get("/spare-batches").json()
    assert view["batches"][0]["committed_qty"] == 2


def test_concurrent_starts_cannot_issue_same_physical_units(tmp_db, client):
    # 两单各要 2 件，B1 实收 5 件（够两单领），B9 未收量只用于承诺。
    # 并发开工串行化后两单都应成功，但同一批实物不能被重复领用：
    # 总扣减恰好 4 件，B1 余量正确保留 1 件。两单用不同成员，隔离占用规则。
    b1 = _batch(client, "P-A", "B1", 5).json()
    _receive(client, b1["id"], 5)
    _batch(client, "P-A", "B9", 3, eta_min=-10)
    window = _window(-5, 90)
    o1 = _book(
        client, members=(1,), window=window,
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    ).json()
    o2 = _book(
        client, members=(4,), window=window,
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    ).json()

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

    t1 = threading.Thread(target=worker, args=(o1["id"],))
    t2 = threading.Thread(target=worker, args=(o2["id"],))
    t1.start(); t2.start()
    t1.join(); t2.join()

    assert errors == []
    issues = client.get("/material-issues").json()
    assert sum(i["qty"] for i in issues) == 4  # 没有重复领用
    assert {i["maintenance_id"] for i in issues} == {o1["id"], o2["id"]}
    view = client.get(f"/spare-batches/{b1['id']}").json()
    assert view["issued_qty"] == 4
    assert view["on_hand_qty"] == 1


def test_serial_start_rejected_when_physical_stock_cannot_cover_both(client):
    # 串行版本的超额领用防护，与并发测试互补，覆盖“掏空别人实收件”分支。
    # B1 实收 3 件：单 1、单 2 各要 2 件（共 4 件），B9 的未收量只让承诺纸面成立。
    # 因为无论哪一单先开工都会掏空另一单的实收件，两单开工都必须被拒，
    # 且拒绝不消耗任何料。
    b1 = _batch(client, "P-A", "B1", 3).json()
    _receive(client, b1["id"], 3)
    _batch(client, "P-A", "B9", 3, eta_min=-10)  # 未收，只让承诺成立
    window = _window(-5, 90)
    o1 = _book(
        client, members=(1,), window=window,
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    ).json()
    o2 = _book(
        client, members=(4,), window=window,
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    ).json()

    first = client.post(f"/maintenances/{o1['id']}/start", headers=h(SUPERVISOR))
    assert first.status_code == 409
    assert first.json()["code"] == "spares_cannot_cover_without_breaking_promises"
    second = client.post(f"/maintenances/{o2['id']}/start", headers=h(SUPERVISOR))
    assert second.status_code == 409
    assert second.json()["code"] == "spares_cannot_cover_without_breaking_promises"
    # 两次拒绝都没有扣料，排期都保持 booked
    assert client.get("/material-issues").json() == []
    for oid in (o1["id"], o2["id"]):
        assert client.get(f"/maintenances/{oid}").json()["status"] == "booked"
    view = client.get(f"/spare-batches/{b1['id']}").json()
    assert view["on_hand_qty"] == 3


def test_cancelled_order_frees_physical_stock_for_later_start(client):
    # 串行“先拒绝、取消释放后放行”：B1 实收 3 件，B9 未收 2 件只让承诺成立。
    # 单 1、单 2 各要 2 件：预订都成功，但物理总量不足 → 开工被拒；
    # 取消单 1（不再占额度）后，单 2 可正常领料开工。
    b1 = _batch(client, "P-A", "B1", 3).json()
    _receive(client, b1["id"], 3)
    _batch(client, "P-A", "B9", 2, eta_min=-10)
    window = _window(-5, 90)
    o1 = _book(
        client, members=(1,), window=window,
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    ).json()
    o2 = _book(
        client, members=(4,), window=window,
        material_lines=[{"qty": 2, "accepted_part_nos": ["P-A"]}],
    ).json()

    blocked = client.post(f"/maintenances/{o2['id']}/start", headers=h(SUPERVISOR))
    assert blocked.status_code == 409
    assert blocked.json()["code"] == "spares_cannot_cover_without_breaking_promises"
    assert client.get("/material-issues").json() == []

    assert client.post(
        f"/maintenances/{o1['id']}/cancel", headers=h(SUPERVISOR), json={}
    ).status_code == 200
    started = client.post(f"/maintenances/{o2['id']}/start", headers=h(SUPERVISOR))
    assert started.status_code == 200, started.text
    picks = started.json()["material_draw"]["picks"]
    assert sum(p["qty"] for p in picks) == 2
    view = client.get(f"/spare-batches/{b1['id']}").json()
    assert view["issued_qty"] == 2 and view["on_hand_qty"] == 1
