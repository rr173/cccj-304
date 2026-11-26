"""端到端业务演示（不依赖外部系统，全部走 HTTP 接口）。

演示主线：
  A. 接入幂等：同内容重送返回原件，不同内容拒绝
  B. 三种视角：组看得到的未结报告 / 每人实际承担 / 更换接收人不溯及既往
  C. 两个重叠邀请的真实竞争：先接受者赢，另一份整个剩余移交被拒绝
  D. 发出后摘要冻结、期间新报告不随邀请走、已结案条目跳过、空交接
  E. 交还原负责人仍拒绝整个剩余移交
  F. 移交后旧负责人失去结案权限；跨组移动后实际负责人不变

直接运行：python scripts/demo.py
"""
from __future__ import annotations

import json
import pathlib
import sys

# 允许从 scripts/ 直接运行
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

from app import database, seed  # noqa: E402
from app.main import app  # noqa: E402

# 固定身份（与 seed 对应）
SUPERVISOR, ZHAO, QIAN, SUN = 1, 2, 3, 4
NET_GROUP, SYS_GROUP = 1, 2
NAMES = {1: "林岚(主管)", 2: "赵衡", 3: "钱雯", 4: "孙澈"}


def banner(title: str) -> None:
    print("\n" + "=" * 78)
    print(f"  {title}")
    print("=" * 78)


def show(label: str, data) -> None:
    print(f"-- {label}")
    print(json.dumps(data, ensure_ascii=False, indent=2))


