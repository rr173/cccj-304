# 服务台报障处理后端（FastAPI + SQLite）

本地模拟系统报障的临时归类、值班责任与移交邀请，并支持检修许可与检修备料
（备件批次、备料承诺与开工领料）。**不接外部告警源、采购/仓库系统、不做自动分派、不发通知。**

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

### 6. 检修备料：备件批次、备料承诺与开工领料

备件数据全部由主管在本服务内登记，**不接外部采购或仓库系统**。旧单和未申报备件的单没有备料清单，开工仍只走第 5 节的现场许可规则。

#### 6.1 备件批次（`spare_batches`）

主管登记每个批次的**料号、批次号、预计数量、UTC 预计到货时间（ETA）与失效时间**，之后：

- 可分多次登记**部分或全部实收**；实收只增、只扣不补，**实收不能超出未收数量**（`expected_qty - received_qty`），超出整笔 `409 spare_receive_exceeds_outstanding`。
- 可调整**尚未收到部分**的预计数量与 ETA：预计数量不得低于已实收（`409 spare_adjust_below_received`），失效时间登记后不改；**已实收数量与已领走事实永远不会被调整改动**。每次登记/实收/调整都追加一条 `spare_batch_events` 事件。
- 批次视图给出 `received_qty`（累计实收）、`issued_qty`（已领走）、`on_hand_qty`（实收可用余量）、`outstanding_qty`（未收）与当前承诺占用量。

#### 6.2 备料清单与承诺可行性（最大流）

检修预订可附备料清单（也可事后 `PUT /maintenances/{id}/materials` 整体替换，开工后锁定）。**每行**写需要的件数和一个或多个可接受料号；同一行允许用不同合格批次凑齐。

批次对某行合格的条件：

1. 批次料号在行的可接受料号内；
2. **批次失效时间不早于该单窗口终点**（必须有效到窗口结束）；
3. 行能占用的数量 = 批次实收余量 + 未收量，但**未收量只有在 ETA 不晚于该单窗口起点时才算数**；预计到货不保证实际到货。

接受新清单或调整未收供货时，系统在 `BEGIN IMMEDIATE` 事务内对**所有未到期、尚未开工（booked 且窗口终点仍在未来）**的清单做一次全局可行性求解——建模为最大流（源点→清单行→合格批次→汇点，批次汇点容量 = 实收余量 + 未收量）：

- 总流量必须等于总需求，否则整笔拒绝（`409 spare_commitment_infeasible` / `spare_adjust_breaks_commitments`），不写入任何排期或改动。
- **同一件料不能许给两份需求，哪怕两个窗口不重叠**——批次汇点容量是硬上界。
- 承诺**不锁定具体批次**：每次写入都重新求解，只要存在满足各单的方案就接受，不会因为早先选过别的批次而拒绝。
- **取消或到期未开工的单不参与求解，自然不再占备料额度**；已开工/已完成单的需求也已由实际领料兑现，不再占额度。

### 7. 联合事故处置：并案、按记录拆回、修复确认与统一结案

同一次故障常被多个值班组分别上报。主管把相关报障组成**事故**联合处置。
**事故不是值班组**：加入、并案、拆回都不改变各条报障的编号、分组与实际负责人。

数据结构（`app/incident_service.py`）：

- `incidents`：事故主表，`id INTEGER PRIMARY KEY AUTOINCREMENT`，**事故编号永不复用**；
  被并入他起的事故行仍保留（`status` 仍为 `open`），可继续查询。
- `incident_reports`：报障**直接**加入的事故（`report_id UNIQUE`）。直接归属不随并案/拆回改变。
- `incident_merges`：并案记录，一条 `source_incident_id -> target_incident_id` 父子边；
  撤销 = 把该记录标记 `undone_at`（边失效但留审计行），不删记录。
- `report_fix_confirmations`：修复就绪确认（追加写），记录确认时的 `owner_history` 水位线。

事故树规则：

- 主管可用**一条或多条尚未加入事故的未结报障** `POST /incidents` 创建事故；
  已结案或已加入事故的报障返回 `409 report_already_in_incident` / `report_not_open`。
- 主管可把**两起当前独立（各是事故树根）、尚未结案**的事故并为一起：
  `POST /incidents/{source}/merge`，body 给 `{"target_incident_id": T}`
  （也兼容 top-level `POST /incidents/merge` 的 `source_incident_id/target_incident_id`
  以及 `other_incident_id` 等大量别名字段/路径）。
- 当前归属沿**仍生效**的父边走到根。`GET /incidents/{任一事故编号}` 给出
  `current_incident_id/root_incident_id`、归属链 `attribution_chain`、
  当前根范围所辖 `reports/report_ids`、`unconfirmed_report_ids/unconfirmed_items`
  以及全部并案/撤销记录 `merges/merge_records`。被并入的编号仍可查询。
