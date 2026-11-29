from __future__ import annotations

import pytest
from conftest import (
    make_item,
    operation,
    preparation_data,
    schedule_payload,
    write,
)

from consumable_assistant import ledger as stock
from consumable_assistant import workflows as flow


def test_unmatched_preparation_receipts_replenish_without_duplicate_orders(db):
    from consumable_assistant.chat import _fill_versions
    from consumable_assistant.preparations import view

    preparation = write(db, "preparation", _fill_versions(db, "preparation", preparation_data([], lines=[{
        "item_ids": [], "item_name": "新型刻度吸管", "spec": "15 mL", "unit": "支",
        "action": "consume", "quantity": "10",
    }])))
    demand_id = preparation["procurement_demands"][0]["id"]
    assert preparation["status"] == "awaiting_procurement"
    assert preparation["lines"][0]["unmet_quantity"] == "10"
    assert db.execute("SELECT COUNT(*) FROM purchase_orders WHERE item_id IS NOT NULL").fetchone()[0] == 0


    write(db, "procurement", _fill_versions(db, "procurement", {
        "demand_id": demand_id, "action": "place", "owner": "采购教师",
        "expected_at": "2026-11-30T12:00:00+08:00",
    }))
    write(db, "procurement", _fill_versions(db, "procurement", {
        "demand_id": demand_id, "action": "receive", "quantity": "4",
        "lab": "307", "location_code": "07-Ac2",
    }))

    current = view(db, preparation["id"])
    replenished = write(db, "preparation_update", _fill_versions(db, "preparation_update", {
        "preparation_id": current["id"], "action": "replenish", "note": "部分到货后补充预留",
    }))
    assert replenished["lines"][0]["reserved_quantity"] == "4"
    assert replenished["lines"][0]["unmet_quantity"] == "6"
    assert replenished["lines"][0]["procurement_pending_quantity"] == "6"
    assert db.execute("SELECT COUNT(*) FROM purchase_orders WHERE item_id IS NOT NULL").fetchone()[0] == 0

    write(db, "procurement", _fill_versions(db, "procurement", {
        "demand_id": demand_id, "action": "receive", "quantity": "6",
        "lab": "307", "location_code": "07-Ac2",
    }))
    updated = write(db, "preparation_update", _fill_versions(db, "preparation_update", {
        "preparation_id": replenished["id"], "action": "replenish", "note": "余量到货后补充预留",
    }))
    assert updated["status"] == "reserved"
    assert updated["lines"][0]["reserved_quantity"] == "10"
    assert updated["lines"][0]["unmet_quantity"] == "0"
    assert db.execute("SELECT status FROM purchase_orders WHERE id=?", (demand_id,)).fetchone()[0] == "received"
    assert db.execute("SELECT COUNT(*) FROM purchase_orders WHERE item_id IS NOT NULL").fetchone()[0] == 0


def test_revising_unmatched_preparation_preserves_one_linked_procurement_need(db):
    from consumable_assistant.chat import _fill_versions

    original = write(
        db,
        "preparation",
        _fill_versions(
            db,
            "preparation",
            preparation_data(
                [],
                lines=[{
                    "item_ids": [], "item_name": "实验专用聚合物滴管", "spec": "3 mL",
                    "unit": "支", "action": "consume", "quantity": "10",
                }],
            ),
        ),
    )
    original_demand = original["procurement_demands"][0]

    revised = write(
        db,
        "preparation_update",
        _fill_versions(
            db,
            "preparation_update",
            {"preparation_id": original["id"], "action": "revise", "people": 6, "note": "更新实验人数"},
        ),
    )
    revised_demands = revised["procurement_demands"]
    assert len(revised_demands) == 2
    assert revised_demands[0]["id"] == original_demand["id"]
    assert revised_demands[0]["status"] == "cancelled"
    active = [demand for demand in revised_demands if demand["status"] == "draft"]
    assert len(active) == 1
    assert active[0]["id"] == revised["lines"][0]["procurement_demand_id"]
    assert active[0]["preparation_id"] == revised["id"]
    assert active[0]["quantity"] == "10"

    write(
        db,
        "procurement",
        _fill_versions(
            db,
            "procurement",
            {"demand_id": active[0]["id"], "action": "place", "owner": "采购教师",
             "expected_at": "2026-11-30T12:00:00+08:00"},
        ),
    )
    next_revision = write(
        db,
        "preparation_update",
        _fill_versions(
            db,
            "preparation_update",
            {"preparation_id": revised["id"], "action": "revise", "people": 7, "note": "再次更新人数"},
        ),
    )
    pending = [demand for demand in next_revision["procurement_demands"] if demand["status"] == "ordered"]
    assert len(pending) == 1
    assert pending[0]["id"] == active[0]["id"]
    assert next_revision["lines"][0]["procurement_demand_id"] == active[0]["id"]
    assert db.execute("SELECT COUNT(*) FROM purchase_orders WHERE item_id IS NULL AND preparation_id=? AND status='draft'",
                      (original["id"],)).fetchone()[0] == 0


