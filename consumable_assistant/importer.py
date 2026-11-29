from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import pandas as pd

from . import ledger as stock
from .normalization import (
    clean_cell,
    extract_aliases,
    normalize_text,
    parse_decimal,
    stable_key,
)
from .settings import ATTACHMENT_DIR


@dataclass(frozen=True)
class SourceConfig:
    filename: str
    category: str
    lab: str
    name_col: str
    location_col: str
    quantity_col: str
    unit_col: str
    threshold_col: str
    spec_col: str | None = None
    brand_col: str | None = None
    remark_col: str | None = None
    lab_col: str | None = None


SOURCE_CONFIGS = [
    SourceConfig(
        filename="普通化学实验室耗材（不单列规格、带库存预警）.xlsx",
        category="普通化学",
        lab=None,
        lab_col="实验室",
        name_col="耗材名称",
        location_col="耗材位置",
        quantity_col="耗材数量",
        unit_col="数量单位",
        threshold_col="库存预警",
        remark_col="备注",
    ),
    SourceConfig(
        filename="307+310有机化学部分.xls",
        category="有机化学",
        lab="307/310",
        name_col="产品名",
        location_col="存放地",
        quantity_col="数量",
        unit_col="数量单位",
        threshold_col="数量预警",
        spec_col="规格型号",
        remark_col="备注",
    ),
    SourceConfig(
        filename="314物理化学.xls",
        category="物理化学",
        lab="314",
        name_col="产品名",
        location_col="存放地",
        quantity_col="数量",
        unit_col="数量单位",
        threshold_col="数量预警",
        spec_col="规格型号",
        brand_col="品牌",
        remark_col="备注",
    ),
]


def read_inventory_sheet(path: Path) -> pd.DataFrame:
    """Source importer reads its first sheet without executing Office."""
    from .attachments import tables

    sheet = tables(path)[0]
    frame = pd.DataFrame([row["values"] for row in sheet["records"]], columns=sheet["columns"])
    frame.attrs["source_sheet"] = sheet["sheet"]
    return frame


def import_all_sources(
    conn: sqlite3.Connection, attachment_dir: Path = ATTACHMENT_DIR
) -> dict[str, Any]:
    summaries: list[dict[str, Any]] = []
    for config in SOURCE_CONFIGS:
        path = attachment_dir / config.filename
        if not path.exists():
            summaries.append({"source_file": config.filename, "status": "missing"})
            continue
        summaries.append(import_source(conn, path, config))
    return {
        "sources": summaries,
        "total_imported_rows": sum(item.get("imported_rows", 0) for item in summaries),
        "total_skipped_rows": sum(item.get("skipped_rows", 0) for item in summaries),
        "total_created_items": sum(item.get("created_items", 0) for item in summaries),
    }


def backfill_duplicate_source_rows(
    conn: sqlite3.Connection, attachment_dir: Path = ATTACHMENT_DIR
) -> int:
    """Restore provenance for duplicate rows without changing inventory balances."""
    inserted = 0
    for config in SOURCE_CONFIGS:
        path = attachment_dir / config.filename
        if not path.exists():
            continue
        frame = read_inventory_sheet(path)
        source_sheet = frame.attrs.get("source_sheet", "Sheet1")
        frame.columns = [str(column).strip() for column in frame.columns]
        for index, row in frame.dropna(how="all").iterrows():
            mapped = map_source_row(
                row.to_dict(), config, path.name, int(index) + 2, source_sheet
            )
            if not mapped:
                continue
            existing = source_row_by_hash(conn, mapped["row_hash"])
            if not existing:
                continue
            same_source = conn.execute(
                "SELECT 1 FROM source_rows WHERE row_hash=? AND source_file=? "
                "AND COALESCE(source_sheet,'')=? AND source_row_number=? LIMIT 1",
                (
                    mapped["row_hash"],
                    mapped["source_file"],
                    mapped["source_sheet"],
                    mapped["source_row_number"],
                ),
            ).fetchone()
            if same_source:
                continue
            legacy_source = conn.execute(
                "SELECT id FROM source_rows WHERE row_hash=? AND source_file=? "
                "AND source_row_number=? ORDER BY id LIMIT 1",
                (mapped["row_hash"], mapped["source_file"], mapped["source_row_number"]),
            ).fetchone()
            if legacy_source:
                conn.execute(
                    "UPDATE source_rows SET source_sheet=? WHERE id=?",
                    (source_sheet, legacy_source["id"]),
                )
                continue
            conn.execute(
                "INSERT INTO source_rows(row_hash,source_file,source_sheet,source_row_number,"
                "category,lab,location_code,item_name,normalized_name,spec,brand,quantity,unit,"
                "threshold,remark,raw_json,duplicate_of) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mapped["row_hash"],
                    mapped["source_file"],
                    mapped["source_sheet"],
                    mapped["source_row_number"],
                    mapped["category"],
                    mapped["lab"],
                    mapped["location_code"],
                    mapped["item_name"],
                    mapped["normalized_name"],
                    mapped["spec"],
                    mapped["brand"],
                    mapped["quantity"],
                    mapped["unit"],
                    mapped["threshold"],
                    mapped["remark"],
                    mapped["raw_json"],
                    existing["id"],
                ),
            )
            inserted += 1
    conn.commit()
    return inserted


