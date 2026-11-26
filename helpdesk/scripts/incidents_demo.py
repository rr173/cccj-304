"""联合事故处置：误并拆回后“哪起能结案、哪起还缺确认”的可复跑示例。

每次运行都重置 runtime/incidents-demo.db，可反复运行。

主线（对应题目给出的 B 并入 A、A 再并入 C，再撤销第一笔）：
  1. 接入 3 份报障：rA/rC 归网络组赵衡，rB 归系统组钱雯。
  2. 分别创建事故 A(rA)、B(rB)、C(rC)。
  3. B 并入 A（m1），A 再并入 C（m2）；按 B 编号可查到它当前在 C 下，
     并能看到两笔并案记录。报障编号/分组/实际负责人始终不变。
  4. 赵衡分别确认 rA、rC 修复就绪；钱雯尚未确认 rB。
  5. 发现 B 是误并：按 m1 撤销第一笔合并 -> B 恢复独立，A 仍在 C 下，
     m2 保持生效。
  6. 此时 C（含 A 的 rA 与 C 自己的 rC）每条报障都有有效确认，可以统一结案；
     B 仍缺钱雯对 rB 的确认，结案被 409 拒绝并列出未确认项。
  7. 钱雯补确认 rB 后，B 也可结案。
  8. 重开数据库连接（模拟服务重启）后，归属、报障、记录与结案结果仍可查询。

附加小节演示“先撤销第二笔”：B 会随 A 一起拆回。

运行：python scripts/incidents_demo.py
"""
from __future__ import annotations

import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import database, incident_service, seed  # noqa: E402
from app.main import app  # noqa: E402

SUPERVISOR, ZHAO, QIAN, SUN = 1, 2, 3, 4
NET_GROUP, SYS_GROUP = 1, 2


def banner(title: str) -> None:
    print("\n" + "=" * 84)
    print(f"  {title}")
    print("=" * 84)


def show(label: str, data) -> None:
    print(f"-- {label}")
    print(json.dumps(data, ensure_ascii=False, indent=2))


def ids(items, key="id"):
    return [x[key] for x in items]