def test_procurement_partial_receipt_cancel_and_quantity_boundaries(db):
    from consumable_assistant.chat import _fill_versions

    preparation = write(
        db,
        "preparation",
        _fill_versions(
            db,
            "preparation",
            preparation_data(
                [],
                lines=[
                    {
                        "item_ids": [],
                        "item_name": "待采购滤纸",
                        "spec": "中速",
                        "unit": "盒",
                        "action": "consume",
                        "quantity": "10",
                    }
                ],
            ),
        ),
    )
    demand_id = preparation["procurement_demands"][0]["id"]
    from consumable_assistant.chat import _run_read_tool

    listed = _run_read_tool(db, "unused", "workflow_query", {"kind": "procurement"}, [], None)
    assert listed["type"] == "procurement"
    assert [row["id"] for row in listed["rows"]] == [demand_id]
    write(
        db,
        "procurement",
        _fill_versions(
            db,
            "procurement",
            {"demand_id": demand_id, "action": "place", "owner": "采购教师", "expected_at": "2026-11-30T12:00:00+08:00"},
        ),
    )
    demand = db.execute("SELECT * FROM purchase_orders WHERE id=?", (demand_id,)).fetchone()
    for quantity in ("0", "11"):
        with pytest.raises(ValueError):
            write(
                db,
                "procurement",
                {"demand_id": demand_id, "version": demand["version"], "action": "receive",
                 "quantity": quantity, "lab": "307", "location_code": "07-Ac2"},
            )
    assert db.execute("SELECT received FROM purchase_orders WHERE id=?", (demand_id,)).fetchone()[0] == "0"
    receipt = write(
        db,
        "procurement",
        _fill_versions(db, "procurement", {
            "demand_id": demand_id, "action": "receive", "quantity": "4", "lab": "307", "location_code": "07-Ac2"
        }),
    )
    item_id = db.execute("SELECT item_id FROM purchase_receipts WHERE order_id=?", (demand_id,)).fetchone()[0]
    assert receipt["received"] == "4"
    assert stock.view(db, item_id)["ready"] == "4"
    cancelled = write(
        db,
        "procurement",
        _fill_versions(db, "procurement", {"demand_id": demand_id, "action": "cancel", "note": "取消未到货余量"}),
    )
    assert cancelled["status"] == "cancelled"
    assert cancelled["received"] == "4"
    with pytest.raises(stock.Conflict):
        write(
            db,
            "procurement",
            {"demand_id": demand_id, "version": cancelled["version"], "action": "receive",
             "quantity": "1", "lab": "307", "location_code": "07-Ac2"},
        )
    assert stock.view(db, item_id)["ready"] == "4"