def import_source(
    conn: sqlite3.Connection, path: Path, config: SourceConfig
) -> dict[str, Any]:
    job_id = conn.execute(
        "INSERT INTO import_jobs(source_file) VALUES (?)", (path.name,)
    ).lastrowid
    imported_rows = 0
    skipped_rows = 0
    created_items = 0
    try:
        df = read_inventory_sheet(path)
        source_sheet = df.attrs.get("source_sheet", "Sheet1")
        df.columns = [str(col).strip() for col in df.columns]
        df = df.dropna(how="all")
        for index, row in df.iterrows():
            mapped = map_source_row(
                row.to_dict(), config, path.name, int(index) + 2, source_sheet
            )
            if mapped is None:
                skipped_rows += 1
                continue
            existing = source_row_by_hash(conn, mapped["row_hash"])
            same_source = conn.execute(
                "SELECT 1 FROM source_rows WHERE row_hash=? AND source_file=? "
                "AND COALESCE(source_sheet,'')=? AND source_row_number=? LIMIT 1",
                (
                    mapped["row_hash"],
                    mapped["source_file"],
                    mapped["source_sheet"],
                    mapped["source_row_number"],
                ),
            ).fetchone()
            if same_source:
                skipped_rows += 1
                continue
            conn.execute(
                """
                INSERT INTO source_rows(
                    row_hash, source_file, source_sheet, source_row_number, category,
                    lab, location_code, item_name, normalized_name, spec, brand,
                    quantity, unit, threshold, remark, raw_json, duplicate_of
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    mapped["row_hash"],
                    mapped["source_file"],
                    mapped["source_sheet"],
                    mapped["source_row_number"],
                    mapped["category"],
                    mapped["lab"],
                    mapped["location_code"],
                    mapped["item_name"],
                    mapped["normalized_name"],
                    mapped["spec"],
                    mapped["brand"],
                    mapped["quantity"],
                    mapped["unit"],
                    mapped["threshold"],
                    mapped["remark"],
                    mapped["raw_json"],
                    existing["id"] if existing else None,
                ),
            )
            if existing:
                skipped_rows += 1
                continue
            item_id, was_created = upsert_inventory_item(conn, mapped)
            if was_created:
                created_items += 1
            insert_import_transaction(conn, item_id, mapped)
            imported_rows += 1
        conn.execute(
            """
            UPDATE import_jobs
            SET imported_rows = ?, skipped_rows = ?, created_items = ?,
                status = 'finished', finished_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (imported_rows, skipped_rows, created_items, job_id),
        )
        conn.commit()
        return {
            "source_file": path.name,
            "status": "finished",
            "imported_rows": imported_rows,
            "skipped_rows": skipped_rows,
            "created_items": created_items,
        }
    except Exception as exc:
        conn.rollback()
        conn.execute(
            """
            UPDATE import_jobs
            SET status = 'failed', message = ?, finished_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (str(exc), job_id),
        )
        conn.commit()
        raise


def map_source_row(
    row: dict[str, Any],
    config: SourceConfig,
    source_file: str,
    row_number: int,
    source_sheet: str = "Sheet1",
) -> dict[str, Any] | None:
    item_name = clean_cell(row.get(config.name_col))
    if not item_name:
        return None
    location = clean_cell(row.get(config.location_col))
    lab = clean_cell(row.get(config.lab_col)) if config.lab_col else config.lab
    quantity = parse_decimal(row.get(config.quantity_col)) or Decimal(0)
    threshold = parse_decimal(row.get(config.threshold_col))
    unit = clean_cell(row.get(config.unit_col)) or "个"
    mapped = {
        "source_file": source_file,
        "source_sheet": source_sheet,
        "source_row_number": row_number,
        "category": config.category,
        "lab": lab,
        "location_code": location,
        "item_name": item_name,
        "normalized_name": normalize_text(item_name),
        "spec": clean_cell(row.get(config.spec_col)) if config.spec_col else None,
        "brand": clean_cell(row.get(config.brand_col)) if config.brand_col else None,
        "quantity": stock.text(quantity),
        "unit": unit,
        "threshold": stock.text(threshold) if threshold is not None else "0",
        "remark": clean_cell(row.get(config.remark_col)) if config.remark_col else None,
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
    raw_for_hash = {
        key: mapped[key]
        for key in [
            "source_file",
            "category",
            "lab",
            "location_code",
            "item_name",
            "spec",
            "brand",
            "quantity",
            "unit",
            "threshold",
            "remark",
        ]
    }
    mapped["row_hash"] = hashlib.sha256(
        json.dumps(raw_for_hash, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    mapped["raw_json"] = json.dumps(mapped["raw"], ensure_ascii=False, sort_keys=True)
    return mapped


def source_row_exists(conn: sqlite3.Connection, row_hash: str) -> bool:
    return source_row_by_hash(conn, row_hash) is not None


def source_row_by_hash(conn: sqlite3.Connection, row_hash: str):
    return conn.execute(
        "SELECT id FROM source_rows WHERE row_hash = ? ORDER BY id LIMIT 1", (row_hash,)
    ).fetchone()


def upsert_inventory_item(
    conn: sqlite3.Connection, mapped: dict[str, Any]
) -> tuple[int, bool]:
    qty = stock.number(mapped["quantity"])
    threshold_in = stock.number(mapped["threshold"] or "0")
    existing = conn.execute(
        "SELECT id, ready, threshold, remark, original_quantity, review_reason FROM inventory_items WHERE item_key = ?",
        (mapped["item_key"],),
    ).fetchone()
    if existing:
        item_id = int(existing["id"])
        threshold_val = max(stock.number(existing["threshold"] or "0"), threshold_in)
        remark = existing["remark"] or mapped["remark"]
        raw_total = stock.number(existing["original_quantity"] or existing["ready"]) + qty
        review_reason = existing["review_reason"] or (
            "原始数量为负数，请实物清点" if raw_total < 0 else None
        )
        new_ready = "0" if review_reason else stock.text(max(stock.number(existing["ready"]) + qty, Decimal(0)))
        conn.execute(
            """
            UPDATE inventory_items
            SET ready = ?, threshold = ?, original_quantity = ?, review_reason = ?,
                remark = ?, source_count = source_count + 1, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (
                new_ready,
                stock.text(threshold_val),
                stock.text(raw_total),
                review_reason,
                remark,
                item_id,
            ),
        )
        add_aliases(conn, item_id, mapped["item_name"])
        stock.alerts_changed(conn, item_id)
        return item_id, False

    review_reason = "原始数量为负数，请实物清点" if qty < 0 else None
    ready_text = "0" if review_reason else stock.text(max(qty, Decimal(0)))
    item_id = int(
        conn.execute(
            """
            INSERT INTO inventory_items(
                item_key, category, lab, location_code, item_name, normalized_name,
                spec, brand, unit, ready, threshold, original_quantity, review_reason,
                remark, source_count
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
            """,
            (
                mapped["item_key"],
                mapped["category"],
                mapped["lab"],
                mapped["location_code"],
                mapped["item_name"],
                mapped["normalized_name"],
                mapped["spec"],
                mapped["brand"],
                mapped["unit"],
                ready_text,
                stock.text(threshold_in),
                stock.text(qty),
                review_reason,
                mapped["remark"],
            ),
        ).lastrowid
    )
    add_aliases(conn, item_id, mapped["item_name"])
    stock.alerts_changed(conn, item_id)
    return item_id, True


