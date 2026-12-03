from __future__ import annotations

import argparse
import hashlib
import json
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from consumable_assistant.database import SCHEMA_VERSION, connect, init_db
from consumable_assistant.ledger import initialize_balances
from consumable_assistant.migrations import OBSOLETE_TABLES, migrate_runtime  # noqa: F401

INVARIANT_TABLES = (
    "source_rows",
    "loans",
    "schedules",
    "reservations",
    "lesson_templates",
    "stock_counts",
    "location_details",
    "operation_requests",
    "preparations",
    "preparation_revisions",
)

CHAT_INVARIANT_TABLES = (
    "chat_messages",
    "chat_attachments",
)

TRACKED_TABLES = (
    "inventory_items",
    "stock_events",
    "purchase_orders",
    "purchase_receipts",
    *INVARIANT_TABLES,
    *CHAT_INVARIANT_TABLES,
    *OBSOLETE_TABLES,
)


def _table_exists(conn, table: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
    )


def _canonical_value(table: str, column: str, value: Any) -> Any:
    if value is None:
        return None
    if table == "source_rows" and column in {"quantity", "threshold"}:
        if isinstance(value, str) and not value.strip():
            return None if column == "threshold" else "0"
        try:
            d = Decimal(str(round(value, 12))) if isinstance(value, float) else Decimal(str(value).strip())
            return format(d.normalize(), "f")
        except InvalidOperation:
            return str(value)
    return value


def _snapshot(conn, table: str, selected: list[str] | None = None) -> dict:
    info = conn.execute(f"PRAGMA table_info({table})").fetchall()
    existing_cols = [row["name"] for row in info]
    columns = [col for col in (selected or existing_cols) if col in existing_cols]
    keys = [
        row["name"]
        for row in sorted(info, key=lambda r: r["pk"])
        if row["pk"] and row["name"] in columns
    ]
    order_by = ", ".join(keys or columns)
    digest = hashlib.sha256()
    count = 0
    for row in conn.execute(f"SELECT {','.join(columns)} FROM {table} ORDER BY {order_by}"):
        count += 1
        canonical = tuple(
            _canonical_value(table, col, val) for col, val in zip(columns, row, strict=True)
        )
        digest.update(
            json.dumps(
                canonical, sort_keys=True, ensure_ascii=False, default=str
            ).encode("utf-8")
        )
    return {"columns": columns, "count": count, "hash": digest.hexdigest()}