def main() -> None:
    demo_db = (
        pathlib.Path(__file__).resolve().parent.parent
        / "runtime"
        / "incidents-demo.db"
    )
    database.DB_PATH = demo_db
    seed.seed(str(demo_db), reset=True)

    with TestClient(app) as client:
        def call(method: str, path: str, actor: int | None = SUPERVISOR, **kw):
            headers = kw.pop("headers", {})
            if actor is not None:
                headers["X-Staff-Id"] = str(actor)
            return client.request(method, path, headers=headers, **kw)

        def ok(resp, context: str):
            if resp.status_code >= 400:
                raise AssertionError(f"{context} -> {resp.status_code}: {resp.text}")
            return resp.json()

        def open_report(ref: str, group: int) -> int:
            resp = client.post(
                "/reports",
                json={
                    "source": "local-monitor",
                    "event_ref": ref,
                    "content": "同一故障被不同值班组分别上报",
                    "group_id": group,
                },
            )
            return ok(resp, f"接入 {ref}")["report"]["id"]

        def create_incident(*report_ids: int) -> int:
            data = ok(
                call("POST", "/incidents", json={"report_ids": list(report_ids)}),
                f"用报障 {report_ids} 创建事故",
            )
            return data["id"]

        # ------------------------------------------------------------ 1. 接入
        banner("1. 三份报障：编号/分组/实际负责人（与事故轴线相互独立）")
        rA = open_report("INC-A", NET_GROUP)   # 赵衡
        rB = open_report("INC-B", SYS_GROUP)   # 钱雯
        rC = open_report("INC-C", NET_GROUP)   # 赵衡
        for rid in (rA, rB, rC):
            d = client.get(f"/reports/{rid}").json()
            print(
                f"报障 #{rid}: 组={d['group_id']} 负责人={d['owner_name']}"
                f"({d['owner_id']}) 状态={d['status']}"
            )

        # ------------------------------------------------------------ 2. 建事故
        banner("2. 主管分别创建事故 A / B / C")
        A = create_incident(rA)
        B = create_incident(rB)
        C = create_incident(rC)
        print(f"A=#{A}(报障 {rA})  B=#{B}(报障 {rB})  C=#{C}(报障 {rC})")

        # ------------------------------------------- 3. B 并入 A，A 再并入 C
        banner("3. 并案：B 并入 A（m1），A 再并入 C（m2）")
        m1 = ok(
            call("POST", f"/incidents/{B}/merge",
                 json={"target_incident_id": A}),
            "B 并入 A",
        )
        m2 = ok(
            call("POST", f"/incidents/{A}/merge",
                 json={"target_incident_id": C}),
            "A 并入 C",
        )
        m1_id, m2_id = m1["id"], m2["id"]
        print(f"并案记录 m1=#{m1_id} (B#{B} -> A#{A})，m2=#{m2_id} (A#{A} -> C#{C})")

        b_view = ok(call("GET", f"/incidents/{B}", actor=None), f"按 B#{B} 查询")
        show(
            f"被并入编号 B#{B} 仍可查询，当前在事故 #{b_view['current_incident_id']} 下",
            {
                "id": b_view["id"],
                "state": b_view["state"],
                "current_incident_id": b_view["current_incident_id"],
                "attribution_chain": [x["id"] for x in b_view["attribution_chain"]],
                "report_ids": b_view["report_ids"],
                "merge_records": [
                    {
                        "id": m["id"],
                        "source": m["source_incident_id"],
                        "target": m["target_incident_id"],
                        "active": m["active"],
                    }
                    for m in b_view["merge_records"]
                ],
            },
        )
        assert b_view["current_incident_id"] == C
        assert b_view["report_ids"] == [rA, rB, rC]

        # 事故中的报障不能单独结案
        blocked = call("POST", f"/reports/{rB}/close",
                       json={"note": "想单独结"}, actor=QIAN)
        assert blocked.status_code == 409
        print(f"报障 #{rB} 单独结案被拒：{blocked.json()['code']}")

        # ------------------------------------------- 4. 负责人分别确认修复就绪
        banner("4. 修复就绪由各报障当时的负责人分别确认（钱雯暂不确认 rB）")
        ok(call("POST", f"/reports/{rA}/confirm-fix", actor=ZHAO), "赵衡确认 rA")
        ok(call("POST", f"/reports/{rC}/confirm-fix", actor=ZHAO), "赵衡确认 rC")
        forbidden = call("POST", f"/reports/{rB}/confirm-fix", actor=ZHAO)
        assert forbidden.status_code == 403
        print(f"赵衡不能替钱雯确认 rB -> {forbidden.status_code}（仅当前负责人可确认）")

        # ------------------------------------------- 5. 撤销第一笔（误并）
        banner("5. 发现 B 是误并：按 m1 撤销第一笔合并")
        undone = ok(
            call("POST", f"/incident-merges/{m1_id}/undo",
                 json={"note": "B 与本起无关，拆回误并分支"}),
            "撤销 m1",
        )
        print("撤销返回 undone =", undone["undone"], "，恢复独立事故 #",
              undone["source_incident"]["id"])

        Bv = ok(call("GET", f"/incidents/{B}", actor=None), f"B#{B}")
        Av = ok(call("GET", f"/incidents/{A}", actor=None), f"A#{A}")
        Cv = ok(call("GET", f"/incidents/{C}", actor=None), f"C#{C}")
        print(f"撤销 m1 后：B 的根=#{Bv['root_incident_id']}（独立）；"
              f"A 的根=#{Av['root_incident_id']}；C 的根=#{Cv['root_incident_id']}")
        assert Bv["root_incident_id"] == B
        assert Av["root_incident_id"] == C  # A 仍在 C 下，m2 保持生效
        assert Cv["report_ids"] == [rA, rC]

        # ------------------------------------------- 6. 谁能结、谁还缺确认
        banner("6. 拆回后的结案判断")
        print(f"事故 C#{C}（含 A#{A}）所辖报障 {Cv['report_ids']}，"
              f"未确认 {Cv['unconfirmed_report_ids']}，"
              f"可结案={Cv['ready_to_close']}")
        print(f"事故 B#{B} 所辖报障 {Bv['report_ids']}，"
              f"未确认 {Bv['unconfirmed_report_ids']}，"
              f"可结案={Bv['ready_to_close']}")
        assert Cv["ready_to_close"] is True
        assert Bv["ready_to_close"] is False
        assert Bv["unconfirmed_report_ids"] == [rB]

        fail_resp = call(
            "POST", f"/incidents/{B}/close",
            json={"note": "试图提前结 B"},
        )
        assert fail_resp.status_code == 409
        show("B 结案被拒（409），未确认项", fail_resp.json().get("details"))

        closed_c = ok(
            call("POST", f"/incidents/{C}/close",
                 json={"note": "rA/rC 均经当前负责人确认，统一结案"}),
            f"结案 C#{C}",
        )
        show(f"事故 C#{C} 一次结清的报障", {
            "closed_report_ids": closed_c["closed_report_ids"],
            "closed_count": closed_c["closed_count"],
        })
        assert closed_c["closed_report_ids"] == [rA, rC]
        for rid in (rA, rC):
            d = client.get(f"/reports/{rid}").json()
            assert d["status"] == "closed"
            assert [n["kind"] for n in d["notes"]] == ["closure"]

        # ------------------------------------------- 7. 钱雯补确认后 B 可结
        banner("7. 钱雯补确认 rB 后，B 也可统一结案")
        ok(call("POST", f"/reports/{rB}/confirm-fix", actor=QIAN), "钱雯确认 rB")
        closed_b = ok(
            call("POST", f"/incidents/{B}/close",
                 json={"note": "rB 修复确认齐全，B 结案"}),
            f"结案 B#{B}",
        )
        print("B 本次结清报障：", closed_b["closed_report_ids"])
        assert closed_b["closed_report_ids"] == [rB]

        # 已结事故不能再拆回
        undo_after_close = call("POST", f"/merges/{m2_id}/undo")
        assert undo_after_close.status_code == 409
        print(f"已结后再撤销 m2 被拒：{undo_after_close.json()['code']}")

        # ------------------------------------------- 8. 第二种撤销顺序
        banner("8. 附加：若先撤销第二笔 m2，B 会随 A 一起拆回")
        d1 = open_report("INC-D", NET_GROUP)
        e1 = open_report("INC-E", SYS_GROUP)
        f1 = open_report("INC-F", NET_GROUP)
        D = create_incident(d1)
        E = create_incident(e1)
        F = create_incident(f1)
        n1 = ok(call("POST", f"/incidents/{E}/merge",
                     json={"target_incident_id": D}), "E->D")["id"]
        n2 = ok(call("POST", f"/incidents/{D}/merge",
                     json={"target_incident_id": F}), "D->F")["id"]
        ok(call("POST", f"/merges/{n2}/undo", json={"note": "先撤第二笔"}),
           "撤销 n2")
        Dv = call("GET", f"/incidents/{D}", actor=None).json()
        Ev = call("GET", f"/incidents/{E}", actor=None).json()
        Fv = call("GET", f"/incidents/{F}", actor=None).json()
        print(f"撤 n2 后：D 根=#{Dv['root_incident_id']}（独立），"
              f"E 根=#{Ev['root_incident_id']}（仍在 D 下，随 D 一起拆回），"
              f"F 根=#{Fv['root_incident_id']}")
        assert Dv["root_incident_id"] == D
        assert Ev["root_incident_id"] == D
        assert set(Dv["report_ids"]) == {d1, e1}

    # ------------------------------------------------ 重启后仍可查询
    banner("9. 模拟服务重启：重跑建表脚本并用全新连接查询")
    database.init_db(str(demo_db))
    conn = database.get_connection(demo_db)
    try:
        c_view = incident_service.get_incident(conn, C)
        b_view2 = incident_service.get_incident(conn, B)
        print(f"重启后 C#{C}: status={c_view['status']} "
              f"closed_report_ids 对应 reports="
              f"{[r['id'] for r in c_view['reports']]}")
        print(f"重启后 B#{B}: status={b_view2['status']} "
              f"reports={b_view2['report_ids']}")
        assert c_view["status"] == "closed"
        assert b_view2["status"] == "closed"
        rows = conn.execute(
            "SELECT report_id FROM report_notes WHERE kind='closure' ORDER BY id"
        ).fetchall()
        print("所有报障的 closure 记录：", [r["report_id"] for r in rows])
    finally:
        conn.close()

    print("\n示例完成：拆回误并的 B 后，C（含 A）确认齐全可结案，"
          "B 当时仍缺 rB 的负责人确认；补确认后 B 结案。")


if __name__ == "__main__":
    main()