def add_aliases(conn: sqlite3.Connection, item_id: int, name: str) -> None:
    for alias in extract_aliases(name):
        conn.execute(
            """
            INSERT OR IGNORE INTO item_aliases(item_id, alias, normalized_alias)
            VALUES (?, ?, ?)
            """,
            (item_id, alias, normalize_text(alias)),
        )


def insert_import_transaction(
    conn: sqlite3.Connection, item_id: int, mapped: dict[str, Any]
) -> None:
    item = stock.ensure_balance(conn, item_id)
    qty_after = stock.number(item["ready"])
    qty_delta = stock.number(mapped["quantity"])
    qty_before = max(qty_after - qty_delta, Decimal(0))
    snapshot = {
        "item_name": item["item_name"],
        "spec": item.get("spec"),
        "unit": item.get("unit"),
        "lab": item.get("lab"),
        "location_code": item.get("location_code"),
        "category": item.get("category"),
        "quantity_before": stock.text(qty_before),
        "quantity_after": stock.text(qty_after),
        "source_ref": f"{mapped['source_file']}:{mapped['source_row_number']}",
    }
    conn.execute(
        """
        INSERT INTO stock_events(item_id, action, changes, snapshot, note, actor)
        VALUES (?, 'import', ?, ?, ?, 'system')
        """,
        (
            item_id,
            json.dumps({"ready": mapped["quantity"]}, ensure_ascii=False),
            json.dumps(snapshot, ensure_ascii=False),
            f"初始导入：{mapped['source_file']} 第 {mapped['source_row_number']} 行",
        ),
    )
