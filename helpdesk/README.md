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

### 5. 检修许可：预订成功 ≠ 现场获准开工

服务池目录是 `app/catalog.py` 中的固定配置，不连接真实设备或外部监控。每个成员只属于一个池：

| 池 id / code | 成员 id / code | 最低在线 |
| --- | --- | ---: |
| `1` / `edge`（边缘接入池） | `1..3` / `edge-1..edge-3` | 2 |
| `2` / `application`（应用服务池） | `4..7` / `app-1..app-4` | 2 |
| `3` / `data`（数据服务池） | `8..12` / `data-1..data-5` | 3 |

路径或请求中的成员既可以传整数 id，也可以传 `edge-1` 这类 code。

许可状态机：

```text
booked（已预订） --start--> in_progress（检修中） --最后一人确认--> completed
       |
       +--cancel--> cancelled（仅未开工可取消）
```

规则：

- 主管用 `POST /maintenances` 为一批成员预订同一个 UTC 窗口；区间为 `[starts_at, ends_at)`，起点计入、终点不计。请求也兼容 `start_at/end_at/start_time/end_time`、`members` 等近义字段，以及 `/bookings` 路径别名。
- 同一成员不能有时间重叠的有效排期（`booked` / `in_progress`）；端点相接（一个窗口的 `end` 等于下一个窗口的 `start`）不算重叠。
- 预订时扫描所有有效窗口：任一时刻把窗口内成员停用后，每个受影响池都必须满足最低在线数；否则整笔拒绝，不写入任何排期。
- 未开工（`booked`）排期可以取消；开工后不能取消。
- 主管可把一份**未结报障**登记为某成员的停机依据：`POST /fault-bases` 或 `POST /reports/{report_id}/fault-basis`。一份报障只能指向一个成员；同一成员可有多份依据。只要还有一份关联报障未结，该成员就因 `fault_offline` 不可用。结案、移动分组、移交负责人都不会删除依据；结案只让该依据变为 `active=false`。
- 在预约窗口内 `POST /maintenances/{id}/start` 时，整批成员必须都能取得。系统把以下成员取并集（同一成员只扣一次）：
  1. 未结报障导致的故障离线成员；
  2. 其他 `in_progress` 许可中尚未确认恢复、仍在占用的成员；
  3. 本次拟停用的目标成员。  
  若任一目标成员所在池在线数低于最低值，或目标成员被其他检修硬占用，整笔不开工，排期仍保持 `booked`。
- 开工后逐个调用 `POST /maintenances/{id}/members/{member_id}/confirm`（或 `POST /maintenances/{id}/confirm` 并在 body 给 `member_id`）。确认后该许可不再占用此成员；最后一个成员确认后整笔变为 `completed`。
- 窗口过期或服务重启都没有自动释放任务：未确认成员在 SQLite 中仍是 `planned`，许可仍是 `in_progress`，成员可用性视图会给出 `maintenance_in_progress` 原因及 `window_expired=true`。
- 预订、开工、取消、确认和依据登记都使用 `BEGIN IMMEDIATE` 事务。并发重叠窗口只会有一个预订成功；并发开工在锁内重新计算同一份故障/占用/剩余冗余，不会一起获准。

## 数据模型（SQLite，`app/database.py`）

`staff` / `groups` / `reports` / `report_notes` / `owner_history` /
`group_history` / `invitations` / `invitation_items` / `transfer_outcomes` /
`maintenance_orders` / `maintenance_members` / `member_fault_bases`

关键设计：

- `reports.group_id`（现在归哪组看）与 `reports.owner_id`（实际谁负责）分列，互不联动。
- `invitation_items.owner_history_marker` 记录发出时的负责人变更水位线，
  接受时检查 `owner_history` 是否出现过更新的记录——用自增 id 而非时间戳比较，
  同一秒内发生的移交也能正确判定“曾交给别人”。
- `transfer_outcomes` 与邀请一对一，保存 `accepted/skipped/rejected` 三份编号清单。
- `maintenance_orders` 保存 UTC 半开窗口和 `booked/in_progress/completed/cancelled` 状态；`maintenance_members` 逐人保存 `planned/confirmed`，因此窗口结束或进程重启都不会绕过人工确认。
- `member_fault_bases.report_id` 唯一，落实“一份报障只能指向一个成员”；是否故障离线实时 join `reports.status='open'` 推导，所以结案/改组/交接不需要改挂接关系。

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
python3 -m pytest -q               # 38 个测试，各自使用独立临时数据库
python3 scripts/demo.py            # 原有六个场景的完整 HTTP 级演示
python3 scripts/maintenance_demo.py
```

`scripts/demo.py` 覆盖：接入幂等与拒收、三种视角、**两个重叠邀请的真实竞争**、
摘要冻结/新报告留原主/跳过/空交接、交还原负责人仍整体拒绝、
旧权限失效与**跨组移动后实际负责人不变**。

`scripts/maintenance_demo.py` 每次重置 `runtime/maintenance-demo.db`，可重复运行，
展示：**预订成功但因另一成员存在未结故障、现场冗余不足而整笔拒绝开工**；
报障结案后重新开工并逐个确认；以及短窗口过期后未确认成员仍被占用、
新排期无法取得该成员、人工确认后才放行。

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
| `GET /directory/service-pools` · `GET /service-pools` | 任意 | 固定服务池目录、当前在线数/最低在线数和成员不可用原因 |
| `GET /members/{member_id}/availability` | 任意 | 单个成员是否可用，以及故障/检修占用原因 |
| `POST /maintenances`（别名 `/bookings`） | 主管 | 为一批成员预订同一 UTC 半开窗口；校验重叠与全时段冗余 |
| `GET /maintenances` · `GET /maintenances/{id}` | 任意 | 排期状态、确认进度、窗口是否有效、开工预检/阻塞原因 |
| `POST /maintenances/{id}/cancel` | 主管 | 取消尚未开工的排期 |
| `POST /maintenances/{id}/start` | 主管 | 在预订窗口内整批取得成员并按合并后的冗余判定是否开工 |
| `POST /maintenances/{id}/members/{member_id}/confirm` | 主管 | 逐个确认成员完成检修/恢复；最后一人确认后整笔完成 |
| `POST /fault-bases` · `POST /reports/{id}/fault-basis` | 主管 | 把未结报障登记为某成员的停机依据 |
| `GET /fault-bases` | 任意 | 依据及关联报障是否仍未结/生效 |

错误约定：`403` 权限不足、`404` 资源不存在、`409` 状态/幂等冲突、`422` 请求不合法。
检修 `409` 响应还包含机器可读的 `code` 与 `details`，例如
`member_double_booked`、`booking_redundancy_violation`、
`members_occupied_by_other_maintenance`、`insufficient_online_redundancy`。
