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
