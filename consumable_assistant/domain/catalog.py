from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from .. import ledger as stock
from ..attachments import uploaded_frame
from ..importer import add_aliases
from ..matching import cabinet_codes, matches_cabinet, physical_room, same_material
from ..normalization import clean_cell, normalize_text, stable_key


def create_item(conn: sqlite3.Connection, data: dict[str, Any]) -> int:
    name = stock.required(data, "item_name")
    unit = stock.required(data, "unit")
    fields = [
        data.get("category"),
        data.get("lab"),
        data.get("location_code"),
        name,
        data.get("spec"),
        data.get("brand"),
        unit,
    ]
    key = stable_key(fields)
    old = conn.execute(
        "SELECT id FROM inventory_items WHERE item_key=?", (key,)
    ).fetchone()
    if old:
        return int(old["id"])
    threshold = stock.text(stock.number(data.get("threshold")))
    item_id = int(
        conn.execute(
            """
            INSERT INTO inventory_items(
                item_key, category, lab, location_code, item_name, normalized_name,
                spec, brand, unit, ready, threshold, remark
            ) VALUES (?,?,?,?,?,?,?,?,?,'0',?,?)
            """,
            (
                key,
                data.get("category"),
                data.get("lab"),
                data.get("location_code"),
                name,
                normalize_text(name),
                data.get("spec"),
                data.get("brand"),
                unit,
                threshold,
                data.get("remark"),
            ),
        ).lastrowid
    )
    add_aliases(conn, item_id, name)
    return item_id


def update_item(conn: sqlite3.Connection, data: dict[str, Any], actor: str) -> dict[str, Any]:
    item = stock.ensure_balance(conn, int(data["item_id"]))
    stock.check_version(item, data.get("version"))
    fields = (
        "item_name",
        "spec",
        "brand",
        "lab",
        "location_code",
        "category",
        "remark",
    )
    values = {field: data.get(field, item[field]) for field in fields}
    if (values["lab"], values["location_code"]) != (
        item["lab"],
        item["location_code"],
    ) and (
        stock.number(stock.view(conn, item["item_id"])["owned_quantity"])
        or stock.reserved(conn, item["item_id"])
    ):
        raise ValueError("有数量的物品请通过数量转移调整位置")
    if not str(values["item_name"] or "").strip():
        raise ValueError("耗材名称不能为空")
    key = stable_key(
        [
            values["category"],
            values["lab"],
            values["location_code"],
            values["item_name"],
            values["spec"],
            values["brand"],
            item["unit"],
        ]
    )
    if conn.execute(
        "SELECT id FROM inventory_items WHERE item_key=? AND id!=?",
        (key, item["item_id"]),
    ).fetchone():
        raise ValueError("目标位置已有相同物品，请使用数量转移")
    conversions = data.get("conversions", json.loads(item["conversions"] or "{}"))
    if not isinstance(conversions, dict) or any(
        stock.number(value) <= 0 for value in conversions.values()
    ):
        raise ValueError("包装换算必须是大于零的倍数")
    if any(
        not str(conv_key).strip() or normalize_text(conv_key) == normalize_text(item["unit"])
        for conv_key in conversions
    ):
        raise ValueError("包装单位不能为空，也不能覆盖基础单位")
    usage = data.get("usage_type", item["usage_type"])
    if usage not in ("consumable", "reusable", "unclassified"):
        raise ValueError("请选择有效的使用方式")
    conn.execute(
        """
        UPDATE inventory_items
        SET item_name=?, spec=?, brand=?, lab=?, location_code=?, category=?, remark=?,
            item_key=?, normalized_name=?, conversions=?, usage_type=?,
            version=version+1, updated_at=CURRENT_TIMESTAMP
        WHERE id=?
        """,
        (
            *[values[field] for field in fields],
            key,
            normalize_text(values["item_name"]),
            json.dumps({conv_key: stock.text(val) for conv_key, val in conversions.items()}),
            usage,
            item["item_id"],
        ),
    )
    stock.event(
        conn,
        item["item_id"],
        "metadata",
        {"before": {field: item[field] for field in fields}, "after": values},
        actor,
    )
    return {"item": stock.view(conn, item["item_id"])}


