from __future__ import annotations

import json
import math
import sqlite3
from decimal import Decimal
from typing import Any

from .. import ledger as stock
from ..matching import SCOPE_FIELDS, in_scope, require_scope, same_material
from .inventory_query import exact_item_query
from .purchasing import purchase


def template_lines(data: dict[str, Any]) -> list[dict[str, Any]]:
    people = int(data.get("people") or 0)
    group_size = int(data.get("group_size") or 1)
    if people < 0 or group_size <= 0:
        raise ValueError("人数及每组人数无效")
    groups = math.ceil(people / group_size)
    result = []
    for line in data.get("lines", []):
        values = {
            key: stock.number(line.get(key))
            for key in ("per_person", "per_group", "fixed", "spare")
        }
        if any(value < 0 for value in values.values()):
            raise ValueError("需求不能为负数")
        amount = (
            values["per_person"] * people
            + values["per_group"] * groups
            + values["fixed"]
            + values["spare"]
        )
        if line.get("quantity") is not None:
            amount = stock.number(line["quantity"])
        if amount <= 0 or line.get("action") not in ("consume", "borrow"):
            raise ValueError("每项物品必须填写正数需求并选择消耗或借用")
        result.append(
            {**line, "item_id": int(line["item_id"]), "quantity": stock.text(amount)}
        )
    if not result:
        raise ValueError("至少需要一项物品")
    return result


def save_template(conn: sqlite3.Connection, data: dict[str, Any]) -> dict[str, Any]:
    template_lines({**data, "people": 1, "group_size": 1})
    for line in data["lines"]:
        stock.ensure_balance(conn, int(line["item_id"]))
    template_id = data.get("template_id")
    if template_id:
        changed = conn.execute(
            "UPDATE lesson_templates SET name=?, course=?, lines=?, version=version+1 WHERE id=? AND version=?",
            (
                stock.required(data, "name"),
                stock.required(data, "course"),
                json.dumps(data["lines"], ensure_ascii=False),
                template_id,
                data.get("version"),
            ),
        ).rowcount
        if not changed:
            raise stock.Conflict("模板已经变化")
    else:
        template_id = conn.execute(
            "INSERT INTO lesson_templates(name, course, lines) VALUES (?, ?, ?)",
            (
                stock.required(data, "name"),
                stock.required(data, "course"),
                json.dumps(data["lines"], ensure_ascii=False),
            ),
        ).lastrowid
    return {"ok": True, "id": template_id}


def schedule(
    conn: sqlite3.Connection, data: dict[str, Any], actor: str
) -> dict[str, Any]:
    start, end = (
        stock.moment(stock.required(data, "starts_at")),
        stock.moment(stock.required(data, "ends_at")),
    )
    if start >= end:
        raise ValueError("结束时间必须晚于开始时间")
    lines = template_lines(data)
    amounts: dict[int, Decimal] = {}
    for line in lines:
        item = stock.ensure_balance(conn, line["item_id"])
        require_scope(item, line)
        stock.check_version(item, line.get("version"))
        if item["review_reason"] or not item["active"]:
            raise ValueError("安排中包含待核对或停用物品")
        amount = stock.convert(item, line["quantity"], line.get("unit"))
        line["quantity"], line["unit"] = stock.text(amount), item["unit"]
        amounts[line["item_id"]] = amounts.get(line["item_id"], Decimal(0)) + amount
        has_consumption = any(
            entry["item_id"] == line["item_id"] and entry["action"] == "consume"
            for entry in lines
        )
        needed = stock.reserved(
            conn, line["item_id"], None if has_consumption else start, end
        )
        if amounts[line["item_id"]] + needed > stock.number(item["ready"]):
            raise ValueError(f"{item['item_name']} 在所选时间的可用数量不足")
    schedule_id = int(
        conn.execute(
            "INSERT INTO schedules(name, course, starts_at, ends_at, venue, actor, lines) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                stock.required(data, "name"),
                stock.required(data, "course"),
                start,
                end,
                stock.required(data, "venue"),
                actor,
                json.dumps(lines, ensure_ascii=False),
            ),
        ).lastrowid
    )
    for line in lines:
        prior = conn.execute(
            "SELECT quantity FROM reservations WHERE schedule_id=? AND item_id=? AND action=?",
            (schedule_id, line["item_id"], line["action"]),
        ).fetchone()
        amount = stock.number(line["quantity"]) + (
            stock.number(prior["quantity"]) if prior else Decimal(0)
        )
        conn.execute(
            """
            INSERT INTO reservations(schedule_id, item_id, quantity, action)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(schedule_id, item_id, action) DO UPDATE SET quantity=excluded.quantity
            """,
            (schedule_id, line["item_id"], stock.text(amount), line["action"]),
        )
        stock.event(
            conn,
            line["item_id"],
            "reserve",
            {},
            actor,
            f"{stock.required(data, 'course')} / {stock.required(data, 'name')}",
            schedule_id,
        )
        stock.alerts_changed(conn, line["item_id"])
    return {"ok": True, "id": schedule_id}


