from __future__ import annotations

import json
import sqlite3
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .database import SCHEMA_SQL, SCHEMA_VERSION

OBSOLETE_TABLES = (
    "procurement_receipts",
    "procurement_demands",
    "preparation_purchases",
    "legacy_snapshots",
    "inventory_transactions",
    "stock_balances",
)


def _dec(value: Any, default: Decimal = Decimal(0)) -> Decimal:
    if value is None:
        return default
    if isinstance(value, Decimal):
        return value
    if isinstance(value, bool):
        return Decimal(int(value))
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(round(value, 12)))
    raw = str(value).strip()
    if not raw:
        return default
    try:
        return Decimal(raw)
    except InvalidOperation:
        return default


def _dec_text(value: Any, default: str = "0") -> str:
    parsed = _dec(value, Decimal(default))
    return format(parsed.normalize(), "f")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (name,),
        ).fetchone()
    )


def _table_columns(conn: sqlite3.Connection, name: str) -> dict[str, str]:
    if not _table_exists(conn, name):
        return {}
    return {
        str(row["name"]): str(row["type"] or "").upper()
        for row in conn.execute(f"PRAGMA table_info({name})").fetchall()
    }


def _ensure_column(
    conn: sqlite3.Connection, table_name: str, column_name: str, column_def: str
) -> None:
    cols = _table_columns(conn, table_name)
    if cols and column_name not in cols:
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_def}")


def _exec_schema_statements(conn: sqlite3.Connection, *, tables_only: bool = False) -> None:
    for statement in SCHEMA_SQL.split(";"):
        sql = statement.strip()
        if not sql:
            continue
        if tables_only and not sql.upper().startswith("CREATE TABLE"):
            continue
        conn.execute(sql)


