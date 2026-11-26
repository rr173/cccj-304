"""报告接入幂等性、初始责任人、换接收人不溯及既往。"""
from __future__ import annotations

from tests.conftest import NET_GROUP, QIAN, SUN, SUPERVISOR, ZHAO, h


def _ingest(client, ref: str, content: str = "打印机离线", group: int = NET_GROUP):
    return client.post(
        "/reports",
        json={
            "source": "local-monitor",
            "event_ref": ref,
            "content": content,
            "group_id": group,
        },
    )


def test_ingest_sets_initial_owner_to_group_receiver(client):
    r = _ingest(client, "E-1001")
    assert r.status_code == 200
    body = r.json()
    assert body["duplicate"] is False
    assert body["report"]["owner_id"] == ZHAO
    assert body["report"]["status"] == "open"


def test_same_content_redelivery_returns_original(client):
    first = _ingest(client, "E-1002").json()["report"]
    again = _ingest(client, "E-1002")
    assert again.status_code == 200
    body = again.json()
    assert body["duplicate"] is True
    assert body["report"]["id"] == first["id"]


def test_different_content_same_key_is_rejected(client):
    _ingest(client, "E-1003", "原始内容")
    r = _ingest(client, "E-1003", "被篡改过的内容")
    assert r.status_code == 409
    # 被拒收后原件仍可按同内容重取回
    again = _ingest(client, "E-1003", "原始内容")
    assert again.json()["duplicate"] is True


def test_change_receiver_does_not_retroactively_change_owners(client):
    old = _ingest(client, "E-1004").json()["report"]
    assert old["owner_id"] == ZHAO

    r = client.put(
        f"/directory/groups/{NET_GROUP}/receiver",
        json={"receiver_id": SUN},
        headers=h(SUPERVISOR),
    )
    assert r.status_code == 200 and r.json()["receiver_id"] == SUN

    # 已有报告负责人不变
    detail = client.get(f"/reports/{old['id']}").json()
    assert detail["owner_id"] == ZHAO

    # 新报告归新接收人
    new = _ingest(client, "E-1005").json()["report"]
    assert new["owner_id"] == SUN


def test_non_supervisor_cannot_change_receiver(client):
    r = client.put(
        f"/directory/groups/{NET_GROUP}/receiver",
        json={"receiver_id": SUN},
        headers=h(ZHAO),
    )
    assert r.status_code == 403


def test_unknown_group_on_ingest_is_404(client):
    r = client.post(
        "/reports",
        json={
            "source": "x",
            "event_ref": "E-9",
            "content": "c",
            "group_id": 999,
        },
    )
    assert r.status_code == 404