def transfer(conn: sqlite3.Connection, data: dict[str, Any], actor: str) -> dict[str, Any]:
    item = stock.ensure_balance(conn, int(data["item_id"]))
    stock.check_version(item, data.get("version"))
    target_lab = stock.required(data, "target_lab")
    target_location = stock.required(data, "target_location")
    if (target_lab, target_location) == (item["lab"], item["location_code"]):
        raise ValueError("原位置与目标位置相同")
    state = data.get("state", "ready")
    quantity = stock.convert(item, data.get("quantity"), data.get("unit"))
    if state not in stock.STATES or quantity <= 0:
        raise ValueError("转移数量或状态无效")
    if state == "ready" and quantity > stock.number(item["ready"]) - stock.reserved(
        conn, item["item_id"]
    ):
        raise ValueError("转移数量超过未预留数量")
    destination = {**item, "lab": target_lab, "location_code": target_location}
    target_id = create_item(conn, destination)
    target = stock.ensure_balance(conn, target_id)
    if not target["active"] or target["review_reason"]:
        raise ValueError("目标位置物品已停用或需要清点")
    stock.update_states(conn, item, {state: -quantity})
    stock.event(
        conn,
        item["item_id"],
        "transfer_out",
        {state: stock.text(-quantity)},
        actor,
        str(data.get("note") or ""),
        target_id,
    )
    stock.update_states(conn, target, {state: quantity})
    stock.event(
        conn,
        target_id,
        "transfer_in",
        {state: stock.text(quantity)},
        actor,
        str(data.get("note") or ""),
        item["item_id"],
    )
    return {
        "source": stock.view(conn, item["item_id"]),
        "target": stock.view(conn, target_id),
    }


def archive_location(conn: sqlite3.Connection, data: dict[str, Any], actor: str) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT id FROM inventory_items WHERE COALESCE(lab,'')=? AND COALESCE(location_code,'')=? AND active=1",
        (data.get("lab") or "", data.get("location_code") or ""),
    ).fetchall()
    if not rows:
        raise ValueError("位置没有有效物品")
    note = stock.required(data, "note")
    views_map = stock.views(conn, [int(row["id"]) for row in rows])
    for row in rows:
        item = views_map[int(row["id"])]
        if (
            stock.number(item["owned_quantity"])
            or stock.number(item["reserved_quantity"])
            or item["review_reason"]
        ):
            raise ValueError("请先转移或处理所有数量，并完成待核对事项，再停用位置")
        conn.execute(
            "UPDATE inventory_items SET active=0, version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (row["id"],),
        )
        stock.event(conn, row["id"], "archive", {}, actor, note)
        stock.alerts_changed(conn, row["id"])
    return {"ok": True, "archived_count": len(rows)}


def update_location_details(conn: sqlite3.Connection, data: dict[str, Any], actor: str) -> dict[str, Any]:
    lab = stock.required(data, "lab")
    location = stock.required(data, "location_code")
    old = conn.execute(
        "SELECT * FROM location_details WHERE lab=? AND location_code=?",
        (lab, location),
    ).fetchone()
    if old and old["version"] != int(data.get("version", 0)):
        raise stock.Conflict("位置说明已经变化")
    conn.execute(
        """
        INSERT INTO location_details(lab, location_code, description, photo_path)
        VALUES (?,?,?,?)
        ON CONFLICT(lab, location_code) DO UPDATE SET
            description=excluded.description,
            photo_path=COALESCE(excluded.photo_path, location_details.photo_path),
            version=location_details.version+1
        """,
        (
            lab,
            location,
            str(data.get("description", old["description"] if old else "") or ""),
            "attachment:" + data["photo_attachment_id"]
            if data.get("photo_attachment_id")
            else data.get("photo_path"),
        ),
    )
    for item in conn.execute(
        "SELECT id FROM inventory_items WHERE lab=? AND location_code=?",
        (lab, location),
    ).fetchall():
        stock.event(
            conn,
            item["id"],
            "metadata",
            {},
            actor,
            f"位置资料更新：{data.get('description') or ''}",
        )
    return {"ok": True}


def archive_item(conn: sqlite3.Connection, data: dict[str, Any], actor: str) -> dict[str, Any]:
    item = stock.view(conn, int(data["item_id"]))
    stock.check_version(item, data.get("version"))
    if (
        not item["active"]
        or item["review_reason"]
        or stock.number(item["owned_quantity"])
        or stock.number(item["reserved_quantity"])
    ):
        raise ValueError("请先清点并处理库存、借用和预留，再停用该记录")
    if conn.execute(
        "SELECT 1 FROM purchase_orders WHERE item_id=? AND status IN ('draft','ordered','partial')",
        (item["item_id"],),
    ).fetchone():
        raise ValueError("此记录还有未完成的采购")
    conn.execute(
        "UPDATE inventory_items SET active=0, version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (item["item_id"],),
    )
    stock.event(conn, item["item_id"], "archive", {}, actor, stock.required(data, "note"))
    stock.alerts_changed(conn, item["item_id"])
    return {"ok": True}


