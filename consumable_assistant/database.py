from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from .settings import DB_PATH, ensure_data_dir

SCHEMA_VERSION = 21

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT DEFAULT CURRENT_TIMESTAMP,
    report TEXT
);

CREATE TABLE IF NOT EXISTS permission_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL DEFAULT '',
    permissions_json TEXT NOT NULL DEFAULT '[]',
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    permissions_json TEXT NOT NULL DEFAULT '[]',
    template_id INTEGER REFERENCES permission_templates(id) ON DELETE SET NULL,
    active INTEGER NOT NULL DEFAULT 1,
    must_change_password INTEGER NOT NULL DEFAULT 0,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS user_sessions (
    id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash TEXT NOT NULL UNIQUE,
    device_id TEXT,
    ip_address TEXT,
    user_agent TEXT,
    expires_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS auth_audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    target_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    action TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    ip_address TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS source_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    row_hash TEXT NOT NULL,
    source_file TEXT NOT NULL,
    source_sheet TEXT,
    source_row_number INTEGER,
    category TEXT,
    lab TEXT,
    location_code TEXT,
    item_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    spec TEXT,
    brand TEXT,
    quantity TEXT NOT NULL DEFAULT '0',
    unit TEXT,
    threshold TEXT,
    remark TEXT,
    raw_json TEXT NOT NULL,
    duplicate_of INTEGER,
    imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS inventory_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_key TEXT NOT NULL UNIQUE,
    category TEXT,
    lab TEXT,
    location_code TEXT,
    item_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    spec TEXT,
    brand TEXT,
    unit TEXT NOT NULL DEFAULT '个',
    ready TEXT NOT NULL DEFAULT '0',
    cleaning TEXT NOT NULL DEFAULT '0',
    repair TEXT NOT NULL DEFAULT '0',
    quarantine TEXT NOT NULL DEFAULT '0',
    threshold TEXT NOT NULL DEFAULT '0',
    original_quantity TEXT,
    review_reason TEXT,
    usage_type TEXT NOT NULL DEFAULT 'unclassified',
    conversions TEXT NOT NULL DEFAULT '{}',
    active INTEGER NOT NULL DEFAULT 1,
    version INTEGER NOT NULL DEFAULT 1,
    remark TEXT,
    source_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS item_aliases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES inventory_items(id) ON DELETE CASCADE,
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL,
    UNIQUE(item_id, normalized_alias)
);

CREATE TABLE IF NOT EXISTS import_jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file TEXT NOT NULL,
    imported_rows INTEGER NOT NULL DEFAULT 0,
    skipped_rows INTEGER NOT NULL DEFAULT 0,
    created_items INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running',
    message TEXT,
    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS operation_requests (
    request_id TEXT PRIMARY KEY,
    fingerprint TEXT NOT NULL,
    result TEXT NOT NULL,
    actor TEXT NOT NULL,
    device_id TEXT,
    actor_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS stock_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES inventory_items(id),
    action TEXT NOT NULL,
    changes TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    note TEXT,
    actor TEXT NOT NULL,
    actor_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    device_id TEXT,
    request_id TEXT,
    related_id INTEGER,
    legacy_transaction_id INTEGER,
    reversed_by INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS loans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES inventory_items(id),
    quantity TEXT NOT NULL,
    outstanding TEXT NOT NULL,
    borrower TEXT NOT NULL,
    purpose TEXT NOT NULL,
    destination TEXT NOT NULL,
    due_at TEXT NOT NULL,
    actor TEXT NOT NULL,
    schedule_id INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS lesson_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    course TEXT NOT NULL,
    lines TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS schedules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    course TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    venue TEXT NOT NULL,
    actor TEXT NOT NULL,
    lines TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'reserved',
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    schedule_id INTEGER NOT NULL REFERENCES schedules(id),
    item_id INTEGER NOT NULL REFERENCES inventory_items(id),
    quantity TEXT NOT NULL,
    action TEXT NOT NULL,
    UNIQUE(schedule_id, item_id, action)
);

CREATE TABLE IF NOT EXISTS preparations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    course TEXT NOT NULL,
    venue TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    people INTEGER NOT NULL,
    group_size INTEGER NOT NULL,
    lines TEXT NOT NULL,
    schedule_id INTEGER REFERENCES schedules(id),
    actor TEXT NOT NULL,
    status TEXT NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS preparation_schedules (
    preparation_id INTEGER NOT NULL REFERENCES preparations(id),
    schedule_id INTEGER NOT NULL REFERENCES schedules(id),
    retired INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(preparation_id, schedule_id)
);