def main() -> None:
    demo_db = pathlib.Path(__file__).resolve().parent.parent / "runtime" / "demo.db"
    database.DB_PATH = demo_db
    seed.seed(str(demo_db), reset=True)

    with TestClient(app) as c:
        def call(method: str, path: str, actor: int | None = None, **kwargs):
            headers = kwargs.pop("headers", {})
            if actor is not None:
                headers["X-Staff-Id"] = str(actor)
            resp = getattr(c, method)(path, headers=headers, **kwargs)
            if resp.status_code >= 400:
                raise AssertionError(
                    f"{method.upper()} {path} -> {resp.status_code}: {resp.text}"
                )
            return resp.json()

        def ingest(ref: str, content: str, group: int = NET_GROUP):
            return call(
                "post", "/reports",
                json={"source": "local-sim", "event_ref": ref,
                      "content": content, "group_id": group},
            )

        # --------------------------------------------------------------- A
        banner("A. 接入幂等：(来源, 事件编号) 唯一确定一份报告")
        first = ingest("INC-100", "核心交换机端口 Gi0/1 频繁抖动")
        show("首次接入（duplicate=false，负责人=网络组当前接收人赵衡）", first)
        redeliver = ingest("INC-100", "核心交换机端口 Gi0/1 频繁抖动")
        show("同内容重送（返回原件 id，duplicate=true，不产生新数据）", redeliver)
        try:
            ingest("INC-100", "被篡改过的不同内容")
        except AssertionError as exc:
            print(f"-- 不同内容重送被拒绝 -> {exc}")

        # --------------------------------------------------------------- B
        banner("B. 三种视角：组视图 / 个人实际承担 / 换接收人不溯及既往")
        r2 = ingest("INC-101", "VPN 网关证书即将过期")["report"]
        r3 = ingest("INC-200", "计费数据库主从延迟 12s", group=SYS_GROUP)["report"]
        net_view = c.get("/reports", params={"group_id": NET_GROUP}).json()
        show("网络组现在看得到的未结报告（按组归属，与负责人无关）",
             [{"id": x["id"], "owner": NAMES[x["owner_id"]]} for x in net_view["open_reports"]])
        show("赵衡实际承担的未结案件与当前分组",
             {
                 "open_reports": [x["id"] for x in
                                  call("get", "/reports/mine", ZHAO)["open_reports"]],
                 "current_groups": [g["name"] for g in
                                    call("get", "/reports/mine", ZHAO)["current_groups"]],
             })
        call("put", f"/directory/groups/{NET_GROUP}/receiver", SUPERVISOR,
             json={"receiver_id": SUN})
        r4 = ingest("INC-102", "新接入期间产生的报告")["report"]
        # 换回来，方便后续主线
        call("put", f"/directory/groups/{NET_GROUP}/receiver", SUPERVISOR,
             json={"receiver_id": ZHAO})
        r2_owner = NAMES[c.get(f"/reports/{r2['id']}").json()["owner_id"]]
        print(f"-- 主管把网络组接收人换成孙澈：旧报告 INC-101 负责人仍为 "
              f"{r2_owner}，新报告 INC-102 负责人为 {NAMES[r4['owner_id']]}")

        # --------------------------------------------------------------- C
        banner("C. 两个重叠邀请的真实竞争：同一报告同时挂在两份待接受邀请里")
        shared = ingest("INC-300", "存储阵列双控制器之一离线")["report"]
        only_sun = ingest("INC-301", "备份窗口任务连续两天失败")["report"]
        only_qian = ingest("INC-302", "监控探针心跳丢失")["report"]
        inv_a = call("post", "/invitations", ZHAO,
                     json={"to_owner_id": SUN,
                           "report_ids": [shared["id"], only_sun["id"]]})
        inv_b = call("post", "/invitations", ZHAO,
                     json={"to_owner_id": QIAN,
                           "report_ids": [shared["id"], only_qian["id"]]})
        print(f"-- 邀请 #{inv_a['id']} -> 孙澈；邀请 #{inv_b['id']} -> 钱雯；"
              f"报告 {shared['id']} 同时在两份邀请中，责任仍属赵衡")
        out_a = call("post", f"/invitations/{inv_a['id']}/respond", SUN,
                     json={"accept": True})
        show(f"孙澈先接受邀请 #{inv_a['id']}", out_a["outcome"])
        out_b = call("post", f"/invitations/{inv_b['id']}/respond", QIAN,
                     json={"accept": True})
        show(f"钱雯再接受重叠邀请 #{inv_b['id']}：剩余移交整体拒绝", out_b["outcome"])
        owners = {rid: NAMES[c.get(f"/reports/{rid}").json()["owner_id"]]
                  for rid in (shared["id"], only_sun["id"], only_qian["id"])}
        show("竞争后的实际责任归属（钱雯一份都拿不到，无部分移交）", owners)

        # --------------------------------------------------------------- D
        banner("D. 摘要冻结 / 期间新报告留原主 / 结案跳过 / 空交接")
        r5 = ingest("INC-400", "机房精密空调回风温度偏高")["report"]
        call("post", f"/reports/{r5['id']}/summary", ZHAO,
             json={"note": "初判：压缩机老化"})
        inv_c = call("post", "/invitations", ZHAO,
                     json={"to_owner_id": SUN, "report_ids": [r5["id"]]})
        call("post", f"/reports/{r5['id']}/summary", ZHAO,
             json={"note": "复检：实为温度传感器漂移"})
        frozen = call("get", f"/invitations/{inv_c['id']}", SUN)
        show(f"邀请 #{inv_c['id']} 仍展示发出时摘要（实时摘要已变更）",
             {"snapshot_summary": frozen["items"][0]["snapshot_summary"],
              "live_summary": c.get(f"/reports/{r5['id']}").json()["summary"]})

        # 等待期间新来的报告留在原负责人名下，不进任何邀请
        r_new = ingest("INC-401", "邀请等待期间新进来的报障")["report"]
        print(f"-- 等待期间新报告 {r_new['id']} 负责人：{NAMES[r_new['owner_id']]}（赵衡）")

        # 一份混合邀请：一份已结案（跳过）+ 一份未结案（接手）
        r6 = ingest("INC-500", "待结案条目")["report"]
        r7 = ingest("INC-501", "待移交条目")["report"]
        inv_d = call("post", "/invitations", ZHAO,
                     json={"to_owner_id": QIAN,
                           "report_ids": [r6["id"], r7["id"]]})
        call("post", f"/reports/{r6['id']}/close", ZHAO, json={"note": "自行修复结案"})
        out_d = call("post", f"/invitations/{inv_d['id']}/respond", QIAN,
                     json={"accept": True})
        show(f"混合邀请 #{inv_d['id']}：已结案跳过、未结案接手", out_d["outcome"])

        # 全部结案后的接受 = 空交接
        inv_e = call("post", "/invitations", ZHAO,
                     json={"to_owner_id": SUN, "report_ids": [r5["id"]]})
        call("post", f"/reports/{r5['id']}/close", ZHAO, json={"note": "更换传感器后结案"})
        out_e = call("post", f"/invitations/{inv_e['id']}/respond", SUN,
                     json={"accept": True})
        show(f"全部结案后接受邀请 #{inv_e['id']}：空交接，责任不变", out_e["outcome"])

        # --------------------------------------------------------------- E
        banner("E. 曾交给别人、即使交还原负责人，也拒绝整个剩余移交")
        e1 = ingest("INC-600", "会被绕一圈交回的报告")["report"]
        e2 = ingest("INC-601", "同一份邀请里的连带报告")["report"]
        original = call("post", "/invitations", ZHAO,
                        json={"to_owner_id": SUN, "report_ids": [e1["id"], e2["id"]]})
        detour = call("post", "/invitations", ZHAO,
                      json={"to_owner_id": QIAN, "report_ids": [e1["id"]]})
        call("post", f"/invitations/{detour['id']}/respond", QIAN,
             json={"accept": True})
        back = call("post", "/invitations", QIAN,
                    json={"to_owner_id": ZHAO, "report_ids": [e1["id"]]})
        call("post", f"/invitations/{back['id']}/respond", ZHAO,
             json={"accept": True})
        print(f"-- 报告 {e1['id']} 赵衡 -> 钱雯 -> 赵衡，当前负责人又是赵衡")
        out_f = call("post", f"/invitations/{original['id']}/respond", SUN,
                     json={"accept": True})
        show(f"孙澈接受原始邀请 #{original['id']}：整个剩余移交被拒", out_f["outcome"])

        # --------------------------------------------------------------- F
        banner("F. 旧权限失效 + 跨组移动后谁仍要处理")
        g = ingest("INC-700", "跨组移动演示报告")["report"]
        inv_g = call("post", "/invitations", ZHAO,
                     json={"to_owner_id": SUN, "report_ids": [g["id"]]})
        call("post", f"/invitations/{inv_g['id']}/respond", SUN,
             json={"accept": True})
        try:
            call("post", f"/reports/{g['id']}/close", ZHAO,
                 json={"note": "旧负责人尝试结案"})
        except AssertionError as exc:
            print(f"-- 移交后赵衡按旧权限结案被拒 -> {exc}")
        moved = call("post", f"/reports/{g['id']}/move", SUPERVISOR,
                     json={"group_id": SYS_GROUP})
        show("主管把报告移到系统组（分组变了，实际负责人不变）",
             {"id": moved["id"], "group": moved["group_name"],
              "owner": NAMES[moved["owner_id"]]})
        sys_view = c.get("/reports", params={"group_id": SYS_GROUP}).json()["open_reports"]
        print(f"-- 系统组未结视图包含该报告：{any(x['id'] == g['id'] for x in sys_view)}")
        sun_mine = call("get", "/reports/mine", SUN)
        print(f"-- 孙澈的未结案件仍包含它：{any(x['id'] == g['id'] for x in sun_mine['open_reports'])}")
        closed = call("post", f"/reports/{g['id']}/close", SUN,
                      json={"note": "由实际负责人孙澈跨组结案"})
        show("孙澈正常结案", {"id": closed["id"], "status": closed["status"],
                            "owner": NAMES[closed["owner_id"]]})

        # 幂等结果：重试看到同一次结果
        retry = call("post", f"/invitations/{inv_g['id']}/respond", SUN,
                     json={"accept": True})
        print(f"-- 已决定的邀请重试：status={retry['status']}，"
              f"outcome id 保持 {retry['outcome']['id']}（同一次确定结果）")

        print("\n演示完成。数据库文件：", demo_db)


if __name__ == "__main__":
    main()