def execute_schedule(
    conn: sqlite3.Connection, data: dict[str, Any], actor: str
) -> dict[str, Any]:
    entry = conn.execute(
        "SELECT * FROM schedules WHERE id=?", (data.get("schedule_id"),)
    ).fetchone()
    if (
        not entry
        or entry["status"] != "reserved"
        or int(data.get("version", 0)) != entry["version"]
    ):
        raise stock.Conflict("实验安排已变化或已经执行")
    lines = json.loads(entry["lines"])
    for line in lines:
        item = stock.ensure_balance(conn, line["item_id"])
        stock.check_version(
            item, (data.get("item_versions") or {}).get(str(line["item_id"]))
        )
    conn.execute(
        "UPDATE schedules SET status='executed', version=version+1 WHERE id=?",
        (entry["id"],),
    )
    results = []
    for line in lines:
        op = {
            **line,
            "note": f"{entry['course']} / {entry['name']}",
            "schedule_id": entry["id"],
            "reservation_start": entry["starts_at"],
            "reservation_end": entry["ends_at"],
        }
        if line["action"] == "borrow":
            op.update(
                {
                    "borrower": stock.required(data, "borrower"),
                    "purpose": entry["name"],
                    "destination": entry["venue"],
                    "due_at": entry["ends_at"],
                }
            )
        results.append(stock.operate(conn, op, actor, checked=True))
    return {"ok": True, "transactions": results}


def cancel_schedule(
    conn: sqlite3.Connection, data: dict[str, Any], actor: str
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM schedules WHERE id=?", (data.get("schedule_id"),)
    ).fetchone()
    if (
        not row
        or row["status"] != "reserved"
        or row["version"] != int(data.get("version", 0))
    ):
        raise stock.Conflict("安排已经变化")
    conn.execute(
        "UPDATE schedules SET status='cancelled', version=version+1 WHERE id=?",
        (row["id"],),
    )
    for line in json.loads(row["lines"]):
        stock.event(
            conn,
            line["item_id"],
            "cancel_reservation",
            {},
            actor,
            stock.required(data, "note"),
            row["id"],
        )
        stock.alerts_changed(conn, line["item_id"])
    return {"ok": True}


