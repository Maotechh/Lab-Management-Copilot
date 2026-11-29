from __future__ import annotations

import io
import json
import sqlite3
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from openpyxl import Workbook

from .. import ledger as stock
from ..database import row_to_dict, rows_to_dicts
from ..normalization import quantity_to_text
from .inventory_query import search_items

ACTION_LABELS = {
    "stocktake_reference": "旧合计转为历史参考",
    "restore_item": "恢复耗材使用",
    "inbound": "入库",
    "consume": "消耗",
    "borrow": "借出",
    "return": "归还",
    "adjust": "修正",
    "threshold": "预警设置",
    "needs_review": "需要确认",
    "import": "初始导入",
    "batch_import": "批量导入",
    "move": "位置转移",
    "batch_delete": "批量删除",
    "undo": "撤销",
    "count": "实物清点",
    "state": "状态变更",
    "create": "新建物品",
    "metadata": "资料维护",
    "transfer_out": "转移出库",
    "transfer_in": "转移入库",
    "archive": "停用",
    "reserve": "实验预留",
    "cancel_reservation": "取消实验预留",
    "purchase_draft": "采购草案",
    "purchase_order": "登记采购",
    "purchase_receive": "采购到货",
    "purchase_cancel": "取消采购余量",
    "alert_acknowledge": "确认预警",
    "alert_snooze": "暂缓提醒",
    "alert_remind": "恢复提醒",
}

UNDOABLE_ACTIONS = (
    "inbound",
    "consume",
    "borrow",
    "threshold",
    "adjust",
    "count",
    "state",
)


def normalize_history_filters(query: dict[str, Any]) -> dict[str, Any]:
    filters = dict(query)
    if filters.get("action"):
        action = str(filters["action"]).strip()
        aliases = {label: code for code, label in ACTION_LABELS.items()}
        aliases["借用"] = "borrow"
        action = aliases.get(action, action)
        if action not in ACTION_LABELS:
            raise ValueError("无法识别业务历史的操作类型，请核对筛选条件")
        filters["action"] = action
    return filters


def _hydrate_event_row(entry: dict[str, Any], version: int | None = None) -> dict[str, Any]:
    snapshot_raw = entry.get("snapshot")
    snapshot = json.loads(snapshot_raw) if isinstance(snapshot_raw, str) and snapshot_raw else {}
    changes_raw = entry.get("changes")
    changes = json.loads(changes_raw) if isinstance(changes_raw, str) and changes_raw else {}
    result = {**entry, **snapshot}
    delta = stock.text(changes.get("ready", 0))
    quantity_after = stock.text(result.get("quantity_after", 0))
    quantity_before = stock.text(
        result.get("quantity_before", stock.number(quantity_after) - stock.number(delta))
    )
    is_legacy = result.get("legacy_transaction_id") is not None
    can_undo = (
        not is_legacy
        and not result.get("reversed_by")
        and result.get("action") in UNDOABLE_ACTIONS
    )
    result.update(
        {
            "delta_quantity": delta,
            "quantity_after": quantity_after,
            "quantity_before": quantity_before,
            "undone_by": result.get("reversed_by"),
            "source_type": "legacy" if is_legacy else "ledger",
            "legacy": is_legacy,
            "can_undo": can_undo,
            "action_label": ACTION_LABELS.get(str(result.get("action") or ""), str(result.get("action") or "")),
            "delta_quantity_text": quantity_to_text(delta),
            "quantity_after_text": quantity_to_text(quantity_after),
            "quantity_before_text": quantity_to_text(quantity_before),
        }
    )
    if version is not None:
        result["version"] = version
    return result


def attach_latest_transactions(
    conn: sqlite3.Connection, items: list[dict[str, Any]]
) -> None:
    if not items:
        return
    item_ids = [int(item["id"]) for item in items]
    placeholders = ",".join("?" for _ in item_ids)
    recent_by_item = {
        int(row["item_id"]): dict(row)
        for row in conn.execute(
            f"""
            SELECT * FROM stock_events
            WHERE id IN (
                SELECT MAX(id) FROM stock_events
                WHERE item_id IN ({placeholders})
                GROUP BY item_id
            )
            """,
            item_ids,
        ).fetchall()
    }
    for item in items:
        recent = recent_by_item.get(int(item["id"]))
        if recent is None:
            item["latest_transaction"] = None
            continue
        item["latest_transaction"] = _hydrate_event_row(recent, version=item.get("version"))