def _rebuild_source_rows(conn: sqlite3.Connection) -> int:
    if not _table_exists(conn, "source_rows"):
        return 0
    cols = _table_columns(conn, "source_rows")
    rows = [dict(r) for r in conn.execute("SELECT * FROM source_rows ORDER BY id").fetchall()]
    conn.execute("DROP INDEX IF EXISTS legacy_source_rows_hash")
    conn.execute(
        """
        CREATE TABLE _v20_source_rows (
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
        )
        """
    )
    for row in rows:
        threshold_val = row.get("threshold") if "threshold" in cols else None
        threshold_txt = (
            _dec_text(threshold_val)
            if threshold_val is not None and str(threshold_val).strip() != ""
            else None
        )
        conn.execute(
            """
            INSERT INTO _v20_source_rows(
                id, row_hash, source_file, source_sheet, source_row_number,
                category, lab, location_code, item_name, normalized_name,
                spec, brand, quantity, unit, threshold, remark,
                raw_json, duplicate_of, imported_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["id"],
                row["row_hash"],
                row["source_file"],
                row.get("source_sheet"),
                row.get("source_row_number"),
                row.get("category"),
                row.get("lab"),
                row.get("location_code"),
                row["item_name"],
                row["normalized_name"],
                row.get("spec"),
                row.get("brand"),
                _dec_text(row.get("quantity"), "0"),
                row.get("unit"),
                threshold_txt,
                row.get("remark"),
                row.get("raw_json") or "{}",
                row.get("duplicate_of"),
                row.get("imported_at") or "1970-01-01 00:00:00",
            ),
        )
    conn.execute("DROP TABLE source_rows")
    conn.execute("ALTER TABLE _v20_source_rows RENAME TO source_rows")
    return len(rows)


def _rebuild_inventory_items(conn: sqlite3.Connection) -> int:
    if not _table_exists(conn, "inventory_items"):
        return 0
    item_cols = _table_columns(conn, "inventory_items")
    has_balances = _table_exists(conn, "stock_balances")
    balances: dict[int, dict[str, Any]] = {}
    if has_balances:
        balances = {
            int(row["item_id"]): dict(row)
            for row in conn.execute("SELECT * FROM stock_balances").fetchall()
        }
    legacy_borrow_items: set[int] = set()
    if _table_exists(conn, "inventory_transactions"):
        legacy_borrow_items = {
            int(row[0])
            for row in conn.execute(
                "SELECT DISTINCT item_id FROM inventory_transactions WHERE action IN ('borrow','return')"
            ).fetchall()
        }

    items = [dict(r) for r in conn.execute("SELECT * FROM inventory_items ORDER BY id").fetchall()]
    conn.execute("DROP INDEX IF EXISTS idx_inventory_items_name")
    conn.execute("DROP INDEX IF EXISTS idx_inventory_items_location")
    conn.execute("DROP INDEX IF EXISTS idx_inventory_items_category")
    conn.execute(
        """
        CREATE TABLE _v20_inventory_items (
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
        )
        """
    )
    for item in items:
        item_id = int(item["id"])
        bal = balances.get(item_id)
        if bal is not None:
            ready = _dec_text(bal.get("ready"), "0")
            cleaning = _dec_text(bal.get("cleaning"), "0")
            repair = _dec_text(bal.get("repair"), "0")
            quarantine = _dec_text(bal.get("quarantine"), "0")
            original_quantity = (
                str(bal["original_quantity"])
                if bal.get("original_quantity") is not None
                else None
            )
            review_reason = bal.get("review_reason")
            usage_type = str(bal.get("usage_type") or "unclassified")
            conversions = str(bal.get("conversions") or "{}")
            active = int(bal.get("active", 1))
            version = int(bal.get("version", 1))
        elif "ready" in item_cols:
            ready = _dec_text(item.get("ready"), "0")
            cleaning = _dec_text(item.get("cleaning"), "0")
            repair = _dec_text(item.get("repair"), "0")
            quarantine = _dec_text(item.get("quarantine"), "0")
            original_quantity = item.get("original_quantity")
            review_reason = item.get("review_reason")
            usage_type = str(item.get("usage_type") or "unclassified")
            conversions = str(item.get("conversions") or "{}")
            active = int(item.get("active", 1))
            version = int(item.get("version", 1))
        else:
            raw_qty = _dec(item.get("quantity"), Decimal(0))
            reason = (
                "原始数量为负数，请实物清点"
                if raw_qty < 0
                else ("历史借还需要核对" if item_id in legacy_borrow_items else None)
            )
            pos_qty = _dec_text(max(raw_qty, Decimal(0)), "0")
            ready = pos_qty if not reason else "0"
            cleaning = "0"
            repair = "0"
            quarantine = pos_qty if reason else "0"
            original_quantity = _dec_text(raw_qty, "0")
            review_reason = reason
            usage_type = "unclassified"
            conversions = "{}"
            active = 1
            version = 1

        unit = str(item.get("unit") or "").strip() or "个"
        threshold = _dec_text(item.get("threshold"), "0")
        conn.execute(
            """
            INSERT INTO _v20_inventory_items(
                id, item_key, category, lab, location_code, item_name, normalized_name,
                spec, brand, unit, ready, cleaning, repair, quarantine, threshold,
                original_quantity, review_reason, usage_type, conversions, active, version,
                remark, source_count, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_id,
                item["item_key"],
                item.get("category"),
                item.get("lab"),
                item.get("location_code"),
                item["item_name"],
                item["normalized_name"],
                item.get("spec"),
                item.get("brand"),
                unit,
                ready,
                cleaning,
                repair,
                quarantine,
                threshold,
                original_quantity,
                review_reason,
                usage_type,
                conversions,
                active,
                version,
                item.get("remark"),
                int(item.get("source_count") or 0),
                item.get("updated_at") or "1970-01-01 00:00:00",
            ),
        )
    conn.execute("DROP TABLE inventory_items")
    conn.execute("ALTER TABLE _v20_inventory_items RENAME TO inventory_items")
    return len(items)