def test_scheduling_overlap_and_cleaning(db):
    item = make_item(db, quantity=10)
    first = write(
        db,
        "schedule",
        schedule_payload(
            db, item, "2026-12-01T10:00:00+08:00", "2026-12-01T11:00:00+08:00"
        ),
    )["id"]
    with pytest.raises(ValueError):
        write(
            db,
            "schedule",
            schedule_payload(
                db, item, "2026-12-01T10:30:00+08:00", "2026-12-01T11:30:00+08:00"
            ),
        )
    second = write(
        db,
        "schedule",
        schedule_payload(
            db, item, "2026-12-01T12:00:00+08:00", "2026-12-01T13:00:00+08:00"
        ),
    )["id"]
    result = write(
        db,
        "execute_schedule",
        {
            "schedule_id": first,
            "version": 1,
            "item_versions": {str(item): stock.view(db, item)["version"]},
            "borrower": "实验班",
        },
    )
    loan = result["transactions"][0]["loan_id"]
    operation(db, item, "return", 8, loan_id=loan, return_state="cleaning")
    with pytest.raises(ValueError):
        write(
            db,
            "execute_schedule",
            {
                "schedule_id": second,
                "version": 1,
                "item_versions": {str(item): stock.view(db, item)["version"]},
                "borrower": "实验班",
            },
        )
    operation(db, item, "state", 8, from_state="cleaning", to_state="ready")
    write(
        db,
        "execute_schedule",
        {
            "schedule_id": second,
            "version": 1,
            "item_versions": {str(item): stock.view(db, item)["version"]},
            "borrower": "实验班",
        },
    )
    assert stock.view(db, item)["ready"] == "2"


def test_consumables_cannot_be_reserved_twice_at_different_times(db):
    item = make_item(db, quantity=10)
    write(
        db,
        "schedule",
        schedule_payload(
            db,
            item,
            "2026-12-01T10:00:00+08:00",
            "2026-12-01T11:00:00+08:00",
            action="consume",
        ),
    )
    with pytest.raises(ValueError):
        write(
            db,
            "schedule",
            schedule_payload(
                db,
                item,
                "2026-12-02T10:00:00+08:00",
                "2026-12-02T11:00:00+08:00",
                action="consume",
            ),
        )


def test_templates_calculate_groups():
    result = flow.template_lines(
        {
            "people": 31,
            "group_size": 2,
            "lines": [
                {
                    "item_id": 1,
                    "action": "borrow",
                    "per_group": 2,
                    "per_person": 1,
                    "fixed": 2,
                    "spare": 3,
                }
            ],
        }
    )
    assert result[0]["quantity"] == "68"


def test_purchase_partial_delivery(db):
    item = make_item(db, quantity=0)
    order = write(
        db,
        "purchase",
        {
            "item_id": item,
            "version": 1,
            "quantity": "10",
            "owner": "采购教师",
            "expected_at": "2026-12-01T12:00:00+08:00",
        },
    )["id"]
    assert stock.view(db, item)["ready"] == "0"
    write(
        db,
        "purchase",
        {
            "action": "receive",
            "order_id": order,
            "order_version": 1,
            "version": 1,
            "quantity": "3",
        },
    )
    assert stock.view(db, item)["ready"] == "3"
    with pytest.raises(ValueError):
        write(
            db,
            "purchase",
            {
                "action": "receive",
                "order_id": order,
                "order_version": 2,
                "version": 2,
                "quantity": "8",
            },
        )
    assert stock.view(db, item)["ready"] == "3"


def test_purchase_receipt_cannot_bypass_order_history(db):
    item = make_item(db, quantity=0)
    order = write(
        db,
        "purchase",
        {
            "item_id": item,
            "version": 1,
            "quantity": "10",
            "owner": "采购教师",
            "expected_at": "2026-12-01T12:00:00+08:00",
        },
    )["id"]
    write(
        db,
        "purchase",
        {
            "action": "receive",
            "order_id": order,
            "order_version": 1,
            "version": 1,
            "quantity": "3",
        },
    )
    event = db.execute(
        "SELECT id FROM stock_events WHERE action='purchase_receive'"
    ).fetchone()[0]
    with pytest.raises(ValueError):
        write(db, "undo", {"event_id": event, "version": 2})
    assert (
        db.execute(
            "SELECT received FROM purchase_orders WHERE id=?", (order,)
        ).fetchone()[0]
        == "3"
    )
    assert stock.view(db, item)["ready"] == "3"


def test_later_borrow_reservation_protects_against_new_consumption(db):
    item = make_item(db, quantity=10)
    write(
        db,
        "schedule",
        schedule_payload(
            db,
            item,
            "2026-12-02T10:00:00+08:00",
            "2026-12-02T11:00:00+08:00",
            quantity=8,
        ),
    )
    with pytest.raises(ValueError):
        write(
            db,
            "schedule",
            schedule_payload(
                db,
                item,
                "2026-12-01T10:00:00+08:00",
                "2026-12-01T11:00:00+08:00",
                quantity=8,
                action="consume",
            ),
        )
    assert db.execute("SELECT COUNT(*) FROM schedules").fetchone()[0] == 1