- **按并案记录撤销任意一笔仍生效的合并**：`POST /incident-merges/{merge_id}/undo`
  （另有 `/merges/{id}/undo`、`/incidents/{id}/split` 等别名）。只删指定边：
  源分支及其下面仍归它的报障整体拆回，其他合并保持生效。
  - B 并入 A（m1）、A 再并入 C（m2）：撤销 m1 → B 恢复独立，A 仍在 C 下；
    先撤销 m2 → B 随 A 一起拆回。
  - 已撤销的记录不能再撤（`409 merge_already_undone`）；
    **已结事故不能再并案或拆回**（`409 incident_closed_cannot_merge/split`）。
- 事故中的报障继续按原规则移动、写摘要、移交，但**不能单独结案**
  （`POST /reports/{id}/close` 返回 `409 report_in_incident_cannot_close_separately`）。
  未加入事故的报障仍照常结案。
- **修复就绪由各报障当时的实际负责人分别确认**：
  `POST /reports/{id}/confirm-fix`（兼容 `/confirm`、`/fix-ready`、`/ready` 等别名）。
  确认是否有效 = 最新确认人仍是当前 `owner_id` 且确认时记录的
  `owner_history` 水位线仍是当前最大值。**改组、并案、拆回不写 owner_history，
  不抹掉确认；实际负责人一旦变更（哪怕又转回原人）水位线推进，旧确认失效，必须重新确认。**
- 只有当前事故（根范围）里每条报障都有有效确认，主管才能
  `POST /incidents/{id}/close` 提交结案说明，在**同一个 `BEGIN IMMEDIATE` 事务**内
  给每条报障写 `closure` 记录并置 `closed`。有未确认项时
  `409 incident_not_all_confirmed`，`details.unconfirmed_report_ids` 列出缺口，
  不写入任何结案结果。成功响应的 `closed_report_ids/closed_reports` 列出本次结清的报障。
- 结案就是把 `reports.status` 改成 `closed`，因此现有组视图、`/reports/mine`、
  移交邀请的 skipped 判定，以及 `member_fault_bases` 基于未结报障的停机判断
  （`active=false`）全部自动认这次结案。
- 创建、并案、撤销、确认、结案都在 IMMEDIATE 事务内重新读取最新事故树/负责权/水位线，
  并发撤并、移交、确认、结案由 SQLite 写锁串行化；统一结案多报障同生共死，不留半套结果。
- 所有数据落 SQLite，重开连接/重启服务后归属、报障、确认与并案撤销记录仍可查询。
- 可复跑示例：`python3 scripts/incidents_demo.py`
  （每次重置 `runtime/incidents-demo.db`），演示误并拆回后
  **C（含 A）确认齐全可结案、B 仍缺钱雯的确认**，以及“先撤第二笔则 B 随 A 拆回”。

#### 6.3 开工领料：一次领齐、原子落账

开工在原有现场许可条件之外，追加备件条件，事务内做两次最大流：

1. **实收口径**（批次汇点只给实收余量容量）：本单与其余占额度单全部只能用实收件。缺口在本单 → `409 spares_not_physically_available`（只有预计到货、没有合适实收库存不能开工）；缺口在别的单 → `409 spares_cannot_cover_without_breaking_promises`（本单领走会掏空别人将来可领的实物）。
2. **承诺口径**（本单只吃实收、其余单仍可按 ETA 用未收量）：保证领走后其余有效承诺仍能兑现。

**只要存在可行领法就允许**；求解结果按“清单行 × 批次”写入 `maintenance_material_issues`（实际批次与数量）。开工状态翻转、库存扣减、领料明细在同一事务内，**拒绝整体回滚，不消耗任何料**。

- 重复申请开工幂等返回，不会再次扣料；恢复确认也不退回已领用耗材。
- 领料明细持久化，服务重启后 `GET /material-issues` 仍可查到实际领料。
- 收货、改供货、预订与领料的并发全部由 `BEGIN IMMEDIATE` 串行化，锁内重新求解，不会超额承诺或重复领用。

## 数据模型（SQLite，`app/database.py`）

`staff` / `groups` / `reports` / `report_notes` / `owner_history` /
`group_history` / `invitations` / `invitation_items` / `transfer_outcomes` /
`maintenance_orders` / `maintenance_members` / `member_fault_bases` /
`spare_batches` / `spare_batch_events` / `maintenance_material_lines` /
`maintenance_material_issues` /
`incidents` / `incident_reports` / `incident_merges` /
`report_fix_confirmations`

关键设计：

- `reports.group_id`（现在归哪组看）与 `reports.owner_id`（实际谁负责）分列，互不联动。
- `invitation_items.owner_history_marker` 记录发出时的负责人变更水位线，
  接受时检查 `owner_history` 是否出现过更新的记录——用自增 id 而非时间戳比较，
  同一秒内发生的移交也能正确判定“曾交给别人”。