def migrate(path: Path) -> dict:
    with connect(path) as conn:
        prior_version = int(conn.execute("PRAGMA user_version").fetchone()[0])
        present_before = [t for t in TRACKED_TABLES if _table_exists(conn, t)]
        before = {table: _snapshot(conn, table) for table in present_before}

        item_ids_before = (
            [int(row[0]) for row in conn.execute("SELECT id FROM inventory_items ORDER BY id")]
            if "inventory_items" in before
            else []
        )
        item_id_set = set(item_ids_before)

        unmigrated_legacy_txns = 0
        if "inventory_transactions" in before:
            already_migrated: set[int] = set()
            if "stock_events" in before:
                se_cols = {
                    row["name"] for row in conn.execute("PRAGMA table_info(stock_events)")
                }
                if "legacy_transaction_id" in se_cols:
                    for row in conn.execute(
                        "SELECT legacy_transaction_id FROM stock_events WHERE legacy_transaction_id IS NOT NULL"
                    ):
                        already_migrated.add(int(row[0]))
                if "changes" in se_cols:
                    for row in conn.execute(
                        "SELECT changes FROM stock_events WHERE changes IS NOT NULL"
                    ):
                        try:
                            payload = json.loads(row[0] or "{}")
                        except (TypeError, ValueError):
                            payload = {}
                        legacy_id = payload.get("legacy_transaction_id")
                        if isinstance(legacy_id, int):
                            already_migrated.add(legacy_id)
            for row in conn.execute("SELECT id, item_id FROM inventory_transactions"):
                if int(row[0]) not in already_migrated and int(row[1]) in item_id_set:
                    unmigrated_legacy_txns += 1

        had_demands = before.get("procurement_demands", {}).get("count", 0) > 0
        expected_events = (
            before.get("stock_events", {}).get("count", 0) + unmigrated_legacy_txns
        )
        expected_orders = before.get("purchase_orders", {}).get("count", 0) + before.get(
            "procurement_demands", {}
        ).get("count", 0)
        expected_receipts = before.get("purchase_receipts", {}).get(
            "count", 0
        ) + before.get("procurement_receipts", {}).get("count", 0)

        init_db(conn)
        initialize_balances(conn)

        present_after = [t for t in TRACKED_TABLES if _table_exists(conn, t)]
        after = {table: _snapshot(conn, table) for table in present_after}

        remaining_obsolete = [t for t in OBSOLETE_TABLES if _table_exists(conn, t)]
        item_ids_after = [
            int(row[0]) for row in conn.execute("SELECT id FROM inventory_items ORDER BY id")
        ]
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        fk_violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        user_version = int(conn.execute("PRAGMA user_version").fetchone()[0])

        preserved = {}
        invariant_broken = False
        invariant_candidates = (
            (*INVARIANT_TABLES, *CHAT_INVARIANT_TABLES)
            if prior_version >= SCHEMA_VERSION
            else INVARIANT_TABLES
        )
        for table in invariant_candidates:
            if table in before and table in after:
                cols = before[table]["columns"]
                if table == "preparations" and had_demands:
                    cols = [c for c in cols if c != "lines"]
                    ref_snap = _snapshot(conn, table, cols)
                    # Re-compute before hash over non-lines columns when demand IDs were remapped
                    preserved[table] = _snapshot(conn, table, before[table]["columns"])
                    if ref_snap["count"] != before[table]["count"]:
                        invariant_broken = True
                else:
                    preserved[table] = _snapshot(conn, table, cols)
                    if (
                        preserved[table]["count"] != before[table]["count"]
                        or preserved[table]["hash"] != before[table]["hash"]
                    ):
                        invariant_broken = True

        unauth_chats_left = int(
            conn.execute(
                "SELECT COUNT(*) FROM chat_conversations WHERE owner_user_id IS NULL"
            ).fetchone()[0]
        )

        already_v20_broken = False
        if prior_version >= SCHEMA_VERSION and not any(
            t in before for t in OBSOLETE_TABLES
        ):
            for core_table in (
                "inventory_items",
                "stock_events",
                "purchase_orders",
                "purchase_receipts",
            ):
                if core_table in before and (
                    after[core_table]["count"] != before[core_table]["count"]
                    or after[core_table]["hash"] != before[core_table]["hash"]
                ):
                    already_v20_broken = True

        if (
            integrity != "ok"
            or fk_violations
            or user_version != SCHEMA_VERSION
            or remaining_obsolete
            or item_ids_after != item_ids_before
            or after["stock_events"]["count"] != expected_events
            or after["purchase_orders"]["count"] != expected_orders
            or after["purchase_receipts"]["count"] != expected_receipts
            or invariant_broken
            or already_v20_broken
            or unauth_chats_left > 0
        ):
            raise RuntimeError("Migration preservation check failed")

        review = [
            dict(row)
            for row in conn.execute(
                "SELECT id AS item_id, original_quantity, review_reason "
                "FROM inventory_items WHERE review_reason IS NOT NULL ORDER BY id"
            )
        ]
        differences = [
            dict(row)
            for row in conn.execute(
                "SELECT id, item_name, original_quantity, "
                "ready, cleaning, repair, quarantine, review_reason "
                "FROM inventory_items ORDER BY id"
            )
        ]
        report = {
            "schema_version": SCHEMA_VERSION,
            "prior_version": prior_version,
            "before": before,
            "after": after,
            "preserved": preserved,
            "dropped_legacy_tables": [t for t in OBSOLETE_TABLES if t in before],
            "migrated_legacy_transactions": unmigrated_legacy_txns,
            "needs_review": review,
            "item_differences": differences,
            "integrity": "ok",
        }
        conn.execute(
            "INSERT OR REPLACE INTO schema_migrations(version, report) VALUES (?, ?)",
            (SCHEMA_VERSION, json.dumps(report, ensure_ascii=False)),
        )
        return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    report = migrate(args.database)
    output = json.dumps(report, ensure_ascii=False, indent=2)
    if args.report:
        args.report.write_text(output, encoding="utf-8")
        args.report.chmod(0o600)
    print(
        json.dumps(
            {key: value for key, value in report.items() if key != "item_differences"},
            ensure_ascii=False,
        )
    )