def test_preparation_partial_stock_draft_and_explicit_replenish(db):
    from consumable_assistant.chat import _fill_versions
    from consumable_assistant.preparations import view

    first = make_item(db, quantity=2)
    second = make_item(db, quantity=3, location="B1")
    result = write(db, "preparation", _fill_versions(db, "preparation", preparation_data([first, second])))
    assert result["lines"][0]["required_quantity"] == "7"
    assert result["lines"][0]["reserved_quantity"] == "5"
    assert result["lines"][0]["unmet_quantity"] == "2"
    draft_id = result["purchase_draft_ids"][0]
    draft = db.execute("SELECT * FROM purchase_orders WHERE id=?", (draft_id,)).fetchone()
    assert draft["status"] == "draft"
    assert stock.view(db, first)["ready_quantity"] == "2"
    with pytest.raises(ValueError, match="草案"):
        write(db, "purchase", _fill_versions(db, "purchase", {"action": "receive", "order_id": draft_id, "quantity": "2"}))
    write(db, "purchase", _fill_versions(db, "purchase", {"action": "place", "order_id": draft_id, "owner": "教师",
                                                        "expected_at": "2026-11-30T12:00:00+08:00"}))
    write(db, "purchase", _fill_versions(db, "purchase", {"action": "receive", "order_id": draft_id, "quantity": "1"}))
    assert view(db, result["id"])["lines"][0]["unmet_quantity"] == "2"
    assert stock.view(db, first)["reserved_quantity"] == "2"
    updated = write(db, "preparation_update", _fill_versions(db, "preparation_update", {
        "preparation_id": result["id"], "action": "replenish", "note": "部分到货后补充预留"}))
    assert updated["lines"][0]["unmet_quantity"] == "1"
    assert len(updated["schedules"]) == 2
    assert stock.view(db, first)["reserved_quantity"] == "3"
    cancelled = write(db, "preparation_update", _fill_versions(db, "preparation_update", {
        "preparation_id": result["id"], "action": "cancel", "note": "课程取消"}))
    assert cancelled["status"] == "cancelled"
    assert stock.view(db, first)["reserved_quantity"] == "0"
    assert db.execute("SELECT status FROM purchase_orders WHERE id=?", (draft_id,)).fetchone()[0] == "ordered"


def test_preparation_repeated_decimal_demands_and_review_stock(db):
    from consumable_assistant.chat import _fill_versions

    item = make_item(db, quantity="0.3", unit="L")
    pending = make_item(db, quantity=20, unit="L", location="B2")
    db.execute("UPDATE inventory_items SET review_reason='待清点' WHERE id=?", (pending,))
    db.commit()
    lines = [{"item_ids": [item, pending], "action": action, "quantity": "0.2"}
             for action in ("borrow", "consume")]
    result = write(db, "preparation", _fill_versions(db, "preparation", preparation_data([item], lines=lines)))
    assert [line["reserved_quantity"] for line in result["lines"]] == ["0.2", "0.1"]
    assert [line["unmet_quantity"] for line in result["lines"]] == ["0", "0.1"]
    assert result["lines"][0]["locations"][1]["available_quantity"] == "0"
    assert stock.view(db, item)["reserved_quantity"] == "0.3"


def test_mixed_plan_rolls_back_all_steps(db):
    from consumable_assistant.chat import _fill_versions

    item = make_item(db, quantity=10)
    payload = _fill_versions(db, "mixed", {"operations": [
        {"kind": "stock", "payload": {"item_id": item, "action": "consume", "quantity": "4"}},
        {"kind": "stock", "payload": {"item_id": item, "action": "consume", "quantity": "7"}},
    ]})
    with pytest.raises(ValueError):
        write(db, "mixed", payload)
    assert stock.view(db, item)["ready_quantity"] == "10"
    assert db.execute("SELECT count(*) FROM stock_events").fetchone()[0] == 0