- `transfer_outcomes` 与邀请一对一，保存 `accepted/skipped/rejected` 三份编号清单。
- `maintenance_orders` 保存 UTC 半开窗口和 `booked/in_progress/completed/cancelled` 状态；`maintenance_members` 逐人保存 `planned/confirmed`，因此窗口结束或进程重启都不会绕过人工确认。
- `member_fault_bases.report_id` 唯一，落实“一份报障只能指向一个成员”；是否故障离线实时 join `reports.status='open'` 推导，所以结案/改组/交接不需要改挂接关系。
- `spare_batches` 以 `(part_no, batch_ref)` 唯一，`received_qty <= expected_qty` 由库内 CHECK 兜底；`spare_batch_events` 追加登记/实收/调整事件，已实收事实不可被调整改写。
- `maintenance_material_lines` 保存每行需求件数与可接受料号（JSON 数组）；`maintenance_material_issues` 按 `(检修单, 清单行, 批次)` 唯一记录开工时的实际领料，重启不丢。承诺方案不落库、不硬锁批次，每次写入在事务内用最大流重新求解。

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
python3 -m pytest -q               # 86 个测试，各自使用独立临时数据库
python3 scripts/demo.py            # 原有六个场景的完整 HTTP 级演示
python3 scripts/maintenance_demo.py
python3 scripts/spares_demo.py     # 检修备料端到端演示（含避让领料场景）
python3 scripts/incidents_demo.py  # 并案/按记录拆回/确认门禁/统一结案可复跑示例
```

`scripts/demo.py` 覆盖：接入幂等与拒收、三种视角、**两个重叠邀请的真实竞争**、
摘要冻结/新报告留原主/跳过/空交接、交还原负责人仍整体拒绝、
旧权限失效与**跨组移动后实际负责人不变**。

`scripts/maintenance_demo.py` 每次重置 `runtime/maintenance-demo.db`，可重复运行，
展示：**预订成功但因另一成员存在未结故障、现场冗余不足而整笔拒绝开工**；
报障结案后重新开工并逐个确认；以及短窗口过期后未确认成员仍被占用、
新排期无法取得该成员、人工确认后才放行。

`scripts/spares_demo.py` 每次重置 `runtime/spares-demo.db`，可重复运行，展示：
批次登记/分批实收/超限拒收/调整不改实收；两单备料承诺的全局可行方案；
**一单开工领料时主动避开另一单离不开的批次（即使本单也能用那批料）**；
只有预计到货不能开工且拒绝不扣料；重复开工不重复扣料、恢复确认不退耗材；
重启后实际领料明细仍可查。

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
| `POST /spare-batches` | 主管 | 登记备件批次（料号、批次号、预计数量、ETA、失效时间） |
| `POST /spare-batches/{id}/receive` | 主管 | 登记部分/全部实收；超出未收数量则 409 |
| `POST /spare-batches/{id}/adjust` | 主管 | 调整未收部分的预计数量与 ETA；破坏既有承诺则整笔回滚 |
| `GET /spare-batches` · `GET /spare-batches/{id}` | 任意 | 各批次未收/实收可用数量、承诺占用、事件与领料记录 |
| `PUT /maintenances/{id}/materials` | 主管 | 整体替换未开工单的备料清单（全局可行性校验） |
| `GET /maintenances/{id}/materials` | 任意 | 单条清单、动态承诺方案与实际领料 |
| `GET /material-commitments` | 任意 | 所有占额度单的全局备料承诺与可行方案/缺口 |
| `GET /material-issues` · `GET /maintenances/{id}/issues` | 任意 | 实际领料明细（逐清单行 × 批次，重启可查） |
| `POST /incidents`（别名 `/cases`、`/joint-incidents`） | 主管 | 用一条或多条尚未加入事故的未结报障创建事故 |
| `GET /incidents` · `GET /incidents/{id}`（另有 `/cases/{id}` 等别名） | 任意 | 事故列表；详情含当前归属、所辖报障、未确认项、并案/撤销记录 |
| `POST /incidents/{id}/merge` · `POST /incidents/merge` | 主管 | 两起当前独立、未结案事故并案（方向字段或路径指定 source/target） |
| `POST /incident-merges/{merge_id}/undo` · `POST /merges/{id}/undo` · `POST /incidents/{id}/split` | 主管 | 撤销一笔仍生效的并案，只拆回源分支；其他合并保持生效 |
| `POST /reports/{id}/confirm-fix`（别名 `/confirm`、`/fix-ready`、`/ready` 等） | 当前负责人 | 确认修复就绪；负责人变更后旧确认失效，须重新确认 |
| `POST /incidents/{id}/close`（别名 `/cases/{id}/close` 等） | 主管 | 全部报障有效确认后提交结案说明，事务内一次结清并逐条留 closure 记录 |

错误约定：`403` 权限不足、`404` 资源不存在、`409` 状态/幂等冲突、`422` 请求不合法。
检修 `409` 响应还包含机器可读的 `code` 与 `details`，例如
`member_double_booked`、`booking_redundancy_violation`、
`members_occupied_by_other_maintenance`、`insufficient_online_redundancy`。
备料相关 `code`：`spare_batch_already_registered`、
`spare_receive_exceeds_outstanding`、`spare_adjust_below_received`、
`spare_adjust_breaks_commitments`、`spare_commitment_infeasible`、
`material_list_locked_after_start`、`spares_not_physically_available`、
`spares_cannot_cover_without_breaking_promises`。
