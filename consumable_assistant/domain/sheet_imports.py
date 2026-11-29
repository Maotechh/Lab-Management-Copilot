from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from .. import ledger as stock
from ..attachments import uploaded_frame
from ..matching import (
    SCOPE_FIELDS,
    cabinet_codes,
    in_scope,
    matches_cabinet,
    same_material,
)
from ..normalization import clean_cell, normalize_text, stable_key
from .catalog import archive_item, create_item, restore_item, retire_shared_balance

COUNT_MODES = {"count", "count_full"}

UPLOAD_COLUMNS = {
    "category": ["类别", "科目", "分类", "category"],
    "lab": ["实验室", "房间", "所属实验室", "lab"],
    "location": ["位置", "存放地", "耗材位置", "柜位", "位置编号", "location"],
    "name": ["耗材名称", "产品名", "名称", "物品", "耗材", "item", "product"],
    "spec": ["规格型号", "规格", "型号", "spec"],
    "brand": ["品牌", "brand"],
    "quantity": ["数量", "耗材数量", "库存数量", "qty", "quantity"],
    "unit": ["数量单位", "单位", "unit"],
    "threshold": ["库存预警", "数量预警", "预警数量", "安全库存", "threshold"],
    "remark": ["备注", "说明", "remark", "note"],
}


def resolve_column(columns: list[str] | pd.Index, names: list[str]) -> str | None:
    normalized = {normalize_text(col): col for col in columns}
    for name in names:
        key = normalize_text(name)
        if key in normalized:
            return str(normalized[key])
    for col in columns:
        col_key = normalize_text(col)
        if any(normalize_text(name) in col_key for name in names):
            return str(col)
    return None


def resolve_upload_column(columns: list[str] | pd.Index, key: str) -> str | None:
    return resolve_column(columns, UPLOAD_COLUMNS[key])


def map_upload_row(
    row: dict[str, Any],
    columns: list[str] | pd.Index,
    default_category: str | None,
) -> dict[str, Any] | None:
    name_col = resolve_upload_column(columns, "name")
    quantity_col = resolve_upload_column(columns, "quantity")
    if not name_col or not quantity_col:
        raise ValueError("批量上传需要包含耗材名称和数量列")
    item_name = clean_cell(row.get(name_col))
    if not item_name:
        return None

    raw_quantity = clean_cell(row.get(quantity_col))
    quantity = stock.number(raw_quantity) if raw_quantity is not None else None
    if quantity is None or quantity < 0:
        raise ValueError(f"耗材“{item_name}”的数量无效")

    def cell(key: str) -> str | None:
        column = resolve_upload_column(columns, key)
        return clean_cell(row.get(column)) if column else None

    threshold_col = resolve_upload_column(columns, "threshold")
    mapped: dict[str, Any] = {
        "category": cell("category") or clean_cell(default_category) or "未分类",
        "lab": cell("lab"),
        "location_code": cell("location"),
        "item_name": item_name,
        "normalized_name": normalize_text(item_name),
        "spec": cell("spec"),
        "brand": cell("brand"),
        "quantity": stock.text(quantity),
        "unit": cell("unit"),
        "threshold": stock.text(stock.number(clean_cell(row.get(threshold_col))))
        if threshold_col and clean_cell(row.get(threshold_col)) is not None
        else None,
        "remark": cell("remark"),
        "raw": {
            str(key): clean_cell(value)
            for key, value in row.items()
            if clean_cell(value) is not None
        },
    }
    mapped["item_key"] = stable_key(
        [
            mapped["category"],
            mapped["lab"],
            mapped["location_code"],
            mapped["item_name"],
            mapped["spec"],
            mapped["brand"],
            mapped["unit"],
        ]
    )
    return mapped


def count_matches(conn: sqlite3.Connection, row: dict[str, Any]) -> list[dict[str, Any]]:
    candidates = conn.execute(
        """
        SELECT i.*
        FROM inventory_items i
        WHERE i.category=? AND i.location_code=? COLLATE NOCASE
          AND i.normalized_name=? AND i.unit=?
          AND (
              i.active=1
              OR (SELECT action FROM stock_events WHERE item_id=i.id ORDER BY id DESC LIMIT 1)='archive'
          )
        ORDER BY i.active DESC, i.id
        """,
        tuple(row[key] for key in ("category", "location_code", "normalized_name", "unit")),
    )
    matches = [
        item
        for item in map(dict, candidates)
        if in_scope({**item, "location_code": row["location_code"]}, row)
        and (
            not row["spec"]
            or same_material(row["item_name"], row["spec"], item["item_name"], item["spec"])
        )
        and (not row["brand"] or normalize_text(row["brand"]) == normalize_text(item["brand"]))
    ]
    return [item for item in matches if item["active"]] or matches


