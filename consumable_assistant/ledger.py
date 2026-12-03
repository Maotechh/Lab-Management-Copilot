from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal, DefaultContext, InvalidOperation, getcontext
from typing import Any

from .normalization import normalize_text

STATES = ("ready", "cleaning", "repair", "quarantine")
UNDOABLE_ACTIONS = (
    "inbound",
    "consume",
    "threshold",
    "adjust",
    "count",
    "state",
    "borrow",
)
DefaultContext.prec = 50
getcontext().prec = 50


class Conflict(ValueError):
    pass


def number(value: Any) -> Decimal:
    try:
        result = Decimal(str(value if value is not None else 0))
    except InvalidOperation as exc:
        raise ValueError("数量必须是有效数字") from exc
    if (
        not result.is_finite()
        or abs(result) > Decimal("1e12")
        or result.as_tuple().exponent < -24
    ):
        raise ValueError("数量超出允许范围或精度")
    return result


def text(value: Any) -> str:
    return format(number(value).normalize(), "f")


def required(data: dict, key: str) -> str:
    result = str(data.get(key) or "").strip()
    if not result:
        raise ValueError(f"请填写 {key}")
    return result


def moment(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError("时间需要包含时区")
        return parsed.astimezone(UTC).isoformat(timespec="microseconds")
    except (ValueError, TypeError) as exc:
        raise ValueError("请填写有效的日期时间及其时区") from exc


def _normalize_item_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    item_id = int(data["id"])
    data["id"] = item_id
    data["item_id"] = item_id
    data["active"] = int(data.get("active", 1))
    data["version"] = int(data.get("version", 1))
    data["conversions"] = str(data.get("conversions") or "{}")
    data["usage_type"] = str(data.get("usage_type") or "unclassified")
    for state in STATES:
        data[state] = text(data.get(state, "0"))
    data["threshold_text"] = text(data.get("threshold", "0"))
    return data


def ensure_balance(conn: sqlite3.Connection, item_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM inventory_items WHERE id=?", (int(item_id),)
    ).fetchone()
    if not row:
        raise ValueError("耗材不存在")
    return _normalize_item_row(row)


def initialize_balances(conn: sqlite3.Connection) -> None:
    """Compatibility no-op: Schema v20 stores exact Decimal state balances directly on inventory_items."""
    return None


def _reserved_from_rows(
    rows: Any,
    start: str | None = None,
    end: str | None = None,
) -> Decimal:
    if not rows:
        return Decimal(0)
    if start is None:
        return sum((number(row["quantity"]) for row in rows), Decimal(0))
    changes = []
    consumed = Decimal(0)
    for row in rows:
        if row["action"] == "consume":
            consumed += number(row["quantity"])
            continue
        left, right = max(start, row["starts_at"]), min(end or start, row["ends_at"])
        if left < right:
            changes.extend(
                [(left, number(row["quantity"])), (right, -number(row["quantity"]))]
            )
    current = peak = Decimal(0)
    for _, delta in sorted(changes, key=lambda entry: (entry[0], entry[1])):
        current += delta
        peak = max(peak, current)
    return peak + consumed


def reserved(
    conn: sqlite3.Connection,
    item_id: int,
    start: str | None = None,
    end: str | None = None,
    exclude: int = 0,
) -> Decimal:
    query = """
        SELECT r.quantity, r.action, s.starts_at, s.ends_at
        FROM reservations r
        JOIN schedules s ON s.id = r.schedule_id
        WHERE r.item_id = ? AND s.status = 'reserved' AND s.id != ?
    """
    rows = conn.execute(query, (item_id, exclude)).fetchall()
    return _reserved_from_rows(rows, start, end)


def _build_view_dict(item: dict[str, Any], borrowed: Decimal, held: Decimal) -> dict[str, Any]:
    normalized = _normalize_item_row(item)
    ready = number(normalized["ready"])
    threshold_dec = number(normalized["threshold_text"])
    return {
        **normalized,
        "quantity": float(ready),
        "quantity_text": text(ready),
        "ready_quantity": text(ready),
        "threshold": float(threshold_dec),
        "threshold_text": text(threshold_dec),
        "borrowed_quantity": text(borrowed),
        "reserved_quantity": text(held),
        "available_quantity": text(max(ready - held, Decimal(0))),
        "owned_quantity": text(
            sum((number(normalized[state]) for state in STATES), borrowed)
        ),
        "unit_conversions": json.loads(normalized["conversions"]),
    }


def view(
    conn: sqlite3.Connection,
    item_id: int,
    start: str | None = None,
    end: str | None = None,
) -> dict[str, Any]:
    item = ensure_balance(conn, item_id)
    borrowed = sum(
        (
            number(row[0])
            for row in conn.execute(
                "SELECT outstanding FROM loans WHERE item_id=?", (item["id"],)
            )
        ),
        Decimal(0),
    )
    held = reserved(conn, item["id"], start, end)
    return _build_view_dict(item, borrowed, held)


def views(
    conn: sqlite3.Connection,
    items_or_ids: Any = None,
    start: str | None = None,
    end: str | None = None,
) -> dict[int, dict[str, Any]]:
    if items_or_ids is None:
        items_map = {
            int(row["id"]): dict(row)
            for row in conn.execute("SELECT * FROM inventory_items").fetchall()
        }
    else:
        seq = list(items_or_ids)
        if not seq:
            return {}
        if isinstance(seq[0], dict) and "ready" in seq[0] and "conversions" in seq[0]:
            items_map = {int(row["id"]): dict(row) for row in seq}
        else:
            ids = [
                int(entry["id"]) if isinstance(entry, dict) else int(entry)
                for entry in seq
            ]
            if len(ids) <= 900:
                placeholders = ",".join("?" for _ in ids)
                items_map = {
                    int(row["id"]): dict(row)
                    for row in conn.execute(
                        f"SELECT * FROM inventory_items WHERE id IN ({placeholders})",
                        ids,
                    ).fetchall()
                }
            else:
                wanted = set(ids)
                items_map = {
                    int(row["id"]): dict(row)
                    for row in conn.execute("SELECT * FROM inventory_items").fetchall()
                    if int(row["id"]) in wanted
                }
    if not items_map:
        return {}

    loans_by_item: dict[int, Decimal] = {}
    for row in conn.execute("SELECT item_id, outstanding FROM loans").fetchall():
        iid = int(row["item_id"])
        loans_by_item[iid] = loans_by_item.get(iid, Decimal(0)) + number(row["outstanding"])

    res_by_item: dict[int, list[sqlite3.Row]] = {}
    for row in conn.execute(
        """
        SELECT r.item_id, r.quantity, r.action, s.starts_at, s.ends_at
        FROM reservations r
        JOIN schedules s ON s.id = r.schedule_id
        WHERE s.status = 'reserved'
        """
    ).fetchall():
        res_by_item.setdefault(int(row["item_id"]), []).append(row)

    result: dict[int, dict[str, Any]] = {}
    for iid, item_row in items_map.items():
        borrowed = loans_by_item.get(iid, Decimal(0))
        held = _reserved_from_rows(res_by_item.get(iid, ()), start, end)
        result[iid] = _build_view_dict(item_row, borrowed, held)
    return result


def convert(item: dict[str, Any], quantity: Any, unit: str | None) -> Decimal:
    amount = number(quantity)
    if unit and normalize_text(unit) != normalize_text(item.get("unit")):
        conversions = json.loads(item.get("conversions") or "{}")
        factor = conversions.get(unit)
        if factor is None:
            raise ValueError(
                f"单位不一致：库存单位为 {item.get('unit') or '未设置'}，请先确认包装换算"
            )
        amount *= number(factor)
    return amount


def alerts_changed(conn: sqlite3.Connection, item_id: int) -> None:
    item = ensure_balance(conn, item_id)
    threshold_dec = number(item["threshold"])
    low = int(
        bool(item["active"])
        and threshold_dec > 0
        and number(item["ready"]) - reserved(conn, item_id) < threshold_dec
    )
    previous = conn.execute(
        "SELECT * FROM alert_states WHERE item_id=?", (item_id,)
    ).fetchone()
    if previous and previous["is_low"] == low:
        return
    ev_id = conn.execute(
        "INSERT INTO notification_events(item_id, kind) VALUES (?, ?)",
        (item_id, "low_stock" if low else "stock_updated"),
    ).lastrowid
    conn.execute(
        """
        INSERT INTO alert_states(item_id, is_low, event_id)
        VALUES (?, ?, ?)
        ON CONFLICT(item_id) DO UPDATE SET
            is_low = excluded.is_low,
            event_id = excluded.event_id,
            acknowledged = 0,
            snooze_until = NULL
        """,
        (item_id, low, ev_id),
    )
    if low:
        conn.execute(
            """
            INSERT OR IGNORE INTO push_deliveries(event_id, subscription_id)
            SELECT ?, id FROM push_subscriptions WHERE active = 1
            """,
            (ev_id,),
        )


def event(
    conn: sqlite3.Connection,
    item_id: int,
    action: str,
    changes: dict[str, Any],
    actor: str,
    note: str = "",
    related_id: int | None = None,
) -> int:
    current = ensure_balance(conn, item_id)
    snapshot = {
        "item_name": current["item_name"],
        "spec": current.get("spec"),
        "unit": current.get("unit"),
        "lab": current.get("lab"),
        "location_code": current.get("location_code"),
        "category": current.get("category"),
        "quantity_after": current["ready"],
    }
    return int(
        conn.execute(
            """
            INSERT INTO stock_events(item_id, action, changes, snapshot, note, actor, related_id)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item_id,
                action,
                json.dumps(changes, ensure_ascii=False),
                json.dumps(snapshot, ensure_ascii=False),
                note,
                actor,
                related_id,
            ),
        ).lastrowid
    )


def update_states(
    conn: sqlite3.Connection, item: dict[str, Any], changes: dict[str, Any]
) -> None:
    values = {
        state: number(item[state]) + number(changes.get(state, 0)) for state in STATES
    }
    if any(value < 0 for value in values.values()):
        raise ValueError("库存数量不足或状态数量不一致")
    item_id = int(item["id"])
    conn.execute(
        """
        UPDATE inventory_items
        SET ready = ?, cleaning = ?, repair = ?, quarantine = ?,
            version = version + 1, updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (*[text(values[state]) for state in STATES], item_id),
    )
    alerts_changed(conn, item_id)


def check_version(item: dict[str, Any], expected: Any) -> None:
    if expected is None or int(expected) != int(item["version"]):
        raise Conflict("库存已经变化，请刷新预览后重新确认")


def write(
    conn: sqlite3.Connection,
    request_id: str,
    actor: str,
    device_id: str,
    payload: dict[str, Any],
    fn: Callable[[], dict[str, Any]],
    *,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        result = write_in_transaction(
            conn,
            request_id,
            actor,
            device_id,
            payload,
            fn,
            actor_user_id=actor_user_id,
        )
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise


def write_in_transaction(
    conn: sqlite3.Connection,
    request_id: str,
    actor: str,
    device_id: str,
    payload: dict[str, Any],
    fn: Callable[[], dict[str, Any]],
    *,
    actor_user_id: int | None = None,
) -> dict[str, Any]:
    if (
        not request_id
        or len(request_id) > 100
        or not actor.strip()
        or not device_id.strip()
    ):
        raise ValueError("请登记操作人，并提供请求编号和设备编号")
    fingerprint = hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()
    old = conn.execute(
        "SELECT * FROM operation_requests WHERE request_id=?", (request_id,)
    ).fetchone()
    if old:
        same_user = (
            actor_user_id is None
            or old["actor_user_id"] is None
            or int(old["actor_user_id"]) == int(actor_user_id)
        )
        if (
            old["fingerprint"] != fingerprint
            or old["actor"] != actor
            or old["device_id"] != device_id
            or not same_user
        ):
            raise Conflict("请求编号已经用于其他操作")
        return json.loads(old["result"])
    first = conn.execute("SELECT COALESCE(MAX(id), 0) FROM stock_events").fetchone()[0]
    result = fn()
    conn.execute(
        """
        UPDATE stock_events
        SET request_id=?, device_id=?, actor_user_id=COALESCE(actor_user_id, ?)
        WHERE id>?
        """,
        (request_id, device_id, actor_user_id, first),
    )
    conn.execute(
        """
        INSERT INTO operation_requests(
            request_id, fingerprint, result, actor, device_id, actor_user_id
        )
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            request_id,
            fingerprint,
            json.dumps(result, ensure_ascii=False, default=str),
            actor,
            device_id,
            actor_user_id,
        ),
    )
    return result


def operate(
    conn: sqlite3.Connection, op: dict[str, Any], actor: str, checked: bool = False
) -> dict[str, Any]:
    item_id = int(required(op, "item_id"))
    item = ensure_balance(conn, item_id)
    if not item["active"]:
        raise ValueError("耗材已停用")
    if not checked:
        check_version(item, op.get("version"))
    action = required(op, "action")
    if action in ("consume", "borrow"):
        from .matching import require_scope

        require_scope(item, op)
    if op.get("quantity") is None or op.get("quantity") == "":
        raise ValueError("请填写操作数量")
    quantity = convert(item, op.get("quantity"), op.get("unit"))
    if quantity < 0 or (
        quantity == 0 and action not in ("adjust", "count", "threshold")
    ):
        raise ValueError("请填写有效的非负数量")
    changes: dict[str, Any] = {}
    related: int | None = None
    note = str(op.get("note") or "")
    if item["review_reason"] and action not in ("count", "threshold"):
        raise ValueError("此物品需要先进行实物清点")
    if action == "consume":
        available = max(
            Decimal(0),
            number(item["ready"])
            - reserved(conn, item_id, op.get("reservation_start"), op.get("reservation_end")),
        )
        if quantity > available:
            raise ValueError(
                f"库存不足（已扣除预留）：本柜可用 {text(available)}{item['unit']}，还差 {text(quantity - available)}{item['unit']}"
            )
    if action in ("inbound", "consume", "adjust", "count"):
        delta = (
            quantity
            if action == "inbound"
            else -quantity
            if action == "consume"
            else quantity - number(item["ready"])
        )
        if delta < 0 and number(item["ready"]) + delta < reserved(
            conn, item_id, op.get("reservation_start"), op.get("reservation_end")
        ):
            raise ValueError("数量已被实验安排预留，请先调整安排")
        changes = {"ready": text(delta)}
        if action in ("adjust", "count"):
            note = required(op, "note")
            changes["quarantine"] = (
                text(-number(item["quarantine"])) if item["review_reason"] else "0"
            )
            conn.execute(
                "UPDATE inventory_items SET review_reason=NULL WHERE id=?",
                (item_id,),
            )
            changes["review_reason_before"] = item["review_reason"]
    elif action == "threshold":
        changes = {
            "threshold_before": text(item["threshold"]),
            "threshold_after": text(quantity),
        }
        conn.execute(
            "UPDATE inventory_items SET threshold=? WHERE id=?",
            (text(quantity), item_id),
        )
    elif action == "borrow":
        if quantity > number(item["ready"]) - reserved(
            conn, item_id, op.get("reservation_start"), op.get("reservation_end")
        ):
            raise ValueError("可借数量不足，部分库存已预留")
        related = int(
            conn.execute(
                """
                INSERT INTO loans(
                    item_id, quantity, outstanding, borrower, purpose,
                    destination, due_at, actor, schedule_id
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    text(quantity),
                    text(quantity),
                    required(op, "borrower"),
                    required(op, "purpose"),
                    required(op, "destination"),
                    moment(required(op, "due_at")),
                    actor,
                    op.get("schedule_id"),
                ),
            ).lastrowid
        )
        changes = {"ready": text(-quantity), "borrowed": text(quantity)}
    elif action == "return":
        related = int(op.get("loan_id") or 0)
        loan = conn.execute(
            "SELECT * FROM loans WHERE id=? AND item_id=?", (related, item_id)
        ).fetchone()
        if not loan or quantity > number(loan["outstanding"]):
            raise ValueError("归还数量超过对应借用记录的未归还数量")
        state = required(op, "return_state")
        if state not in (*STATES, "damaged", "lost"):
            raise ValueError("请选择归还后的物品状态")
        conn.execute(
            "UPDATE loans SET outstanding=? WHERE id=?",
            (text(number(loan["outstanding"]) - quantity), related),
        )
        changes = {"borrowed": text(-quantity)}
        if state in STATES:
            changes[state] = text(quantity)
    elif action == "state":
        source, target = required(op, "from_state"), required(op, "to_state")
        if (
            source not in STATES
            or target not in (*STATES, "damaged", "lost")
            or source == target
        ):
            raise ValueError("物品状态无效")
        if source == "ready" and quantity > number(item["ready"]) - reserved(
            conn, item_id
        ):
            raise ValueError("部分库存已被实验安排预留")
        changes = {source: text(-quantity)}
        if target in STATES:
            changes[target] = text(quantity)
    else:
        raise ValueError("不支持的库存动作")

    update_states(conn, item, changes)
    event_id = event(conn, item_id, action, changes, actor, note, related)
    if action in ("count", "adjust"):
        conn.execute(
            """
            INSERT INTO stock_counts(item_id, before_quantity, actual_quantity, reason, actor, event_id)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (item_id, item["ready"], text(quantity), note, actor, event_id),
        )
    refreshed = view(conn, item_id)
    return {
        "id": event_id,
        "item_id": item_id,
        "loan_id": related,
        "action": action,
        "quantity_after": refreshed["quantity"],
        "quantity_after_text": refreshed["ready_quantity"],
        "item": refreshed,
    }


def undo(
    conn: sqlite3.Connection,
    event_id: int,
    actor: str,
    version: int,
    *,
    later_batch_events: Any = (),
) -> dict[str, Any]:
    old = conn.execute("SELECT * FROM stock_events WHERE id=?", (event_id,)).fetchone()
    if (
        not old
        or old["reversed_by"]
        or old["legacy_transaction_id"]
        or old["action"] not in UNDOABLE_ACTIONS
    ):
        raise ValueError("此记录不能直接撤销，请使用对应业务的更正操作")
    item_id = int(old["item_id"])
    item = ensure_balance(conn, item_id)
    check_version(item, version)
    changes = json.loads(old["changes"])
    if old["action"] == "borrow":
        loan = conn.execute(
            "SELECT * FROM loans WHERE id=?", (old["related_id"],)
        ).fetchone()
        if loan["outstanding"] != loan["quantity"]:
            raise ValueError("借用已经发生归还或破损处理，不能直接撤销")
        conn.execute("UPDATE loans SET outstanding='0' WHERE id=?", (loan["id"],))
    if old["action"] == "inbound" and any(
        row[0] not in later_batch_events
        for row in conn.execute(
            """
            SELECT id FROM stock_events
            WHERE item_id=? AND id>?
              AND action NOT IN ('inbound','threshold','metadata','alert_acknowledge','alert_snooze','alert_remind')
            """,
            (item_id, event_id),
        )
    ):
        raise Conflict("入库后已有使用、借还、转移或预留，请通过清点更正")
    if old["action"] in ("state", "count", "adjust") and any(
        row[0] not in later_batch_events
        for row in conn.execute(
            "SELECT id FROM stock_events WHERE item_id=? AND id>?",
            (item_id, event_id),
        )
    ):
        raise Conflict("后续已有相关操作，请通过实物清点或状态转移更正")
    inverse = {
        key: text(-number(value))
        for key, value in changes.items()
        if key in (*STATES, "borrowed")
    }
    if "threshold_after" in changes:
        if number(item["threshold"]) != number(changes["threshold_after"]):
            raise Conflict("预警数量后来已改变，请重新设置")
        conn.execute(
            "UPDATE inventory_items SET threshold=? WHERE id=?",
            (text(changes["threshold_before"]), item_id),
        )
    if number(item["ready"]) + number(inverse.get("ready", 0)) < reserved(conn, item_id):
        raise ValueError("撤销会影响已预留库存")
    update_states(conn, item, inverse)
    if changes.get("review_reason_before"):
        conn.execute(
            "UPDATE inventory_items SET review_reason=? WHERE id=?",
            (changes["review_reason_before"], item_id),
        )
    new_id = event(
        conn, item_id, "undo", inverse, actor, f"撤销记录 {event_id}", event_id
    )
    conn.execute("UPDATE stock_events SET reversed_by=? WHERE id=?", (new_id, event_id))
    return {"ok": True, "id": new_id, "item": view(conn, item_id)}
