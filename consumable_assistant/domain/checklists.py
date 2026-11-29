from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .. import ledger as stock
from ..attachments import uploaded_frame
from ..matching import SCOPE_FIELDS, require_scope, same_material
from ..normalization import clean_cell, normalize_quantity, normalize_text
from .inventory_query import exact_item_query, strict_matches
from .sheet_imports import (
    COUNT_MODES,
    UPLOAD_COLUMNS,
    batch_detail,
    batches,
    commit_import,
    count_matches,
    count_scope_changes,
    import_uploaded_inventory,
    map_upload_row,
    preview_import,
    resolve_column,
    resolve_upload_column,
    undo_batch,
)


def allocate_preparation(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    selections: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    allocated: dict[int, Decimal] = {}
    purchased: dict[int, Decimal] = {}
    result: list[dict[str, Any]] = []
    for original in rows:
        row = dict(original)
        matches, candidates = strict_matches(
            conn, row["name"], row["spec"], row["unit"], row
        )
        chosen = (selections or {}).get(
            str(row["row_number"]), row.get("selected_item_id")
        )
        if chosen:
            item = stock.view(conn, int(chosen))
            require_scope(item, row)
            if not item["active"] or item["review_reason"]:
                raise ValueError("选定物品需要清点或已经停用")
            query = " ".join(part for part in (row["name"], row["spec"]) if part)
            candidate = next(
                (value for value in candidates if int(value["id"]) == item["item_id"]),
                None,
            )
            names = [item["item_name"], *(candidate or {}).get("aliases", [])]
            if (
                candidate is None
                or not exact_item_query(candidate, query)
                or (
                    row["spec"]
                    and not any(
                        same_material(row["name"], row["spec"], name, item["spec"])
                        for name in names
                    )
                )
            ):
                raise ValueError("选定物品名称或规格与清单不一致")
            stock.convert(item, 1, row["unit"])
            matches = [item]
            row["selected_item_id"] = item["item_id"]

        row["unit"] = row["unit"] or (matches[0]["unit"] if matches else None)
        amount = remaining = stock.number(row["required_quantity"])
        locations: list[dict[str, Any]] = []
        outstanding = Decimal(0)
        total_available = Decimal(0)
        for item in matches:
            item_id = int(item["item_id"])
            factor = stock.convert(item, 1, row["unit"])
            ready = max(
                stock.number(item["ready"])
                - stock.reserved(conn, item_id)
                - allocated.get(item_id, Decimal(0)),
                Decimal(0),
            )
            total_available += ready / factor
            take = min(ready, remaining * factor)
            locations.append(
                {
                    "item_id": item_id,
                    "item_name": item["item_name"],
                    "spec": item["spec"],
                    "unit": item["unit"],
                    "quantity": stock.text(ready),
                    "allocated_quantity": stock.text(take),
                    "category": item["category"],
                    "lab": item["lab"],
                    "location_code": item["location_code"],
                    "version": item["version"],
                }
            )
            allocated[item_id] = allocated.get(item_id, Decimal(0)) + take
            remaining -= take / factor
            ordered = sum(
                (
                    max(stock.number(po["quantity"]) - stock.number(po["received"]), Decimal(0))
                    for po in conn.execute(
                        "SELECT quantity, received FROM purchase_orders WHERE item_id=? AND status IN ('ordered','partial')",
                        (item_id,),
                    )
                ),
                Decimal(0),
            )
            use = min(
                max(ordered - purchased.get(item_id, Decimal(0)), Decimal(0)),
                max(remaining * factor, Decimal(0)),
            )
            outstanding += use / factor
            purchased[item_id] = purchased.get(item_id, Decimal(0)) + use

        row.update(
            {
                "available_quantity": stock.text(total_available),
                "allocated_quantity": stock.text(amount - remaining),
                "missing_quantity": stock.text(remaining),
                "purchase_quantity": stock.text(max(remaining - outstanding, Decimal(0)))
                if matches
                else None,
                "purchase_unit": row["unit"],
                "on_order_quantity": stock.text(outstanding),
                "locations": locations,
                "match_count": len(locations),
                "candidates": candidates[:30],
                "status": "需要确认匹配"
                if not matches
                else "需要核对数量"
                if row["required_quantity"] is None
                else "需要采购"
                if remaining > outstanding
                else "等待到货"
                if remaining
                else "足够",
            }
        )
        result.append(row)
    return result


def remap_preparation(conn: sqlite3.Connection, data: dict[str, Any]) -> dict[str, Any]:
    preview = conn.execute(
        "SELECT * FROM upload_previews WHERE id=? AND mode='prepare'",
        (data.get("preview_id"),),
    ).fetchone()
    if not preview or preview["committed"]:
        raise ValueError("清单预览不存在或已经执行")
    rows = allocate_preparation(
        conn, json.loads(preview["rows"]), data.get("selections")
    )
    for row in rows:
        row["previously_consumed"] = previously_consumed(conn, preview["file_hash"], row)
        row["previously_borrowed"] = previously_consumed(
            conn, preview["file_hash"], row, "borrow"
        )
    token = uuid.uuid4().hex
    conn.execute("UPDATE upload_previews SET committed=1 WHERE id=?", (preview["id"],))
    conn.execute(
        "INSERT INTO upload_previews(id,file_hash,content_hash,filename,mode,rows,errors) VALUES (?,?,'',?,'prepare',?,'[]')",
        (token, preview["file_hash"], preview["filename"], json.dumps(rows, ensure_ascii=False)),
    )
    return {"preview_id": token, "rows": rows}


def preparation(
    conn: sqlite3.Connection,
    path: Path,
    course: str = "",
    commit: bool = True,
    *,
    scope: dict[str, Any] | None = None,
    filename: str | None = None,
) -> dict[str, Any]:
    df = uploaded_frame(path).dropna(how="all")
    df.columns = [str(col).strip() for col in df.columns]
    alternatives = {
        "name": ["耗材名称", "名称", "物品", "耗材"],
        "required_quantity": ["需求数量", "所需数量", "数量", "用量"],
        "unit": ["数量单位", "单位"],
        "spec": ["规格型号", "规格", "型号"],
        "course": ["课程", "课程名称"],
        "category": ["科目", "取用科目", "类别", "学科"],
        "lab": ["实验室", "房间", "取用房间"],
        "location_code": ["柜位", "位置", "柜号", "位置编号", "存放位置"],
        "experiment": ["实验", "实验名称", "实验项目"],
        "action": ["使用方式", "动作"],
    }
    columns = {
        key: resolve_column(df.columns, names) for key, names in alternatives.items()
    }
    if not columns["name"] or not columns["required_quantity"]:
        raise ValueError("清单需要名称和需求数量列")

    rows: list[dict[str, Any]] = []
    for index, record in df.iterrows():
        row: dict[str, Any] = {
            key: clean_cell(record.get(col)) if col else None
            for key, col in columns.items()
        }
        if not row["name"]:
            continue
        amount = stock.number(row["required_quantity"])
        if amount <= 0:
            raise ValueError(f"第 {int(index) + 2} 行需求数量必须大于零")
        row.update(
            {
                "row_number": int(index) + 2,
                **df.attrs["sources"][int(index)],
                "course": row["course"] or course or "未命名课程",
                "experiment": row["experiment"] or "未命名实验",
                "required_quantity": stock.text(amount),
            }
        )
        action = {"消耗": "consume", "借用": "borrow", "借出": "borrow"}.get(
            row["action"], row["action"]
        )
        row["action"] = action if action in ("consume", "borrow") else ""
        rows.append(row)
    return checklist(
        conn,
        rows,
        filename or path.name,
        commit=commit,
        scope=scope,
        file_hash=hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def classroom_signature(row: dict[str, Any], location: dict[str, Any]) -> str:
    identity: list[Any] = [normalize_text(row.get(key)) for key in ("course", "experiment")]
    identity.extend(
        (location["item_id"], stock.text(stock.number(location["allocated_quantity"])))
    )
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()


def previously_consumed(
    conn: sqlite3.Connection,
    file_hash: str,
    row: dict[str, Any],
    action: str = "consume",
) -> bool:
    if not file_hash:
        return False
    if conn.execute(
        """
        SELECT 1
        FROM classroom_consumption_rows r
        JOIN stock_events e ON e.id=r.event_id
        WHERE r.file_hash=? AND r.source_sheet=? AND r.source_row=?
          AND e.action=? AND e.reversed_by IS NULL
        LIMIT 1
        """,
        (file_hash, row["source_sheet"], row["source_row"], action),
    ).fetchone():
        return True
    signatures = [
        classroom_signature(row, site)
        for site in row["locations"]
        if stock.number(site["allocated_quantity"]) > 0
    ]
    return bool(
        signatures
        and conn.execute(
            f"""
            SELECT 1
            FROM classroom_consumption_rows r
            JOIN stock_events e ON e.id=r.event_id
            WHERE r.signature IN ({','.join('?' for _ in signatures)})
              AND e.action=? AND e.reversed_by IS NULL
            LIMIT 1
            """,
            [*signatures, action],
        ).fetchone()
    )


class ChecklistRow(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str = Field(min_length=1, max_length=300)
    spec: str | None = Field(default=None, max_length=300)
    unit: str | None = Field(default=None, max_length=50)
    required_quantity: str | int | float | None = None
    action: str = ""
    course: str = "未命名课程"
    category: str | None = None
    lab: str | None = None
    location_code: str | None = None
    experiment: str = "未命名实验"
    source_sheet: str = "照片"
    source_row: int = Field(default=1, ge=1)
    row_number: int = Field(default=1, ge=1)


def checklist(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    filename: str,
    *,
    commit: bool = False,
    attachment_id: str | None = None,
    replaces: str | None = None,
    scope: dict[str, Any] | None = None,
    file_hash: str = "",
) -> dict[str, Any]:
    if not rows or len(rows) > 200:
        raise ValueError("清单需要一至二百个条目")
    prepared: list[dict[str, Any]] = []
    for index, value in enumerate(rows):
        row = ChecklistRow.model_validate(value).model_dump()
        for field in SCOPE_FIELDS:
            selected = (scope or {}).get(field)
            if selected and row[field] and selected != row[field]:
                raise ValueError(f"第 {index + 1} 项与选定取用范围不一致")
            row[field] = selected or row[field]
        raw_amount = row["required_quantity"]
        amount = stock.number(raw_amount) if raw_amount not in (None, "") else None
        if amount is not None and amount <= 0:
            raise ValueError(f"第 {index + 1} 项需求数量必须大于零")
        if row["action"] not in ("", "borrow", "consume"):
            raise ValueError("使用方式请选择借用或消耗")
        row.update(
            row_number=index + 1 if attachment_id else row["row_number"],
            required_quantity=stock.text(amount) if amount is not None else None,
            source_file=filename,
            attachment_id=attachment_id,
        )
        prepared.append(row)
    if len({row["row_number"] for row in prepared}) != len(prepared):
        raise ValueError("清单行号不能重复")

    prepared = allocate_preparation(conn, prepared)
    for row in prepared:
        row["previously_consumed"] = previously_consumed(conn, file_hash, row)
        row["previously_borrowed"] = previously_consumed(conn, file_hash, row, "borrow")

    token = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO upload_previews(id,file_hash,content_hash,filename,mode,rows,errors) VALUES (?,?,'',?,'prepare',?,'[]')",
        (token, file_hash, filename, json.dumps(prepared, ensure_ascii=False)),
    )
    if replaces:
        conn.execute("UPDATE upload_previews SET committed=1 WHERE id=?", (replaces,))
    if commit:
        conn.commit()
    return {
        "preview_id": token,
        "rows": prepared,
        "row_count": len(prepared),
        "attachment_id": attachment_id,
        "groups": [
            {"course": a, "experiment": b}
            for a, b in sorted({(row["course"], row["experiment"]) for row in prepared})
        ],
    }


def consume_preparation(
    conn: sqlite3.Connection, data: dict[str, Any], actor: str
) -> dict[str, Any]:
    preview = conn.execute(
        "SELECT * FROM upload_previews WHERE id=? AND mode='prepare'",
        (data.get("preview_id"),),
    ).fetchone()
    if not preview or preview["committed"]:
        raise ValueError("清单预览不存在或已经执行")
    selected = set(data["selected_rows"])
    saved_rows = json.loads(preview["rows"])
    rows = [row for row in saved_rows if row["row_number"] in selected]
    if not rows or len(rows) != len(selected):
        raise ValueError("请选择此清单中的实际条目")
    actions = data.get("actions") or {}
    edits = data.get("edits") or {}
    if set(edits) - {str(number) for number in selected}:
        raise ValueError("只能修改本次选择的清单条目")

    choices: dict[str, Any] = {}
    for row in rows:
        if not all(field in row for field in SCOPE_FIELDS):
            raise ValueError("旧预览未核对取用范围，请重新上传清单")
        for location in row["locations"]:
            stock.check_version(
                stock.ensure_balance(conn, location["item_id"]),
                location["version"],
            )
        for field in SCOPE_FIELDS:
            if data.get(field):
                if row.get(field) and row[field] != data[field]:
                    raise ValueError(f"{row['name']}与新指定的取用范围不一致")
                row[field] = data[field]
        key = str(row["row_number"])
        row["action"] = actions.get(key, row["action"])
        if row["action"] not in {"consume", "borrow"}:
            raise ValueError(f"{row['name']}请选择消耗或借用")
        edit = edits.get(key, {})
        if any(
            field in edit and edit[field] != row.get(field)
            for field in ("name", "spec", "unit")
        ):
            row.pop("selected_item_id", None)
        for field in ("name", "spec", "unit", "required_quantity"):
            if field in edit:
                row[field] = edit[field]
        amount = stock.number(row["required_quantity"])
        if amount <= 0:
            raise ValueError(f"{row['name']}需求数量必须大于零")
        row["required_quantity"] = stock.text(amount)
        if edit.get("item_id"):
            choices[key] = edit["item_id"]

    rows = allocate_preparation(conn, rows, choices)
    file_hash = preview["file_hash"]
    duplicates = [
        row for row in rows if previously_consumed(conn, file_hash, row, row["action"])
    ]
    reason = str(data.get("repeat_reason") or "").strip()
    if duplicates and not reason:
        sources = "、".join(
            f"{row['source_sheet']} 第 {row['source_row']} 行"
            for row in duplicates[:8]
        )
        raise ValueError(
            f"这些条目已登记消耗或借用：{sources}；如确需再一次取用，请填写再次登记原因"
        )

    loan_details = {}
    if any(row["action"] == "borrow" for row in rows):
        loan_details = {
            key: stock.required(data, key)
            for key in ("borrower", "purpose", "destination", "due_at")
        }

    for row in rows:
        if not row["locations"]:
            raise ValueError(f"{row['name']}请先核对匹配的物品、规格和单位")
        if stock.number(row["missing_quantity"]) > 0:
            raise ValueError(
                f"{row['name']}当前可分配 {row['allocated_quantity']}，尚缺 {row['missing_quantity']}{row['unit'] or ''}，请核对取用位置和需求数量"
            )

    results: list[dict[str, Any]] = []
    for row in rows:
        note = f"{row['course']} / {row['experiment']} · {row['source_file']} · {row['source_sheet']} 第 {row['source_row']} 行"
        if reason:
            note += f" · 再次登记原因：{reason}"
        for location in row["locations"]:
            if stock.number(location["allocated_quantity"]) <= 0:
                continue
            result = stock.operate(
                conn,
                {
                    "item_id": location["item_id"],
                    "action": row["action"],
                    **loan_details,
                    **{field: row.get(field) for field in SCOPE_FIELDS},
                    "quantity": location["allocated_quantity"],
                    "unit": location["unit"],
                    "note": note,
                },
                actor,
                checked=True,
            )
            results.append(result)
            if file_hash:
                conn.execute(
                    "INSERT INTO classroom_consumption_rows(file_hash,source_sheet,source_row,event_id,signature) VALUES (?,?,?,?,?)",
                    (
                        file_hash,
                        row["source_sheet"],
                        row["source_row"],
                        result["id"],
                        classroom_signature(row, location),
                    ),
                )
    conn.execute("UPDATE upload_previews SET committed=1 WHERE id=?", (preview["id"],))
    return {
        "ok": True,
        "transaction_count": len(results),
        "transactions": results,
        "selected_rows": sorted(selected),
        "skipped": [
            {"row_number": row["row_number"], "name": row["name"]}
            for row in saved_rows
            if row["row_number"] not in selected
        ],
    }


def parse_prepare_file(
    conn: sqlite3.Connection, path: Path, default_course: str | None = None
) -> dict[str, Any]:
    return preparation(conn, path, default_course or "")


def consume_prepare_rows(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    actor: str | None = None,
) -> dict[str, Any]:
    raise ValueError("请使用服务器保存的清单预览编号及请求编号确认操作")


def choose_prepare_matches(
    query: str, candidates: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    q = normalize_text(query)
    exact = [
        item for item in candidates if q and q == normalize_text(item.get("item_name"))
    ]
    if exact:
        return exact
    if not candidates:
        return []
    top_score = float(candidates[0].get("score") or 0)
    if top_score >= 90:
        return [
            item
            for item in candidates
            if float(item.get("score") or 0) >= top_score - 2
        ]
    return [item for item in candidates if float(item.get("score") or 0) >= 75][:3]


def infer_package_suggestion(
    missing: float, unit: str | None, matches: list[dict[str, Any]]
) -> dict[str, Any]:
    if missing <= 0:
        return {"purchase_quantity": 0, "purchase_unit": unit}
    if unit:
        for item in matches:
            spec = item.get("spec") or ""
            pattern = rf"(\d+(?:\.\d+)?)\s*{re.escape(unit)}\s*/\s*([包盒袋箱筒])"
            match = re.search(pattern, spec)
            if match:
                per_package = float(match.group(1))
                if per_package > 0:
                    return {
                        "purchase_quantity": math.ceil(missing / per_package),
                        "purchase_unit": match.group(2),
                    }
    return {"purchase_quantity": normalize_quantity(missing), "purchase_unit": unit}

__all__ = [
    "COUNT_MODES",
    "ChecklistRow",
    "UPLOAD_COLUMNS",
    "allocate_preparation",
    "batch_detail",
    "batches",
    "checklist",
    "choose_prepare_matches",
    "classroom_signature",
    "commit_import",
    "consume_prepare_rows",
    "consume_preparation",
    "count_matches",
    "count_scope_changes",
    "import_uploaded_inventory",
    "infer_package_suggestion",
    "map_upload_row",
    "parse_prepare_file",
    "preparation",
    "preview_import",
    "previously_consumed",
    "remap_preparation",
    "resolve_column",
    "resolve_upload_column",
    "undo_batch",
]