def restore_item(conn: sqlite3.Connection, data: dict[str, Any], actor: str) -> dict[str, Any]:
    item = stock.view(conn, int(data["item_id"]))
    stock.check_version(item, data.get("version"))
    if item["active"]:
        raise ValueError("此耗材仍在使用")
    last = conn.execute(
        "SELECT action FROM stock_events WHERE item_id=? ORDER BY id DESC LIMIT 1",
        (item["item_id"],),
    ).fetchone()
    if not last or last["action"] != "archive":
        raise ValueError("此记录已转为历史参考，请按实际柜位登记实盘")
    conn.execute(
        "UPDATE inventory_items SET active=1, version=version+1, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (item["item_id"],),
    )
    stock.event(
        conn, item["item_id"], "restore_item", {}, actor, stock.required(data, "note")
    )
    stock.alerts_changed(conn, item["item_id"])
    return {"ok": True, "item_id": item["item_id"]}


def retire_shared_balance(
    conn: sqlite3.Connection, item_id: int, actor: str, filename: str
) -> int:
    item = stock.view(conn, item_id)
    if stock.number(item["owned_quantity"]) != stock.number(
        item["ready"]
    ) or stock.number(item["reserved_quantity"]):
        raise ValueError(f"{item['item_name']}的多柜合计有借用、预留或待处理状态，请先核对")
    if conn.execute(
        "SELECT 1 FROM purchase_orders WHERE item_id=? AND status IN ('draft','ordered','partial')",
        (item_id,),
    ).fetchone():
        raise ValueError(f"{item['item_name']}的多柜合计还有未完成采购")
    conn.execute(
        "UPDATE inventory_items SET active=0, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (item_id,),
    )
    changes = {
        "ready": stock.text(-stock.number(item["ready"])),
        "original_quantity": item["ready"],
    }
    stock.update_states(conn, item, changes)
    return stock.event(
        conn,
        item_id,
        "stocktake_reference",
        changes,
        actor,
        f"多柜旧库存转为历史参考，来源 {filename}",
    )