def count_scope_changes(
    conn: sqlite3.Connection,
    scope: dict[str, Any],
    rows: list[dict[str, Any]],
    *,
    full: bool,
) -> list[dict[str, Any]]:
    location = scope["location_code"]
    candidates = conn.execute(
        """
        SELECT i.*
        FROM inventory_items i
        WHERE i.active=1 AND i.category=?
        ORDER BY i.id
        """,
        (scope["category"],),
    )
    uploaded = {row["item_id"] for row in rows}
    changes: list[dict[str, Any]] = []
    for item in map(dict, candidates):
        if item["id"] in uploaded or not matches_cabinet(item["location_code"], location):
            continue
        if not in_scope({**item, "location_code": location}, scope):
            continue
        shared = len(cabinet_codes(item["location_code"])) > 1
        overlap = shared and any(
            row["normalized_name"] == item["normalized_name"]
            and row["unit"] == item["unit"]
            and (
                not row["spec"]
                or same_material(row["item_name"], row["spec"], item["item_name"], item["spec"])
            )
            and (not row["brand"] or normalize_text(row["brand"]) == normalize_text(item["brand"]))
            for row in rows
        )
        if full or overlap:
            changes.append(
                {
                    key: item[key]
                    for key in (
                        "id",
                        "item_name",
                        "spec",
                        "brand",
                        "category",
                        "lab",
                        "location_code",
                        "unit",
                        "version",
                        "ready",
                    )
                }
                | {"action": "reference" if shared else "zero"}
            )
    return changes


