from __future__ import annotations

import sqlite3
from typing import Any

from .. import ledger as stock
from ..matching import same_material
from .catalog import create_item


def purchase(conn: sqlite3.Connection, data: dict[str, Any], actor: str) -> dict[str, Any]:
    action = data.get("action", "order")
    if action in {"order", "draft"}:
        item = stock.ensure_balance(conn, int(data["item_id"]))
        stock.check_version(item, data.get("version"))
        amount = stock.convert(item, data.get("quantity"), data.get("unit"))
        if amount <= 0:
            raise ValueError("订购数量必须大于零")
        order_id = int(
            conn.execute(
                """
                INSERT INTO purchase_orders(
                    item_id, preparation_id, item_name, spec, unit,
                    quantity, actor, expected_at, note, status
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item["item_id"],
                    data.get("preparation_id"),
                    item["item_name"],
                    item.get("spec"),
                    item.get("unit"),
                    stock.text(amount),
                    str(data.get("owner") or actor)
                    if action == "draft"
                    else stock.required(data, "owner"),
                    ""
                    if action == "draft"
                    else stock.moment(stock.required(data, "expected_at")),
                    data.get("note"),
                    "draft" if action == "draft" else "ordered",
                ),
            ).lastrowid
        )
        stock.event(
            conn,
            item["item_id"],
            "purchase_draft" if action == "draft" else "purchase_order",
            {},
            actor,
            str(data.get("note") or ""),
            order_id,
        )
        return {"ok": True, "id": order_id}

    order = conn.execute(
        "SELECT * FROM purchase_orders WHERE id=? AND item_id IS NOT NULL",
        (data.get("order_id"),),
    ).fetchone()
    if (
        not order
        or order["status"] not in {"ordered", "draft"}
        or int(data.get("order_version", 0)) != order["version"]
    ):
        raise stock.Conflict("采购记录已经变化或已完成")
    if action == "place":
        if order["status"] != "draft":
            raise stock.Conflict("此采购草案已经变化")
        conn.execute(
            """
            UPDATE purchase_orders
            SET status='ordered', actor=?, expected_at=?, version=version+1
            WHERE id=?
            """,
            (
                stock.required(data, "owner"),
                stock.moment(stock.required(data, "expected_at")),
                order["id"],
            ),
        )
        stock.event(
            conn,
            order["item_id"],
            "purchase_order",
            {},
            actor,
            str(data.get("note") or ""),
            order["id"],
        )
    elif action == "cancel":
        conn.execute(
            "UPDATE purchase_orders SET status='cancelled', version=version+1 WHERE id=?",
            (order["id"],),
        )
        stock.event(
            conn,
            order["item_id"],
            "purchase_cancel",
            {},
            actor,
            stock.required(data, "note"),
            order["id"],
        )
    elif action == "receive":
        if order["status"] != "ordered":
            raise ValueError("采购草案需要先登记订购，才能登记到货")
        item = stock.ensure_balance(conn, order["item_id"])
        stock.check_version(item, data.get("version"))
        amount = stock.convert(item, data.get("quantity"), data.get("unit"))
        if amount <= 0 or amount > stock.number(order["quantity"]) - stock.number(
            order["received"]
        ):
            raise ValueError("到货数量超过尚未到货数量")
        receipt = stock.operate(
            conn,
            {
                "item_id": item["item_id"],
                "action": "inbound",
                "quantity": stock.text(amount),
                "note": f"采购到货 {order['id']}",
            },
            actor,
            checked=True,
        )
        conn.execute(
            "UPDATE stock_events SET action='purchase_receive', related_id=? WHERE id=?",
            (order["id"], receipt["id"]),
        )
        conn.execute(
            "INSERT INTO purchase_receipts(order_id, item_id, quantity, event_id) VALUES (?, ?, ?, ?)",
            (order["id"], item["item_id"], stock.text(amount), receipt["id"]),
        )
        total = stock.number(order["received"]) + amount
        conn.execute(
            "UPDATE purchase_orders SET received=?, status=?, version=version+1 WHERE id=?",
            (
                stock.text(total),
                "received" if total == stock.number(order["quantity"]) else "ordered",
                order["id"],
            ),
        )
    else:
        raise ValueError("采购动作无效")
    return {"ok": True, "id": order["id"]}


def operate_procurement(
    conn: sqlite3.Connection, data: dict[str, Any], actor: str
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM purchase_orders WHERE id=? AND item_id IS NULL",
        (data["demand_id"],),
    ).fetchone()
    if (
        not row
        or row["version"] != data.get("version")
        or row["status"] not in {"draft", "ordered"}
    ):
        raise stock.Conflict("采购需求已经变化或已完成，请重新查询并预览")
    action = data["action"]
    if action == "place":
        if row["status"] != "draft":
            raise ValueError("只有采购草案可以登记订购")
        conn.execute(
            """
            UPDATE purchase_orders
            SET status='ordered', actor=?, expected_at=?, version=version+1
            WHERE id=?
            """,
            (
                stock.required(data, "owner"),
                stock.moment(stock.required(data, "expected_at")),
                row["id"],
            ),
        )
    elif action == "cancel":
        conn.execute(
            "UPDATE purchase_orders SET status='cancelled', note=?, version=version+1 WHERE id=?",
            (stock.required(data, "note"), row["id"]),
        )
    elif action == "receive":
        if row["status"] != "ordered":
            raise ValueError("采购草案需要先登记订购，才能登记到货")
        quantity = stock.number(data.get("quantity"))
        if quantity <= 0 or quantity > stock.number(row["quantity"]) - stock.number(
            row["received"]
        ):
            raise ValueError("到货数量必须大于零且不超过尚未到货数量")
        lab, location = (
            stock.required(data, "lab"),
            stock.required(data, "location_code"),
        )
        items = [
            dict(item)
            for item in conn.execute(
                "SELECT * FROM inventory_items WHERE lab=? AND location_code=? AND unit=?",
                (lab, location, row["unit"]),
            )
            if same_material(row["item_name"], row["spec"], item["item_name"], item["spec"])
        ]
        if len(items) > 1:
            raise ValueError("目标位置存在多个相同规格记录，请先核对物品资料")
        if items:
            item_id = items[0]["id"]
        else:
            item_id = create_item(
                conn,
                {
                    "item_name": row["item_name"],
                    "spec": row["spec"],
                    "unit": row["unit"],
                    "lab": lab,
                    "location_code": location,
                    "category": data.get("category"),
                },
            )
            stock.event(conn, item_id, "create", {}, actor, f"采购需求 {row['id']} 实际到货")
        receipt = stock.operate(
            conn,
            {
                "item_id": item_id,
                "action": "inbound",
                "quantity": stock.text(quantity),
                "note": f"采购需求 {row['id']} 实际到货",
            },
            actor,
            checked=True,
        )
        conn.execute(
            "UPDATE stock_events SET action='purchase_receive', related_id=? WHERE id=?",
            (row["id"], receipt["id"]),
        )
        conn.execute(
            "INSERT INTO purchase_receipts(order_id, item_id, quantity, event_id) VALUES (?, ?, ?, ?)",
            (row["id"], item_id, stock.text(quantity), receipt["id"]),
        )
        total = stock.number(row["received"]) + quantity
        conn.execute(
            "UPDATE purchase_orders SET received=?, status=?, version=version+1 WHERE id=?",
            (
                stock.text(total),
                "received" if total == stock.number(row["quantity"]) else "ordered",
                row["id"],
            ),
        )
    else:
        raise ValueError("采购操作无效")
    return {
        "ok": True,
        "type": "procurement",
        **dict(
            conn.execute("SELECT * FROM purchase_orders WHERE id=?", (row["id"],)).fetchone()
        ),
    }