def apply_transaction(
    conn: sqlite3.Connection,
    item_id: int,
    action: str,
    quantity: float | str,
    note: str | None = None,
    actor: str | None = None,
    unit: str | None = None,
    source_type: str = "manual",
    commit: bool = True,
    **business: Any,
) -> dict[str, Any]:
    del source_type
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        item = stock.ensure_balance(conn, item_id)
        result = stock.operate(
            conn,
            {
                "item_id": item_id,
                "action": action,
                "quantity": quantity,
                "unit": unit,
                "note": note,
                "version": item["version"],
                **business,
            },
            actor or "script",
        )
        result.update(
            {
                "quantity_before": float(item["ready"]),
                "delta_quantity": float(result["item"]["quantity"]) - float(item["ready"]),
                "threshold_before": item["threshold"],
                "threshold_after": result["item"]["threshold"],
            }
        )
        if commit:
            conn.commit()
        return result
    except Exception:
        if owns:
            conn.rollback()
        raise


def undo_transaction(
    conn: sqlite3.Connection, txn_id: int, actor: str | None = None
) -> dict[str, Any]:
    owns = not conn.in_transaction
    if owns:
        conn.execute("BEGIN IMMEDIATE")
    try:
        old = conn.execute(
            "SELECT item_id, legacy_transaction_id FROM stock_events WHERE id=?",
            (txn_id,),
        ).fetchone()
        if not old or old["legacy_transaction_id"] is not None:
            raise ValueError("历史导入记录不能撤销")
        result = stock.undo(
            conn,
            txn_id,
            actor or "script",
            stock.ensure_balance(conn, old["item_id"])["version"],
        )
        result.update(
            {
                "quantity_after": result["item"]["quantity"],
                "threshold_after": result["item"]["threshold"],
            }
        )
        if owns:
            conn.commit()
        return result
    except Exception:
        if owns:
            conn.rollback()
        raise


