from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .. import ledger as stock
from ..matching import SCOPE_FIELDS
from .catalog import (
    archive_item,
    archive_location,
    create_item,
    remove_reference,
    restore_item,
    save_reference,
    transfer,
    update_item,
    update_location_details,
)
from .checklists import (
    batch_detail,
    commit_import,
    consume_preparation,
    remap_preparation,
    undo_batch,
)
from .inventory_query import alert_action, strict_matches
from .purchasing import operate_procurement, purchase
from .scheduling import (
    cancel_schedule,
    create_preparation,
    execute_schedule,
    save_template,
    schedule,
    update_preparation,
    view_preparation,
)

BUSINESS_TABLES = (
    "inventory_items",
    "loans",
    "purchase_orders",
    "purchase_receipts",
    "schedules",
    "reservations",
    "lesson_templates",
    "stock_counts",
    "location_details",
    "alert_states",
    "preparations",
    "preparation_schedules",
    "preparation_revisions",
    "stock_events",
    "source_rows",
    "item_aliases",
    "import_jobs",
    "upload_previews",
    "notification_events",
    "reference_files",
    "reference_positions",
)


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def dispatch(
    conn: sqlite3.Connection, kind: str, data: dict[str, Any], actor: str
) -> dict[str, Any]:
    if kind == "undo_batch":
        return undo_batch(conn, data, actor)
    if kind == "archive_item":
        return archive_item(conn, data, actor)
    if kind == "restore_item":
        return restore_item(conn, data, actor)
    if kind == "save_reference":
        return save_reference(conn, data, actor)
    if kind == "remove_reference":
        return remove_reference(conn, data)
    if kind == "mixed":
        operations = data["operations"]
        receipt_items: set[Any] = set()
        inbound_items: set[Any] = set()
        for step in operations:
            payload = step["payload"]
            if step["kind"] == "purchase" and payload.get("action") == "receive":
                order = conn.execute(
                    "SELECT item_id FROM purchase_orders WHERE id=? AND item_id IS NOT NULL",
                    (payload.get("order_id"),),
                ).fetchone()
                if order:
                    receipt_items.add(order["item_id"])
            stock_operations = (
                payload.get("operations", [])
                if step["kind"] == "bulk"
                else [payload]
                if step["kind"] == "stock"
                else []
            )
            inbound_items.update(
                op.get("item_id")
                for op in stock_operations
                if op.get("action") == "inbound"
            )
        if receipt_items & inbound_items:
            raise ValueError(
                "采购到货登记已经增加实际库存，不能在同一计划中为该物品重复登记普通入库。如有独立的其他入库，请另建计划。"
            )
        for step in operations:
            current = fill_versions(conn, step["kind"], step["payload"])
            if current != step["payload"]:
                raise stock.Conflict("计划所引用的记录已经变化，请重新预览")
        results = []
        for step in operations:
            payload = fill_versions(conn, step["kind"], step["payload"])
            results.append(dispatch(conn, step["kind"], payload, actor))
        return {"ok": True, "results": results}
    if kind == "preparation":
        return create_preparation(conn, data, actor)
    if kind == "preparation_update":
        return update_preparation(conn, data, actor)
    if kind == "bulk":
        operations = data.get("operations") or []
        if not operations or len(operations) > 200:
            raise ValueError("一次需要提交一至二百项操作")
        for op in operations:
            stock.check_version(
                stock.ensure_balance(conn, int(op["item_id"])), op.get("version")
            )
        return {
            "ok": True,
            "transactions": [
                stock.operate(conn, op, actor, checked=True) for op in operations
            ],
        }
    if kind == "stock":
        return stock.operate(conn, data, actor)
    if kind == "undo":
        return stock.undo(
            conn, int(data["event_id"]), actor, int(data.get("version", 0))
        )
    if kind == "metadata":
        return update_item(conn, data, actor)
    if kind == "create_item":
        created_id = create_item(conn, data)
        stock.event(conn, created_id, "create", {}, actor)
        return {"item": stock.view(conn, created_id)}
    if kind == "transfer":
        return transfer(conn, data, actor)
    if kind == "archive_location":
        return archive_location(conn, data, actor)
    if kind == "import":
        return commit_import(conn, data, actor)
    if kind == "prepare":
        return consume_preparation(conn, data, actor)
    if kind == "prepare_remap":
        selections = data.get("selections")
        if selections is None:
            selections = {str(data["row_number"]): data["item_id"]}
        return remap_preparation(conn, {**data, "selections": selections})
    if kind == "procurement":
        return operate_procurement(conn, data, actor)
    if kind == "purchase":
        return purchase(conn, data, actor)
    if kind == "schedule":
        return schedule(conn, data, actor)
    if kind == "execute_schedule":
        return execute_schedule(conn, data, actor)
    if kind == "cancel_schedule":
        return cancel_schedule(conn, data, actor)
    if kind == "template":
        return save_template(conn, data)
    if kind == "location_details":
        return update_location_details(conn, data, actor)
    if kind == "alert":
        return alert_action(conn, data, actor)
    raise ValueError("未知操作")


