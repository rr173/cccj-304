# 服务台报障处理后端（FastAPI + SQLite）

本地模拟系统报障的临时归类、值班责任与移交邀请。**不接外部告警源、不做自动分派、不发通知。**

## 领域规则（与实现一一对应）

### 1. 报告接入：由 `(来源 source, 事件编号 event_ref)` 唯一确定

| 重送情况 | 行为 |
| --- | --- |
| 同内容重送 | 返回原件（响应 `duplicate=true`），不产生任何新数据 |
| 不同内容 | `409` 拒绝，原件保留 |

新报告进入某组时，负责人 = **该组当前接收人（值班人）**。

### 2. 分组 ≠ 接手（两条独立轴线）

- **主管**可以移动任意**未结案**报告到另一组：只改 `group_id`，负责人不变。
- **主管**可以为某组更换接收人：只影响**之后**的新报告，已有报告负责人一律不变。
- 组视图（`GET /reports?group_id=`）回答“各组现在看得到的未结报告”；
  个人视图（`GET /reports/mine`）回答“每人实际承担的报告”，并附这些案件当前所在分组。

### 3. 负责人的处置权

- 只有**当前负责人**能对自己的未结案件留公开摘要或结案（主管也不能代写/代结）。
- 移交完成后旧负责人立刻失去权限（再结案返回 `403`）。

### 4. 移交邀请（独立于“移动组”的另一条操作）

- 当前负责人可向**另一位**值班人发出邀请，列出自己选择的未结案编号，
  条目**冻结发出时的摘要与状态**；之后实时摘要怎么改，邀请里展示的仍是旧摘要。
- 同一报告允许同时出现在**多份尚未接受**的邀请中；邀请挂起不改变任何责任。
- 等待期间新来的报告留在原负责人名下，不会被任何既有邀请带走。
- 受邀人回应（整个判定在一个 `BEGIN IMMEDIATE` 事务内，并发安全）：
  - 邀请中**已结案**的报告 → 记入 `skipped_ids`；
  - 仍未结案的报告，只要在邀请发出后**曾交给过别人**（哪怕又交还原负责人）
    → **整个剩余移交拒绝**，所有未结案条目记入 `rejected_ids`，不存在部分移交；
  - 其余未结案条目整体接手，记入 `accepted_ids`；
  - 无剩余可接（全部已结案）→ 状态仍为 accepted，但返回**空交接**，不改任何责任；
  - 受邀人显式拒绝 → 未结案条目全部进 `rejected_ids`。
- 一份邀请**只有一次确定结果**：之后同一受邀人（或任何人）再调用，返回同一份 outcome。

## 数据模型（SQLite，`app/database.py`）

`staff` / `groups` / `reports` / `report_notes` / `owner_history` /
`group_history` / `invitations` / `invitation_items` / `transfer_outcomes`

关键设计：

- `reports.group_id`（现在归哪组看）与 `reports.owner_id`（实际谁负责）分列，互不联动。
- `invitation_items.owner_history_marker` 记录发出时的负责人变更水位线，
  接受时检查 `owner_history` 是否出现过更新的记录——用自增 id 而非时间戳比较，
  同一秒内发生的移交也能正确判定“曾交给别人”。
- `transfer_outcomes` 与邀请一对一，保存 `accepted/skipped/rejected` 三份编号清单。

## 目录与身份

`python3 -m app.seed` 写入固定演示数据（id 稳定，方便用 `X-Staff-Id` 头模拟身份）：

| id | 值班人 | 角色 |
| -- | -- | -- |
| 1 | 林岚 | 主管 |
| 2 | 赵衡 | 网络组接收人 |
| 3 | 钱雯 | 系统组接收人 |
| 4 | 孙澈 | 系统组值班人（常作受邀人） |

组：1=网络组（接收人赵衡），2=系统组（接收人钱雯）。
身份仅通过请求头 `X-Staff-Id: <id>` 识别，纯本地模拟，无外部认证。

## 运行

```bash
pip install -r requirements.txt
python3 -m app.seed                      # 初始化并写入演示目录（重置 runtime/helpdesk.db）
python3 -m uvicorn app.main:app --reload # http://127.0.0.1:8000/docs 查看交互式文档
```

## 测试与端到端演示

```bash
python3 -m pytest -q          # 24 个测试，各自使用独立临时数据库
python3 scripts/demo.py       # 六个场景的完整 HTTP 级演示，输出每一步的真实响应
```

`scripts/demo.py` 覆盖：接入幂等与拒收、三种视角、**两个重叠邀请的真实竞争**、
摘要冻结/新报告留原主/跳过/空交接、交还原负责人仍整体拒绝、
旧权限失效与**跨组移动后实际负责人不变**。

## HTTP 接口一览

| 方法 & 路径 | 操作人 | 说明 |
| --- | --- | --- |
| `POST /reports` | 无需身份（模拟系统接入） | 幂等接入；`duplicate` 标明是否重送 |
| `GET /reports?group_id=` | 任意 | 各组看得到的未结报告 |
| `GET /reports/mine` | 值班人 | 我的未结案件 + 当前分组 |
| `GET /reports/{id}` | 任意 | 详情，含公开摘要/结案记录、负责人变更轨迹 |
| `POST /reports/{id}/move` | 主管 | 移动未结案报告到另一组（不动负责人） |
| `POST /reports/{id}/summary` | 当前负责人 | 留公开处置摘要 |
| `POST /reports/{id}/close` | 当前负责人 | 结案 |
| `GET /directory/staff` · `GET /directory/groups` | 任意 | 目录 |
| `PUT /directory/groups/{id}/receiver` | 主管 | 更换组接收人（不溯及既往） |
| `POST /invitations` | 当前负责人 | 发起移交邀请（条目快照冻结） |
| `GET /invitations/sent` · `GET /invitations/received` | 值班人 | 我发出/收到的邀请 |
| `GET /invitations/{id}` | 当事双方 | 邀请详情（含快照与最终 outcome） |
| `POST /invitations/{id}/respond` | 受邀人 | `{"accept": true|false}`；结果一次性、重试幂等 |

错误约定：`403` 权限不足、`404` 资源不存在、`409` 状态/幂等冲突、`422` 请求不合法。