@pytest.mark.parametrize('stock_kind', ['stock', 'bulk'])
def test_mixed_purchase_receipt_cannot_duplicate_the_same_inbound(db, stock_kind):
    from consumable_assistant.chat import _fill_versions

    item = make_item(db, quantity=10)
    order = write(db, 'purchase', _fill_versions(db, 'purchase', {
        'action': 'order', 'item_id': item, 'quantity': '8', 'owner': '教师',
        'expected_at': '2026-12-01T12:00:00+08:00'}))['id']
    inbound = {'item_id': item, 'action': 'inbound', 'quantity': '3'}
    payload = _fill_versions(db, 'mixed', {'operations': [
        {'kind': 'purchase', 'payload': {'action': 'receive', 'order_id': order, 'quantity': '3'}},
        {'kind': stock_kind, 'payload': {'operations': [inbound]} if stock_kind == 'bulk' else inbound},
    ]})
    with pytest.raises(ValueError, match='采购到货登记已经增加实际库存'):
        write(db, 'mixed', payload)
    assert stock.view(db, item)['ready'] == '10'
    assert db.execute('SELECT received FROM purchase_orders WHERE id=?', (order,)).fetchone()[0] == '0'
    assert db.execute("SELECT count(*) FROM stock_events WHERE action IN ('purchase_receive','inbound')").fetchone()[0] == 0
    # A receipt itself includes inbound and remains one confirmed operation.
    write(db, 'purchase', _fill_versions(db, 'purchase', {'action': 'receive', 'order_id': order, 'quantity': '3'}))
    assert stock.view(db, item)['ready'] == '13'
    assert db.execute('SELECT received FROM purchase_orders WHERE id=?', (order,)).fetchone()[0] == '3'


def test_preparation_revision_preserves_history_and_releases_old_stock(db):
    from consumable_assistant.chat import _fill_versions

    item = make_item(db, quantity=5)
    original = write(db, "preparation", _fill_versions(db, "preparation", preparation_data([item])))
    old_order = original["purchase_draft_ids"][0]
    write(db, "purchase", _fill_versions(db, "purchase", {"action": "place", "order_id": old_order,
          "owner": "采购教师", "expected_at": "2026-11-30T12:00:00+08:00"}))
    revised = write(db, "preparation_update", _fill_versions(db, "preparation_update", {
        "preparation_id": original["id"], "action": "revise", "people": 3, "note": "人数改为三人"}))
    assert revised["lines"][0]["required_quantity"] == "5"
    assert revised["lines"][0]["reserved_quantity"] == "5"
    assert revised["schedules"][0]["status"] == "cancelled"
    assert revised["schedules"][0]["retired"] == 1
    assert revised["purchases"][0]["status"] == "ordered"
    assert stock.view(db, item)["reserved_quantity"] == "5"
    assert db.execute("SELECT count(*) FROM preparation_revisions").fetchone()[0] == 1
    replenished = write(db, "preparation_update", _fill_versions(db, "preparation_update", {
        "preparation_id": original["id"], "action": "replenish", "note": "检查准备结果"}))
    assert replenished["lines"][0]["unmet_quantity"] == "0"
    assert len(replenished["schedules"]) == 2
    write(db, "execute_schedule", _fill_versions(db, "execute_schedule", {
        "schedule_id": revised["schedules"][1]["id"], "borrower": "实验教师"}))
    with pytest.raises(ValueError, match="实际取用"):
        write(db, "preparation_update", _fill_versions(db, "preparation_update", {
            "preparation_id": original["id"], "action": "revise", "people": 1, "note": "修改人数"}))
    assert stock.view(db, item)["borrowed_quantity"] == "5"


def test_preparation_revision_preserves_original_calculation_units(db):
    from consumable_assistant.chat import _fill_versions

    item = make_item(db, quantity=2, unit="盒", spec="50片/盒")
    write(db, "metadata", {"item_id": item, "version": 1, "conversions": {"片": "0.02"}})
    payload = preparation_data([item], people=10, lines=[{"item_ids": [item], "action": "consume",
                                                      "per_person": "1", "unit": "片"}])
    original = write(db, "preparation", _fill_versions(db, "preparation", payload))
    assert original["lines"][0]["required_quantity"] == "0.2"
    revised = write(db, "preparation_update", _fill_versions(db, "preparation_update", {
        "preparation_id": original["id"], "action": "revise", "people": 20, "note": "增加人数"}))
    assert revised["lines"][0]["required_quantity"] == "0.4"
    assert stock.view(db, item)["reserved_quantity"] == "0.4"
