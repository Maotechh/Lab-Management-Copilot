from __future__ import annotations

import re
import sqlite3
from decimal import Decimal
from difflib import SequenceMatcher
from typing import Any

from .. import ledger as stock
from ..database import rows_to_dicts
from ..matching import (
    SCOPE_FIELDS,
    beaker_capacity_match,
    cabinet_codes,
    matches_cabinet,
    physical_room,
    same_material,
)
from ..normalization import clean_cell, normalize_text, quantity_to_text


def get_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    items = search_items(conn, limit=1_000_000, include_details=False)
    item_count = len(items)
    source_count = conn.execute("SELECT COUNT(*) FROM source_rows").fetchone()[0]
    txn_count = conn.execute("SELECT COUNT(*) FROM stock_events").fetchone()[0]
    low_stock_count = sum(1 for item in items if item["low_stock"])
    needs_review_count = conn.execute(
        "SELECT COUNT(*) FROM inventory_items WHERE review_reason IS NOT NULL"
    ).fetchone()[0]
    unset_threshold_count = sum(
        1 for item in items if stock.number(item["threshold"]) <= 0
    )
    categories = []
    for category in sorted({item["category"] or "" for item in items}):
        rows = [item for item in items if (item["category"] or "") == category]
        categories.append(
            {
                "category": category,
                "item_count": len(rows),
                "total_quantity": stock.text(
                    sum((stock.number(item["ready_quantity"]) for item in rows), Decimal(0))
                ),
            }
        )
    return {
        "item_count": item_count,
        "source_row_count": source_count,
        "transaction_count": txn_count,
        "low_stock_count": low_stock_count,
        "needs_review_count": needs_review_count,
        "unset_threshold_count": unset_threshold_count,
        "categories": categories,
    }


def list_rooms_and_categories(conn: sqlite3.Connection) -> dict[str, Any]:
    rooms = sorted(
        {
            physical_room(dict(row))
            for row in conn.execute("SELECT lab, location_code FROM inventory_items")
            if row["lab"]
        }
    )
    categories = [
        row[0]
        for row in conn.execute(
            """
            SELECT category FROM inventory_items WHERE category IS NOT NULL
            UNION
            SELECT category FROM reference_files WHERE active=1
            ORDER BY 1
            """
        )
    ]
    return {"rooms": rooms, "categories": categories}


def load_alias_map(conn: sqlite3.Connection) -> dict[int, list[str]]:
    rows = conn.execute(
        "SELECT item_id, alias FROM item_aliases ORDER BY alias"
    ).fetchall()
    alias_map: dict[int, list[str]] = {}
    for row in rows:
        alias_map.setdefault(int(row["item_id"]), []).append(str(row["alias"]))
    return alias_map


def score_item(row: dict[str, Any], query: str, aliases: list[str]) -> float:
    if not query:
        return 1.0
    fields = [
        row.get("normalized_name") or "",
        normalize_text(row.get("spec")),
        normalize_text(row.get("brand")),
        normalize_text(row.get("category")),
        *[normalize_text(alias) for alias in aliases],
    ]
    best = 0.0
    for field in fields:
        if not field:
            continue
        if field == query:
            best = max(best, 100.0)
        elif query in field:
            best = max(best, 86.0 + min(10.0, len(query) / max(len(field), 1) * 10))
        elif field in query:
            best = max(best, 72.0 + min(10.0, len(field) / max(len(query), 1) * 10))
        else:
            best = max(best, SequenceMatcher(None, field, query).ratio() * 70)
    location = normalize_text(row.get("location_code"))
    if location and query and (query == location or query in location):
        best = max(best, 100.0)
    return best


def exact_item_query(item: dict[str, Any], query: str) -> bool:
    """Match a name or alias, optionally qualified by its specification."""
    query = normalize_text(query)
    names = [item.get("item_name"), *(item.get("aliases") or [])]
    if any(same_material(query, "", name, item.get("spec")) for name in names):
        return True
    specification = normalize_text(item.get("spec"))
    for name in names:
        normalized = normalize_text(name)
        if normalized and query in {
            normalized,
            normalized + specification,
            specification + normalized,
        }:
            return True
    return False