def _business_records(conn: sqlite3.Connection) -> dict[str, dict[str, dict[str, Any]]]:
    records: dict[str, dict[str, dict[str, Any]]] = {}
    for table in BUSINESS_TABLES:
        columns = conn.execute(f"PRAGMA table_info({table})").fetchall()
        if not columns:
            continue
        keys = [
            row["name"]
            for row in sorted(columns, key=lambda row: row["pk"])
            if row["pk"]
        ]
        records[table] = {}
        for row in conn.execute(f"SELECT * FROM {table}"):
            value = dict(row)
            key = json_text([value[name] for name in keys])
            if value.get("photo_path"):
                value["photo_path"] = Path(value["photo_path"]).name
            records[table][key] = value
    return records


def _state_summary(item: dict[str, Any]) -> dict[str, str]:
    return {
        key: str(item.get(key) or "0")
        for key in (
            "owned_quantity",
            "ready_quantity",
            "borrowed_quantity",
            "reserved_quantity",
            "available_quantity",
            "cleaning",
            "repair",
            "quarantine",
        )
    }


def safe_result(value: Any) -> Any:
    return json.loads(json_text(value))


def preview_dispatch(
    conn: sqlite3.Connection,
    kind: str,
    payload: dict[str, Any],
    actor: str,
    dispatch_fn: Callable[[sqlite3.Connection, str, dict[str, Any], str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    runner = dispatch_fn or dispatch
    before_records = _business_records(conn)
    before = stock.views(conn)
    conn.execute("SAVEPOINT chat_preview")
    try:
        result = runner(conn, kind, payload, actor or "聊天预览")
        after = stock.views(conn)
        after_records = _business_records(conn)
    except Exception:
        conn.execute("ROLLBACK TO chat_preview")
        conn.execute("RELEASE chat_preview")
        raise
    conn.execute("ROLLBACK TO chat_preview")
    conn.execute("RELEASE chat_preview")

    changes: list[dict[str, Any]] = []
    for current_id in sorted(before.keys() | after.keys()):
        old, new = before.get(current_id), after.get(current_id)
        if old == new:
            continue
        item = new or old
        assert item is not None
        changes.append(
            {
                "item_id": current_id,
                "item_name": item["item_name"],
                "spec": item["spec"],
                "category": item["category"],
                "unit": item["unit"],
                "lab": item["lab"],
                "location_code": item["location_code"],
                "before": _state_summary(old) if old else None,
                "after": _state_summary(new) if new else None,
                "version": old["version"] if old else None,
            }
        )

    records: list[dict[str, Any]] = []
    for table in before_records:
        previous, current = before_records[table], after_records[table]
        for key in sorted(previous.keys() | current.keys()):
            old_rec, new_rec = previous.get(key), current.get(key)
            if old_rec != new_rec:
                records.append(
                    {"table": table, "record_key": key, "before": old_rec, "after": new_rec}
                )
    return {
        "changes": changes,
        "record_changes": records,
        "business_result": safe_result(result),
        "operation": {"kind": kind, "details": payload},
    }


def item_ids(conn: sqlite3.Connection, kind: str, payload: dict[str, Any]) -> list[int]:
    values: list[int] = []
    if kind == "mixed":
        for step in payload["operations"]:
            values.extend(item_ids(conn, step["kind"], step["payload"]))
    elif kind == "preparation":
        for line in payload["lines"]:
            values.extend(int(value) for value in line["item_ids"])
    elif kind == "preparation_update":
        for line in payload.get("lines", []):
            values.extend(int(value) for value in line["item_ids"])
        row = conn.execute(
            "SELECT lines FROM preparations WHERE id=?",
            (payload["preparation_id"],),
        ).fetchone()
        if row:
            lines = json.loads(row["lines"])
            for line in lines:
                values.extend(int(value) for value in line["item_ids"])
                demand_id = line.get("procurement_demand_id")
                if demand_id:
                    values.extend(
                        int(receipt[0])
                        for receipt in conn.execute(
                            "SELECT DISTINCT item_id FROM purchase_receipts WHERE order_id=? AND item_id IS NOT NULL",
                            (demand_id,),
                        )
                    )
    elif kind == "undo_batch":
        values.extend(int(v) for v in payload["item_ids"])
    elif kind == "bulk":
        values.extend(int(row["item_id"]) for row in payload.get("operations", []))
    else:
        if payload.get("item_id"):
            values.append(int(payload["item_id"]))
        for row in payload.get("lines", []):
            if row.get("item_id"):
                values.append(int(row["item_id"]))
        if kind == "purchase" and payload.get("order_id"):
            row = conn.execute(
                "SELECT item_id FROM purchase_orders WHERE id=? AND item_id IS NOT NULL",
                (payload["order_id"],),
            ).fetchone()
            if row:
                values.append(int(row["item_id"]))
        elif kind in {"execute_schedule", "cancel_schedule"} and payload.get("schedule_id"):
            row = conn.execute(
                "SELECT lines FROM schedules WHERE id=?",
                (payload["schedule_id"],),
            ).fetchone()
            if row:
                values.extend(int(line["item_id"]) for line in json.loads(row["lines"]))
        elif kind == "undo" and payload.get("event_id"):
            row = conn.execute(
                "SELECT item_id FROM stock_events WHERE id=?",
                (payload["event_id"],),
            ).fetchone()
            if row:
                values.append(int(row["item_id"]))
        elif kind == "import" and payload.get("preview_id"):
            row = conn.execute(
                "SELECT rows, scope_json FROM upload_previews WHERE id=?",
                (payload["preview_id"],),
            ).fetchone()
            if row:
                values.extend(
                    int(entry["item_id"])
                    for entry in json.loads(row["rows"])
                    if entry.get("item_id")
                )
                values.extend(
                    int(item["id"])
                    for item in json.loads(row["scope_json"]).get("affected", [])
                )
        elif kind == "prepare" and payload.get("preview_id"):
            values.extend(
                int(edit["item_id"])
                for edit in payload.get("edits", {}).values()
                if edit.get("item_id")
            )
            row = conn.execute(
                "SELECT rows FROM upload_previews WHERE id=? AND mode='prepare'",
                (payload["preview_id"],),
            ).fetchone()
            if row:
                selected = set(payload["selected_rows"])
                for entry in json.loads(row["rows"]):
                    if entry["row_number"] not in selected:
                        continue
                    values.extend(int(location["item_id"]) for location in entry["locations"])
                    edit = payload.get("edits", {}).get(str(entry["row_number"]), {})
                    scope = {
                        field: payload.get(field) or entry.get(field)
                        for field in SCOPE_FIELDS
                    }
                    _, candidates = strict_matches(
                        conn,
                        edit.get("name", entry["name"]),
                        edit.get("spec", entry["spec"]),
                        edit.get("unit", entry["unit"]),
                        scope,
                    )
                    values.extend(int(item["id"]) for item in candidates)
    return list(dict.fromkeys(values))


def fill_versions(
    conn: sqlite3.Connection, kind: str, payload: dict[str, Any]
) -> dict[str, Any]:
    payload = json.loads(json_text(payload))
    if kind == "mixed":
        for step in payload["operations"]:
            step["payload"] = fill_versions(conn, step["kind"], step["payload"])
        return payload
    if kind == "procurement":
        demand = conn.execute(
            "SELECT version FROM purchase_orders WHERE id=? AND item_id IS NULL",
            (payload["demand_id"],),
        ).fetchone()
        if not demand:
            raise ValueError("采购需求不存在")
        payload["version"] = demand["version"]
        return payload
    if kind in {"preparation", "preparation_update"}:
        payload["item_versions"] = {
            str(value): stock.ensure_balance(conn, value)["version"]
            for value in item_ids(conn, kind, payload)
        }
        if kind == "preparation_update":
            row = conn.execute(
                "SELECT version FROM preparations WHERE id=?",
                (payload["preparation_id"],),
            ).fetchone()
            if not row:
                raise ValueError("实验准备记录不存在")
            payload["version"] = row["version"]
        return payload
    if kind == "bulk":
        for operation in payload.get("operations", []):
            operation["version"] = stock.ensure_balance(
                conn, int(operation["item_id"])
            )["version"]
    else:
        if payload.get("item_id") and kind not in {"alert", "undo"}:
            payload["version"] = stock.ensure_balance(
                conn, int(payload["item_id"])
            )["version"]
        for line in payload.get("lines", []):
            line["version"] = stock.ensure_balance(conn, int(line["item_id"]))["version"]
    if kind == "purchase" and payload.get("order_id"):
        order = conn.execute(
            "SELECT * FROM purchase_orders WHERE id=? AND item_id IS NOT NULL",
            (payload["order_id"],),
        ).fetchone()
        if not order:
            raise ValueError("采购记录不存在")
        payload["order_version"] = order["version"]
        payload["version"] = stock.ensure_balance(conn, order["item_id"])["version"]
    elif kind in {"execute_schedule", "cancel_schedule"}:
        sched = conn.execute(
            "SELECT * FROM schedules WHERE id=?",
            (payload.get("schedule_id"),),
        ).fetchone()
        if not sched:
            raise ValueError("实验安排不存在")
        payload["version"] = sched["version"]
        payload["item_versions"] = {
            str(line["item_id"]): stock.ensure_balance(conn, line["item_id"])["version"]
            for line in json.loads(sched["lines"])
        }
    elif kind == "template" and payload.get("template_id"):
        row = conn.execute(
            "SELECT version FROM lesson_templates WHERE id=?",
            (payload["template_id"],),
        ).fetchone()
        if not row:
            raise ValueError("实验模板不存在")
        payload["version"] = row["version"]
    elif kind == "location_details":
        row = conn.execute(
            "SELECT version FROM location_details WHERE lab=? AND location_code=?",
            (payload.get("lab"), payload.get("location_code")),
        ).fetchone()
        payload["version"] = row["version"] if row else 0
    elif kind == "undo":
        row = conn.execute(
            "SELECT item_id FROM stock_events WHERE id=?",
            (payload.get("event_id"),),
        ).fetchone()
        if not row:
            raise ValueError("操作记录不存在")
        payload["version"] = stock.ensure_balance(conn, row["item_id"])["version"]
    return payload


def context_hash(
    conn: sqlite3.Connection, kind: str, payload: dict[str, Any]
) -> str:
    state: list[Any] = []
    steps = (
        payload["operations"]
        if kind == "mixed"
        else [{"kind": kind, "payload": payload}]
    )
    for step in steps:
        data = step["payload"]
        if step["kind"] == "template" and data.get("template_id"):
            row = conn.execute(
                "SELECT * FROM lesson_templates WHERE id=?",
                (data["template_id"],),
            ).fetchone()
            state.append(dict(row) if row else None)
        if step["kind"] in {"location_details", "archive_location", "create_item"}:
            params = (data.get("lab") or "", data.get("location_code") or "")
            row = conn.execute(
                "SELECT * FROM location_details WHERE lab=? AND location_code=?",
                params,
            ).fetchone()
            state.append(dict(row) if row else None)
            for item in conn.execute(
                "SELECT id FROM inventory_items WHERE COALESCE(lab,'')=? AND COALESCE(location_code,'')=? ORDER BY id",
                params,
            ):
                state.append(stock.view(conn, item["id"]))
        if data.get("preview_id"):
            row = conn.execute(
                "SELECT * FROM upload_previews WHERE id=?",
                (data["preview_id"],),
            ).fetchone()
            state.append(dict(row) if row else None)
        if step["kind"] == "alert":
            row = conn.execute(
                "SELECT * FROM alert_states WHERE item_id=?",
                (data.get("item_id"),),
            ).fetchone()
            state.append(dict(row) if row else None)
        if step["kind"] == "remove_reference":
            row = conn.execute(
                "SELECT * FROM reference_files WHERE id=?",
                (data["file_id"],),
            ).fetchone()
            state.append(dict(row) if row else None)
        if step["kind"] == "undo_batch":
            state.append(batch_detail(conn, data["batch_id"]))
        if step["kind"] == "procurement":
            row = conn.execute(
                "SELECT * FROM purchase_orders WHERE id=? AND item_id IS NULL",
                (data["demand_id"],),
            ).fetchone()
            state.append(dict(row) if row else None)
            if data.get("lab") and data.get("location_code"):
                state.append(
                    [
                        stock.view(conn, r[0])
                        for r in conn.execute(
                            "SELECT id FROM inventory_items WHERE lab=? AND location_code=? ORDER BY id",
                            (data["lab"], data["location_code"]),
                        )
                    ]
                )
        if step["kind"] == "preparation_update":
            state.append(view_preparation(conn, step["payload"]["preparation_id"]))

    for current_id in sorted(item_ids(conn, kind, payload)):
        state.append(stock.view(conn, current_id))
        for sql in (
            "SELECT * FROM loans WHERE item_id=? ORDER BY id",
            "SELECT r.*, s.status, s.version, s.starts_at, s.ends_at FROM reservations r JOIN schedules s ON s.id=r.schedule_id WHERE r.item_id=? ORDER BY r.schedule_id, r.action",
            "SELECT * FROM purchase_orders WHERE item_id=? ORDER BY id",
        ):
            state.append([dict(row) for row in conn.execute(sql, (current_id,))])
    return hashlib.sha256(json_text(state).encode()).hexdigest()


def workflows_overview(conn: sqlite3.Connection) -> dict[str, Any]:
    queries = {
        "loans": "SELECT * FROM loans ORDER BY id DESC LIMIT 1000",
        "templates": "SELECT * FROM lesson_templates ORDER BY id DESC LIMIT 1000",
        "schedules": "SELECT * FROM schedules ORDER BY id DESC LIMIT 1000",
        "purchases": "SELECT * FROM purchase_orders WHERE item_id IS NOT NULL ORDER BY id DESC LIMIT 1000",
        "counts": "SELECT * FROM stock_counts ORDER BY id DESC LIMIT 1000",
    }
    result = {
        name: [dict(row) for row in conn.execute(sql)]
        for name, sql in queries.items()
    }
    all_views = stock.views(conn)
    items = {
        current_id: item_view
        for current_id, item_view in all_views.items()
        if item_view.get("active")
    }
    now_iso = datetime.now(UTC).isoformat()
    for row in result["loans"] + result["purchases"] + result["counts"]:
        row["item"] = (
            items.get(row["item_id"])
            or all_views.get(row["item_id"])
            or stock.view(conn, row["item_id"])
        )
        if "due_at" in row:
            row["overdue"] = (
                stock.number(row["outstanding"]) > 0 and row["due_at"] < now_iso
            )
    for row in result["templates"] + result["schedules"]:
        row["lines"] = json.loads(row["lines"])
        row["item_versions"] = {
            str(line["item_id"]): items.get(line["item_id"], {}).get("version")
            for line in row["lines"]
        }
    return result
