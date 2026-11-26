"""SQLite 连接管理与建表脚本。

每个请求使用独立连接（sqlite3 连接不应跨线程共享）。
写入密集的“接受邀请”流程用 BEGIN IMMEDIATE 串行化，避免竞争下双写。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "runtime" / "helpdesk.db"

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS staff (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    is_supervisor INTEGER NOT NULL DEFAULT 0 CHECK (is_supervisor IN (0, 1))
);

-- 值班组：receiver_id 只决定“新报告由谁接收”，不追溯已有报告。
CREATE TABLE IF NOT EXISTS groups (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    receiver_id INTEGER NOT NULL REFERENCES staff(id)
);

CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    event_ref TEXT NOT NULL,
    content TEXT NOT NULL,
    group_id INTEGER NOT NULL REFERENCES groups(id),
    owner_id INTEGER NOT NULL REFERENCES staff(id),
    status TEXT NOT NULL CHECK (status IN ('open', 'closed')) DEFAULT 'open',
    summary TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    closed_at TEXT,
    UNIQUE(source, event_ref)
);

-- 公开处置摘要 / 结案记录（追加写，保留历史）
CREATE TABLE IF NOT EXISTS report_notes (
    id INTEGER PRIMARY KEY,
    report_id INTEGER NOT NULL REFERENCES reports(id),
    staff_id INTEGER NOT NULL REFERENCES staff(id),
    kind TEXT NOT NULL CHECK (kind IN ('summary', 'closure')),
    note TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 负责人变更轨迹（移交时写入；换组、换接收人都不写这里）
CREATE TABLE IF NOT EXISTS owner_history (
    id INTEGER PRIMARY KEY,
    report_id INTEGER NOT NULL REFERENCES reports(id),
    old_owner_id INTEGER REFERENCES staff(id),
    new_owner_id INTEGER NOT NULL REFERENCES staff(id),
    reason TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 分组移动轨迹
CREATE TABLE IF NOT EXISTS group_history (
    id INTEGER PRIMARY KEY,
    report_id INTEGER NOT NULL REFERENCES reports(id),
    old_group_id INTEGER NOT NULL REFERENCES groups(id),
    new_group_id INTEGER NOT NULL REFERENCES groups(id),
    staff_id INTEGER NOT NULL REFERENCES staff(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 移交邀请：一个邀请只能有一次确定结果
CREATE TABLE IF NOT EXISTS invitations (
    id INTEGER PRIMARY KEY,
    from_owner_id INTEGER NOT NULL REFERENCES staff(id),
    to_owner_id INTEGER NOT NULL REFERENCES staff(id),
    status TEXT NOT NULL
        CHECK (status IN ('pending', 'accepted', 'rejected')) DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    decided_at TEXT
);

-- 邀请条目：发出时冻结摘要与状态快照，之后不再变化；
-- owner_history_marker 记录发出时该报告的负责人变更水位线，
-- 接受时只要发现之后出现过任何负责人变更（哪怕又交回），整个剩余移交拒绝。
CREATE TABLE IF NOT EXISTS invitation_items (
    id INTEGER PRIMARY KEY,
    invitation_id INTEGER NOT NULL REFERENCES invitations(id),
    report_id INTEGER NOT NULL REFERENCES reports(id),
    snapshot_summary TEXT,
    snapshot_status TEXT NOT NULL,
    owner_history_marker INTEGER NOT NULL DEFAULT 0
);

-- 一次确定结果的交接明细
CREATE TABLE IF NOT EXISTS transfer_outcomes (
    id INTEGER PRIMARY KEY,
    invitation_id INTEGER NOT NULL UNIQUE REFERENCES invitations(id),
    accepted_ids TEXT NOT NULL,   -- JSON 数组
    skipped_ids TEXT NOT NULL,    -- JSON：邀请中已结案
    rejected_ids TEXT NOT NULL,   -- JSON：剩余移交被整体拒绝的未结案
    note TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 检修排期/许可。booked 仅预订成功；in_progress 才是现场获准开工。
CREATE TABLE IF NOT EXISTS maintenance_orders (
    id INTEGER PRIMARY KEY,
    supervisor_id INTEGER NOT NULL REFERENCES staff(id),
    starts_at TEXT NOT NULL,      -- UTC ISO-8601，起点计入
    ends_at TEXT NOT NULL,        -- UTC ISO-8601，终点不计
    status TEXT NOT NULL
        CHECK (status IN ('booked', 'in_progress', 'completed', 'cancelled'))
        DEFAULT 'booked',
    note TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    cancelled_at TEXT,
    cancel_reason TEXT
);

-- 排期成员及逐个恢复确认。status='planned' 且主单 in_progress 时表示仍占用。
CREATE TABLE IF NOT EXISTS maintenance_members (
    id INTEGER PRIMARY KEY,
    maintenance_id INTEGER NOT NULL REFERENCES maintenance_orders(id),
    member_id INTEGER NOT NULL,   -- 对应 app.catalog 固定目录成员
    status TEXT NOT NULL CHECK (status IN ('planned', 'confirmed')) DEFAULT 'planned',
    confirmed_by INTEGER REFERENCES staff(id),
    confirmed_at TEXT,
    confirm_note TEXT,
    UNIQUE (maintenance_id, member_id)
);

CREATE INDEX IF NOT EXISTS idx_maintenance_members_member
    ON maintenance_members(member_id, status);
CREATE INDEX IF NOT EXISTS idx_maintenance_orders_status_window
    ON maintenance_orders(status, starts_at, ends_at);

-- 报障作为成员停机依据。一份报障只能指向一个成员（report_id UNIQUE）。
-- 是否仍生效由 reports.status='open' 实时推导，因此结案/改组/交接都不需要删行。
CREATE TABLE IF NOT EXISTS member_fault_bases (
    id INTEGER PRIMARY KEY,
    report_id INTEGER NOT NULL UNIQUE REFERENCES reports(id),
    member_id INTEGER NOT NULL,
    registered_by INTEGER NOT NULL REFERENCES staff(id),
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_member_fault_bases_member
    ON member_fault_bases(member_id);

-- ---------------------------------------------------------------------------
-- 检修备料（备件批次 / 备料清单 / 实际领料）。纯本地数据，不接外部采购或仓库系统。
-- ---------------------------------------------------------------------------

-- 主管登记的备件批次。expected_qty = 已实收 + 未收，实收只增不改、只扣不补。
CREATE TABLE IF NOT EXISTS spare_batches (
    id INTEGER PRIMARY KEY,
    part_no TEXT NOT NULL,              -- 料号
    batch_ref TEXT NOT NULL,            -- 批次号（同一料号下唯一）
    expected_qty INTEGER NOT NULL CHECK (expected_qty >= 0),
    received_qty INTEGER NOT NULL DEFAULT 0 CHECK (received_qty >= 0),
    eta TEXT,                           -- 未收部分的预计 UTC 到货时间，可调
    expires_at TEXT NOT NULL,           -- 失效时间（UTC），登记后不改
    created_at TEXT NOT NULL,
    UNIQUE (part_no, batch_ref),
    CHECK (received_qty <= expected_qty)
);

CREATE INDEX IF NOT EXISTS idx_spare_batches_part
    ON spare_batches(part_no);

-- 批次登记/实收/调整的追加事件，保证“已实收的事实不能被调整改动”可审计。
CREATE TABLE IF NOT EXISTS spare_batch_events (
    id INTEGER PRIMARY KEY,
    batch_id INTEGER NOT NULL REFERENCES spare_batches(id),
    kind TEXT NOT NULL CHECK (kind IN ('register', 'receive', 'adjust')),
    delta_received INTEGER NOT NULL DEFAULT 0,
    expected_qty INTEGER NOT NULL,
    received_qty INTEGER NOT NULL,
    eta TEXT,
    staff_id INTEGER NOT NULL REFERENCES staff(id),
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_spare_batch_events_batch
    ON spare_batch_events(batch_id, id);

-- 检修单备料清单：一行 = 需要 qty 件、可接受 accepted_part_nos 中任意料号，
-- 同一行允许用不同合格批次凑齐。
CREATE TABLE IF NOT EXISTS maintenance_material_lines (
    id INTEGER PRIMARY KEY,
    maintenance_id INTEGER NOT NULL REFERENCES maintenance_orders(id),
    line_no INTEGER NOT NULL,
    qty INTEGER NOT NULL CHECK (qty > 0),
    accepted_part_nos TEXT NOT NULL,    -- JSON 数组（料号字符串）
    UNIQUE (maintenance_id, line_no)
);

CREATE INDEX IF NOT EXISTS idx_material_lines_order
    ON maintenance_material_lines(maintenance_id);

-- 开工一次领齐时按“清单行 × 批次”落账的实际领料明细，重启后仍可查。
CREATE TABLE IF NOT EXISTS maintenance_material_issues (
    id INTEGER PRIMARY KEY,
    maintenance_id INTEGER NOT NULL REFERENCES maintenance_orders(id),
    line_id INTEGER NOT NULL REFERENCES maintenance_material_lines(id),
    batch_id INTEGER NOT NULL REFERENCES spare_batches(id),
    part_no TEXT NOT NULL,
    qty INTEGER NOT NULL CHECK (qty > 0),
    issued_by INTEGER NOT NULL REFERENCES staff(id),
    issued_at TEXT NOT NULL,
    UNIQUE (maintenance_id, line_id, batch_id)
);

CREATE INDEX IF NOT EXISTS idx_material_issues_order
    ON maintenance_material_issues(maintenance_id);
CREATE INDEX IF NOT EXISTS idx_material_issues_batch
    ON maintenance_material_issues(batch_id);

-- ---------------------------------------------------------------------------
-- 联合事故处置：事故 ≠ 值班组。并案/拆回只改变事故树，
-- 不改变报障编号、分组与实际负责人。
-- ---------------------------------------------------------------------------

-- 事故主表。id 使用 AUTOINCREMENT，事故编号永不复用；
-- 被并入他起事故的事故行仍保留（status 仍为 open），可继续查询与拆回。
CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT,
    status TEXT NOT NULL CHECK (status IN ('open', 'closed')) DEFAULT 'open',
    created_by INTEGER NOT NULL REFERENCES staff(id),
    created_at TEXT NOT NULL,
    close_note TEXT,
    closed_by INTEGER REFERENCES staff(id),
    closed_at TEXT
);

-- 报障“直接加入”的事故。直接归属不随并案/拆回改变：
-- 并案只在 incident_merges 上增加父子边，拆回只撤销边。
-- report_id UNIQUE：一条报障同一时刻只能直接属于一起事故
-- （一旦加入，其事故分支只会被并案/拆回，不会被移出）。
CREATE TABLE IF NOT EXISTS incident_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL REFERENCES incidents(id),
    report_id INTEGER NOT NULL UNIQUE REFERENCES reports(id),
    added_by INTEGER NOT NULL REFERENCES staff(id),
    added_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_incident_reports_incident
    ON incident_reports(incident_id);

-- 并案记录：source_incident_id（被并入的一支）-> target_incident_id（并入哪一起）。
-- 撤销 = 把对应记录标记 undone（边失效），不删行，因此撤销记录也可审计。
CREATE TABLE IF NOT EXISTS incident_merges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_incident_id INTEGER NOT NULL REFERENCES incidents(id),
    target_incident_id INTEGER NOT NULL REFERENCES incidents(id),
    merged_by INTEGER NOT NULL REFERENCES staff(id),
    note TEXT,
    created_at TEXT NOT NULL,
    undone_at TEXT,
    undone_by INTEGER REFERENCES staff(id),
    undo_note TEXT
);

CREATE INDEX IF NOT EXISTS idx_incident_merges_source
    ON incident_merges(source_incident_id);
CREATE INDEX IF NOT EXISTS idx_incident_merges_target
    ON incident_merges(target_incident_id);

-- 修复就绪确认（追加写）。是否“当前有效”由两部分决定：
--   1. 最新一条确认的 staff_id 仍是报障当前 owner_id；
--   2. 确认时记录的 owner_history 水位线仍是当前最大值
--      —— 实际负责人一旦变更（哪怕又转回原人），水位线推进，旧确认失效。
-- 改组、并案、拆回都不写 owner_history，因此不会抹掉确认。
CREATE TABLE IF NOT EXISTS report_fix_confirmations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_id INTEGER NOT NULL REFERENCES reports(id),
    staff_id INTEGER NOT NULL REFERENCES staff(id),
    owner_marker INTEGER NOT NULL DEFAULT 0,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_fix_confirmations_report
    ON report_fix_confirmations(report_id, id);
"""


def get_connection(db_path: Path | str | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # 自己管理事务，respond 流程里显式 BEGIN IMMEDIATE
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(db_path: Path | str | None = None) -> None:
    conn = get_connection(db_path)
    try:
        conn.executescript(SCHEMA)
    finally:
        conn.close()