CREATE TABLE IF NOT EXISTS preparation_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    preparation_id INTEGER NOT NULL REFERENCES preparations(id),
    version INTEGER NOT NULL,
    actor TEXT NOT NULL,
    note TEXT NOT NULL,
    snapshot TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS purchase_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER REFERENCES inventory_items(id),
    preparation_id INTEGER REFERENCES preparations(id),
    item_name TEXT,
    spec TEXT,
    unit TEXT,
    quantity TEXT NOT NULL,
    received TEXT NOT NULL DEFAULT '0',
    actor TEXT NOT NULL,
    expected_at TEXT,
    note TEXT,
    status TEXT NOT NULL DEFAULT 'ordered',
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS purchase_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER NOT NULL REFERENCES purchase_orders(id),
    item_id INTEGER NOT NULL REFERENCES inventory_items(id),
    quantity TEXT NOT NULL,
    event_id INTEGER NOT NULL REFERENCES stock_events(id),
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS stock_counts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER NOT NULL REFERENCES inventory_items(id),
    before_quantity TEXT NOT NULL,
    actual_quantity TEXT NOT NULL,
    reason TEXT NOT NULL,
    actor TEXT NOT NULL,
    event_id INTEGER NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS location_details (
    lab TEXT NOT NULL,
    location_code TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    photo_path TEXT,
    version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(lab, location_code)
);