def preview_import(
    conn: sqlite3.Connection,
    path: Path,
    filename: str,
    mode: str,
    category: str = "",
    commit: bool = True,
    *,
    lab: str = "",
    location_code: str = "",
    sum_parts: bool = False,
) -> dict[str, Any]:
    if mode not in {"add", "overwrite", *COUNT_MODES}:
        raise ValueError("上传方式无效")
    scope = {"category": category, "lab": lab, "location_code": location_code}
    if mode in COUNT_MODES and (
        not all(str(value or "").strip() for value in scope.values())
        or len(cabinet_codes(location_code)) != 1
    ):
        raise ValueError("分批实盘必须选择科目、房间和柜位")

    df = uploaded_frame(path, arithmetic=True).dropna(how="all")
    df.columns = [str(col).strip() for col in df.columns]
    if (
        mode == "count_full"
        and df.empty
        and not all(
            resolve_upload_column(df.attrs["recognized_columns"], field)
            for field in ("name", "quantity", "unit")
        )
    ):
        raise ValueError("空柜整柜实盘需要保留耗材名称、数量和单位表头")

    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()
    parts: dict[str, list[dict[str, Any]]] = {}
    for index, row in df.iterrows():
        source = df.attrs["sources"][int(index)]
        try:
            mapped = map_upload_row(row.to_dict(), list(df.columns), category)
            if not mapped:
                if mode == "count_full":
                    raise ValueError("此行存在内容但未识别耗材记录，请核对名称、数量和单位")
                continue
            if not mapped["unit"]:
                raise ValueError("必须填写数量单位")
            if mode in COUNT_MODES:
                for field in SCOPE_FIELDS:
                    if mapped[field] and mapped[field] != scope[field]:
                        raise ValueError("表格条目不在本次清点范围")
                    mapped[field] = scope[field]
                mapped["threshold"] = None
                matches = count_matches(conn, mapped)
                if len(matches) > 1:
                    raise ValueError("本柜有多条符合记录，请在表格补全规格、品牌")
                mapped["item_key"] = (
                    matches[0]["item_key"]
                    if matches
                    else stable_key(
                        [mapped[key] for key in (*SCOPE_FIELDS, "item_name", "spec", "brand", "unit")]
                    )
                )
                if not matches and conn.execute(
                    "SELECT 1 FROM inventory_items WHERE item_key=?",
                    (mapped["item_key"],),
                ).fetchone():
                    raise ValueError("此耗材记录已停用，请先恢复使用，再重新清点")
            if mapped["threshold"] is not None and stock.number(mapped["threshold"]) < 0:
                raise ValueError("预警数量不能为负数")
            signature = hashlib.sha256(
                json.dumps(mapped, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()
            old = conn.execute(
                "SELECT id FROM inventory_items WHERE item_key=?",
                (mapped["item_key"],),
            ).fetchone()
            balance = stock.ensure_balance(conn, old["id"]) if old else None
            mapped.update(
                {
                    "row_number": int(index) + 2,
                    **source,
                    "duplicate_row": signature in seen if mode not in COUNT_MODES else False,
                    "item_id": old["id"] if old else None,
                    "version": balance["version"] if balance else None,
                    "before": balance["ready"] if balance else "0",
                    "restore": bool(balance and not balance["active"] and mode in COUNT_MODES),
                }
            )
            seen.add(signature)
            rows.append(mapped)
            if mode in COUNT_MODES:
                group = parts.setdefault(mapped["item_key"], [])
                group.append(mapped)
                if len(group) > 1 and not sum_parts:
                    raise ValueError(
                        f"同一条目重复（首行：{group[0]['source_sheet']} 第 {group[0]['source_row']} 行）；请修正，或确认这些行是分开数的份数"
                    )
        except ValueError as exc:
            errors.append({"row_number": int(index) + 2, **source, "error": str(exc)})

    for group in parts.values():
        group[0]["count_total"] = stock.text(
            sum((stock.number(row["quantity"]) for row in group), Decimal(0))
        )
        for row in group[1:]:
            row["count_part"] = True

    affected: list[dict[str, Any]] = []
    if mode in COUNT_MODES and not errors and (rows or (mode == "count_full" and df.empty)):
        affected = count_scope_changes(conn, scope, rows, full=mode == "count_full")
    metadata = {"scope": scope, "affected": affected} if mode in COUNT_MODES else {}
    if mode == "count_full" and not rows and not df.empty and not errors:
        errors.append({"error": "清单含有未识别的条目，请核对名称、数量和单位"})

    token = uuid.uuid4().hex
    file_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    normalized = [
        {
            key: value
            for key, value in row.items()
            if key not in ("version", "item_id", "before", "restore")
        }
        for row in rows
    ]
    content_hash = hashlib.sha256(
        json.dumps(
            [mode, scope, normalized] if mode == "count_full" else normalized,
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
    ).hexdigest()
    duplicate = bool(
        conn.execute(
            "SELECT 1 FROM upload_previews WHERE mode=? AND committed=1 AND (content_hash=? OR (? AND file_hash=?))",
            (mode, content_hash, mode not in COUNT_MODES, file_hash),
        ).fetchone()
    )
    conn.execute(
        "INSERT INTO upload_previews(id,file_hash,content_hash,filename,mode,rows,errors,scope_json) VALUES (?,?,?,?,?,?,?,?)",
        (
            token,
            file_hash,
            content_hash,
            filename,
            mode,
            json.dumps(rows, ensure_ascii=False),
            json.dumps(errors, ensure_ascii=False),
            json.dumps(metadata, ensure_ascii=False),
        ),
    )
    if commit:
        conn.commit()
    return {
        "preview_id": token,
        "rows": rows,
        "errors": errors,
        "duplicate_file": duplicate,
        "mode": mode,
        "affected": affected,
    }


def commit_import(conn: sqlite3.Connection, data: dict[str, Any], actor: str) -> dict[str, Any]:
    preview = conn.execute(
        "SELECT * FROM upload_previews WHERE id=? AND mode IN ('add','overwrite','count','count_full')",
        (data.get("preview_id"),),
    ).fetchone()
    if not preview or preview["committed"]:
        raise ValueError("上传预览不存在或已执行")
    if json.loads(preview["errors"]):
        raise ValueError("请先修正表格中的错误行")
    old = conn.execute(
        "SELECT 1 FROM upload_previews WHERE mode=? AND committed=1 AND (content_hash=? OR (? AND file_hash=?))",
        (preview["mode"], preview["content_hash"], preview["mode"] not in COUNT_MODES, preview["file_hash"]),
    ).fetchone()
    if old and not (data.get("allow_duplicate") and str(data.get("note") or "").strip()):
        raise stock.Conflict("该表格已导入，再次登记需要明确确认及填写原因")

    all_rows = json.loads(preview["rows"])
    rows = [row for row in all_rows if not row["duplicate_row"] and not row.get("count_part")]
    metadata = json.loads(preview["scope_json"])
    if not rows and not (preview["mode"] == "count_full" and metadata.get("affected")):
        raise ValueError("没有可导入的记录")

    affected: list[dict[str, Any]] = []
    if preview["mode"] in COUNT_MODES:
        scope = metadata.get("scope") or {field: rows[0][field] for field in SCOPE_FIELDS}
        affected = count_scope_changes(conn, scope, rows, full=preview["mode"] == "count_full")
        if affected != metadata.get("affected", []):
            raise stock.Conflict("清点涉及的旧记录已变化，请重新上传并核对")

    for row in rows:
        if preview["mode"] in COUNT_MODES:
            matches = count_matches(conn, row)
            if [item["id"] for item in matches] != ([row["item_id"]] if row["item_id"] else []):
                raise stock.Conflict("清点范围内的记录已变化，请重新预览")
        if not row["item_id"] and conn.execute(
            "SELECT 1 FROM inventory_items WHERE item_key=?",
            (row["item_key"],),
        ).fetchone():
            raise stock.Conflict("记录已存在或已停用，请重新核对")
        if row["item_id"]:
            stock.check_version(stock.ensure_balance(conn, row["item_id"]), row["version"])

    if preview["mode"] in COUNT_MODES:
        for item in affected:
            if item["action"] == "reference":
                event_id = retire_shared_balance(conn, item["id"], actor, preview["filename"])
            else:
                event_id = stock.operate(
                    conn,
                    {
                        "item_id": item["id"],
                        "version": item["version"],
                        "action": "count",
                        "quantity": "0",
                        "note": f"整柜实盘遗漏项目核对为零，来源 {preview['filename']}",
                    },
                    actor,
                )["id"]
            conn.execute(
                "INSERT INTO upload_events(batch_id,event_id,item_id,created_item) VALUES (?,?,?,0)",
                (preview["id"], event_id, item["id"]),
            )

    for row in rows:
        item_id = row["item_id"] or create_item(conn, {**row, "threshold": None})
        item = stock.ensure_balance(conn, item_id)
        if row.get("restore"):
            restore_item(
                conn,
                {
                    "item_id": item_id,
                    "version": item["version"],
                    "note": f"实盘恢复耗材，来源 {preview['filename']}",
                },
                actor,
            )
            item = stock.ensure_balance(conn, item_id)
        if item["review_reason"] and preview["mode"] not in COUNT_MODES:
            raise ValueError("上传涉及待清点物品，请先完成实物清点")
        result = stock.operate(
            conn,
            {
                "item_id": item_id,
                "version": item["version"],
                "action": "inbound" if preview["mode"] == "add" else "count",
                "quantity": row.get("count_total", row["quantity"]),
                "unit": row["unit"],
                "note": (
                    f"库存表 {preview['filename']} {row.get('source_sheet') or ''} "
                    f"第 {row.get('source_row', row['row_number'])} 行；{data.get('note') or ''}"
                ),
            },
            actor,
        )

        def record_event(event_res: dict[str, Any]) -> None:
            conn.execute(
                "INSERT INTO upload_events(batch_id,event_id,item_id,created_item) VALUES (?,?,?,?)",
                (preview["id"], event_res["id"], item_id, int(not row["item_id"])),
            )

        record_event(result)
        if row["threshold"] is not None:
            result = stock.operate(
                conn,
                {
                    "item_id": item_id,
                    "version": stock.ensure_balance(conn, item_id)["version"],
                    "action": "threshold",
                    "quantity": row["threshold"],
                },
                actor,
            )
            record_event(result)

    source_ids: dict[tuple[str, str, str, str], int] = {}
    for row in all_rows:
        identity = (
            row["item_key"],
            str(row["quantity"]),
            str(row.get("threshold")),
            json.dumps(row["raw"], ensure_ascii=False, sort_keys=True),
        )
        cursor = conn.execute(
            """
            INSERT INTO source_rows(
                row_hash, source_file, source_sheet, source_row_number,
                category, lab, location_code, item_name, normalized_name,
                spec, brand, quantity, unit, threshold, remark, raw_json, duplicate_of
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                f"{preview['id']}:{row['row_number']}",
                preview["filename"],
                row.get("source_sheet"),
                row.get("source_row", row["row_number"]),
                row.get("category"),
                row.get("lab"),
                row.get("location_code"),
                row["item_name"],
                row["normalized_name"],
                row.get("spec"),
                row.get("brand"),
                row["quantity"],
                row["unit"],
                row.get("threshold"),
                row.get("remark"),
                json.dumps(row["raw"], ensure_ascii=False),
                source_ids.get(identity) if row["duplicate_row"] else None,
            ),
        )
        source_ids.setdefault(identity, int(cursor.lastrowid))

    conn.execute("UPDATE upload_previews SET committed=1 WHERE id=?", (preview["id"],))
    return {
        "ok": True,
        "imported_rows": len(rows),
        "affected": affected if preview["mode"] in COUNT_MODES else [],
    }


def batches(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            """
            SELECT p.id, p.filename, p.mode, p.created_at,
                   EXISTS(SELECT 1 FROM upload_events u WHERE u.batch_id=p.id) AS tracked
            FROM upload_previews p
            WHERE p.committed=1 AND p.mode IN ('add','overwrite','count','count_full')
            ORDER BY p.created_at DESC, p.rowid DESC
            """
        )
    ]


def batch_detail(conn: sqlite3.Connection, batch_id: str) -> list[dict[str, Any]]:
    groups: dict[int, dict[str, Any]] = {}
    for row in conn.execute(
        """
        SELECT u.item_id, u.created_item, e.*
        FROM upload_events u
        JOIN stock_events e ON e.id=u.event_id
        WHERE u.batch_id=?
        ORDER BY e.id
        """,
        (batch_id,),
    ):
        snapshot = json.loads(row["snapshot"])
        entry = groups.setdefault(
            int(row["item_id"]),
            {
                **snapshot,
                "item_id": int(row["item_id"]),
                "events": [],
                "before": stock.text(
                    stock.number(snapshot["quantity_after"])
                    - stock.number(json.loads(row["changes"]).get("ready"))
                ),
                "created_item": bool(row["created_item"]),
                "reversed": 0,
            },
        )
        entry["after"] = snapshot["quantity_after"]
        entry["events"].append(int(row["id"]))
        entry["shared_reference"] = (
            entry.get("shared_reference", False) or row["action"] == "stocktake_reference"
        )
        entry["reversed"] += int(bool(row["reversed_by"]))

    for entry in groups.values():
        later = conn.execute(
            "SELECT 1 FROM stock_events WHERE item_id=? AND id>? LIMIT 1",
            (entry["item_id"], entry["events"][-1]),
        ).fetchone()
        entry["status"] = (
            "已撤销"
            if entry["reversed"] == len(entry["events"])
            else "需重新清点"
            if later or entry["reversed"] or entry["shared_reference"]
            else "可撤销"
        )
    return list(groups.values())


def undo_batch(conn: sqlite3.Connection, data: dict[str, Any], actor: str) -> dict[str, Any]:
    rows = batch_detail(conn, data["batch_id"])
    preview = conn.execute(
        "SELECT rows FROM upload_previews WHERE id=?",
        (data["batch_id"],),
    ).fetchone()
    restored = (
        {row["item_id"] for row in json.loads(preview["rows"]) if row.get("restore")}
        if preview
        else set()
    )
    eligible = [row for row in rows if row["status"] == "可撤销"]
    selected = set(data["item_ids"])
    if not selected or not selected <= {row["item_id"] for row in eligible}:
        raise stock.Conflict("可撤销范围已经变化，请重新查看上传批次")
    eligible = [row for row in eligible if row["item_id"] in selected]
    for row in eligible:
        ignored: set[int] = set()
        for event_id in reversed(row["events"]):
            item = stock.ensure_balance(conn, row["item_id"])
            inverse = stock.undo(
                conn,
                event_id,
                actor,
                item["version"],
                later_batch_events=ignored,
            )
            ignored.update((event_id, inverse["id"]))
        if row["created_item"] or row["item_id"] in restored:
            item = stock.ensure_balance(conn, row["item_id"])
            archive_item(
                conn,
                {
                    "item_id": row["item_id"],
                    "version": item["version"],
                    "note": "撤销上传时启用的记录",
                },
                actor,
            )
    return {
        "ok": True,
        "reversed_items": len(eligible),
        "needs_count": [row["item_id"] for row in rows if row["status"] == "需重新清点"],
    }


def import_uploaded_inventory(
    conn: sqlite3.Connection,
    path: Path,
    filename: str,
    mode: str,
    default_category: str | None = None,
) -> dict[str, Any]:
    return preview_import(conn, path, filename, mode, default_category or "")