def get_transaction(conn: sqlite3.Connection, txn_id: int) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT e.*, i.item_name, i.location_code, i.category, i.lab, i.version AS item_version
        FROM stock_events e
        JOIN inventory_items i ON i.id = e.item_id
        WHERE e.id = ?
        """,
        (txn_id,),
    ).fetchone()
    raw = row_to_dict(row)
    if not raw:
        raise ValueError("操作记录不存在")
    version = raw.pop("item_version", None)
    return _hydrate_event_row(raw, version=version)


def list_transactions(
    conn: sqlite3.Connection, limit: int = 80
) -> list[dict[str, Any]]:
    rows = rows_to_dicts(
        conn.execute(
            """
            SELECT e.*, i.item_name, i.location_code, i.category, i.lab, i.version AS item_version
            FROM stock_events e
            JOIN inventory_items i ON i.id = e.item_id
            ORDER BY e.created_at DESC, e.id DESC
            LIMIT ?
            """,
            (limit,),
        )
    )
    return [_hydrate_event_row(row, version=row.pop("item_version", None)) for row in rows]


def history_rows(
    conn: sqlite3.Connection, query: dict[str, Any], *, all_rows: bool = False
) -> list[dict[str, Any]]:
    query = normalize_history_filters(query)
    versions = {
        int(row["id"]): int(row["version"])
        for row in conn.execute("SELECT id, version FROM inventory_items").fetchall()
    }
    result: list[dict[str, Any]] = []
    for row in conn.execute("SELECT * FROM stock_events ORDER BY id DESC"):
        raw = dict(row)
        raw_snapshot = raw.pop("snapshot", "{}")
        snapshot = json.loads(raw_snapshot) if raw_snapshot else {}
        changes = json.loads(raw.get("changes") or "{}")
        entry = {**raw, **snapshot}
        is_legacy = entry.get("legacy_transaction_id") is not None
        entry["delta_quantity"] = stock.text(changes.get("ready", 0))
        entry["action_label"] = ACTION_LABELS.get(entry["action"], entry["action"])
        entry["can_undo"] = (
            not is_legacy
            and not entry["reversed_by"]
            and entry["action"] in UNDOABLE_ACTIONS
        )
        if is_legacy:
            entry["legacy"] = True
        item_id = int(entry["item_id"])
        if item_id not in versions:
            versions[item_id] = stock.ensure_balance(conn, item_id)["version"]
        entry["version"] = versions[item_id]
        result.append(entry)

    def include(row: dict[str, Any]) -> bool:
        return (
            (not query.get("actor") or query["actor"] in str(row.get("actor") or ""))
            and (
                not query.get("q")
                or query["q"]
                in " ".join(
                    str(row.get(key) or "")
                    for key in ("item_name", "note", "lab", "location_code")
                )
            )
            and (not query.get("action") or query["action"] == row["action"])
            and (
                not query.get("from_date")
                or row["created_at"][:10] >= query["from_date"]
            )
            and (not query.get("to_date") or row["created_at"][:10] <= query["to_date"])
            and (not query.get("item_id") or str(row["item_id"]) == str(query["item_id"]))
        )

    tz = ZoneInfo("Asia/Shanghai")

    def local_date(row: dict[str, Any]) -> str:
        raw_dt = str(row.get("created_at") or "")
        try:
            parsed = datetime.fromisoformat(raw_dt)
        except ValueError:
            return raw_dt[:10]
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(tz).date().isoformat()

    for row in result:
        row["local_date"] = local_date(row)
    result.sort(key=lambda row: (str(row.get("created_at") or ""), int(row.get("id") or 0)), reverse=True)
    filtered = [row for row in result if include({**row, "created_at": row["local_date"]})]
    if all_rows:
        return filtered
    return filtered[: min(max(int(query.get("limit") or 200), 1), 10000)]


def export_inventory_workbook(
    conn: sqlite3.Connection,
    q: str = "",
    category: str | None = None,
    lab: str | None = None,
) -> bytes:
    matches = search_items(conn, q=q, category=category, lab=lab, limit=2000)
    item_ids = [int(item["id"]) for item in matches]
    if item_ids:
        placeholders = ",".join("?" for _ in item_ids)
        items = rows_to_dicts(
            conn.execute(
                f"""
                SELECT *
                FROM inventory_items WHERE id IN ({placeholders})
                ORDER BY category, lab, item_name, location_code
                """,
                item_ids,
            )
        )
        batch_views = stock.views(conn, items)
    else:
        items = []
        batch_views = {}
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "当前库存"
    headers = [
        "类别",
        "实验室",
        "耗材名称",
        "规格型号",
        "品牌",
        "位置",
        "数量",
        "单位",
        "库存预警",
        "备注",
        "来源行数",
        "总拥有量",
        "借出数量",
        "待清洗数量",
        "维修数量",
        "待核对数量",
        "预留数量",
        "可分配数量",
        "待核对说明",
    ]
    sheet.append(headers)
    for item in items:
        item_view = batch_views.get(int(item["id"]))
        if not item_view:
            continue
        item.update(item_view)
        if not item["active"]:
            continue
        sheet.append(
            [
                item["category"],
                item["lab"],
                item["item_name"],
                item["spec"],
                item["brand"],
                item["location_code"],
                item["quantity"],
                item["unit"],
                item["threshold"],
                item["remark"],
                item["source_count"],
                item["owned_quantity"],
                item["borrowed_quantity"],
                item["cleaning"],
                item["repair"],
                item["quarantine"],
                item["reserved_quantity"],
                item["available_quantity"],
                item["review_reason"],
            ]
        )
    return workbook_to_bytes(workbook)


def export_prepare_workbook(rows: list[dict[str, Any]]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "实验准备核对"
    sheet.append(
        [
            "耗材名称",
            "规格",
            "需求数量",
            "单位",
            "可用数量",
            "尚缺数量",
            "采购数量",
            "采购单位",
            "位置",
            "状态",
        ]
    )
    for row in rows:
        locations = "；".join(
            f"{item.get('lab') or ''} {item.get('location_code') or ''} {quantity_to_text(item.get('quantity'))}{item.get('unit') or ''}".strip()
            for item in row.get("locations", [])
        )
        sheet.append(
            [
                row.get("name"),
                row.get("spec"),
                row.get("required_quantity"),
                row.get("unit"),
                row.get("available_quantity"),
                row.get("missing_quantity") if row.get("locations") else None,
                row.get("purchase_quantity") if row.get("locations") else None,
                row.get("purchase_unit"),
                locations,
                row.get("status"),
            ]
        )
    return workbook_to_bytes(workbook)


def workbook_to_bytes(workbook: Workbook) -> bytes:
    for sheet in workbook:
        for row in sheet:
            for cell in row:
                if cell.data_type == "f":
                    cell.data_type = "s"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def save_upload_to_temp(contents: bytes, suffix: str) -> Path:
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as handle:
        handle.write(contents)
        return Path(handle.name)