CREATE TABLE IF NOT EXISTS upload_previews (
    id TEXT PRIMARY KEY,
    file_hash TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    filename TEXT NOT NULL,
    mode TEXT NOT NULL,
    rows TEXT NOT NULL,
    errors TEXT NOT NULL,
    scope_json TEXT NOT NULL DEFAULT '{}',
    committed INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS upload_events (
    batch_id TEXT NOT NULL REFERENCES upload_previews(id),
    event_id INTEGER PRIMARY KEY REFERENCES stock_events(id),
    item_id INTEGER NOT NULL REFERENCES inventory_items(id),
    created_item INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS reference_files (
    id INTEGER PRIMARY KEY,
    filename TEXT NOT NULL,
    category TEXT NOT NULL,
    digest TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    actor TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS reference_positions (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES reference_files(id),
    sheet TEXT,
    source_row INTEGER,
    item_name TEXT NOT NULL,
    spec TEXT,
    unit TEXT,
    lab TEXT,
    location_code TEXT,
    original_location TEXT,
    original_quantity TEXT
);

CREATE TABLE IF NOT EXISTS classroom_consumption_rows (
    file_hash TEXT NOT NULL,
    source_sheet TEXT NOT NULL,
    source_row INTEGER NOT NULL,
    event_id INTEGER PRIMARY KEY REFERENCES stock_events(id),
    signature TEXT
);

CREATE TABLE IF NOT EXISTS alert_states (
    item_id INTEGER PRIMARY KEY REFERENCES inventory_items(id),
    is_low INTEGER NOT NULL,
    event_id INTEGER,
    acknowledged INTEGER NOT NULL DEFAULT 0,
    snooze_until TEXT,
    last_reminded_at TEXT
);

CREATE TABLE IF NOT EXISTS notification_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id INTEGER,
    kind TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS push_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    endpoint TEXT NOT NULL UNIQUE,
    subscription TEXT NOT NULL,
    actor TEXT NOT NULL,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    device_id TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS push_deliveries (
    event_id INTEGER NOT NULL REFERENCES notification_events(id),
    subscription_id INTEGER NOT NULL REFERENCES push_subscriptions(id),
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt TEXT DEFAULT CURRENT_TIMESTAMP,
    error TEXT,
    PRIMARY KEY(event_id, subscription_id)
);

CREATE TABLE IF NOT EXISTS service_health (
    name TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    detail TEXT,
    checked_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS ai_provider_checks (
    provider TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    status TEXT NOT NULL,
    checked_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    elapsed_ms INTEGER,
    error_type TEXT
);

CREATE TABLE IF NOT EXISTS chat_conversations (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL,
    device_id TEXT NOT NULL,
    owner_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    title TEXT NOT NULL DEFAULT '新对话',
    version INTEGER NOT NULL DEFAULT 1,
    active_message_id TEXT,
    active_until TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
    request_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    result_json TEXT,
    request_hash TEXT,
    actor TEXT NOT NULL DEFAULT '',
    device_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(conversation_id, request_id, role)
);

CREATE TABLE IF NOT EXISTS chat_tasks (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
    message_id INTEGER NOT NULL REFERENCES chat_messages(id),
    status TEXT NOT NULL,
    kind TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    plan_hash TEXT NOT NULL,
    preview_json TEXT NOT NULL,
    request_id TEXT,
    result_json TEXT,
    initiator TEXT NOT NULL DEFAULT '',
    initiator_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    confirmer TEXT NOT NULL DEFAULT '',
    confirmer_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    confirm_device TEXT NOT NULL DEFAULT '',
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS chat_task_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES chat_tasks(id),
    from_status TEXT,
    to_status TEXT NOT NULL,
    event_type TEXT NOT NULL,
    request_id TEXT,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS chat_runs (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES chat_conversations(id),
    message_id INTEGER NOT NULL UNIQUE REFERENCES chat_messages(id),
    status TEXT NOT NULL,
    request_json TEXT NOT NULL,
    actor TEXT NOT NULL,
    user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    device_id TEXT NOT NULL,
    error TEXT,
    callback_hash TEXT,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    result_json TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    completed_at TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS chat_tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
    message_id INTEGER NOT NULL REFERENCES chat_messages(id),
    name TEXT NOT NULL,
    arguments_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    provider TEXT,
    run_id TEXT REFERENCES chat_runs(id),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS chat_attachments (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES chat_conversations(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    path TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS chat_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES chat_conversations(id),
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS analysis_jobs (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES chat_conversations(id),
    status TEXT NOT NULL,
    result_json TEXT,
    run_id TEXT REFERENCES chat_runs(id),
    arguments_hash TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS exported_files (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES chat_conversations(id),
    task_id TEXT REFERENCES chat_tasks(id),
    job_id TEXT REFERENCES analysis_jobs(id),
    filename TEXT NOT NULL,
    media_type TEXT NOT NULL,
    size INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    path TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_inventory_items_name ON inventory_items(normalized_name);
CREATE INDEX IF NOT EXISTS idx_inventory_items_location ON inventory_items(location_code);
CREATE INDEX IF NOT EXISTS idx_inventory_items_category ON inventory_items(category);
CREATE INDEX IF NOT EXISTS idx_events_item ON stock_events(item_id, id);
CREATE INDEX IF NOT EXISTS idx_loans_item ON loans(item_id);
CREATE INDEX IF NOT EXISTS idx_reservations_item ON reservations(item_id);
CREATE INDEX IF NOT EXISTS idx_purchase_item ON purchase_orders(item_id);
CREATE INDEX IF NOT EXISTS idx_purchase_prep ON purchase_orders(preparation_id);
CREATE INDEX IF NOT EXISTS idx_purchase_receipts_order ON purchase_receipts(order_id);
CREATE INDEX IF NOT EXISTS idx_upload_events_batch ON upload_events(batch_id, item_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_reference_active ON reference_files(digest, category) WHERE active=1;
CREATE INDEX IF NOT EXISTS idx_classroom_consumption_source ON classroom_consumption_rows(file_hash, source_sheet, source_row);
CREATE INDEX IF NOT EXISTS idx_classroom_signature ON classroom_consumption_rows(signature);
CREATE INDEX IF NOT EXISTS idx_chat_conversations_updated ON chat_conversations(updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_messages_conversation ON chat_messages(conversation_id, id);
CREATE INDEX IF NOT EXISTS idx_chat_tasks_conversation ON chat_tasks(conversation_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_one_active_task ON chat_tasks(conversation_id) WHERE status IN ('awaiting_details', 'pending_confirmation', 'executing');
CREATE INDEX IF NOT EXISTS idx_chat_task_events_task ON chat_task_events(task_id, id);
CREATE INDEX IF NOT EXISTS idx_chat_attachments_conversation ON chat_attachments(conversation_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_events_conversation ON chat_events(conversation_id, id);
CREATE INDEX IF NOT EXISTS idx_chat_runs_queue ON chat_runs(status, message_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_runs_active ON chat_runs(conversation_id) WHERE status='running';
CREATE UNIQUE INDEX IF NOT EXISTS idx_analysis_run_args ON analysis_jobs(run_id, arguments_hash);
CREATE INDEX IF NOT EXISTS idx_users_active ON users(active, is_admin);
CREATE INDEX IF NOT EXISTS idx_user_sessions_user ON user_sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_auth_audit_created ON auth_audit_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_conversations_owner ON chat_conversations(owner_user_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_stock_events_actor_user ON stock_events(actor_user_id, id);
"""


def connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    ensure_data_dir()
    path = Path(db_path) if db_path else DB_PATH
    conn = sqlite3.connect(path, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    has_items = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='inventory_items'"
    ).fetchone()
    has_migrations = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
    ).fetchone()
    is_current = bool(
        has_migrations
        and conn.execute(
            "SELECT 1 FROM schema_migrations WHERE version=?", (SCHEMA_VERSION,)
        ).fetchone()
    )
    if not has_items or is_current:
        conn.executescript(SCHEMA_SQL)
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, report) VALUES (?, ?)",
            (SCHEMA_VERSION, json.dumps({"schema_version": SCHEMA_VERSION, "fresh": not bool(has_items)})),
        )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.commit()
        return
    from .migrations import migrate

    migrate(conn)


def ensure_column(
    conn: sqlite3.Connection, table_name: str, column_name: str, column_type: str
) -> None:
    columns = {
        row["name"] for row in conn.execute(f"PRAGMA table_info({table_name})")
    }
    if column_name not in columns:
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_type}")


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return dict(row)


def rows_to_dicts(rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    return [row_to_dict(row) or {} for row in rows]


def inventory_is_empty(conn: sqlite3.Connection) -> bool:
    value = conn.execute("SELECT COUNT(*) FROM inventory_items").fetchone()[0]
    return int(value) == 0