def search_items(
    conn: sqlite3.Connection,
    q: str = "",
    category: str | None = None,
    lab: str | None = None,
    low_stock: bool = False,
    limit: int = 80,
    starts_at: str | None = None,
    ends_at: str | None = None,
    offset: int = 0,
    location_code: str | None = None,
    *,
    include_details: bool = True,
) -> list[dict[str, Any]]:
    params: list[Any] = []
    where: list[str] = ["1 = 1"]
    if category:
        where.append("category = ?")
        params.append(category)
    rows = rows_to_dicts(
        conn.execute(
            f"""
            SELECT *
            FROM inventory_items
            WHERE {" AND ".join(where)}
            ORDER BY updated_at DESC, id DESC
            """,
            params,
        )
    )
    alias_map = load_alias_map(conn)

    # A standalone room number is an exact scope, never a fuzzy quantity query.
    room_query = re.fullmatch(r"\s*(\d{3})(?:实验室|房间)?\s*", q)
    requested_room = None
    if room_query:
        requested_room = room_query[1]
        if lab and lab != requested_room:
            return []
        lab, q = requested_room, ""

    query = normalize_text(q)
    candidates: list[dict[str, Any]] = []
    for row in rows:
        room = physical_room(row)
        if room_query and lab is None and room != requested_room:
            continue
        if lab and lab not in {room, row["lab"]}:
            continue
        if location_code and not matches_cabinet(row["location_code"], location_code):
            continue
        row["physical_room"] = room
        codes = cabinet_codes(row["location_code"])
        if len(codes) > 1:
            row["shared_location_quantity"] = True
        candidates.append(row)

    views_map = stock.views(conn, candidates, starts_at, ends_at)
    ranked: list[dict[str, Any]] = []
    for row in candidates:
        details = views_map.get(int(row["id"]))
        if not details or not details["active"]:
            continue
        row.update(details)
        score = score_item(row, query, alias_map.get(int(row["id"]), []))
        if query and (
            same_material(q, "", row["item_name"], row.get("spec"))
            or beaker_capacity_match(q, row)
        ):
            score = 100.0
        if query and score < 40:
            continue
        row["score"] = round(score, 2)
        row["quantity_text"] = quantity_to_text(row["quantity"])
        row["threshold_text"] = quantity_to_text(row["threshold"])
        threshold_val = stock.number(row["threshold"])
        row["low_stock"] = bool(
            threshold_val > 0
            and stock.number(row["available_quantity"]) < threshold_val
        )
        if low_stock and not row["low_stock"]:
            continue
        row["aliases"] = alias_map.get(int(row["id"]), [])
        ranked.append(row)

    if query:
        ranked.sort(key=lambda item: (item["score"], stock.number(item["quantity"])), reverse=True)
        exact = [
            item
            for item in ranked
            if exact_item_query(item, query) or beaker_capacity_match(q, item)
        ]
        if exact:
            ranked = exact
    else:
        ranked.sort(
            key=lambda item: (item["low_stock"], item["updated_at"]), reverse=True
        )

    limited = ranked[max(offset, 0) : max(offset, 0) + limit]
    if include_details and limited:
        from .history import attach_latest_transactions

        counted = {
            row[0]
            for row in conn.execute(
                """
                SELECT DISTINCT c.item_id
                FROM stock_counts c
                JOIN stock_events e ON e.id=c.event_id
                WHERE e.action='count' AND e.reversed_by IS NULL
                """
            )
        }
        for item in limited:
            item["count_status"] = (
                "待核对"
                if item["review_reason"]
                else "已实盘"
                if item["id"] in counted
                else "未实盘"
            )
        attach_latest_transactions(conn, limited)
    return limited


def transaction_candidates(
    conn: sqlite3.Connection, item_query: str, limit: int = 8
) -> list[dict[str, Any]]:
    """Prefer exact item names while retaining multi-location rows."""
    candidates = search_items(conn, item_query, limit=limit)
    specifications = set(
        re.findall(r"\d+(?:\.\d+)?(?:ml|mm|cm|kg|g|l)", normalize_text(item_query))
    )
    if specifications:
        candidates = [
            item
            for item in candidates
            if specifications.issubset(
                set(
                    re.findall(
                        r"\d+(?:\.\d+)?(?:ml|mm|cm|kg|g|l)",
                        normalize_text(
                            str(item["item_name"]) + " " + str(item.get("spec") or "")
                        ),
                    )
                )
            )
        ]
    query = normalize_text(item_query)
    if not query:
        return candidates

    exact_name = [
        item for item in candidates if normalize_text(item.get("item_name")) == query
    ]
    if exact_name:
        return exact_name

    exact_alias = [
        item
        for item in candidates
        if any(normalize_text(alias) == query for alias in item.get("aliases") or [])
    ]
    if exact_alias:
        return exact_alias

    return candidates


def capacities(value: str) -> list[str]:
    return re.findall(r"\d+(?:\.\d+)?(?:ml|mm|cm|kg|g|l)", normalize_text(value))