def _allocate(
    conn: sqlite3.Connection, data: dict[str, Any], sources: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    start, end = data["starts_at"], data["ends_at"]
    versions = data.get("item_versions", {})
    consumption_ids = {
        int(value)
        for line in sources
        if line["action"] == "consume"
        for value in line["item_ids"]
    }
    assigned_totals: dict[int, Decimal] = {}
    allocations, demands = [], []
    for source in sources:
        items = [
            stock.ensure_balance(conn, int(value))
            for value in dict.fromkeys(source["item_ids"])
        ]
        if source.get("procurement_demand_id"):
            received_items = [
                stock.ensure_balance(conn, row[0])
                for row in conn.execute(
                    "SELECT DISTINCT item_id FROM purchase_receipts WHERE order_id=? ORDER BY item_id",
                    (source["procurement_demand_id"],),
                )
            ]
            items = list(
                {
                    item["item_id"]: item
                    for item in items
                    + [entry for entry in received_items if in_scope(entry, source)]
                }.values()
            )
            source = {**source, "item_ids": [item["item_id"] for item in items]}
        if not items:
            for field in ("item_name", "spec", "unit"):
                stock.required(source, field)
            required = (
                stock.number(source["unmet_quantity"])
                if "unmet_quantity" in source
                else stock.number(
                    template_lines({**data, "lines": [{**source, "item_id": 1}]})[0][
                        "quantity"
                    ]
                )
            )
            demands.append(
                {
                    **source,
                    "required_quantity": source.get(
                        "required_quantity", stock.text(required)
                    ),
                    "reserved_quantity": source.get("reserved_quantity", "0"),
                    "unmet_quantity": stock.text(required),
                    "available_quantity": "0",
                    "locations": [],
                }
            )
            continue
        first = items[0]
        for item in items:
            require_scope(item, source)
            stock.check_version(item, versions.get(str(item["item_id"])))
            if not same_material(
                first["item_name"], first["spec"], item["item_name"], item["spec"]
            ) or any(
                (item.get(key) or "") != (first.get(key) or "")
                for key in ("brand", "unit")
            ):
                raise ValueError("同一条目只能分配名称、规格、品牌和单位相同的物品")
            requested_name = str(source.get("item_name") or "").strip()
            requested_spec = str(source.get("spec") or "").strip()
            if requested_name:
                aliases = [
                    row[0]
                    for row in conn.execute(
                        "SELECT alias FROM item_aliases WHERE item_id=? ORDER BY alias",
                        (item["item_id"],),
                    )
                ]
                query = " ".join(
                    part for part in (requested_name, requested_spec) if part
                )
                candidate = {**item, "aliases": aliases}
                if not exact_item_query(candidate, query):
                    raise ValueError("需求名称或规格与选定物品不一致，请重新查询并核对")
        if "unmet_quantity" in source:
            required = stock.number(source["unmet_quantity"])
        else:
            calculated = template_lines(
                {**data, "lines": [{**source, "item_id": first["item_id"]}]}
            )[0]
            required = stock.convert(first, calculated["quantity"], source.get("unit"))
        remaining, located = required, []
        for item in items:
            item_id = item["item_id"]
            held = stock.reserved(
                conn, item_id, None if item_id in consumption_ids else start, end
            )
            available = max(
                Decimal(0),
                stock.number(item["ready"])
                - held
                - assigned_totals.get(item_id, Decimal(0)),
            )
            eligible = bool(item["active"] and not item["review_reason"])
            assigned = min(remaining, available) if eligible else Decimal(0)
            located.append(
                {
                    "item_id": item_id,
                    "lab": item["lab"],
                    "location_code": item["location_code"],
                    "available_quantity": stock.text(available if eligible else 0),
                    "quantity": stock.text(assigned),
                    "review_reason": item["review_reason"],
                    "active": item["active"],
                }
            )
            if assigned:
                assigned_totals[item_id] = (
                    assigned_totals.get(item_id, Decimal(0)) + assigned
                )
                allocations.append(
                    {
                        "item_id": item_id,
                        "action": source["action"],
                        **{field: source.get(field) for field in SCOPE_FIELDS},
                        "quantity": stock.text(assigned),
                        "unit": item["unit"],
                        "version": item["version"],
                    }
                )
                remaining -= assigned
        prior = stock.number(source.get("reserved_quantity", 0))
        demands.append(
            {
                **source,
                "item_name": first["item_name"],
                "spec": first["spec"],
                "calculation_unit": source.get("calculation_unit", source.get("unit")),
                "unit": first["unit"],
                "required_quantity": source.get(
                    "required_quantity", stock.text(required)
                ),
                "reserved_quantity": stock.text(prior + required - remaining),
                "unmet_quantity": stock.text(remaining),
                "available_quantity": stock.text(
                    sum(
                        (stock.number(row["available_quantity"]) for row in located),
                        Decimal(0),
                    )
                ),
                "locations": source.get("locations", []) + located,
            }
        )
    return allocations, demands


def _schedule(
    conn: sqlite3.Connection,
    data: dict[str, Any],
    allocations: list[dict[str, Any]],
    actor: str,
) -> int | None:
    if not allocations:
        return None
    return schedule(conn, {**data, "lines": allocations}, actor)["id"]


def _draft(
    conn: sqlite3.Connection,
    line: dict[str, Any],
    data: dict[str, Any],
    actor: str,
    quantity: str | None = None,
) -> None:
    if not line["item_ids"]:
        line["procurement_demand_id"] = int(
            conn.execute(
                """
                INSERT INTO purchase_orders(
                    item_id, preparation_id, item_name, spec, unit,
                    quantity, actor, note, status
                )
                VALUES (NULL, ?, ?, ?, ?, ?, ?, ?, 'draft')
                """,
                (
                    data.get("id"),
                    line["item_name"],
                    line["spec"],
                    line["unit"],
                    quantity or line["unmet_quantity"],
                    actor,
                    f"实验准备：{data['name']}",
                ),
            ).lastrowid
        )
        return
    item = stock.ensure_balance(conn, line["item_ids"][0])
    result = purchase(
        conn,
        {
            "action": "draft",
            "item_id": item["item_id"],
            "preparation_id": data.get("id"),
            "quantity": quantity or line["unmet_quantity"],
            "owner": actor,
            "version": item["version"],
            "note": f"实验准备：{data['name']}",
        },
        actor,
    )
    line["purchase_draft_id"] = result["id"]


def create_preparation(
    conn: sqlite3.Connection, data: dict[str, Any], actor: str
) -> dict[str, Any]:
    start = stock.moment(stock.required(data, "starts_at"))
    end = stock.moment(stock.required(data, "ends_at"))
    if start >= end:
        raise ValueError("结束时间必须晚于开始时间")
    data = {**data, "starts_at": start, "ends_at": end}
    allocations, demands = _allocate(conn, data, data["lines"])
    schedule_id = _schedule(conn, data, allocations, actor)
    for line in demands:
        if stock.number(line["unmet_quantity"]):
            _draft(conn, line, data, actor)
    status = (
        "awaiting_procurement"
        if any(stock.number(line["unmet_quantity"]) for line in demands)
        else "reserved"
    )
    preparation_id = int(
        conn.execute(
            """
            INSERT INTO preparations(
                name, course, venue, starts_at, ends_at,
                people, group_size, lines, schedule_id, actor, status
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data["name"],
                data["course"],
                data["venue"],
                start,
                end,
                data.get("people", 0),
                data.get("group_size", 1),
                json.dumps(demands, ensure_ascii=False),
                schedule_id,
                actor,
                status,
            ),
        ).lastrowid
    )
    for line in demands:
        if line.get("procurement_demand_id"):
            conn.execute(
                "UPDATE purchase_orders SET preparation_id=? WHERE id=?",
                (preparation_id, line["procurement_demand_id"]),
            )
        if line.get("purchase_draft_id"):
            conn.execute(
                "UPDATE purchase_orders SET preparation_id=? WHERE id=?",
                (preparation_id, line["purchase_draft_id"]),
            )
    if schedule_id:
        conn.execute(
            "INSERT INTO preparation_schedules(preparation_id, schedule_id) VALUES (?, ?)",
            (preparation_id, schedule_id),
        )
    return view_preparation(conn, preparation_id)


def view_preparation(
    conn: sqlite3.Connection, preparation_id: int
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM preparations WHERE id=?", (preparation_id,)
    ).fetchone()
    if not row:
        raise ValueError("实验准备记录不存在")
    result = dict(row)
    result["lines"] = json.loads(result["lines"])
    result["schedules"] = [
        dict(entry)
        for entry in conn.execute(
            """
            SELECT s.id, s.status, s.version, p.retired
            FROM schedules s
            JOIN preparation_schedules p ON p.schedule_id = s.id
            WHERE p.preparation_id = ?
            ORDER BY s.id
            """,
            (preparation_id,),
        )
    ]
    result["purchase_draft_ids"] = [
        line["purchase_draft_id"]
        for line in result["lines"]
        if line.get("purchase_draft_id")
    ]
    result["purchases"] = [
        dict(order)
        for order in conn.execute(
            "SELECT * FROM purchase_orders WHERE preparation_id=? AND item_id IS NOT NULL ORDER BY id",
            (preparation_id,),
        )
    ]
    result["procurement_demands"] = [
        dict(order)
        for order in conn.execute(
            "SELECT * FROM purchase_orders WHERE preparation_id=? AND item_id IS NULL ORDER BY id",
            (preparation_id,),
        )
    ]
    return {"ok": True, "type": "preparation", **result}


def _cancel_reservations(
    conn: sqlite3.Connection, current: dict[str, Any], actor: str, note: str
) -> None:
    for row in current["schedules"]:
        if row["status"] == "reserved":
            conn.execute(
                "UPDATE schedules SET status='cancelled', version=version+1 WHERE id=?",
                (row["id"],),
            )
            for entry in conn.execute(
                "SELECT item_id FROM reservations WHERE schedule_id=?", (row["id"],)
            ):
                stock.event(
                    conn,
                    entry["item_id"],
                    "cancel_reservation",
                    {},
                    actor,
                    note,
                    row["id"],
                )
                stock.alerts_changed(conn, entry["item_id"])


def _sync_drafts(
    conn: sqlite3.Connection,
    current: dict[str, Any],
    demands: list[dict[str, Any]],
    actor: str,
    note: str,
) -> None:
    pending: dict[tuple[str, ...], Decimal] = {}
    for order in current["purchases"]:
        if order["status"] == "draft":
            purchase(
                conn,
                {
                    "action": "cancel",
                    "order_id": order["id"],
                    "order_version": order["version"],
                    "note": note,
                },
                actor,
            )
        elif order["status"] == "ordered":
            item = stock.ensure_balance(conn, order["item_id"])
            key = tuple(
                item.get(field) or ""
                for field in ("normalized_name", "spec", "brand", "unit")
            )
            pending[key] = (
                pending.get(key, Decimal(0))
                + stock.number(order["quantity"])
                - stock.number(order["received"])
            )

    unknown_pending = []
    for demand in current.get("procurement_demands", []):
        if demand["status"] == "draft":
            conn.execute(
                "UPDATE purchase_orders SET status='cancelled', version=version+1 WHERE id=? AND item_id IS NULL",
                (demand["id"],),
            )
        elif demand["status"] == "ordered":
            unknown_pending.append(
                {
                    **demand,
                    "pending": stock.number(demand["quantity"])
                    - stock.number(demand["received"]),
                }
            )

    for line in demands:
        line.pop("purchase_draft_id", None)
        line.pop("procurement_demand_id", None)
        unmet = stock.number(line["unmet_quantity"])
        procurement_pending = Decimal(0)
        for demand in unknown_pending:
            if line["unit"] == demand["unit"] and same_material(
                line["item_name"], line["spec"], demand["item_name"], demand["spec"]
            ):
                use = min(unmet, demand["pending"])
                unmet -= use
                demand["pending"] -= use
                procurement_pending += use
                line["procurement_demand_id"] = demand["id"]
        line["procurement_pending_quantity"] = stock.text(procurement_pending)
        if not line["item_ids"]:
            if unmet:
                _draft(conn, line, current, actor, stock.text(unmet))
            continue
        item = stock.ensure_balance(conn, line["item_ids"][0])
        key = tuple(
            item.get(field) or ""
            for field in ("normalized_name", "spec", "brand", "unit")
        )
        to_order = stock.number(line["unmet_quantity"]) - procurement_pending
        ordered = min(to_order, pending.get(key, Decimal(0)))
        pending[key] = pending.get(key, Decimal(0)) - ordered
        line["ordered_pending_quantity"] = stock.text(ordered)
        if to_order > ordered:
            _draft(conn, line, current, actor, stock.text(to_order - ordered))


def update_preparation(
    conn: sqlite3.Connection, data: dict[str, Any], actor: str
) -> dict[str, Any]:
    current = view_preparation(conn, int(data["preparation_id"]))
    if current["version"] != data.get("version") or current["status"] == "cancelled":
        raise stock.Conflict("实验准备记录已经变化，请重新预览")
    note = stock.required(data, "note")
    changed_fields = {
        "name",
        "course",
        "venue",
        "starts_at",
        "ends_at",
        "people",
        "group_size",
        "lines",
    }
    if data["action"] != "revise" and changed_fields.intersection(data):
        raise ValueError("修改需求、人数或时间必须使用修改准备操作")
    conn.execute(
        "INSERT INTO preparation_revisions(preparation_id, version, actor, note, snapshot) VALUES (?, ?, ?, ?, ?)",
        (
            current["id"],
            current["version"],
            actor,
            note,
            json.dumps(current, ensure_ascii=False),
        ),
    )
    if data["action"] == "cancel":
        if any(row["status"] == "executed" for row in current["schedules"]):
            raise ValueError("已有实际取用记录，不能取消整个准备。请分别处理消耗和借还记录")
        _cancel_reservations(conn, current, actor, note)
        for order in current["purchases"]:
            if order["status"] == "draft":
                purchase(
                    conn,
                    {
                        "action": "cancel",
                        "order_id": order["id"],
                        "order_version": order["version"],
                        "note": note,
                    },
                    actor,
                )
        conn.execute(
            "UPDATE purchase_orders SET status='cancelled', version=version+1 WHERE preparation_id=? AND item_id IS NULL AND status='draft'",
            (current["id"],),
        )
        conn.execute(
            "UPDATE preparations SET status='cancelled', version=version+1 WHERE id=?",
            (current["id"],),
        )
    elif data["action"] == "replenish":
        if any(
            row["status"] == "cancelled" and not row["retired"]
            for row in current["schedules"]
        ):
            raise ValueError("有关联预留已被取消，请重新建立包含完整需求的准备计划")
        allocations, demands = _allocate(conn, {**current, **data}, current["lines"])
        schedule_id = _schedule(conn, current, allocations, actor)
        if schedule_id:
            conn.execute(
                "INSERT INTO preparation_schedules(preparation_id, schedule_id) VALUES (?, ?)",
                (current["id"], schedule_id),
            )
        _sync_drafts(conn, current, demands, actor, note)
        status = (
            "awaiting_procurement"
            if any(stock.number(line["unmet_quantity"]) for line in demands)
            else "reserved"
        )
        conn.execute(
            "UPDATE preparations SET lines=?, status=?, version=version+1 WHERE id=?",
            (json.dumps(demands, ensure_ascii=False), status, current["id"]),
        )
    elif data["action"] == "revise":
        if any(row["status"] == "executed" for row in current["schedules"]):
            raise ValueError("已有实际取用记录，不能修改原准备需求。请建立新的准备并关联原记录")
        _cancel_reservations(conn, current, actor, note)
        conn.execute(
            "UPDATE preparation_schedules SET retired=1 WHERE preparation_id=?",
            (current["id"],),
        )
        revised = {**current, **data}
        revised["starts_at"] = stock.moment(revised["starts_at"])
        revised["ends_at"] = stock.moment(revised["ends_at"])
        if revised["starts_at"] >= revised["ends_at"]:
            raise ValueError("结束时间必须晚于开始时间")
        fields = {
            *SCOPE_FIELDS,
            "item_name",
            "spec",
            "item_ids",
            "procurement_demand_id",
            "action",
            "unit",
            "quantity",
            "per_person",
            "per_group",
            "fixed",
            "spare",
            "source",
        }
        sources = [
            {key: value for key, value in line.items() if key in fields}
            for line in revised["lines"]
        ]
        if "lines" not in data:
            for source, original in zip(sources, current["lines"], strict=True):
                source["unit"] = original.get("calculation_unit", original.get("unit"))
        allocations, demands = _allocate(conn, revised, sources)
        schedule_id = _schedule(conn, revised, allocations, actor)
        if schedule_id:
            conn.execute(
                "INSERT INTO preparation_schedules(preparation_id, schedule_id) VALUES (?, ?)",
                (current["id"], schedule_id),
            )
        _sync_drafts(conn, {**current, "name": revised["name"]}, demands, actor, note)
        status = (
            "awaiting_procurement"
            if any(stock.number(line["unmet_quantity"]) for line in demands)
            else "reserved"
        )
        conn.execute(
            """
            UPDATE preparations
            SET name=?, course=?, venue=?, starts_at=?, ends_at=?,
                people=?, group_size=?, lines=?, schedule_id=?, status=?, version=version+1
            WHERE id=?
            """,
            (
                revised["name"],
                revised["course"],
                revised["venue"],
                revised["starts_at"],
                revised["ends_at"],
                revised["people"],
                revised["group_size"],
                json.dumps(demands, ensure_ascii=False),
                schedule_id,
                status,
                current["id"],
            ),
        )
    else:
        raise ValueError("实验准备操作无效")
    return view_preparation(conn, current["id"])