def _migrate_legacy_transactions(conn: sqlite3.Connection) -> int:
    if not _table_exists(conn, "inventory_transactions"):
        return 0
    existing_legacy_ids = {
        int(row[0])
        for row in conn.execute(
            "SELECT legacy_transaction_id FROM stock_events WHERE legacy_transaction_id IS NOT NULL"
        ).fetchall()
    }
    snapshots: dict[int, dict[str, Any]] = {}
    if _table_exists(conn, "legacy_snapshots"):
        for row in conn.execute("SELECT transaction_id, snapshot FROM legacy_snapshots").fetchall():
            try:
                snapshots[int(row["transaction_id"])] = json.loads(row["snapshot"] or "{}")
            except json.JSONDecodeError:
                snapshots[int(row["transaction_id"])] = {}

    items_lookup = {
        int(row["id"]): dict(row)
        for row in conn.execute(
            "SELECT id, item_name, spec, unit, lab, location_code, category FROM inventory_items"
        ).fetchall()
    }
    migrated = 0
    for row in conn.execute("SELECT * FROM inventory_transactions ORDER BY id").fetchall():
        tx = dict(row)
        tx_id = int(tx["id"])
        if tx_id in existing_legacy_ids:
            continue
        item_id = int(tx["item_id"])
        if item_id not in items_lookup:
            continue
        base_snap = dict(snapshots.get(tx_id) or items_lookup[item_id])
        base_snap.pop("id", None)
        if tx.get("quantity_before") is not None:
            base_snap["quantity_before"] = _dec_text(tx["quantity_before"])
        base_snap["quantity_after"] = _dec_text(tx.get("quantity_after"), "0")
        changes: dict[str, Any] = {"ready": _dec_text(tx.get("delta_quantity"), "0")}
        if tx.get("threshold_before") is not None or tx.get("threshold_after") is not None:
            changes["threshold_before"] = _dec_text(tx.get("threshold_before"), "0")
            changes["threshold_after"] = _dec_text(tx.get("threshold_after"), "0")
        conn.execute(
            """
            INSERT INTO stock_events(
                item_id, action, changes, snapshot, note, actor,
                legacy_transaction_id, reversed_by, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_id,
                str(tx.get("action") or "import"),
                json.dumps(changes, ensure_ascii=False),
                json.dumps(base_snap, ensure_ascii=False),
                tx.get("note") or "",
                str(tx.get("actor") or "system"),
                tx_id,
                tx.get("undone_by"),
                tx.get("created_at") or "1970-01-01 00:00:00",
            ),
        )
        migrated += 1
    return migrated


def _unify_purchasing_tables(conn: sqlite3.Connection) -> dict[str, int]:
    prep_by_order: dict[int, int] = {}
    if _table_exists(conn, "preparation_purchases"):
        for row in conn.execute(
            "SELECT preparation_id, order_id FROM preparation_purchases"
        ).fetchall():
            prep_by_order[int(row["order_id"])] = int(row["preparation_id"])

    items_meta = {
        int(row["id"]): dict(row)
        for row in conn.execute(
            "SELECT id, item_name, spec, unit FROM inventory_items"
        ).fetchall()
    }

    old_orders = (
        [dict(r) for r in conn.execute("SELECT * FROM purchase_orders ORDER BY id").fetchall()]
        if _table_exists(conn, "purchase_orders")
        else []
    )
    conn.execute("DROP INDEX IF EXISTS idx_purchase_item")
    conn.execute("DROP INDEX IF EXISTS idx_purchase_prep")
    conn.execute(
        """
        CREATE TABLE _v20_purchase_orders (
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
        )
        """
    )
    for order in old_orders:
        order_id = int(order["id"])
        item_id = int(order["item_id"]) if order.get("item_id") is not None else None
        meta = items_meta.get(item_id, {}) if item_id is not None else {}
        prep_id = order.get("preparation_id") or prep_by_order.get(order_id)
        conn.execute(
            """
            INSERT INTO _v20_purchase_orders(
                id, item_id, preparation_id, item_name, spec, unit,
                quantity, received, actor, expected_at, note, status, version, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                order_id,
                item_id,
                prep_id,
                order.get("item_name") or meta.get("item_name"),
                order.get("spec") if order.get("spec") is not None else meta.get("spec"),
                order.get("unit") or meta.get("unit"),
                _dec_text(order.get("quantity"), "0"),
                _dec_text(order.get("received"), "0"),
                str(order.get("actor") or "system"),
                order.get("expected_at"),
                order.get("note"),
                str(order.get("status") or "ordered"),
                int(order.get("version") or 1),
                order.get("created_at") or "1970-01-01 00:00:00",
            ),
        )
    if _table_exists(conn, "purchase_orders"):
        conn.execute("DROP TABLE purchase_orders")
    conn.execute("ALTER TABLE _v20_purchase_orders RENAME TO purchase_orders")

    demand_id_map: dict[int, int] = {}
    if _table_exists(conn, "procurement_demands"):
        for row in conn.execute("SELECT * FROM procurement_demands ORDER BY id").fetchall():
            demand = dict(row)
            old_demand_id = int(demand["id"])
            new_order_id = int(
                conn.execute(
                    """
                    INSERT INTO purchase_orders(
                        item_id, preparation_id, item_name, spec, unit,
                        quantity, received, actor, expected_at, note, status, version, created_at
                    )
                    VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        demand.get("preparation_id"),
                        demand.get("item_name"),
                        demand.get("spec"),
                        demand.get("unit"),
                        _dec_text(demand.get("quantity"), "0"),
                        _dec_text(demand.get("received"), "0"),
                        str(demand.get("actor") or "system"),
                        demand.get("expected_at"),
                        demand.get("note"),
                        str(demand.get("status") or "draft"),
                        int(demand.get("version") or 1),
                        demand.get("created_at") or "1970-01-01 00:00:00",
                    ),
                ).lastrowid
            )
            demand_id_map[old_demand_id] = new_order_id

    migrated_receipts = 0
    if _table_exists(conn, "procurement_receipts"):
        for row in conn.execute("SELECT * FROM procurement_receipts ORDER BY id").fetchall():
            receipt = dict(row)
            mapped_order_id = demand_id_map.get(int(receipt["demand_id"]))
            if mapped_order_id is None:
                continue
            event_id = int(receipt["event_id"])
            conn.execute(
                """
                INSERT INTO purchase_receipts(order_id, item_id, quantity, event_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    mapped_order_id,
                    int(receipt["item_id"]),
                    _dec_text(receipt["quantity"], "0"),
                    event_id,
                    receipt.get("created_at") or "1970-01-01 00:00:00",
                ),
            )
            conn.execute(
                "UPDATE stock_events SET related_id=? WHERE id=?",
                (mapped_order_id, event_id),
            )
            migrated_receipts += 1

    if demand_id_map and _table_exists(conn, "preparations"):
        for row in conn.execute("SELECT id, lines FROM preparations").fetchall():
            try:
                lines = json.loads(row["lines"] or "[]")
            except json.JSONDecodeError:
                continue
            changed = False
            for line in lines:
                old_id = line.get("procurement_demand_id")
                if old_id is not None and int(old_id) in demand_id_map:
                    line["procurement_demand_id"] = demand_id_map[int(old_id)]
                    changed = True
            if changed:
                conn.execute(
                    "UPDATE preparations SET lines=? WHERE id=?",
                    (json.dumps(lines, ensure_ascii=False), row["id"]),
                )

    return {
        "migrated_orders": len(old_orders),
        "migrated_demands": len(demand_id_map),
        "migrated_receipts": migrated_receipts,
    }


def _upgrade_existing_aux_tables(conn: sqlite3.Connection) -> None:
    if _table_exists(conn, "chat_conversations"):
        cols = _table_columns(conn, "chat_conversations")
        if "token_hash" not in cols:
            rows = [dict(r) for r in conn.execute("SELECT * FROM chat_conversations").fetchall()]
            conn.execute("DROP INDEX IF EXISTS idx_chat_conversations_owner_updated")
            conn.execute("DROP INDEX IF EXISTS idx_chat_conversations_updated")
            conn.execute(
                """
                CREATE TABLE _v20_chat_conversations (
                    id TEXT PRIMARY KEY,
                    token_hash TEXT NOT NULL,
                    device_id TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '新对话',
                    version INTEGER NOT NULL DEFAULT 1,
                    active_message_id TEXT,
                    active_until TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            for row in rows:
                conn.execute(
                    """
                    INSERT INTO _v20_chat_conversations(
                        id, token_hash, device_id, title, version,
                        active_message_id, active_until, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["id"],
                        row.get("token_hash") or row.get("owner_hash") or "",
                        row.get("device_id") or "",
                        row.get("title") or "新对话",
                        int(row.get("version") or 1),
                        row.get("active_message_id"),
                        row.get("active_until"),
                        row.get("created_at") or "1970-01-01 00:00:00",
                        row.get("updated_at") or "1970-01-01 00:00:00",
                    ),
                )
            conn.execute("DROP TABLE chat_conversations")
            conn.execute("ALTER TABLE _v20_chat_conversations RENAME TO chat_conversations")
        else:
            _ensure_column(conn, "chat_conversations", "active_message_id", "TEXT")
            _ensure_column(conn, "chat_conversations", "active_until", "TEXT")

    _ensure_column(conn, "loans", "schedule_id", "INTEGER")
    _ensure_column(conn, "upload_previews", "scope_json", "TEXT NOT NULL DEFAULT '{}'")
    _ensure_column(conn, "classroom_consumption_rows", "signature", "TEXT")
    _ensure_column(conn, "chat_messages", "request_hash", "TEXT")
    _ensure_column(conn, "chat_messages", "actor", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "chat_messages", "device_id", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "chat_tasks", "initiator", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "chat_tasks", "confirmer", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "chat_tasks", "confirm_device", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "chat_runs", "callback_hash", "TEXT")
    _ensure_column(conn, "chat_runs", "tool_calls", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "chat_runs", "result_json", "TEXT")
    _ensure_column(conn, "chat_runs", "cancel_requested", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "chat_tool_calls", "provider", "TEXT")
    _ensure_column(conn, "chat_tool_calls", "run_id", "TEXT")
    _ensure_column(conn, "analysis_jobs", "run_id", "TEXT")
    _ensure_column(conn, "analysis_jobs", "arguments_hash", "TEXT")
    _ensure_column(conn, "operation_requests", "actor_user_id", "INTEGER REFERENCES users(id) ON DELETE SET NULL")
    _ensure_column(conn, "stock_events", "actor_user_id", "INTEGER REFERENCES users(id) ON DELETE SET NULL")
    _ensure_column(conn, "chat_conversations", "owner_user_id", "INTEGER REFERENCES users(id) ON DELETE SET NULL")
    _ensure_column(conn, "chat_tasks", "initiator_user_id", "INTEGER REFERENCES users(id) ON DELETE SET NULL")
    _ensure_column(conn, "chat_tasks", "confirmer_user_id", "INTEGER REFERENCES users(id) ON DELETE SET NULL")
    _ensure_column(conn, "chat_runs", "user_id", "INTEGER REFERENCES users(id) ON DELETE SET NULL")


def _purge_unauthenticated_conversations(conn: sqlite3.Connection) -> dict[str, int]:
    """Delete legacy test chat conversations (owner_user_id IS NULL) and dependent records."""
    if not _table_exists(conn, "chat_conversations"):
        return {"purged_conversations": 0, "purged_messages": 0}
    cols = _table_columns(conn, "chat_conversations")
    if "owner_user_id" not in cols:
        return {"purged_conversations": 0, "purged_messages": 0}

    conv_ids = [
        str(row[0])
        for row in conn.execute(
            "SELECT id FROM chat_conversations WHERE owner_user_id IS NULL"
        ).fetchall()
    ]
    if not conv_ids:
        return {"purged_conversations": 0, "purged_messages": 0}

    file_paths: list[str] = []
    for file_table in ("chat_attachments", "exported_files"):
        if _table_exists(conn, file_table):
            for cid in conv_ids:
                for row in conn.execute(
                    f"SELECT path FROM {file_table} WHERE conversation_id=?",
                    (cid,),
                ).fetchall():
                    if row[0]:
                        file_paths.append(str(row[0]))

    purged_messages = 0
    for cid in conv_ids:
        if _table_exists(conn, "exported_files"):
            conn.execute("DELETE FROM exported_files WHERE conversation_id=?", (cid,))
        if _table_exists(conn, "analysis_jobs"):
            conn.execute("DELETE FROM analysis_jobs WHERE conversation_id=?", (cid,))
        if _table_exists(conn, "chat_events"):
            conn.execute("DELETE FROM chat_events WHERE conversation_id=?", (cid,))
        if _table_exists(conn, "chat_attachments"):
            conn.execute("DELETE FROM chat_attachments WHERE conversation_id=?", (cid,))
        if _table_exists(conn, "chat_tool_calls"):
            conn.execute("DELETE FROM chat_tool_calls WHERE conversation_id=?", (cid,))
        if _table_exists(conn, "chat_tasks"):
            if _table_exists(conn, "chat_task_events"):
                conn.execute(
                    "DELETE FROM chat_task_events WHERE task_id IN "
                    "(SELECT id FROM chat_tasks WHERE conversation_id=?)",
                    (cid,),
                )
            conn.execute("DELETE FROM chat_tasks WHERE conversation_id=?", (cid,))
        if _table_exists(conn, "chat_runs"):
            conn.execute("DELETE FROM chat_runs WHERE conversation_id=?", (cid,))
        if _table_exists(conn, "chat_messages"):
            cur = conn.execute("DELETE FROM chat_messages WHERE conversation_id=?", (cid,))
            purged_messages += int(cur.rowcount)
        conn.execute("DELETE FROM chat_conversations WHERE id=?", (cid,))

    for raw_path in file_paths:
        try:
            candidate = Path(raw_path)
            if candidate.is_file() and not candidate.is_symlink():
                candidate.unlink(missing_ok=True)
        except OSError:
            pass

    return {
        "purged_conversations": len(conv_ids),
        "purged_messages": purged_messages,
    }




def _reconcile_chat_tasks(conn: sqlite3.Connection) -> None:
    if not _table_exists(conn, "chat_tasks"):
        return
    convs = [
        row[0]
        for row in conn.execute(
            """
            SELECT conversation_id FROM chat_tasks
            WHERE status IN ('awaiting_details', 'pending_confirmation', 'executing')
            GROUP BY conversation_id HAVING COUNT(*) > 1
            """
        ).fetchall()
    ]
    for conv_id in convs:
        rows = conn.execute(
            """
            SELECT id, status FROM chat_tasks
            WHERE conversation_id=?
              AND status IN ('awaiting_details', 'pending_confirmation', 'executing')
            ORDER BY created_at DESC, rowid DESC
            """,
            (conv_id,),
        ).fetchall()
        for stale in rows[1:]:
            conn.execute(
                "UPDATE chat_tasks SET status='expired', updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (stale["id"],),
            )
            if _table_exists(conn, "chat_task_events"):
                conn.execute(
                    """
                    INSERT INTO chat_task_events(task_id, from_status, to_status, event_type, detail_json)
                    VALUES (?, ?, 'expired', 'migrated_expire', '{}')
                    """,
                    (stale["id"], stale["status"]),
                )
    if _table_exists(conn, "chat_task_events"):
        missing = conn.execute(
            """
            SELECT t.id, t.status FROM chat_tasks t
            LEFT JOIN chat_task_events e ON e.task_id = t.id
            WHERE e.id IS NULL
            """
        ).fetchall()
        for row in missing:
            conn.execute(
                """
                INSERT INTO chat_task_events(task_id, from_status, to_status, event_type, detail_json)
                VALUES (?, NULL, ?, 'migrated_snapshot', '{}')
                """,
                (row["id"], row["status"]),
            )


def migrate(conn: sqlite3.Connection) -> dict[str, Any]:
    if _table_exists(conn, "schema_migrations"):
        existing = conn.execute(
            "SELECT report FROM schema_migrations WHERE version=?",
            (SCHEMA_VERSION,),
        ).fetchone()
        if existing:
            conn.executescript(SCHEMA_SQL)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()
            try:
                return json.loads(existing["report"] or "{}")
            except json.JSONDecodeError:
                return {"schema_version": SCHEMA_VERSION}

    if conn.in_transaction:
        conn.commit()

    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT DEFAULT CURRENT_TIMESTAMP,
                report TEXT
            )
            """
        )
        source_count = _rebuild_source_rows(conn)
        item_count = _rebuild_inventory_items(conn)
        _exec_schema_statements(conn, tables_only=True)
        _upgrade_existing_aux_tables(conn)
        purge_stats = _purge_unauthenticated_conversations(conn)
        _reconcile_chat_tasks(conn)
        migrated_tx = _migrate_legacy_transactions(conn)
        purchasing_stats = _unify_purchasing_tables(conn)

        dropped: list[str] = []
        for obsolete in OBSOLETE_TABLES:
            if _table_exists(conn, obsolete):
                conn.execute(f"DROP TABLE {obsolete}")
                dropped.append(obsolete)

        _exec_schema_statements(conn)
        report = {
            "schema_version": SCHEMA_VERSION,
            "source_rows": source_count,
            "inventory_items": item_count,
            "migrated_legacy_transactions": migrated_tx,
            **purchasing_stats,
            **purge_stats,
            "dropped_tables": dropped,
        }
        conn.execute(
            """
            INSERT INTO schema_migrations(version, report)
            VALUES (?, ?)
            ON CONFLICT(version) DO UPDATE SET
                applied_at=CURRENT_TIMESTAMP,
                report=excluded.report
            """,
            (SCHEMA_VERSION, json.dumps(report, ensure_ascii=False)),
        )
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.isolation_level = prev_isolation

    fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_errors:
        raise RuntimeError(
            f"Foreign key check failed after v{SCHEMA_VERSION} migration: {fk_errors[:5]}"
        )
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(
            f"Integrity check failed after v{SCHEMA_VERSION} migration: {integrity}"
        )
    return report


migrate_runtime = migrate