def archived_items(conn: sqlite3.Connection, query: str = "") -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT id, item_name, spec, unit, category, lab, location_code, version
        FROM inventory_items i
        WHERE i.active=0
          AND (SELECT action FROM stock_events WHERE item_id=i.id ORDER BY id DESC LIMIT 1)='archive'
        ORDER BY i.id DESC
        """
    )
    needle = normalize_text(query)
    return [
        row
        for row in map(dict, rows)
        if needle in normalize_text(" ".join(str(value or "") for value in row.values()))
    ]


def preview_reference(
    conn: sqlite3.Connection,
    path: Path,
    filename: str,
    category: str,
    default_lab: str = "",
    *,
    commit: bool = True,
) -> dict[str, Any]:
    from .checklists import resolve_upload_column

    if not category.strip():
        raise ValueError("请选择旧表所属科目")
    frame = uploaded_frame(path)
    columns = {
        key: resolve_upload_column(frame.columns, key)
        for key in ("name", "spec", "unit", "lab", "location", "quantity")
    }
    rows = []
    for index, record in frame.iterrows():
        values = {
            key: clean_cell(record.get(col)) if col else None
            for key, col in columns.items()
        }
        if not values["name"]:
            continue
        values["lab"] = values["lab"] or default_lab.strip() or None
        locations = cabinet_codes(values["location"]) or [None]
        for location in locations:
            rows.append(
                {
                    **values,
                    **frame.attrs["sources"][int(index)],
                    "category": category,
                    "location_code": location,
                }
            )
    if not rows:
        raise ValueError("旧表没有可识别的耗材条目")
    token = uuid.uuid4().hex
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    conn.execute(
        "INSERT INTO upload_previews(id,file_hash,content_hash,filename,mode,rows,errors) VALUES (?,?,'',?,'reference',?,'[]')",
        (token, digest, filename, json.dumps(rows, ensure_ascii=False)),
    )
    if commit:
        conn.commit()
    return {"preview_id": token, "rows": rows, "errors": [], "mode": "reference"}


def save_reference(conn: sqlite3.Connection, data: dict[str, Any], actor: str) -> dict[str, Any]:
    preview = conn.execute(
        "SELECT * FROM upload_previews WHERE id=? AND mode='reference' AND committed=0",
        (data["preview_id"],),
    ).fetchone()
    if not preview:
        raise ValueError("旧表预览不存在或已经使用")
    rows = json.loads(preview["rows"])
    category = rows[0]["category"]
    if conn.execute(
        "SELECT 1 FROM reference_files WHERE digest=? AND category=? AND active=1",
        (preview["file_hash"], category),
    ).fetchone():
        raise ValueError("已保存相同参考文件")
    file_id = int(
        conn.execute(
            "INSERT INTO reference_files(filename,category,digest,actor) VALUES (?,?,?,?)",
            (preview["filename"], category, preview["file_hash"], actor),
        ).lastrowid
    )
    conn.executemany(
        """
        INSERT INTO reference_positions(
            file_id, sheet, source_row, item_name, spec, unit, lab,
            location_code, original_location, original_quantity
        ) VALUES (?,?,?,?,?,?,?,?,?,?)
        """,
        [
            (
                file_id,
                *(
                    row[key]
                    for key in (
                        "source_sheet",
                        "source_row",
                        "name",
                        "spec",
                        "unit",
                        "lab",
                        "location_code",
                        "location",
                        "quantity",
                    )
                ),
            )
            for row in rows
        ],
    )
    conn.execute("UPDATE upload_previews SET committed=1 WHERE id=?", (preview["id"],))
    return {
        "ok": True,
        "file_id": file_id,
        "filename": preview["filename"],
        "positions": len(rows),
    }


def remove_reference(conn: sqlite3.Connection, data: dict[str, Any]) -> dict[str, Any]:
    if not conn.execute(
        "UPDATE reference_files SET active=0 WHERE id=? AND active=1",
        (data["file_id"],),
    ).rowcount:
        raise ValueError("参考附件已移除或不存在")
    return {"ok": True, "file_id": data["file_id"]}


def reference_files(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in conn.execute(
            "SELECT id AS file_id, filename, category, actor, created_at FROM reference_files WHERE active=1 ORDER BY id DESC"
        )
    ]


def references(
    conn: sqlite3.Connection,
    category: str = "",
    query: str = "",
    lab: str = "",
    location_code: str = "",
) -> list[dict[str, Any]]:
    rows = [
        dict(row)
        for row in conn.execute(
            """
            SELECT p.*, f.category, f.filename
            FROM reference_positions p
            JOIN reference_files f ON p.file_id=f.id
            WHERE f.active=1 AND (?='' OR f.category=?)
            ORDER BY f.category, f.id, p.source_row, p.id
            """,
            (category, category),
        )
    ]
    for event in conn.execute(
        """
        SELECT e.snapshot, e.changes
        FROM stock_events e
        JOIN inventory_items i ON i.id=e.item_id
        WHERE e.action='stocktake_reference' AND i.active=0
        """
    ):
        old = json.loads(event["snapshot"])
        if category and old.get("category") != category:
            continue
        for cabinet in cabinet_codes(old.get("location_code")):
            rows.append(
                {
                    **old,
                    "file_id": None,
                    "filename": "多柜旧库存",
                    "sheet": None,
                    "source_row": None,
                    "original_location": old.get("location_code"),
                    "location_code": cabinet,
                    "lab": physical_room({**old, "location_code": cabinet}),
                    "original_quantity": json.loads(event["changes"])["original_quantity"],
                }
            )
    output = []
    for row in rows:
        if location_code and not matches_cabinet(row["location_code"], location_code):
            continue
        candidates = [
            dict(item)
            for item in conn.execute(
                """
                SELECT i.*,
                       EXISTS(
                           SELECT 1 FROM stock_counts c
                           JOIN stock_events e ON e.id=c.event_id
                           WHERE c.item_id=i.id AND e.action='count' AND e.reversed_by IS NULL
                       ) AS counted
                FROM inventory_items i
                WHERE i.active=1
                  AND i.review_reason IS NULL
                  AND i.category=?
                  AND i.normalized_name=?
                  AND i.unit=?
                """,
                (row["category"], normalize_text(row["item_name"]), row["unit"]),
            )
        ]
        matches = [
            item
            for item in candidates
            if row["location_code"]
            and (item["location_code"] or "").casefold() == row["location_code"].casefold()
            and (not row["lab"] or row["lab"] in {item["lab"], physical_room(item)})
            and (
                not row["spec"]
                or same_material(row["item_name"], row["spec"], item["item_name"], item["spec"])
            )
        ]
        row["counted"] = bool(len(matches) == 1 and matches[0]["counted"])
        if row["counted"]:
            row["lab"] = physical_room(matches[0])
        if lab and row["lab"] != lab:
            continue
        if normalize_text(query) not in normalize_text(
            " ".join(str(row[key] or "") for key in ("item_name", "spec", "lab", "location_code"))
        ):
            continue
        output.append(row)
    return output