def strict_matches(
    conn: sqlite3.Connection,
    name: str,
    spec: str | None,
    unit: str | None,
    scope: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    candidates = search_items(
        conn,
        " ".join(part for part in (name, spec) if part),
        category=scope.get("category"),
        lab=scope.get("lab"),
        limit=1_000_000,
        location_code=scope.get("location_code"),
        include_details=False,
    )
    matches = []
    for candidate in candidates:
        if not any(
            same_material(name, spec, candidate_name, candidate["spec"])
            for candidate_name in [candidate["item_name"], *candidate.get("aliases", [])]
        ):
            continue
        try:
            stock.convert(candidate, 1, unit)
        except ValueError:
            continue
        if candidate["active"] and not candidate["review_reason"]:
            matches.append(dict(candidate))
    variants = {
        (normalize_text(item["spec"]), item["unit"], normalize_text(item["brand"]))
        for item in matches
    }
    if (not spec and len(variants) > 1) or len(
        {tuple(item.get(field) for field in SCOPE_FIELDS) for item in matches}
    ) > 1:
        matches = []
    return matches, candidates


def list_alerts(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = search_items(conn, low_stock=True, limit=1_000_000)
    for row in rows:
        row["missing_quantity"] = stock.text(
            max(
                stock.number(row["threshold"] or 0)
                - stock.number(row["available_quantity"]),
                Decimal(0),
            )
        )
        row["missing_quantity_text"] = quantity_to_text(row["missing_quantity"])
    return rows


def alert_action(conn: sqlite3.Connection, data: dict[str, Any], actor: str) -> dict[str, Any]:
    item_id = int(data["item_id"])
    state = conn.execute(
        "SELECT event_id FROM alert_states WHERE item_id=?", (item_id,)
    ).fetchone()
    if not state or state["event_id"] != data.get("event_id"):
        raise stock.Conflict("此物品的预警状态已经变化，请刷新")
    if data.get("action") == "snooze":
        until = stock.moment(stock.required(data, "until"))
        conn.execute(
            "UPDATE alert_states SET snooze_until=?, acknowledged=0 WHERE item_id=?",
            (until, item_id),
        )
    elif data.get("action") == "remind":
        conn.execute(
            "UPDATE alert_states SET acknowledged=0, snooze_until=NULL, last_reminded_at=NULL WHERE item_id=?",
            (item_id,),
        )
    else:
        conn.execute(
            "UPDATE alert_states SET acknowledged=1 WHERE item_id=?", (item_id,)
        )
    stock.event(conn, item_id, "alert_" + str(data.get("action")), {}, actor)
    return {"ok": True}


def update_threshold(
    conn: sqlite3.Connection, item_id: int, threshold: float
) -> dict[str, Any]:
    from .history import apply_transaction

    return apply_transaction(
        conn, item_id, "threshold", threshold, note="页面设置库存预警"
    )


def list_locations(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for item in search_items(conn, limit=1_000_000, include_details=False):
        key = (item["lab"] or "", item["location_code"] or "")
        row = grouped.setdefault(
            key,
            {
                "lab": key[0],
                "location_code": key[1],
                "item_count": 0,
                "total_quantity": Decimal(0),
                "zero_count": 0,
                "quantity_by_unit": {},
            },
        )
        row["item_count"] += 1
        row["total_quantity"] += stock.number(item["ready_quantity"])
        row["zero_count"] += int(stock.number(item["ready_quantity"]) == 0)
        unit = item["unit"] or ""
        row["quantity_by_unit"][unit] = stock.number(
            row["quantity_by_unit"].get(unit, 0)
        ) + stock.number(item["ready_quantity"])
    result = []
    for key, row in sorted(grouped.items()):
        row["total_quantity"] = stock.text(row["total_quantity"])
        row["quantity_by_unit"] = {
            unit: stock.text(value) for unit, value in row["quantity_by_unit"].items()
        }
        row["label"] = " · ".join(part for part in key if part) or "未填写位置"
        result.append(row)
    return result


def preview_location(
    conn: sqlite3.Connection, lab: str | None, location_code: str | None
) -> dict[str, Any]:
    lab_value = clean_cell(lab) or ""
    location_value = clean_cell(location_code) or ""
    raw_rows = rows_to_dicts(
        conn.execute(
            """
            SELECT *
            FROM inventory_items
            WHERE COALESCE(lab, '') = ? AND COALESCE(location_code, '') = ?
            ORDER BY item_name, spec, id
            """,
            (lab_value, location_value),
        )
    )
    views_map = stock.views(conn, raw_rows)
    rows = []
    for row in raw_rows:
        details = views_map.get(int(row["id"]))
        if not details or not details["active"]:
            continue
        row.update(details)
        row["quantity_text"] = quantity_to_text(row["quantity"])
        row["threshold_text"] = quantity_to_text(row["threshold"])
        rows.append(row)
    return {
        "lab": lab_value,
        "location_code": location_value,
        "rows": rows,
        "row_count": len(rows),
        "zero_count": sum(1 for row in rows if stock.number(row["quantity"] or 0) == 0),
        "total_quantity": stock.text(
            sum((stock.number(row["quantity"]) for row in rows), Decimal(0))
        ),
        "versions": {str(row["id"]): row["version"] for row in rows},
    }


def move_location(
    conn: sqlite3.Connection,
    source_lab: str | None,
    source_location: str | None,
    target_lab: str | None,
    target_location: str | None,
) -> dict[str, Any]:
    raise ValueError("请使用带请求编号及库存版本的位置转移接口")


def delete_location(
    conn: sqlite3.Connection, lab: str | None, location_code: str | None
) -> dict[str, Any]:
    raise ValueError("请先转移数量，再通过停用接口保留历史记录")