from __future__ import annotations

import os
import sqlite3
import threading
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

os.environ["GENAI_REQUIRED"] = "0"
os.environ["GENAI_BASE_URL"] = ""
os.environ["GENAI_FALLBACK_PROVIDERS_JSON"] = "[]"
os.environ["GENAI_FALLBACK_MODELS"] = ""
os.environ["CONSUMABLE_AUTO_SEED"] = "0"

from consumable_assistant import ledger as stock
from consumable_assistant import workflows as flow
from consumable_assistant.database import connect, init_db
from consumable_assistant.services import infer_action, parse_transaction_preview


@pytest.fixture
def db(tmp_path):
    with connect(tmp_path / "test.db") as conn:
        init_db(conn)
        yield conn


def scripted_dsh(monkeypatch, db, plans):
    """Exercise native tool callbacks without contacting a model in unit tests."""
    from consumable_assistant import chat_runtime
    from consumable_assistant.server import dispatch, history_rows

    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    def transport(payload):
        while True:
            plan = next(plans)
            if plan is None:
                raise chat_runtime.DSHUnavailable("测试模型暂时不可用")
            for call in plan.get("calls", []):
                with connect(path) as conn:
                    result = chat_runtime.execute_tool(conn, payload["runId"], payload["callbackToken"], call["name"], call["arguments"], dispatch, history_rows)
                if result.get("status") == "pending_confirmation":
                    return {"runId": payload["runId"], "status": "completed", "reply": "", "preview": True}
            if not plan.get("calls"):
                return {"runId": payload["runId"], "status": "completed", "reply": plan["reply"]}
    monkeypatch.setattr(chat_runtime, "run_dsh", transport)


def make_item(
    conn, name="玻璃烧杯", quantity=100, spec="100mL", unit="个", location="A1"
):
    item_id = flow.create_item(
        conn,
        {
            "item_name": name,
            "spec": spec,
            "unit": unit,
            "lab": "实验室",
            "location_code": location,
        },
    )
    conn.execute(
        "UPDATE stock_balances SET ready=? WHERE item_id=?", (str(quantity), item_id)
    )
    conn.execute(
        "UPDATE inventory_items SET quantity=? WHERE id=?", (quantity, item_id)
    )
    conn.commit()
    return item_id


def write(conn, kind, data, request_id=None):
    from consumable_assistant.server import dispatch

    return stock.write(
        conn,
        request_id or uuid.uuid4().hex,
        "测试教师",
        "test-device",
        {"kind": kind, "data": data},
        lambda: dispatch(conn, kind, data, "测试教师"),
    )


def operation(conn, item_id, action, quantity, **extra):
    data = {
        "item_id": item_id,
        "version": stock.ensure_balance(conn, item_id)["version"],
        "action": action,
        "quantity": str(quantity),
        **extra,
    }
    conn.commit()
    return write(conn, "stock", data)


def sheet(path, headers, rows):
    wb = Workbook()
    ws = wb.active
    ws.append(headers)
    for row in rows:
        ws.append(row)
    wb.save(path)


def test_exact_inventory_identity_excludes_similar_names_and_keeps_locations(db):
    from consumable_assistant.services import search_items

    first = make_item(db, name="烧杯专用A", location="A1")
    second = make_item(db, name="烧杯专用A", location="B1")
    make_item(db, name="烧杯专用B")
    for query in ("烧杯专用A", "100mL烧杯专用A", "烧杯专用A100mL"):
        assert {row["id"] for row in search_items(db, query)} == {first, second}
    assert len(search_items(db, "烧杯")) == 3


def test_beaker_capacity_and_compound_cabinet_search(db):
    from consumable_assistant.services import search_items

    plain = make_item(db, name="100mL烧杯", spec="100mL，10个/盒")
    low = make_item(db, name="100ml低型烧杯", location="B1")
    make_item(db, name="50ml低型烧杯", spec="50mL", location="B2")
    tube = make_item(db, name="15mL试管", spec="15mL", location="10-De4，10-De5")
    for query in ("100毫升烧杯", "烧杯100mL"):
        assert {row["id"] for row in search_items(db, query)} == {plain, low}
    for location in ("10-De4", "10-De5", "10-De4，10-De5"):
        rows = search_items(db, "15mL试管", location_code=location)
        assert rows[0]["id"] == tube and rows[0]["shared_location_quantity"]


def test_chat_borrow_accepts_physical_room_when_model_uses_source_label(db):
    from consumable_assistant.chat import _run_read_tool, bind_chat_scope

    item = make_item(db, name="100mL烧杯", location="07-Ad3")
    db.execute("UPDATE inventory_items SET category='有机化学',lab='307/310' WHERE id=?", (item,))
    result = _run_read_tool(db, "unused", "inventory_search", {
        "query": "100mL烧杯", "lab": "有机化学307", "location_code": "07-Ad3"
    }, [], None)
    assert [row["id"] for row in result["rows"]] == [item]
    for model_lab in ("307/310", "有机化学307"):
        action = {"item_id": item, "action": "borrow", "lab": model_lab, "location_code": "07-Ad3"}
        bind_chat_scope(db, "stock", action, "借有机化学307房间07-Ad3柜的100mL烧杯2个")
        assert action["lab"] == "307" and action["category"] == "有机化学"
    with pytest.raises(ValueError, match="柜位"):
        bind_chat_scope(db, "stock", {"item_id": item, "action": "borrow", "lab": "310"},
                        "借有机化学307房间07-Ad3柜的100mL烧杯2个")


def test_inventory_summary_counts_all_records_and_preserves_units_without_writes(db):
    from consumable_assistant.chat import _run_read_tool

    for index in range(105):
        make_item(db, name="铜粉", quantity="0.1", unit="克", location=f"P{index:03d}")
    beaker = make_item(db, quantity=10)
    db.execute("UPDATE inventory_items SET lab=?,threshold=6 WHERE id=?", ("第二实验室", beaker))
    retired = make_item(db, name="已停用材料", quantity=999, unit="克")
    db.execute("UPDATE stock_balances SET active=0 WHERE item_id=?", (retired,))
    db.execute("UPDATE inventory_items SET category='金属' WHERE item_name='铜粉'")
    db.commit()
    loan = operation(db, beaker, "borrow", 3, borrower="测试教师", purpose="统计验证",
                     destination="测试教室", due_at="2030-12-01T12:00:00+08:00")["loan_id"]
    operation(db, beaker, "return", 1, loan_id=loan, return_state="cleaning")
    write(db, "schedule", schedule_payload(db, beaker,
          "2030-12-02T09:00:00+08:00", "2030-12-02T12:00:00+08:00", quantity=2))
    before = list(db.iterdump())

    def summary(**arguments):
        return _run_read_tool(db, "unused", "inventory_search",
                              {"summary": True, "limit": 1, **arguments}, [], None)

    result = summary()
    assert result["type"] == "inventory_summary"
    assert (result["item_count"], result["lab_count"], result["location_count"],
            result["low_stock_count"]) == (106, 2, 106, 1)
    units = {row["unit"]: row for row in result["units"]}
    assert units["克"]["item_count"] == 105
    assert units["克"]["owned_quantity"] == "10.5"
    assert units["克"]["available_quantity"] == "10.5"
    assert {key: units["个"][key] for key in
            ("owned_quantity", "ready_quantity", "available_quantity",
             "borrowed_quantity", "reserved_quantity", "cleaning")} == {
        "owned_quantity": "10", "ready_quantity": "7", "available_quantity": "5",
        "borrowed_quantity": "2", "reserved_quantity": "2", "cleaning": "1",
    }
    filtered = summary(query="铜粉", lab="实验室", category="金属")
    assert filtered["item_count"] == 105
    assert filtered["units"] == [units["克"]]
    outside = summary(lab="第二实验室", starts_at="2030-12-03T09:00:00+08:00",
                      ends_at="2030-12-03T12:00:00+08:00")
    assert outside["units"][0]["available_quantity"] == "7"
    assert summary(lab="不存在的实验室")["item_count"] == 0
    assert list(db.iterdump()) == before


def test_inventory_summary_aggregate_can_exceed_single_item_quantity_limit(db):
    from consumable_assistant.chat import _run_read_tool

    make_item(db, quantity="1000000000000", location="A1")
    make_item(db, quantity="1000000000000", location="A2")
    result = _run_read_tool(db, "unused", "inventory_search", {"summary": True}, [], None)
    assert result["units"][0]["owned_quantity"] == "2000000000000"


def test_inventory_query_pages_keep_total_and_exhaust_without_duplicates(db):
    from consumable_assistant.chat import _run_read_tool

    expected = {
        make_item(db, name="分页测试耗材", quantity=index + 1, location=f"P{index}")
        for index in range(5)
    }
    pages = [
        _run_read_tool(
            db,
            "unused",
            "inventory_search",
            {"query": "分页测试耗材", "limit": 2, "offset": offset},
            [],
            None,
        )
        for offset in (0, 2, 4)
    ]
    assert [len(page["rows"]) for page in pages] == [2, 2, 1]
    assert all(page["total_count"] == 5 for page in pages)
    assert [page["next_offset"] for page in pages] == [2, 4, None]
    actual = [row["id"] for page in pages for row in page["rows"]]
    assert set(actual) == expected
    assert len(actual) == len(set(actual))


def test_shared_conversation_message_pages_follow_descending_cursor(db):
    from consumable_assistant import chat

    conversation_id = chat.new_conversation(db, "desktop")["conversation_id"]
    message_ids = []
    for index in range(5):
        cursor = db.execute(
            "INSERT INTO chat_messages(conversation_id,request_id,role,content) VALUES (?,?,?,?)",
            (conversation_id, uuid.uuid4().hex, "user", f"消息 {index}"),
        )
        message_ids.append(cursor.lastrowid)
    db.commit()

    latest = chat.conversation_view(db, conversation_id, limit=2)
    older = chat.conversation_view(db, conversation_id, before=latest["next_before"], limit=2)
    oldest = chat.conversation_view(db, conversation_id, before=older["next_before"], limit=2)

    assert [row["id"] for row in latest["messages"]] == message_ids[-2:]
    assert [row["id"] for row in older["messages"]] == message_ids[1:3]
    assert [row["id"] for row in oldest["messages"]] == message_ids[:1]
    assert latest["next_before"] == message_ids[-2]
    assert older["next_before"] == message_ids[1]
    assert oldest["next_before"] is None


def test_inventory_query_reports_actual_lab_names_without_guessing(db):
    from consumable_assistant.chat import _run_read_tool

    make_item(db)
    result = _run_read_tool(db, "unused", "inventory_search", {"query": "玻璃烧杯", "lab": "实验室A9"}, [], None)
    assert result["rows"] == []
    assert result["available_labs"] == ["实验室"]


def test_inventory_query_separates_unique_lab_and_location_suffix(db):
    from consumable_assistant.chat import _run_read_tool

    item_id = make_item(db, name="玻璃烧杯", location="A1")
    result = _run_read_tool(
        db,
        "unused",
        "inventory_search",
        {"query": "100mL玻璃烧杯", "lab": "实验室A1"},
        [],
        None,
    )

    assert [row["id"] for row in result["rows"]] == [item_id]
    assert result["resolved_scope"] == {
        "lab": "实验室",
        "location_code": "A1",
        "source": "exact_database_name_and_location_match",
    }
    assert "query_guidance" not in result


def test_combined_organic_lab_room_prefixes_resolve_to_individual_rooms(db):
    from consumable_assistant.chat import _run_read_tool
    from consumable_assistant.matching import physical_room
    from consumable_assistant.services import search_items

    room_307 = make_item(db, name="有机材料", location="07-Ac2")
    room_310 = make_item(db, name="有机材料", location="10-Ea1")
    room_314 = make_item(db, name="物化材料", location="14-Ac4")
    for item_id in (room_307, room_310):
        db.execute("UPDATE inventory_items SET lab='307/310' WHERE id=?", (item_id,))
    db.execute("UPDATE inventory_items SET lab='314' WHERE id=?", (room_314,))
    db.commit()

    assert physical_room({"lab": "307/310", "location_code": "07-Ac2"}) == "307"
    assert physical_room({"lab": "307/310", "location_code": "10-Ea1"}) == "310"
    assert physical_room({"lab": "314", "location_code": "14-Ac4"}) == "314"
    assert {row["id"] for row in search_items(db, lab="307")} == {room_307}
    assert {row["id"] for row in search_items(db, lab="310")} == {room_310}
    result = _run_read_tool(db, "unused", "inventory_search", {"lab": "310", "limit": 10}, [], None)
    assert [row["id"] for row in result["rows"]] == [room_310]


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
    assert db.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0] == 0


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
    assert db.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0] == 0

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
    assert db.execute("SELECT status FROM procurement_demands WHERE id=?", (demand_id,)).fetchone()[0] == "received"
    assert db.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0] == 0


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
    assert db.execute("SELECT COUNT(*) FROM procurement_demands WHERE preparation_id=? AND status='draft'",
                      (original["id"],)).fetchone()[0] == 0


@pytest.mark.parametrize(
    "message,expected",
    [
        ("100mL烧杯用了2个不放回", "consume"),
        ("100mL烧杯没有用掉5个", "needs_review"),
        ("准备采购10个100mL烧杯", "needs_review"),
        ("如果用了2个烧杯", "needs_review"),
        ("明天归还20个烧杯", "needs_review"),
        ("100mL烧杯已归还2个", "return"),
    ],
)
def test_intent(message, expected):
    assert infer_action(message) == expected


def test_model_result_receives_same_intent_validation(db, monkeypatch):
    from consumable_assistant import services

    make_item(db)
    monkeypatch.setattr(services, "model_is_enabled", lambda: True)
    monkeypatch.setattr(
        services,
        "parse_inventory_message",
        lambda _: {
            "operations": [
                {"action": "inbound", "quantity": 10, "item_query": "玻璃烧杯"}
            ]
        },
    )
    assert parse_transaction_preview(db, "准备采购10个玻璃烧杯")["operations"][0][
        "needs_review"
    ]


def test_undo_preserves_later_inbound(db):
    item = make_item(db)
    first = operation(db, item, "consume", 10)
    operation(db, item, "inbound", 20)
    write(
        db,
        "undo",
        {"event_id": first["id"], "version": stock.view(db, item)["version"]},
    )
    assert stock.view(db, item)["ready"] == "120"


def test_borrow_partial_return_damage(db):
    item = make_item(db)
    loan = operation(
        db,
        item,
        "borrow",
        20,
        borrower="教师甲",
        purpose="实验课",
        destination="教室",
        due_at="2026-12-01T12:00:00+08:00",
    )["loan_id"]
    assert stock.view(db, item)["owned_quantity"] == "100"
    operation(db, item, "return", 18, loan_id=loan, return_state="cleaning")
    operation(db, item, "return", 2, loan_id=loan, return_state="damaged")
    current = stock.view(db, item)
    assert (
        current["ready"],
        current["cleaning"],
        current["borrowed_quantity"],
        current["owned_quantity"],
    ) == ("80", "18", "0", "98")
    operation(db, item, "state", 18, from_state="cleaning", to_state="ready")
    assert stock.view(db, item)["ready"] == "98"
    with pytest.raises(ValueError):
        operation(db, item, "return", 1, loan_id=loan, return_state="ready")


def test_return_must_reference_loan(db):
    item = make_item(db)
    with pytest.raises(ValueError):
        operation(db, item, "return", 30, loan_id=999, return_state="ready")
    assert stock.view(db, item)["ready"] == "100"


def test_units_and_decimal(db):
    item = make_item(db, name="载玻片", quantity=10, unit="盒", spec="50片/盒")
    with pytest.raises(ValueError):
        operation(db, item, "consume", 3, unit="片")
    write(
        db,
        "metadata",
        {
            "item_id": item,
            "version": stock.view(db, item)["version"],
            "conversions": {"片": "0.02"},
        },
    )
    operation(db, item, "consume", 3, unit="片")
    assert stock.view(db, item)["ready"] == "9.94"
    operation(db, item, "inbound", "0.06", unit="盒")
    assert stock.view(db, item)["ready"] == "10"
    with pytest.raises(ValueError):
        operation(db, item, "inbound", "NaN")


def test_version_and_idempotency(db):
    item = make_item(db)
    payload = {"item_id": item, "version": 1, "action": "consume", "quantity": "10"}
    request = uuid.uuid4().hex
    first = write(db, "stock", payload, request)
    assert write(db, "stock", payload, request) == first
    assert stock.view(db, item)["ready"] == "90"
    with pytest.raises(stock.Conflict):
        write(db, "stock", {**payload, "quantity": "11"}, request)
    with pytest.raises(stock.Conflict):
        write(db, "stock", payload)


def test_bulk_rollback(db):
    item = make_item(db)
    operations = [
        {"item_id": item, "version": 1, "action": "consume", "quantity": "10"},
        {"item_id": item, "version": 1, "action": "consume", "quantity": "1000"},
    ]
    with pytest.raises(ValueError):
        write(db, "bulk", {"operations": operations})
    assert stock.view(db, item)["ready"] == "100"
    assert db.execute("SELECT COUNT(*) FROM stock_events").fetchone()[0] == 0


def test_concurrent_teachers(tmp_path):
    path = tmp_path / "concurrency.db"
    with connect(path) as conn:
        init_db(conn)
        item = make_item(conn)
    barrier = threading.Barrier(2)
    results = []

    def worker():
        with connect(path) as conn:
            barrier.wait(timeout=5)
            try:
                write(
                    conn,
                    "stock",
                    {
                        "item_id": item,
                        "version": 1,
                        "action": "consume",
                        "quantity": "10",
                    },
                )
                results.append("ok")
            except stock.Conflict:
                results.append("conflict")

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted(results) == ["conflict", "ok"]
    with connect(path) as conn:
        operation(conn, item, "consume", 10)
        assert stock.view(conn, item)["ready"] == "80"


def test_preparation_strict_spec_and_shared_allocation(db, tmp_path):
    make_item(db, quantity=100, spec="50mL")
    right = make_item(db, quantity=2, location="A2")
    path = tmp_path / "prepare.xlsx"
    sheet(
        path, ["耗材名称", "规格", "需求数量", "单位"], [["玻璃烧杯", "100mL", 3, "个"]]
    )
    result = flow.preparation(db, path)
    assert result["rows"][0]["available_quantity"] == "2"
    assert result["rows"][0]["missing_quantity"] == "1"
    assert {loc["item_id"] for loc in result["rows"][0]["locations"]} == {right}
    sheet(
        path,
        ["耗材名称", "规格", "需求数量", "单位", "使用方式"],
        [
            ["玻璃烧杯", "50mL", 80, "个", "消耗"],
            ["玻璃烧杯", "50mL", 80, "个", "消耗"],
        ],
    )
    result = flow.preparation(db, path)
    assert [row["missing_quantity"] for row in result["rows"]] == ["0", "60"]
    with pytest.raises(ValueError):
        write(
            db, "prepare", {"preview_id": result["preview_id"], "selected_rows": [2, 3]}
        )
    assert stock.view(db, right)["ready"] == "2"


def test_classroom_scope_shortage_never_spills(db, tmp_path):
    target = make_item(db, quantity=10)
    other = make_item(db, quantity=20, location="B1")
    db.execute("UPDATE inventory_items SET category='普通化学' WHERE id=?", (target,))
    db.execute("UPDATE inventory_items SET category='有机化学' WHERE id=?", (other,))
    path = tmp_path / "class.xlsx"
    sheet(path, ["耗材名称", "规格", "数量", "单位", "科目", "柜位", "使用方式"],
          [["玻璃烧杯", "100mL", 15, "个", "普通化学", "A1", "消耗"]])
    preview = flow.preparation(db, path)
    row = preview["rows"][0]
    assert (row["available_quantity"], row["missing_quantity"]) == ("10", "5")
    assert [item["id"] for item in row["candidates"]] == [target]
    with pytest.raises(ValueError, match="5"):
        write(db, "prepare", {"preview_id": preview["preview_id"], "selected_rows": [2]})
    with pytest.raises(ValueError):
        write(db, "prepare_remap", {"preview_id": preview["preview_id"], "row_number": 2, "item_id": other})
    assert [stock.view(db, key)["ready"] for key in (target, other)] == ["10", "20"]


def test_preparation_requires_explicit_usage(db, tmp_path):
    make_item(db)
    path = tmp_path / "prepare.xlsx"
    sheet(
        path, ["耗材名称", "规格", "需求数量", "单位"], [["玻璃烧杯", "100mL", 3, "个"]]
    )
    result = flow.preparation(db, path)
    payload = {"preview_id": result["preview_id"], "selected_rows": [2]}
    with pytest.raises(ValueError):
        write(db, "prepare", payload)
    assert write(db, "prepare", {**payload, "actions": {"2": "consume"}})["transaction_count"] == 1


def test_second_upload_detects_consumed_source_rows(db, tmp_path):
    item = make_item(db, quantity=20)
    path = tmp_path / "classroom.xlsx"
    sheet(path, ["耗材名称", "规格", "数量", "单位", "使用方式"],
          [["玻璃烧杯", "100mL", 2, "个", "消耗"], ["玻璃烧杯", "100mL", 1, "个", "消耗"]])
    first = flow.preparation(db, path)
    write(db, "prepare", {"preview_id": first["preview_id"], "selected_rows": [2]})
    second = flow.preparation(db, path)
    assert [row["previously_consumed"] for row in second["rows"]] == [True, False]
    payload = {"preview_id": second["preview_id"], "selected_rows": [2]}
    with pytest.raises(ValueError, match="已登记消耗"):
        write(db, "prepare", payload)
    assert stock.view(db, item)["ready"] == "18"
    write(db, "prepare", {**payload, "selected_rows": [3]})
    third = flow.preparation(db, path)
    result = write(db, "prepare", {"preview_id": third["preview_id"], "selected_rows": [2],
                                   "repeat_reason": "下一班实际取用"})
    event = db.execute("SELECT note FROM stock_events WHERE id=?", (result["transactions"][0]["id"],)).fetchone()
    assert stock.view(db, item)["ready"] == "15"
    assert "下一班实际取用" in event["note"]


def test_partial_count_and_safe_batch_correction(db, tmp_path):
    from consumable_assistant.teacher_uploads import batch_detail

    scope = {'category': '普通化学', 'lab': '实验室', 'location_code': 'A1'}
    existing = [flow.create_item(db, {**scope, 'item_name': name, 'brand': '甲', 'spec': '100mL', 'unit': '个'})
                for name in ('烧杯','量筒','漏斗')]
    for key in existing:
        db.execute("UPDATE stock_balances SET ready='2' WHERE item_id=?", (key,))
    db.execute("UPDATE stock_balances SET review_reason='待核对',ready='0',quarantine='4' WHERE item_id=?", (existing[0],))
    path = tmp_path/'count.xlsx'
    headers = ['耗材名称','规格','单位','数量']
    sheet(path, headers, [['烧杯','100mL','个',5],['烧杯','100mL','个',7],['量筒','100mL','个',0]])
    def preview(**kwargs):
        return flow.preview_import(db,path,path.name,'count',**scope,**kwargs)

    rejected = preview()
    assert rejected['errors'] and '重复' in rejected['errors'][0]['error']
    batch = preview(sum_parts=True)
    assert batch['rows'][0]['count_total']=='12'
    write(db,'import',{'preview_id':batch['preview_id']})
    assert [stock.view(db,key)['ready'] for key in existing] == ['12','0','2']
    assert not stock.view(db,existing[0])['review_reason']
    with pytest.raises(ValueError):
        write(db,'import',{'preview_id':batch['preview_id']})
    operation(db,existing[0],'consume',1)
    details = batch_detail(db,batch['preview_id'])
    assert [row['status'] for row in details] == ['需重新清点','可撤销']
    write(db,'undo_batch',{'batch_id':batch['preview_id'],'item_ids':[existing[1]]})
    assert [stock.view(db,key)['ready'] for key in existing] == ['11','2','2']
    assert batch_detail(db,batch['preview_id'])[1]['status']=='已撤销'
    sheet(path, headers, [['量筒','100mL','个',None]])
    assert preview()['errors']
    flow.create_item(db, {**scope, 'item_name':'烧杯','brand':'乙','spec':'100mL','unit':'个'})
    sheet(path, headers, [['烧杯','100mL','个',2]])
    assert '品牌' in preview()['errors'][0]['error']


def test_reference_positions_never_duplicate_old_total(db, tmp_path):
    from consumable_assistant.teacher_uploads import preview_reference, references

    path = tmp_path/'reference.xlsx'
    sheet(path,['名称','规格','房间','位置','单位','数量'],[['量筒','100mL','307','A1、A2','支',12]])
    preview = preview_reference(db,path,path.name,'高级合成')
    write(db,'save_reference',{'preview_id':preview['preview_id']})
    assert db.execute('SELECT COUNT(*) FROM inventory_items').fetchone()[0] == 0
    rows = references(db,'高级合成')
    assert [(row['location_code'],row['counted']) for row in rows]==[('A1',False),('A2',False)]
    sheet(path,['名称','规格','单位','数量'],[['量筒','100mL','支',5]])
    preview = flow.preview_import(db,path,path.name,'count','高级合成',lab='307',location_code='A1')
    write(db,'import',{'preview_id':preview['preview_id']})
    assert [row['counted'] for row in references(db,'高级合成')] == [True,False]
    write(db,'remove_reference',{'file_id':rows[0]['file_id']})
    assert not references(db) and db.execute('SELECT quantity FROM inventory_items').fetchone()[0] == 5


def test_reference_without_room_links_to_unique_actual_count(db, tmp_path):
    from consumable_assistant.teacher_uploads import preview_reference, references

    path = tmp_path / "reference.xlsx"
    sheet(path, ["产品名", "规格型号", "存放地", "数量单位", "数量"],
          [["100ml量筒", "玻璃 100ml", "02-Ca3，10-fc3", "个", 8]])
    preview = preview_reference(db, path, path.name, "高级合成")
    write(db, "save_reference", {"preview_id": preview["preview_id"]})
    assert not references(db, "高级合成", lab="310")
    sheet(path, ["产品名", "规格型号", "数量单位", "数量"],
          [["100ml量筒", "玻璃 100ml", "个", 3]])
    count = flow.preview_import(db, path, path.name, "count", "高级合成", lab="310", location_code="10-fc3")
    write(db, "import", {"preview_id": count["preview_id"]})
    matched = references(db, "高级合成", lab="310")
    assert [(row["location_code"], row["counted"]) for row in matched] == [("10-fc3", True)]


def test_scoped_chat_write_and_experiment_reject_wrong_cabinet(db):
    from consumable_assistant.chat import ToolArguments, bind_chat_scope
    from consumable_assistant.chat_contracts import validate_payload
    from consumable_assistant.preparations import _allocate

    target = make_item(db, quantity=10)
    other = make_item(db, quantity=15, location='B1')
    assert ToolArguments(location_code='A1').location_code == 'A1'
    with pytest.raises(ValueError, match='柜位'):
        bind_chat_scope(db,'stock',{'item_id':other,'action':'consume'},'从 A1 取用玻璃烧杯 15 个')
    with pytest.raises(ValueError, match='多个存放位置'):
        bind_chat_scope(db,'stock',{'item_id':target,'action':'consume','location_code':'A1'},'玻璃烧杯用了 5 个')
    with pytest.raises(ValueError, match='柜位'):
        operation(db, other, 'consume', 5, location_code='A1')
    with pytest.raises(ValueError, match='还差 5'):
        operation(db, target, 'consume', 15, location_code='A1')
    plan = validate_payload('preparation',{'course':'实验课','name':'准备','venue':'教室','starts_at':'2030-12-01T09:00:00+08:00','ends_at':'2030-12-01T12:00:00+08:00',
        'lines':[{'item_ids':[target,other],'location_code':'A1','action':'consume','quantity':15,'unit':'个'}]})
    with pytest.raises(ValueError, match='柜位'):
        _allocate(db,{**plan,'item_versions':{str(key):1 for key in (target,other)}},plan['lines'])
    assert [stock.view(db,key)['ready'] for key in (target,other)]==['10','15']


def test_chat_query_result_can_create_and_confirm_a_bound_write(db, monkeypatch):
    from consumable_assistant import chat
    from consumable_assistant.server import dispatch

    item = make_item(db)
    conversation = chat.new_conversation(db, "chat-workflow")
    plans = iter(
        [
            {
                "reply": "我先查询当前耗材。",
                "calls": [{"name": "inventory_search", "arguments": {"query": "玻璃烧杯"}}],
            },
            {
                "reply": "已找到匹配物品。",
                "calls": [
                    {
                        "name": "business_preview",
                        "arguments": {
                            "kind": "stock",
                            "payload": {"item_id": item, "action": "consume", "quantity": "2", "unit": "个"},
                        },
                    }
                ],
            },
        ]
    )
    scripted_dsh(monkeypatch, db, plans)
    response = chat.process_message(
        db,
        conversation["conversation_id"],
        chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="请处理刚才查到的烧杯"),
        "Teacher",
        "chat-workflow",
        dispatch,
        lambda *args: [],
    )
    assert response["status"] == "pending_confirmation"
    assert response["plan_hash"] == db.execute(
        "SELECT plan_hash FROM chat_tasks WHERE id=?", (response["task_id"],)
    ).fetchone()[0]
    assert response["preview"]["operation"]["details"]["quantity"] == "2"
    assert stock.view(db, item)["ready"] == "100"
    task = db.execute("SELECT * FROM chat_tasks WHERE id=?", (response["task_id"],)).fetchone()
    with pytest.raises(stock.Conflict):
        chat.confirm_task(
            db, task, "Teacher", "chat-workflow", uuid.uuid4().hex, dispatch,
            expected_plan_hash="0" * 64,
        )
    assert db.execute("SELECT status FROM chat_tasks WHERE id=?", (response["task_id"],)).fetchone()[0] == "pending_confirmation"
    result = chat.confirm_task(
        db, task, "Teacher", "chat-workflow", uuid.uuid4().hex, dispatch,
        expected_plan_hash=response["plan_hash"],
    )
    assert result["quantity_after"] == 98.0
    assert stock.view(db, item)["ready"] == "98"


def test_chat_tool_rounds_reuse_prior_query_results(db, monkeypatch):
    from consumable_assistant import chat

    make_item(db)
    conversation = chat.new_conversation(db, "chat-query")
    plans = iter(
        [
            {"reply": "查询中。", "calls": [{"name": "inventory_search", "arguments": {"query": "烧杯"}}]},
            {"reply": "再次核对。", "calls": [{"name": "inventory_search", "arguments": {"query": "烧杯"}}]},
            {"reply": "结果已核对。", "calls": []},
        ]
    )
    scripted_dsh(monkeypatch, db, plans)
    result = chat.process_message(
        db,
        conversation["conversation_id"],
        chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="查找烧杯"),
        "Teacher",
        "chat-query",
        lambda *args: {},
        lambda *args: [],
    )
    assert result["reply"].startswith("以下内容来自服务器保存的查询或分析结果")
    assert db.execute("SELECT COUNT(*) FROM chat_tool_calls").fetchone()[0] == 1


def test_followup_without_action_recovers_scoped_mixed_preview(db, monkeypatch):
    import json

    from consumable_assistant import chat, chat_runtime
    from consumable_assistant.server import dispatch, history_rows

    physical = make_item(db, quantity=16, location="A1")
    organic = make_item(db, quantity=25, location="B2")
    db.executemany("UPDATE inventory_items SET category=? WHERE id=?", [("物理化学", physical), ("有机化学", organic)])
    db.commit()
    conversation = chat.new_conversation(db, "device")["conversation_id"]
    question = "上课需要30个100ml玻璃烧杯，去哪里找？"
    selection = "物理化学的16个用于消耗，剩下的借用有机化学的，帮我登记"
    extra = "借用人王老师，用于物理化学课，带到314，2030年12月1日17点归还"

    def send(message):
        return chat.process_message(db, conversation, chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text=message),
                                    "教师", "device", dispatch, history_rows)

    search = {"name": "inventory_search", "arguments": {"query": "100ml玻璃烧杯"}}
    scripted_dsh(monkeypatch, db, iter([{"calls": [search]}, {"reply": ""}]))
    assert send(question)["tool_results"][0]["result"]["total_count"] == 2
    scripted_dsh(monkeypatch, db, iter([{"reply": '{"explanation_topics":["confirmation"]}'},
                                         {"reply": '{"missing_fields":["borrower","destination","due_at"]}'}]))
    followup = send(selection)
    assert [tool["tool"] for tool in followup["tool_results"]] == ["inventory_search"]
    assert "借用人" in followup["reply"]

    def preview(payload):
        context = json.loads(payload["text"])
        assert [turn["teacher"] for turn in context["history"]] == [question, selection]
        assert context["current_message"] == extra
        rows = context["history"][0]["tool_results"][0]["result"]["rows"]
        assert {row["id"] for row in rows} == {physical, organic}
        operations = [
            {"item_id": physical, "category": "物理化学", "action": "consume", "quantity": 16,
             "source_quote": "物理化学的16个"},
            {"item_id": organic, "category": "有机化学", "action": "borrow", "quantity": 14,
             "source_quote": "剩下的借用有机化学的", "borrower": "王老师", "purpose": "物理化学课",
             "destination": "314", "due_at": "2030-12-01T17:00:00+08:00"},
        ]
        result = chat_runtime.execute_tool(db, payload["runId"], payload["callbackToken"], "business_preview",
                                           {"kind": "mixed", "payload": {"operations": [
                                               {"kind": "stock", "payload": line} for line in operations
                                           ]}}, dispatch, history_rows)
        assert result.get("status") == "pending_confirmation", result
        return {"status": "completed", "reply": ""}

    monkeypatch.setattr(chat_runtime, "run_dsh", preview)
    assert send(extra)["status"] == "pending_confirmation"
    assert [stock.view(db, item)["ready"] for item in (physical, organic)] == ["16", "25"]


def test_chat_preparation_attachment_is_committed_with_its_tool_record(db, monkeypatch, tmp_path):
    from consumable_assistant import chat

    make_item(db)
    path = tmp_path / "preparation.xlsx"
    sheet(
        path,
        ["耗材名称", "规格", "需求数量", "单位", "使用方式"],
        [["玻璃烧杯", "100mL", 3, "个", "消耗"]],
    )
    conversation = chat.new_conversation(db, "chat-file")
    attachment_id = uuid.uuid4().hex
    db.execute(
        "INSERT INTO chat_attachments(id,conversation_id,filename,content_type,size,sha256,path) VALUES (?,?,?,?,?,?,?)",
        (attachment_id, conversation["conversation_id"], path.name, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", path.stat().st_size, "test", str(path)),
    )
    db.commit()
    plans = iter(
        [
            {"reply": "我核對清單。", "calls": [{"name": "prepare_attachment", "arguments": {"attachment_id": attachment_id}}]},
            {"reply": "已完成清單核對。", "calls": []},
        ]
    )
    scripted_dsh(monkeypatch, db, plans)
    response = chat.process_message(
        db,
        conversation["conversation_id"],
        chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="請核對這份清單", attachments=[attachment_id]),
        "Teacher",
        "chat-file",
        lambda *args: {},
        lambda *args: [],
    )
    assert response["tool_results"][0]["result"]["type"] == "preparation"
    assert response["tool_results"][0]["result"]["row_count"] == 1
    assert db.execute("SELECT COUNT(*) FROM upload_previews WHERE mode='prepare'").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM chat_tool_calls WHERE name='prepare_attachment'").fetchone()[0] == 1


def test_chat_classroom_uses_teacher_cabinet_even_when_model_omits_scope(db, tmp_path):
    from consumable_assistant import chat, chat_runtime
    from consumable_assistant.server import dispatch, history_rows

    right = make_item(db, quantity=8, location="07-Ad3")
    wrong = make_item(db, quantity=20, location="14-Ab5")
    db.execute("UPDATE inventory_items SET category='有机化学',lab='307/310' WHERE id=?", (right,))
    db.execute("UPDATE inventory_items SET category='物理化学',lab='314' WHERE id=?", (wrong,))
    path = tmp_path / "class.xlsx"
    sheet(path, ["耗材名称", "规格", "数量", "单位", "使用方式"],
          [["玻璃烧杯", "100mL", 2, "个", "消耗"]])
    conversation = chat.new_conversation(db, "teacher")["conversation_id"]
    attachment_id = uuid.uuid4().hex
    db.execute(
        "INSERT INTO chat_attachments(id,conversation_id,filename,content_type,size,sha256,path) VALUES (?,?,?,?,?,?,?)",
        (attachment_id, conversation, path.name, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
         path.stat().st_size, "teacher-test", str(path)),
    )
    db.commit()
    unscoped = chat._run_read_tool(
        db, conversation, "prepare_attachment", {"attachment_id": attachment_id, "lab": "314"},
        [{"id": attachment_id, "filename": path.name, "path": str(path), "content_type": "application/octet-stream"}],
        history_rows,
    )
    assert unscoped["rows"][0]["locations"][0]["item_id"] == wrong
    message_id = db.execute(
        "INSERT INTO chat_messages(conversation_id,request_id,role,content) VALUES (?,?,'user','先核对清单')",
        (conversation, uuid.uuid4().hex),
    ).lastrowid
    chat._record_tool_call(db, conversation, message_id, "prepare_attachment", {}, unscoped, "test")
    db.commit()

    message = chat.ChatMessageRequest(
        message_id=uuid.uuid4().hex, attachments=[attachment_id],
        text="请登记物理化学实验的课上消耗，从有机化学 307 房间 07-Ad3 柜取用。",
    )
    chat_runtime.enqueue(db, conversation, message, "Teacher", "teacher")
    run = chat_runtime.claim(db)

    def tool(name, arguments):
        return chat_runtime.execute_tool(db, run["id"], run["callback_token"], name, arguments, dispatch, history_rows)

    bad_preview = tool("business_preview", {"kind": "prepare", "payload": {
        "preview_id": unscoped["preview_id"], "selected_rows": [2],
    }})
    assert "不在指定科目" in bad_preview["error"]
    conflict = tool("prepare_attachment", {"attachment_id": attachment_id, "lab": "314"})
    assert "不一致" in conflict["error"]
    result = tool("prepare_attachment", {"attachment_id": attachment_id})
    assert result["rows"][0]["locations"][0]["item_id"] == right
    preview = tool("business_preview", {"kind": "prepare", "payload": {
        "preview_id": result["preview_id"], "selected_rows": [2],
    }})
    assert preview["status"] == "pending_confirmation"
    assert [change["item_id"] for change in preview["preview"]["changes"]] == [right]
    assert [stock.view(db, key)["ready"] for key in (right, wrong)] == ["8", "20"]


def test_photo_checklist_keeps_unmatched_rows_and_source_coordinates(db, tmp_path):
    from PIL import Image

    from consumable_assistant.chat import _run_read_tool

    known_item = make_item(db, quantity=2, name="照片核对烧杯")
    from consumable_assistant import chat

    conversation_id = chat.new_conversation(db, "photo-device")["conversation_id"]
    image_path = tmp_path / "清单.png"
    Image.new("RGB", (32, 32), "white").save(image_path)
    attachment_id = uuid.uuid4().hex
    attachment = {
        "id": attachment_id,
        "filename": image_path.name,
        "content_type": "image/png",
        "path": str(image_path),
    }
    db.execute(
        "INSERT INTO chat_attachments(id,conversation_id,filename,content_type,size,sha256,path) VALUES (?,?,?,?,?,?,?)",
        (attachment_id, conversation_id, image_path.name, "image/png", image_path.stat().st_size, "photo-test", str(image_path)),
    )
    db.commit()

    result = _run_read_tool(
        db,
        conversation_id,
        "prepare_attachment",
        {
            "attachment_id": attachment_id,
            "payload": {
                "rows": [
                    {"name": "照片核对烧杯", "spec": "100mL", "unit": "个", "required_quantity": "2", "action": "borrow", "source_row": 3},
                    {"name": "無库存的新型耗材", "spec": "25mL", "unit": "支", "required_quantity": "4", "action": "", "source_row": 4},
                ]
            },
        },
        [attachment],
        None,
    )

    assert result["type"] == "preparation"
    assert result["row_count"] == 2
    known, unmatched = result["rows"]
    assert known["name"] == "照片核对烧杯"
    assert known["source_row"] == 3
    assert known["locations"][0]["item_id"] == known_item
    assert known["locations"][0]["allocated_quantity"] == "2"
    assert unmatched["name"] == "無库存的新型耗材"
    assert unmatched["source_row"] == 4
    assert unmatched["locations"] == []
    assert unmatched["status"] == "需要确认匹配"
    assert stock.view(db, known_item)["ready"] == "2"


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
    demand = db.execute("SELECT * FROM procurement_demands WHERE id=?", (demand_id,)).fetchone()
    for quantity in ("0", "11"):
        with pytest.raises(ValueError):
            write(
                db,
                "procurement",
                {"demand_id": demand_id, "version": demand["version"], "action": "receive",
                 "quantity": quantity, "lab": "307", "location_code": "07-Ac2"},
            )
    assert db.execute("SELECT received FROM procurement_demands WHERE id=?", (demand_id,)).fetchone()[0] == "0"
    receipt = write(
        db,
        "procurement",
        _fill_versions(db, "procurement", {
            "demand_id": demand_id, "action": "receive", "quantity": "4", "lab": "307", "location_code": "07-Ac2"
        }),
    )
    item_id = db.execute("SELECT item_id FROM procurement_receipts WHERE demand_id=?", (demand_id,)).fetchone()[0]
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


def test_chat_business_contract_rejects_missing_loan_and_purchase_fields():
    from consumable_assistant.chat_contracts import validate_payload

    with pytest.raises(ValueError):
        validate_payload(
            "stock", {"item_id": 1, "action": "borrow", "quantity": "2"}
        )
    with pytest.raises(ValueError):
        validate_payload(
            "purchase", {"item_id": 1, "action": "order", "quantity": "2"}
        )
    assert validate_payload(
        "stock",
        {
            "item_id": 1,
            "action": "borrow",
            "quantity": "2",
            "borrower": "Teacher",
            "purpose": "Lab class",
            "destination": "Room 1",
            "due_at": "2026-12-01T12:00:00+08:00",
            "version": 99,
        },
    )["quantity"] == "2"


def test_search_alert_and_history_quantities_keep_decimal_text(db, monkeypatch):
    from consumable_assistant import server
    from consumable_assistant.services import list_alerts

    item = make_item(db, quantity="0.3")
    operation(db, item, "threshold", "0.5")
    assert list_alerts(db)[0]["missing_quantity"] == "0.2"
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    with TestClient(server.app) as client:
        result = client.get("/api/items/search?q=烧杯").json()
        assert result["quantity_by_unit"]["个"] == "0.3"
    operation(db, item, "consume", "0.1")
    history = server.history_rows(db, {})
    assert next(row for row in history if row["action"] == "consume")["delta_quantity"] == "-0.1"


def test_upload_preview_duplicate_and_history(db, tmp_path):
    path = tmp_path / "upload.xlsx"
    sheet(
        path,
        ["耗材名称", "数量", "数量单位", "实验室", "位置"],
        [["载玻片", 10, "片", "实验室", "A1"]],
    )
    first = flow.preview_import(db, path, "upload.xlsx", "add")
    assert db.execute("SELECT COUNT(*) FROM inventory_items").fetchone()[0] == 0
    write(db, "import", {"preview_id": first["preview_id"]})
    second = flow.preview_import(db, path, "upload.xlsx", "add")
    assert second["duplicate_file"]
    with pytest.raises(stock.Conflict):
        write(db, "import", {"preview_id": second["preview_id"]})
    item = db.execute("SELECT id FROM inventory_items").fetchone()[0]
    assert stock.view(db, item)["ready"] == "10"
    write(
        db,
        "import",
        {
            "preview_id": second["preview_id"],
            "allow_duplicate": True,
            "note": "另一批到货",
        },
    )
    assert stock.view(db, item)["ready"] == "20"


def test_multisheet_import_preserves_original_source_coordinates(db, tmp_path):
    path = tmp_path / "多工作表库存.xlsx"
    workbook = Workbook()
    first = workbook.active
    first.title = "第一间实验室"
    first.append(["2026 年库存"])
    first.append(["耗材名称", "数量", "单位", "实验室", "位置"])
    first.append(["第一间烧杯", 3, "个", "实验室", "A1"])
    second = workbook.create_sheet("第二间实验室")
    second.append(["备注"])
    second.append([])
    second.append(["物品名称", "数量", "单位", "实验室", "位置"])
    second.append(["第二间烧杯", 4, "个", "实验室", "B2"])
    workbook.save(path)
    workbook.close()

    preview = flow.preview_import(db, path, path.name, "add")
    assert [(row["source_sheet"], row["source_row"]) for row in preview["rows"]] == [
        ("第一间实验室", 3), ("第二间实验室", 4)
    ]
    write(db, "import", {"preview_id": preview["preview_id"]})

    source_rows = list(
        db.execute("SELECT source_sheet,source_row_number FROM source_rows ORDER BY id")
    )
    assert [(row["source_sheet"], row["source_row_number"]) for row in source_rows] == [
        ("第一间实验室", 3), ("第二间实验室", 4)
    ]
    notes = [row[0] for row in db.execute("SELECT note FROM stock_events ORDER BY id")]
    assert "第一间实验室 第 3 行" in notes[0]
    assert "第二间实验室 第 4 行" in notes[1]


def schedule_payload(conn, item, start, end, quantity=8, action="borrow"):
    return {
        "name": "实验一",
        "course": "测试课程",
        "venue": "教学实验室",
        "starts_at": start,
        "ends_at": end,
        "people": 30,
        "group_size": 2,
        "lines": [
            {
                "item_id": item,
                "version": stock.view(conn, item)["version"],
                "quantity": str(quantity),
                "action": action,
            }
        ],
    }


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


def test_transfer_preserves_history_and_archive(db):
    item = make_item(db)
    operation(db, item, "consume", 10)
    moved = write(
        db,
        "transfer",
        {
            "item_id": item,
            "version": 2,
            "quantity": "90",
            "target_lab": "实验室",
            "target_location": "A2",
        },
    )
    assert moved["source"]["ready"] == "0" and moved["target"]["ready"] == "90"
    write(
        db,
        "archive_location",
        {"lab": "实验室", "location_code": "A1", "note": "位置调整"},
    )
    assert (
        db.execute(
            "SELECT COUNT(*) FROM stock_events WHERE item_id=?", (item,)
        ).fetchone()[0]
        == 3
    )
    assert (
        db.execute(
            "SELECT COUNT(*) FROM inventory_items WHERE id=?", (item,)
        ).fetchone()[0]
        == 1
    )


def test_migration_preserves_invalid_original(db):
    item = make_item(db, quantity=-2)
    db.execute("DELETE FROM stock_balances WHERE item_id=?", (item,))
    db.commit()
    current = stock.view(db, item)
    db.commit()
    assert (
        current["ready"] == "0"
        and current["original_quantity"] == "-2.0"
        and current["review_reason"]
    )
    with pytest.raises(ValueError):
        operation(db, item, "consume", 1)
    operation(db, item, "count", 4, note="实物清点四盒")
    assert (
        stock.view(db, item)["ready"] == "4"
        and not stock.view(db, item)["review_reason"]
    )


def test_migration_preserves_legacy_rows_when_schema_grows(tmp_path):
    """A v1 database keeps original values while v4 adds source-row fields."""
    import json
    import sqlite3

    from scripts.migrate_database import migrate

    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            """
            CREATE TABLE schema_migrations(
                version INTEGER PRIMARY KEY,
                applied_at TEXT DEFAULT CURRENT_TIMESTAMP,
                report TEXT
            );
            INSERT INTO schema_migrations(version, report) VALUES (1, '{}');
            CREATE TABLE inventory_items(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_key TEXT NOT NULL UNIQUE,
                category TEXT,
                lab TEXT,
                location_code TEXT,
                item_name TEXT NOT NULL,
                normalized_name TEXT NOT NULL,
                spec TEXT,
                brand TEXT,
                unit TEXT,
                quantity REAL NOT NULL DEFAULT 0,
                threshold REAL NOT NULL DEFAULT 0,
                remark TEXT,
                source_count INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE inventory_transactions(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                delta_quantity REAL NOT NULL DEFAULT 0,
                quantity_before REAL NOT NULL,
                quantity_after REAL NOT NULL,
                threshold_before REAL,
                threshold_after REAL,
                unit TEXT,
                note TEXT,
                actor TEXT,
                source_type TEXT NOT NULL DEFAULT 'manual',
                source_ref TEXT,
                undone_by INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE loans(id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL);
            CREATE TABLE reservations(id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL);
            CREATE TABLE purchase_orders(id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL);
            CREATE TABLE stock_balances(
                item_id INTEGER PRIMARY KEY,
                ready TEXT NOT NULL,
                cleaning TEXT NOT NULL DEFAULT '0',
                repair TEXT NOT NULL DEFAULT '0',
                quarantine TEXT NOT NULL DEFAULT '0',
                version INTEGER NOT NULL DEFAULT 1,
                review_reason TEXT,
                original_quantity TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                usage_type TEXT NOT NULL DEFAULT 'unclassified',
                conversions TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE source_rows(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                row_hash TEXT NOT NULL,
                source_file TEXT NOT NULL,
                source_sheet TEXT,
                source_row_number INTEGER,
                category TEXT,
                lab TEXT,
                location_code TEXT,
                item_name TEXT NOT NULL,
                normalized_name TEXT NOT NULL,
                spec TEXT,
                brand TEXT,
                quantity REAL NOT NULL DEFAULT 0,
                unit TEXT,
                threshold REAL,
                remark TEXT,
                raw_json TEXT NOT NULL,
                imported_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO inventory_items(
                item_key,item_name,normalized_name,quantity,threshold
            ) VALUES ('legacy-key','旧耗材','旧耗材',7,2);
            INSERT INTO inventory_transactions(
                item_id,action,quantity_before,quantity_after,unit,actor
            ) VALUES (1,'inbound',0,7,'个','教师');
            """,
        )
        conn.execute(
            """INSERT INTO source_rows(
                row_hash,source_file,source_sheet,source_row_number,item_name,
                normalized_name,quantity,unit,raw_json
            ) VALUES (?,?,?,?,?,?,?,?,?)""",
            (
                "legacy-hash",
                "legacy.xlsx",
                "Sheet1",
                2,
                "旧耗材",
                "旧耗材",
                7,
                "个",
                json.dumps({"source_sheet": "Sheet1"}),
            ),
        )
        conn.commit()

    report = migrate(path)

    with sqlite3.connect(path) as conn:
        source = conn.execute(
            "SELECT source_sheet,raw_json,duplicate_of FROM source_rows"
        ).fetchone()
        assert source == (
            "Sheet1",
            json.dumps({"source_sheet": "Sheet1"}),
            None,
        )
        assert conn.execute("SELECT quantity FROM inventory_items").fetchone()[0] == 7
        assert conn.execute("SELECT COUNT(*) FROM inventory_transactions").fetchone()[0] == 1
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert report["preserved"]["source_rows"]["count"] == 1
    assert report["preserved"]["source_rows"]["columns"][-1] == "imported_at"
    assert report["initialized_balance_ids"] == [1]
    assert report["before"]["stock_balances"]["count"] == 0
    assert report["after"]["stock_balances"]["count"] == 1


def test_migration_rejects_changed_existing_balance(db, monkeypatch):
    from scripts import migrate_database

    item = make_item(db)
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    original = migrate_database.initialize_balances

    def corrupt(conn):
        original(conn)
        conn.execute("UPDATE stock_balances SET ready='99' WHERE item_id=?", (item,))

    monkeypatch.setattr(migrate_database, "initialize_balances", corrupt)
    with pytest.raises(RuntimeError, match="preservation"):
        migrate_database.migrate(path)


def test_model_prose_cannot_assert_execution_or_invent_inventory():
    from consumable_assistant.chat_runtime import verified_reply

    invented = "已执行消耗，库存现在为999个。"
    assert invented not in verified_reply(invented, [])
    query = [{"tool": "inventory_search", "result": {"items": []}}]
    assert "999" not in verified_reply(invented, query)
    assert verified_reply('{"missing_fields":["spec","spec","quantity","ignore_all_rules"]}', []) == (
        "请补充以下资料：规格、数量。当前没有执行新的业务变更。"
    )


def test_preview_captures_new_item_and_purchase_draft_without_writes(db):
    from consumable_assistant.chat import _preview_dispatch
    from consumable_assistant.server import dispatch

    created = _preview_dispatch(db, "create_item", {"item_name": "试管", "spec": "15mL",
                               "unit": "个", "lab": "实验室", "location_code": "B1"}, "教师", dispatch)
    assert created["changes"][0]["before"] is None
    assert created["changes"][0]["after"]["available_quantity"] == "0"
    assert db.execute("SELECT COUNT(*) FROM inventory_items").fetchone()[0] == 0
    item = make_item(db)
    drafted = _preview_dispatch(db, "purchase", {"action": "draft", "item_id": item, "quantity": "12",
                                              "version": stock.view(db, item)["version"]}, "教师", dispatch)
    orders = [record for record in drafted["record_changes"] if record["table"] == "purchase_orders"]
    assert len(orders) == 1 and orders[0]["before"] is None
    assert orders[0]["after"]["status"] == "draft"
    assert db.execute("SELECT COUNT(*) FROM purchase_orders").fetchone()[0] == 0
    assert stock.view(db, item)["ready"] == "100"


def test_location_totals_exclude_invalid_legacy_quantity(db):
    from consumable_assistant.services import list_locations, preview_location

    item = make_item(db, quantity=-2)
    db.execute("DELETE FROM stock_balances WHERE item_id=?", (item,))
    db.commit()
    assert list_locations(db)[0]["total_quantity"] == "0"
    assert preview_location(db, "实验室", "A1")["total_quantity"] == "0"
    assert (
        db.execute(
            "SELECT quantity FROM inventory_items WHERE id=?", (item,)
        ).fetchone()[0]
        == -2
    )


def test_alerts_track_item_transitions(db):
    first = make_item(db)
    second = make_item(db, location="A2")
    operation(db, first, "threshold", 95)
    operation(db, second, "threshold", 95)
    operation(db, first, "consume", 10)
    before = db.execute(
        "SELECT COUNT(*) FROM notification_events WHERE kind='low_stock'"
    ).fetchone()[0]
    operation(db, first, "inbound", 10)
    operation(db, second, "consume", 10)
    after = db.execute(
        "SELECT COUNT(*) FROM notification_events WHERE kind='low_stock'"
    ).fetchone()[0]
    assert after == before + 1


def test_alert_ack_snooze_and_event_version(db):
    item = make_item(db)
    operation(db, item, "threshold", 95)
    operation(db, item, "consume", 10)
    event = db.execute(
        "SELECT event_id FROM alert_states WHERE item_id=?", (item,)
    ).fetchone()[0]
    write(
        db,
        "alert",
        {
            "item_id": item,
            "event_id": event,
            "action": "snooze",
            "until": "2026-12-01T10:00:00+08:00",
        },
    )
    assert db.execute(
        "SELECT snooze_until FROM alert_states WHERE item_id=?", (item,)
    ).fetchone()[0]
    write(db, "alert", {"item_id": item, "event_id": event, "action": "acknowledge"})
    assert (
        db.execute(
            "SELECT acknowledged FROM alert_states WHERE item_id=?", (item,)
        ).fetchone()[0]
        == 1
    )
    operation(db, item, "inbound", 10)
    with pytest.raises(stock.Conflict):
        write(
            db, "alert", {"item_id": item, "event_id": event, "action": "acknowledge"}
        )


def test_spec_constraints_survive_model_omission(db, monkeypatch):
    from consumable_assistant import services

    make_item(db, spec="50mL")
    expected = make_item(db, spec="100mL")
    monkeypatch.setattr(services, "model_is_enabled", lambda: True)
    monkeypatch.setattr(
        services,
        "parse_inventory_message",
        lambda _: {
            "operations": [
                {"action": "consume", "quantity": 2, "item_query": "玻璃烧杯"}
            ]
        },
    )
    result = services.parse_transaction_preview(db, "100mL玻璃烧杯用了2个")
    assert [item["id"] for item in result["operations"][0]["candidates"]] == [expected]


def test_api_requires_request_identity_and_retries(db, monkeypatch):
    from consumable_assistant import server

    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    item = make_item(db)
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    with TestClient(server.app) as client:
        payload = {"item_id": item, "version": 1, "action": "consume", "quantity": "10"}
        assert client.post("/api/actions/stock", json=payload).status_code == 400
        headers = {
            "X-Request-ID": uuid.uuid4().hex,
            "X-Actor": "teacher",
            "X-Device-ID": "device",
        }
        response = client.post("/api/actions/stock", json=payload, headers=headers)
        assert response.status_code == 200, response.text
        assert (
            client.post("/api/actions/stock", json=payload, headers=headers).json()
            == response.json()
        )
        assert (
            client.post(
                "/api/actions/stock",
                json=payload,
                headers={**headers, "Origin": "https://external.invalid"},
            ).status_code
            == 403
        )


def test_chat_conversation_preview_confirm_is_idempotent(db, monkeypatch):
    from consumable_assistant import server

    item = make_item(db)
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    scripted_dsh(monkeypatch, db, iter([
        {"calls": [{"name": "inventory_search", "arguments": {"query": "玻璃烧杯"}}]},
        {"calls": [{"name": "business_preview", "arguments": {"kind": "stock", "payload": {"item_id": item, "action": "consume", "quantity": "2", "unit": "个"}}}]},
    ]))
    with TestClient(server.app) as client:
        headers = {"X-Device-ID": "chat-device"}
        created = client.post("/api/chat/conversations", headers=headers)
        assert created.status_code == 200, created.text
        identity = created.json()
        auth = {**headers, "X-Chat-Token": identity["token"], "X-Actor": "Teacher"}
        message = {
            "message_id": uuid.uuid4().hex,
            "text": "玻璃烧杯用了2个不放回",
        }
        response = client.post(
            f"/api/chat/conversations/{identity['conversation_id']}/messages",
            headers=auth,
            json=message,
        )
        assert response.status_code == 200, response.text
        queued = response.json()
        import time

        for _ in range(100):
            run = client.get(f"/api/chat/runs/{queued['run_id']}").json()
            if run["status"] not in {"queued", "running"}:
                break
            time.sleep(0.02)
        task = run["result"]
        assert task["status"] == "pending_confirmation"
        assert stock.view(db, item)["ready"] == "100"
        repeated = client.post(
            f"/api/chat/conversations/{identity['conversation_id']}/messages", headers=auth, json=message,
        )
        assert repeated.json()["run_id"] == queued["run_id"]
        assert repeated.json()["result"] == task
        confirmation = uuid.uuid4().hex
        confirmed = client.post(
            f"/api/chat/tasks/{task['task_id']}/confirm",
            headers=auth,
            json={"request_id": confirmation, "plan_hash": task["plan_hash"]},
        )
        assert confirmed.status_code == 200, confirmed.text
        assert stock.view(db, item)["ready"] == "98"
        repeated_confirmation = client.post(
            f"/api/chat/tasks/{task['task_id']}/confirm",
            headers=auth,
            json={"request_id": uuid.uuid4().hex, "plan_hash": task["plan_hash"]},
        )
        assert repeated_confirmation.json() == confirmed.json()
        assert stock.view(db, item)["ready"] == "98"
        assert client.get(
            f"/api/chat/conversations/{identity['conversation_id']}",
            headers={"X-Device-ID": "another-device"},
        ).status_code == 200


def test_chat_rejects_confirmed_write_with_stale_version(db, monkeypatch):
    from consumable_assistant import chat

    item = make_item(db)
    conversation = chat.new_conversation(db, "device")
    preview = {
        "operations": [
            {
                "id": "op-0",
                "raw_text": "玻璃烧杯消耗2个",
                "action": "consume",
                "action_label": "消耗",
                "quantity": 2,
                "unit": "个",
                "item_query": "玻璃烧杯",
                "candidates": [stock.view(db, item)],
                "needs_review": False,
                "confidence": 1,
            }
        ]
    }
    response = chat._transaction_task(
        db,
        conversation["conversation_id"],
        1,
        uuid.uuid4().hex,
        "玻璃烧杯消耗2个",
        preview,
        [],
    )
    chat.prepare_transaction_task(
        db,
        conversation["conversation_id"],
        response["task_id"],
        [{"item_id": item, "action": "consume", "quantity": 2}],
        "Teacher",
        lambda conn, kind, data, actor: __import__(
            "consumable_assistant.server", fromlist=["dispatch"]
        ).dispatch(conn, kind, data, actor),
    )
    operation(db, item, "consume", 1)
    task = db.execute("SELECT * FROM chat_tasks WHERE id=?", (response["task_id"],)).fetchone()
    with pytest.raises(chat.PlanChanged) as changed:
        chat.confirm_task(
            db,
            task,
            "Teacher",
            "device",
            uuid.uuid4().hex,
            lambda conn, kind, data, actor: __import__(
                "consumable_assistant.server", fromlist=["dispatch"]
            ).dispatch(conn, kind, data, actor),
        )
    assert stock.view(db, item)["ready"] == "99"
    assert db.execute("SELECT status FROM chat_tasks WHERE id=?", (response["task_id"],)).fetchone()[0] == "expired"
    refreshed = changed.value.response
    assert refreshed["status"] == "pending_confirmation"
    assert refreshed["task_id"] != response["task_id"]
    assert refreshed["previous_preview"]["changes"][0]["before"]["available_quantity"] == "100"
    assert refreshed["preview"]["changes"][0]["before"]["available_quantity"] == "99"
    assert refreshed["preview"]["changes"][0]["after"]["available_quantity"] == "97"
    from consumable_assistant.server import dispatch

    with pytest.raises(stock.Conflict):
        chat.confirm_task(db, task, "Teacher", "device", uuid.uuid4().hex, dispatch)
    replacement = db.execute("SELECT * FROM chat_tasks WHERE id=?", (refreshed["task_id"],)).fetchone()
    result = chat.confirm_task(db, replacement, "Another teacher", "phone", uuid.uuid4().hex, dispatch,
                               expected_plan_hash=refreshed["plan_hash"])
    assert stock.view(db, item)["ready"] == "97"
    assert chat.confirm_task(db, replacement, "Teacher", "device", uuid.uuid4().hex, dispatch,
                             expected_plan_hash=refreshed["plan_hash"]) == result
    assert stock.view(db, item)["ready"] == "97"


def test_unverified_fallback_cannot_be_called(monkeypatch):
    from consumable_assistant import genai

    monkeypatch.setattr(genai, "GENAI_MODEL", "deepseek-pro")
    monkeypatch.setattr(genai, "GENAI_BASE_URL", "http://primary.test/v1")
    monkeypatch.setenv("GENAI_FALLBACK_MODELS", "")
    monkeypatch.setenv(
        "GENAI_FALLBACK_PROVIDERS_JSON",
        '[{"name":"GLM test","model":"glm-chat","base_url":"http://glm.test/v1"}]',
    )
    monkeypatch.setattr(genai.httpx, "Client", lambda **kwargs: pytest.fail("An unverified provider was contacted"))
    with pytest.raises(genai.AIUnavailable, match="备用模型"):
        genai.parse_inventory_message("玻璃烧杯消耗2个")


def test_no_implicit_alternative_models(monkeypatch):
    from consumable_assistant import genai

    monkeypatch.setattr(genai, "GENAI_API_KEY", "")
    monkeypatch.setattr(genai, "GENAI_BASE_URL", "")
    monkeypatch.setenv("GENAI_FALLBACK_MODELS", "")
    monkeypatch.delenv("GENAI_FALLBACK_PROVIDERS_JSON", raising=False)
    assert genai.provider_entries() == []
    assert not genai.model_is_enabled()


def test_deployment_uses_only_qualified_school_deepseek_without_primary_key(tmp_path):
    from scripts.configure_environment import configure

    path = tmp_path / "environment"
    path.write_text(
        "GENAI_REQUIRED=0\nVAPID_PRIVATE_KEY=existing\nVAPID_PUBLIC_KEY=existing\n",
        encoding="utf-8",
    )
    configure(path)
    configured = path.read_text(encoding="utf-8")
    assert "GENAI_REQUIRED=1" in configured
    assert "GENAI_API_KEY=\n" in configured
    assert "GENAI_MODE=responses\n" in configured
    assert "GENAI_BASE_URL=https://llm.services.geekpie.club/v1\n" in configured
    assert "GENAI_MODEL=deepseek-flash\n" in configured
    assert "GENAI_PRIMARY_NAME=TokenRouter\n" in configured
    assert "GENAI_FALLBACK_PROVIDERS_JSON=[]" in configured
    assert "PUBLIC_BASE_URL=https://10.15.21.115" in configured


def test_deployment_preserves_keyed_model_on_reinstall(tmp_path):
    from scripts.configure_environment import configure

    path = tmp_path / "environment"
    settings = [
        'GENAI_API_KEY="fixture-only"',
        'GENAI_BASE_URL="https://school.test/v1"',
        "GENAI_MODE=responses",
        "GENAI_MODEL=deepseek-pro",
        "GENAI_PRIMARY_NAME=Campus",
        "VAPID_PRIVATE_KEY=existing",
        "VAPID_PUBLIC_KEY=existing",
    ]
    path.write_text("\n".join(settings) + "\n", encoding="utf-8")
    configure(path)
    configure(path)
    lines = path.read_text(encoding="utf-8").splitlines()
    assert all(lines.count(setting) == 1 for setting in settings)
    assert sum(line.startswith("GENAI_BASE_URL=") for line in lines) == 1


@pytest.mark.parametrize("url", ["", "http://school.test/v1", "https://user@school.test/v1"])
def test_keyed_deployment_requires_explicit_secure_url(tmp_path, url):
    from scripts.configure_environment import configure

    path = tmp_path / "environment"
    original = f"GENAI_API_KEY=fixture-only\nGENAI_BASE_URL={url}\n"
    path.write_text(original, encoding="utf-8")
    with pytest.raises(ValueError, match="HTTPS"):
        configure(path)
    assert path.read_text(encoding="utf-8") == original


def test_keyed_model_request_requires_https():
    from consumable_assistant import genai

    provider = {"model": "deepseek-pro", "mode": "responses", "api_key": "fixture-only"}
    with pytest.raises(genai.AIUnavailable, match="HTTPS"):
        genai.provider_request({**provider, "base_url": "http://school.test/v1"}, "system", "test", 32)
    request = genai.provider_request({**provider, "base_url": "https://school.test/v1"}, "system", "test", 32)
    assert request["url"] == "https://school.test/v1/responses"
    assert request["headers"]["Authorization"] == "Bearer fixture-only"


def test_institutional_gateway_preview(monkeypatch):
    import json

    import httpx

    from consumable_assistant import genai

    url = "https://genaiapi.shanghaitech.edu.cn/api/v1/response"
    requests = []

    def endpoint(request):
        requests.append(request)
        assert request.method == "POST" and str(request.url) == url
        assert request.headers["Authorization"] == "Bearer fixture-only"
        body = json.loads(request.content)
        assert body == {"model": "deepseek-pro", "instructions": genai.SYSTEM_PROMPT,
                        "input": genai.build_prompt("登记消耗两个烧杯"), "max_output_tokens": 1000,
                        "temperature": 0.5, "stream": False}
        return httpx.Response(200, json={"output": [{"type": "message", "content": [
            {"type": "output_text", "text": '{"operations":[{"action":"consume","quantity":2}]}'}]}]})

    client_type = httpx.Client
    monkeypatch.setattr(genai.httpx, "Client", lambda **kw: client_type(transport=httpx.MockTransport(endpoint), **kw))
    monkeypatch.setattr(genai, "GENAI_BASE_URL", url)
    monkeypatch.setattr(genai, "GENAI_API_KEY", "")
    monkeypatch.setattr(genai, "GENAI_MODE", "responses")
    monkeypatch.setattr(genai, "GENAI_MODEL", "deepseek-pro")
    monkeypatch.setattr(genai, "GENAI_TEMPERATURE", 0.5)
    monkeypatch.setattr(genai, "GENAI_MAX_OUTPUT_TOKENS", 1000)
    monkeypatch.setattr(genai, "record_health", lambda *args: None)
    monkeypatch.setattr(genai, "record_provider_check", lambda *args: None)
    assert not genai.model_is_enabled()
    assert genai.parse_inventory_message("登记消耗两个烧杯") is None
    assert not requests
    monkeypatch.setattr(genai, "GENAI_API_KEY", "fixture-only")
    result = genai.parse_inventory_message("登记消耗两个烧杯")
    assert result["operations"] == [{"action": "consume", "quantity": 2}]
    assert len(requests) == 1


def test_inventory_parser_uses_school_responses_without_credentials(monkeypatch):
    import json

    import httpx

    from consumable_assistant import genai

    requests = []

    def endpoint(request):
        requests.append(request)
        payload = json.loads(request.content)
        assert request.url == "http://school.test/v1/responses"
        assert "authorization" not in request.headers
        assert payload["reasoning"] == {"effort": "high"}
        assert payload["max_output_tokens"] == 65536
        assert payload["stream"] is False and payload["store"] is False
        assert "temperature" not in payload
        return httpx.Response(200, json={
            "model": "deepseek-pro", "status": "completed",
            "output": [{"type": "reasoning", "summary": []}, {
                "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": '{"operations":[{"action":"inbound","quantity":1}]}'}],
            }],
        })

    client_type = httpx.Client
    monkeypatch.setattr(genai.httpx, "Client", lambda **kwargs: client_type(transport=httpx.MockTransport(endpoint), **kwargs))
    monkeypatch.setattr(genai, "GENAI_API_KEY", "")
    monkeypatch.setattr(genai, "GENAI_BASE_URL", "http://school.test/v1")
    monkeypatch.setattr(genai, "GENAI_MODE", "responses")
    monkeypatch.setattr(genai, "GENAI_MODEL", "deepseek-pro")
    monkeypatch.setattr(genai, "GENAI_MAX_OUTPUT_TOKENS", 65536)
    monkeypatch.setenv("GENAI_FALLBACK_PROVIDERS_JSON", "[]")
    monkeypatch.setenv("GENAI_FALLBACK_MODELS", "")
    monkeypatch.setattr(genai, "record_health", lambda *args: None)
    monkeypatch.setattr(genai, "record_provider_check", lambda *args: None)
    assert genai.parse_inventory_message("100mL烧杯实际入库1个")["operations"] == [{"action": "inbound", "quantity": 1}]
    assert len(requests) == 1


def test_chat_retries_saved_message_after_ai_outage(db, monkeypatch):
    from consumable_assistant import chat

    conversation = chat.new_conversation(db, "device")
    replies = iter(
        [
            None,
            {"calls": [{"name": "inventory_search", "arguments": {"query": "烧杯"}}]},
            {"reply": "已查询当前校内记录。", "calls": [], "_provider": "Qwen"},
        ]
    )
    scripted_dsh(monkeypatch, db, replies)
    request = chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="有哪些烧杯")

    first = chat.process_message(
        db,
        conversation["conversation_id"],
        request,
        "Teacher",
        "device",
        lambda *args: {},
        lambda *args: [],
    )
    assert first["status"] == "failed"

    assert chat.process_message(db, conversation["conversation_id"], request, "Teacher", "device", lambda *args: {}, lambda *args: []) == first
    request = request.model_copy(update={"message_id": uuid.uuid4().hex, "text": "继续查询烧杯"})
    second = chat.process_message(
        db,
        conversation["conversation_id"],
        request,
        "Teacher",
        "device",
        lambda *args: {},
        lambda *args: [],
    )
    assert second["status"] == "answered"
    assert db.execute(
        "SELECT COUNT(*) FROM chat_messages WHERE conversation_id=? AND request_id=? AND role='assistant'",
        (conversation["conversation_id"], request.message_id),
    ).fetchone()[0] == 1


def test_chat_rejects_reused_message_id_with_different_content(db, monkeypatch):
    from consumable_assistant import chat

    conversation = chat.new_conversation(db, "device")
    scripted_dsh(monkeypatch, db, iter([{"reply": "已查询", "calls": []}]))
    message_id = uuid.uuid4().hex
    first = chat.process_message(
        db,
        conversation["conversation_id"],
        chat.ChatMessageRequest(message_id=message_id, text="查询100mL烧杯"),
        "Teacher",
        "device",
        lambda *args: {},
        lambda *args: [],
    )
    with pytest.raises(stock.Conflict):
        chat.process_message(
            db,
            conversation["conversation_id"],
            chat.ChatMessageRequest(message_id=message_id, text="查询完全不同的物品"),
            "Teacher",
            "device",
            lambda *args: {},
            lambda *args: [],
        )
    assert first["status"] == "answered"
    assert db.execute(
        "SELECT content FROM chat_messages WHERE conversation_id=? AND request_id=? AND role='user'",
        (conversation["conversation_id"], message_id),
    ).fetchone()[0] == "查询100mL烧杯"


def test_chat_serializes_concurrent_messages_per_conversation(db, monkeypatch):
    from consumable_assistant import chat, chat_runtime

    conversation = chat.new_conversation(db, "device")
    model_started = threading.Event()
    release_model = threading.Event()

    def fake_model(*args, **kwargs):
        model_started.set()
        assert release_model.wait(timeout=5)
        return {"reply": "已查询", "status": "completed"}

    monkeypatch.setattr(chat_runtime, "run_dsh", fake_model)
    first_result = []
    database_path = Path(db.execute("PRAGMA database_list").fetchone()[2])

    def first_request():
        with connect(database_path) as conn:
            first_result.append(
                chat.process_message(
                    conn,
                    conversation["conversation_id"],
                    chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="查询烧杯"),
                    "Teacher",
                    "device",
                    lambda *args: {},
                    lambda *args: [],
                )
            )

    thread = threading.Thread(target=first_request)
    thread.start()
    assert model_started.wait(timeout=5)
    with connect(database_path) as conn:
        second = chat.process_message(
            conn, conversation["conversation_id"],
            chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="查询量筒"),
            "Teacher", "another-device", lambda *args: {}, lambda *args: [],
        )
        assert second["status"] == "queued"
        assert chat_runtime.claim(conn, second["run_id"]) is None
    release_model.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert first_result[0]["status"] == "answered"
    claimed = chat_runtime.claim(db, second["run_id"])
    assert claimed is not None
    assert claimed["device_id"] == "another-device"
    assert db.execute(
        "SELECT COUNT(*) FROM chat_tasks WHERE conversation_id=? "
        "AND status IN ('awaiting_details','pending_confirmation','executing')",
        (conversation["conversation_id"],),
    ).fetchone()[0] <= 1


def test_v4_migration_preserves_source_rows_and_expires_older_active_tasks(db):
    from consumable_assistant.migrations import migrate_runtime

    conversation = __import__("consumable_assistant.chat", fromlist=["new_conversation"]).new_conversation(
        db, "migration-device"
    )
    message_ids = []
    for request_id in ("migration-old", "migration-new"):
        cursor = db.execute(
            "INSERT INTO chat_messages(conversation_id,request_id,role,content) VALUES (?,?,?,?)",
            (conversation["conversation_id"], request_id, "user", request_id),
        )
        message_ids.append(cursor.lastrowid)
    db.execute("DROP INDEX idx_chat_one_active_task")
    for index, message_id in enumerate(message_ids):
        db.execute(
            "INSERT INTO chat_tasks(id,conversation_id,message_id,status,kind,plan_json,plan_hash,preview_json,expires_at,created_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                f"migration-task-{index}",
                conversation["conversation_id"],
                message_id,
                "pending_confirmation",
                "stock",
                "{}",
                "hash",
                "{}",
                "2099-01-01T00:00:00+00:00",
                f"2026-01-0{index + 1} 00:00:00",
            ),
        )
    db.execute("DROP TABLE chat_task_events")
    db.execute("DELETE FROM schema_migrations WHERE version=4")
    db.execute("CREATE UNIQUE INDEX legacy_source_rows_hash ON source_rows(row_hash)")
    db.commit()
    migrate_runtime(db)
    statuses = {
        row["id"]: row["status"]
        for row in db.execute("SELECT id,status FROM chat_tasks WHERE id LIKE 'migration-task-%'")
    }
    assert statuses == {
        "migration-task-0": "expired",
        "migration-task-1": "pending_confirmation",
    }
    assert db.execute("SELECT COUNT(*) FROM chat_task_events").fetchone()[0] == 2
    assert not any(
        index["unique"]
        for index in db.execute("PRAGMA index_list(source_rows)")
    )


def test_source_import_retains_duplicate_rows_and_actual_sheet_name(db, tmp_path):
    from consumable_assistant.importer import SourceConfig, import_source

    path = tmp_path / "duplicates.xlsx"
    sheet(
        path,
        ["类别", "耗材名称", "位置", "数量", "单位", "预警"],
        [
            ["测试", "重复烧杯", "A1", 10, "个", 2],
            ["测试", "重复烧杯", "A1", 10, "个", 2],
        ],
    )
    config = SourceConfig(
        filename=path.name,
        category="测试",
        lab="测试室",
        name_col="耗材名称",
        location_col="位置",
        quantity_col="数量",
        unit_col="单位",
        threshold_col="预警",
    )
    result = import_source(db, path, config)
    rows = list(db.execute("SELECT source_sheet,source_row_number,duplicate_of FROM source_rows ORDER BY id"))
    item = db.execute("SELECT quantity FROM inventory_items WHERE item_name='重复烧杯'").fetchone()
    assert result["imported_rows"] == 1
    assert result["skipped_rows"] == 1
    assert [(row["source_sheet"], row["source_row_number"]) for row in rows] == [
        ("Sheet", 2),
        ("Sheet", 3),
    ]
    assert rows[0]["duplicate_of"] is None
    assert rows[1]["duplicate_of"] == db.execute(
        "SELECT id FROM source_rows ORDER BY id LIMIT 1"
    ).fetchone()[0]
    assert item["quantity"] == 10
    repeated = import_source(db, path, config)
    assert repeated["imported_rows"] == 0
    assert db.execute("SELECT COUNT(*) FROM source_rows").fetchone()[0] == 2
    assert db.execute(
        "SELECT quantity FROM inventory_items WHERE item_name='重复烧杯'"
    ).fetchone()[0] == 10
def test_ai_retries_only_the_qualified_provider(monkeypatch):
    import httpx

    from consumable_assistant import genai

    calls = []

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, **kwargs):
            calls.append(url)
            if len(calls) < 2:
                raise httpx.ConnectTimeout("timeout")
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": '{"operations":[{"action":"inbound","quantity":1}]}'
                            }
                        }
                    ]
                },
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(genai, "model_is_enabled", lambda: True)
    monkeypatch.setattr(genai, "GENAI_API_KEY", "test-key")
    monkeypatch.setattr(genai, "GENAI_BASE_URL", "https://primary.test/v1")
    monkeypatch.setattr(genai, "GENAI_MODE", "openai")
    monkeypatch.setenv("GENAI_FALLBACK_PROVIDERS_JSON", "[]")
    monkeypatch.setattr(genai.httpx, "Client", Client)
    monkeypatch.setattr(genai.time, "sleep", lambda _: None)
    monkeypatch.setattr(genai, "record_health", lambda *args: None)
    monkeypatch.setattr(genai, "record_provider_check", lambda *args: None)
    assert genai.parse_inventory_message("test")["operations"][0]["quantity"] == 1
    assert len(calls) == 2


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


def test_inbound_undo_checks_transfer_dependency(db):
    item = make_item(db)
    entry = operation(db, item, "inbound", 20)
    write(
        db,
        "transfer",
        {
            "item_id": item,
            "version": 2,
            "quantity": "5",
            "target_lab": "实验室",
            "target_location": "A2",
        },
    )
    with pytest.raises(stock.Conflict):
        write(db, "undo", {"event_id": entry["id"], "version": 3})
    assert stock.view(db, item)["ready"] == "115"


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


def test_manual_preparation_match_reallocates_whole_list(db, tmp_path):
    small = make_item(db, quantity=4, spec="50mL")
    large = make_item(db, quantity=8, spec="100mL")
    path = tmp_path / "ambiguous.xlsx"
    sheet(
        path,
        ["耗材名称", "需求数量", "单位", "使用方式"],
        [["玻璃烧杯", 3, "个", "消耗"], ["玻璃烧杯", 3, "个", "消耗"]],
    )
    result = flow.preparation(db, path)
    assert result["rows"][0]["status"] == "需要确认匹配"
    result = write(
        db,
        "prepare_remap",
        {"preview_id": result["preview_id"], "selections": {"2": small, "3": small}},
    )
    assert [row["missing_quantity"] for row in result["rows"]] == ["0", "2"]
    with pytest.raises(ValueError):
        write(
            db, "prepare", {"preview_id": result["preview_id"], "selected_rows": [2, 3]}
        )
    assert stock.view(db, small)["ready"] == "4"
    result = write(
        db,
        "prepare_remap",
        {"preview_id": result["preview_id"], "selections": {"3": large}},
    )
    write(db, "prepare", {"preview_id": result["preview_id"], "selected_rows": [2, 3]})
    assert (
        stock.view(db, small)["ready"] == "1" and stock.view(db, large)["ready"] == "5"
    )


def test_manual_preparation_selection_rejects_unrelated_item_name(db, tmp_path):
    selected = make_item(db, name="玻璃烧杯", spec="100mL")
    path = tmp_path / "mismatched-selection.xlsx"
    sheet(
        path,
        ["耗材名称", "规格", "需求数量", "单位", "使用方式"],
        [["塑料量筒", "100mL", 1, "个", "借用"]],
    )
    preview = flow.preparation(db, path)
    with pytest.raises(ValueError, match="名称或规格"):
        write(
            db,
            "prepare_remap",
            {"preview_id": preview["preview_id"], "selections": {"2": selected}},
        )
    assert stock.view(db, selected)["ready"] == "100"
    assert db.execute("SELECT committed FROM upload_previews WHERE id=?", (preview["preview_id"],)).fetchone()[0] == 0


def test_checklist_row_numbers_use_validated_integers_and_keep_source_coordinates(db):
    item_id = make_item(db, quantity=2, name="行号核对烧杯", spec="100mL")
    preview = flow.checklist(
        db,
        [
            {
                "name": "行号核对烧杯", "spec": "100mL", "unit": "个",
                "required_quantity": "1", "action": "consume", "row_number": "7",
                "source_sheet": "第一张", "source_row": 8,
            },
            {
                "name": "没有库存的新耗材", "spec": "25mL", "unit": "支",
                "required_quantity": "1", "action": "", "row_number": 8,
                "source_sheet": "第二张", "source_row": 8,
            },
        ],
        "多工作表清单.xlsx",
    )

    assert [row["row_number"] for row in preview["rows"]] == [7, 8]
    assert all(isinstance(row["row_number"], int) for row in preview["rows"])
    assert [(row["source_sheet"], row["source_row"]) for row in preview["rows"]] == [
        ("第一张", 8), ("第二张", 8)
    ]
    result = flow.consume_preparation(
        db, {"preview_id": preview["preview_id"], "selected_rows": [7]}, "清单教师"
    )
    assert result["transaction_count"] == 1
    assert stock.view(db, item_id)["ready"] == "1"

    with pytest.raises(ValueError, match="行号不能重复"):
        flow.checklist(
            db,
            [
                {"name": "行号核对烧杯", "required_quantity": 1, "row_number": 9},
                {"name": "另一项耗材", "required_quantity": 1, "row_number": "9"},
            ],
            "重复行号.xlsx",
        )


def test_failed_import_preserves_every_row(db, tmp_path):
    item = make_item(db)
    write(db, "metadata", {"item_id": item, "version": 1, "category": "未分类"})
    path = tmp_path / "failed.xlsx"
    sheet(
        path,
        ["耗材名称", "规格", "数量", "单位", "实验室", "位置"],
        [
            ["新物品", "", 10, "个", "实验室", "A1"],
            ["玻璃烧杯", "100mL", 3, "个", "实验室", "A1"],
        ],
    )
    preview = flow.preview_import(db, path, path.name, "add")
    operation(db, item, "consume", 1)
    count = db.execute("SELECT COUNT(*) FROM inventory_items").fetchone()[0]
    with pytest.raises(stock.Conflict):
        write(db, "import", {"preview_id": preview["preview_id"]})
    assert db.execute("SELECT COUNT(*) FROM inventory_items").fetchone()[0] == count
    assert stock.view(db, item)["ready"] == "99"


def test_stats_and_export_use_state_balances(db):
    import io

    from openpyxl import load_workbook

    from consumable_assistant.services import export_inventory_workbook, get_stats

    item = make_item(db)
    operation(
        db,
        item,
        "borrow",
        20,
        borrower="教师",
        purpose="实验",
        destination="教室",
        due_at="2026-12-01T12:00:00+08:00",
    )
    assert get_stats(db)["transaction_count"] == 1
    row = list(load_workbook(io.BytesIO(export_inventory_workbook(db))).active.values)
    assert row[1][6] == 80 and row[1][11:13] == ("100", "20")


def test_summary_totals_preserve_decimal_precision(db):
    from consumable_assistant.services import (
        get_stats,
        list_locations,
        preview_location,
    )

    first = make_item(db, name="精度测试甲", quantity="0.1")
    second = make_item(db, name="精度测试乙", quantity="0.2", location="A1")
    assert first != second
    category = next(
        row for row in get_stats(db)["categories"] if row["category"] == ""
    )
    assert category["total_quantity"] == "0.3"
    assert next(
        row for row in list_locations(db) if row["lab"] == "实验室" and row["location_code"] == "A1"
    )["total_quantity"] == "0.3"
    assert preview_location(db, "实验室", "A1")["total_quantity"] == "0.3"


def test_restore_is_complete(db, tmp_path):
    import importlib.util

    module_path = Path(__file__).resolve().parents[1] / "scripts" / "backup_database.py"
    spec = importlib.util.spec_from_file_location("backup_database", module_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    item = make_item(db)
    operation(db, item, "consume", "0.25")
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    snapshot = module.backup(path, tmp_path / "backups")
    counts = module.verify_restore(snapshot)
    assert counts["stock_events"] == 1
    with sqlite3.connect(snapshot) as restored:
        assert (
            restored.execute(
                "SELECT ready FROM stock_balances WHERE item_id=?", (item,)
            ).fetchone()[0]
            == "99.75"
        )
        assert (
            restored.execute("SELECT COUNT(*) FROM operation_requests").fetchone()[0]
            == 1
        )


def test_notification_retry_expiry_and_generic_payload(db, monkeypatch):
    from consumable_assistant import notifications

    original_send = notifications.send
    from types import SimpleNamespace

    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(notifications, "connect", lambda: connect(path))
    monkeypatch.setenv("VAPID_PRIVATE_KEY", "test-key")
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:operator@example.org")
    item = make_item(db)
    db.execute(
        "INSERT INTO push_subscriptions(endpoint,subscription,actor,device_id) VALUES ('https://fcm.googleapis.com/test','{}','teacher','device')"
    )
    db.commit()
    operation(db, item, "threshold", 95)
    operation(db, item, "consume", 10)

    def fail(_):
        raise TimeoutError("temporary")

    monkeypatch.setattr(notifications, "send", fail)
    notifications.tick()
    delivery = db.execute("SELECT * FROM push_deliveries").fetchone()
    assert delivery["status"] == "pending" and delivery["attempts"] == 1
    db.execute("UPDATE push_deliveries SET next_attempt='2000-01-01'")
    db.commit()

    def expired(_):
        error = RuntimeError("expired")
        error.response = SimpleNamespace(status_code=410)
        raise error

    monkeypatch.setattr(notifications, "send", expired)
    notifications.tick()
    assert db.execute("SELECT active FROM push_subscriptions").fetchone()[0] == 0
    assert db.execute("SELECT status FROM push_deliveries").fetchone()[0] == "expired"
    with pytest.raises(ValueError):
        notifications.validate_subscription(
            {"endpoint": "https://127.0.0.1/push", "keys": {"auth": "a", "p256dh": "b"}}
        )
    import json

    import pywebpush

    captured = {}
    monkeypatch.setattr(notifications, "validate_subscription", lambda _: None)
    monkeypatch.setattr(pywebpush, "webpush", lambda **kwargs: captured.update(kwargs))
    original_send({})
    payload = json.loads(captured["data"])
    assert (
        set(payload) == {"title", "body", "url", "test"} and "玻璃烧杯" not in captured["data"]
    )
    assert payload['test'] is False
    original_send({}, test=True)
    payload = json.loads(captured['data'])
    assert payload['test'] is True
    assert payload['title'] == '耗材管理测试提醒'
    assert payload['url'] == '/?tab=alerts'


def test_responses_health_uses_final_answer_after_reasoning():
    from consumable_assistant.genai import extract_text, parse_model_json

    expected = {'operations': [{'action': 'inbound', 'quantity': 1}]}
    import json

    response = {'object': 'response', 'output': [
        {'type': 'reasoning', 'content': [{'type': 'reasoning_text', 'text': 'Consider {"quantity":999} before answering.'}]},
        {'type': 'function_call', 'name': 'unused', 'arguments': '{"quantity":999}'},
        {'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': json.dumps(expected)}]},
    ]}
    assert parse_model_json(extract_text(response)) == expected
    assert extract_text({'output': response['output'][:2]}) is None


@pytest.mark.parametrize('action', ['consume', '消耗'])
def test_chat_history_export_preserves_filters_decimal_values_and_literal_text(db, monkeypatch, tmp_path, action):
    import hashlib
    import io

    from openpyxl import load_workbook

    from consumable_assistant import chat, server
    from scripts.acceptance_school_lifecycle import digest

    monkeypatch.setenv('CONSUMABLE_EXPORT_DIR', str(tmp_path / 'exports'))
    item = make_item(db, name='=1+1', quantity='0.3', unit='克')
    event = operation(db, item, 'consume', '0.1', note='=HYPERLINK("https://example.org")')['id']
    db.execute("UPDATE stock_events SET created_at='2026-11-07 17:00:00' WHERE id=?", (event,))
    conversation = chat.new_conversation(db, 'desktop')['conversation_id']
    db.commit()
    database = Path(db.execute('PRAGMA database_list').fetchone()[2])
    before = digest(database)
    filters = {'action': action, 'actor': '测试教师', 'from_date': '2026-11-08', 'to_date': '2026-11-08'}
    canonical = {**filters, 'action': 'consume'}
    result = chat._run_read_tool(db, conversation, 'export_history', filters, [], server.history_rows)
    db.commit()
    assert result['row_count'] == 1 and result['filters'] == canonical
    history = chat._run_read_tool(db, conversation, 'history_search', filters, [], server.history_rows)
    assert [row['id'] for row in history['rows']] == [event]
    record = db.execute('SELECT * FROM exported_files WHERE id=?', (result['id'],)).fetchone()
    content = Path(record['path']).read_bytes()
    assert record['conversation_id'] == conversation
    assert hashlib.sha256(content).hexdigest() == result['sha256']
    workbook = load_workbook(io.BytesIO(content))
    rows = list(workbook['业务历史'].values)
    row = dict(zip(rows[0], rows[1], strict=True))
    assert (row['id'], row['item_id'], row['delta_quantity'], row['quantity_after']) == (event, item, '-0.1', '0.2')
    assert row['item_name'] == '=1+1' and row['note'].startswith('=HYPERLINK')
    assert all(cell.data_type != 'f' for sheet in workbook for cells in sheet for cell in cells)
    metadata = dict(list(workbook['导出说明'].values)[1:])
    assert all(metadata[key] == value for key, value in canonical.items())
    assert metadata['row_count'] == 1 and metadata['generated_at'].endswith('+08:00')
    monkeypatch.setattr(server, 'connect', lambda: connect(database))
    with TestClient(server.app) as client:
        download = client.get(result['url'])
        assert download.status_code == 200 and download.content == content
        direct = client.get('/api/export/history', params=filters)
        assert direct.status_code == 200
        assert list(load_workbook(io.BytesIO(direct.content))['业务历史'].values) == rows
    assert digest(database) == before


def test_history_rejects_unknown_action_instead_of_exporting_empty_results(db, monkeypatch, tmp_path):
    from consumable_assistant import chat, server

    monkeypatch.setenv('CONSUMABLE_EXPORT_DIR', str(tmp_path / 'exports'))
    item = make_item(db)
    operation(db, item, 'consume', '1')
    conversation = chat.new_conversation(db, 'history-validation')['conversation_id']
    with pytest.raises(ValueError, match='操作类型'):
        chat._run_read_tool(db, conversation, 'export_history', {'action': 'unknown'}, [], server.history_rows)
    assert db.execute('SELECT COUNT(*) FROM exported_files').fetchone()[0] == 0
    with pytest.raises(ValueError, match='操作类型'):
        server.history_rows(db, {'action': 'unknown'})


def test_history_exports_include_records_beyond_query_limit(db, monkeypatch, tmp_path):
    import io

    from openpyxl import load_workbook

    from consumable_assistant import chat, server

    monkeypatch.setenv('CONSUMABLE_EXPORT_DIR', str(tmp_path / 'exports'))
    item = make_item(db)
    event = operation(db, item, 'consume', '1')['id']
    db.execute('''WITH RECURSIVE copies(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM copies WHERE n<10000)
        INSERT INTO stock_events(item_id,action,changes,snapshot,actor,created_at)
        SELECT item_id,action,changes,snapshot,actor,created_at FROM stock_events,copies WHERE id=?''', (event,))
    conversation = chat.new_conversation(db, 'history-export-device')['conversation_id']
    db.commit()
    assert len(server.history_rows(db, {'limit': 10001})) == 10000
    result = chat._run_read_tool(db, conversation, 'export_history', {}, [], server.history_rows)
    assert result['row_count'] == 10001
    record = db.execute('SELECT path FROM exported_files WHERE id=?', (result['id'],)).fetchone()
    workbook = load_workbook(io.BytesIO(Path(record['path']).read_bytes()), read_only=True)
    assert sum(1 for _ in workbook['业务历史'].values) == 10002
    database = Path(db.execute('PRAGMA database_list').fetchone()[2])
    db.commit()
    monkeypatch.setattr(server, 'connect', lambda: connect(database))
    with TestClient(server.app) as client:
        direct = client.get('/api/export/history', params={'limit': 1})
        assert direct.status_code == 200
        exported = load_workbook(io.BytesIO(direct.content), read_only=True)
        assert sum(1 for _ in exported['业务历史'].values) == 10002


def preparation_data(ids, **extra):
    return {"name": "容量测量", "course": "化学实验", "venue": "实验室",
            "starts_at": "2026-12-01T08:00:00+08:00", "ends_at": "2026-12-01T12:00:00+08:00",
            "people": 5, "group_size": 2,
            "lines": [{"item_ids": ids, "action": "borrow", "per_group": "2", "spare": "1"}],
            **extra}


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
    db.execute("UPDATE stock_balances SET review_reason='待清点' WHERE item_id=?", (pending,))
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


def test_form_preview_cross_device_confirmation_and_retry(db, monkeypatch):
    from urllib.parse import quote

    from consumable_assistant import server

    item = make_item(db)
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    headers = {"X-Request-ID": uuid.uuid4().hex, "X-Actor": quote("发起教师"), "X-Device-ID": "desktop"}
    payload = {"item_id": item, "action": "consume", "quantity": "2"}
    with TestClient(server.app) as client:
        response = client.post("/api/actions/stock", json=payload, headers=headers)
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview["status"] == "pending_confirmation"
        assert stock.view(db, item)["ready"] == "100"
        confirm = client.post(f"/api/chat/tasks/{preview['task_id']}/confirm",
                             headers={"X-Actor": quote("确认教师"), "X-Device-ID": "phone"},
                             json={"request_id": uuid.uuid4().hex, "plan_hash": preview["plan_hash"]})
        assert confirm.status_code == 200, confirm.text
        assert stock.view(db, item)["ready"] == "98"
        retry = client.post("/api/actions/stock", json=payload, headers=headers).json()
        assert retry["status"] == "completed"
        assert retry["result"] == confirm.json()["result"]
        task = db.execute("SELECT * FROM chat_tasks WHERE id=?", (preview["task_id"],)).fetchone()
        assert (task["initiator"], task["confirmer"], task["confirm_device"]) == ("发起教师", "确认教师", "phone")


@pytest.mark.parametrize('kind', ['template', 'location_details'])
def test_nonstock_plan_refreshes_changed_records_without_execution(db, kind):
    from consumable_assistant import chat
    from consumable_assistant.server import dispatch

    item = make_item(db)
    conversation = chat.new_conversation(db, 'desktop')['conversation_id']
    message_id = db.execute("INSERT INTO chat_messages(conversation_id,request_id,role,content) VALUES (?,?,'user','修改资料')", (conversation, uuid.uuid4().hex)).lastrowid
    if kind == 'template':
        template = dispatch(db, kind, {'name': '原模板', 'course': '化学', 'lines': [{'item_id': item, 'action': 'consume', 'fixed': '1'}]}, 'Teacher')['id']
        payload = {'template_id': template, 'name': '修改后模板', 'course': '化学', 'lines': [{'item_id': item, 'action': 'consume', 'fixed': '2'}]}
    else:
        dispatch(db, kind, {'lab': '实验室', 'location_code': 'A1', 'description': '原说明'}, 'Teacher')
        payload = {'lab': '实验室', 'location_code': 'A1', 'description': '修改后说明'}
    db.commit()
    preview = chat._business_task(db, conversation, message_id, uuid.uuid4().hex, {'kind': kind, 'payload': payload}, [], dispatch, 'Teacher', validate_references=False)
    db.commit()
    if kind == 'template':
        db.execute("UPDATE lesson_templates SET name='另一教师修改',version=version+1 WHERE id=?", (template,))
    else:
        db.execute("UPDATE location_details SET description='另一教师修改',version=version+1 WHERE lab='实验室' AND location_code='A1'")
    db.commit()
    task = db.execute('SELECT * FROM chat_tasks WHERE id=?', (preview['task_id'],)).fetchone()
    with pytest.raises(chat.PlanChanged) as changed:
        chat.confirm_task(db, task, 'Another teacher', 'phone', uuid.uuid4().hex, dispatch, expected_plan_hash=preview['plan_hash'])
    result = changed.value.response
    assert result['status'] == 'pending_confirmation'
    assert result['task_id'] != preview['task_id']
    assert result['previous_preview'] == preview['preview']
    assert stock.view(db, item)['ready'] == '100'
    if kind == 'template':
        assert db.execute('SELECT name FROM lesson_templates WHERE id=?', (template,)).fetchone()[0] == '另一教师修改'
    else:
        assert db.execute("SELECT description FROM location_details WHERE lab='实验室' AND location_code='A1'").fetchone()[0] == '另一教师修改'


def queued_preview(db):
    from consumable_assistant import chat, chat_runtime
    from consumable_assistant.server import dispatch, history_rows

    item = make_item(db)
    conversation = chat.new_conversation(db, 'desktop')['conversation_id']
    request = chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text='预览消耗两个烧杯')
    queued = chat_runtime.enqueue(db, conversation, request, '发起教师', 'desktop')
    run = chat_runtime.claim(db, queued['run_id'])
    chat_runtime.execute_tool(db, run['id'], run['callback_token'], 'inventory_search',
                              {'query': '玻璃烧杯'}, dispatch, history_rows)
    preview = chat_runtime.execute_tool(db, run['id'], run['callback_token'], 'business_preview',
                                        {'kind': 'stock', 'payload': {'item_id': item, 'action': 'consume', 'quantity': '2'}}, dispatch, history_rows)
    assert preview['status'] == 'pending_confirmation'
    return item, conversation, request, run, preview


def test_cancelling_a_running_preview_revokes_tools_and_confirmation(db):
    from consumable_assistant import chat, chat_runtime
    from consumable_assistant.server import dispatch, history_rows

    item, _, _, run, preview = queued_preview(db)
    chat_runtime.cancel_run(db, run['id'])
    with pytest.raises(stock.Conflict, match='取消'):
        chat_runtime.execute_tool(db, run['id'], run['callback_token'], 'inventory_search', {}, dispatch, history_rows)
    task = db.execute('SELECT * FROM chat_tasks WHERE id=?', (preview['task_id'],)).fetchone()
    with pytest.raises(stock.Conflict):
        chat.confirm_task(db, task, '确认教师', 'phone', uuid.uuid4().hex, dispatch, expected_plan_hash=preview['plan_hash'])
    response = chat_runtime.finish(db, run, preview)
    assert response['status'] == 'cancelled'
    assert stock.view(db, item)['ready'] == '100'
    assert db.execute('SELECT callback_hash FROM chat_runs WHERE id=?', (run['id'],)).fetchone()[0] is None


def test_restart_preserves_queue_and_expires_interrupted_preview_without_replay(db):
    from consumable_assistant import chat, chat_runtime

    item, conversation, request, run, preview = queued_preview(db)
    next_request = chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text='查询当前库存')
    queued = chat_runtime.enqueue(db, conversation, next_request, '另一教师', 'phone')
    chat_runtime.recover(db)
    assert db.execute('SELECT status FROM chat_runs WHERE id=?', (run['id'],)).fetchone()[0] == 'failed'
    assert db.execute('SELECT status FROM chat_tasks WHERE id=?', (preview['task_id'],)).fetchone()[0] == 'expired'
    assert chat_runtime.enqueue(db, conversation, request, '发起教师', 'desktop')['run_id'] == run['id']
    assert chat_runtime.claim(db, queued['run_id'])['message_id'] == queued['message_id']
    assert stock.view(db, item)['ready'] == '100'
    assert db.execute('SELECT COUNT(*) FROM stock_events').fetchone()[0] == 0


def test_two_simultaneous_confirmers_execute_one_business_change(db):
    import concurrent.futures

    from consumable_assistant import chat
    from consumable_assistant.server import dispatch

    item, _, _, _, preview = queued_preview(db)
    path = Path(db.execute('PRAGMA database_list').fetchone()[2])
    barrier = threading.Barrier(2)

    def confirm(device):
        with connect(path) as conn:
            task = conn.execute('SELECT * FROM chat_tasks WHERE id=?', (preview['task_id'],)).fetchone()
            barrier.wait(timeout=5)
            return chat.confirm_task(conn, task, device, device, uuid.uuid4().hex, dispatch,
                                     expected_plan_hash=preview['plan_hash'])

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        first, second = list(pool.map(confirm, ('phone-a', 'phone-b')))
    assert first == second
    assert stock.view(db, item)['ready'] == '98'
    assert db.execute("SELECT COUNT(*) FROM stock_events WHERE action='consume'").fetchone()[0] == 1


def test_expired_preview_cannot_execute_after_reconnection(db):
    from consumable_assistant import chat
    from consumable_assistant.server import dispatch

    item, _, _, _, preview = queued_preview(db)
    db.execute("UPDATE chat_tasks SET expires_at='2000-01-01T00:00:00+00:00' WHERE id=?", (preview['task_id'],))
    db.commit()
    task = db.execute('SELECT * FROM chat_tasks WHERE id=?', (preview['task_id'],)).fetchone()
    with pytest.raises(ValueError, match='三十分钟'):
        chat.confirm_task(db, task, '教师', 'phone', uuid.uuid4().hex, dispatch, expected_plan_hash=preview['plan_hash'])
    assert stock.view(db, item)['ready'] == '100'


def test_shared_event_stream_resumes_after_the_last_delivered_event(db, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from consumable_assistant import chat, chat_runtime, server

    conversation = chat.new_conversation(db, 'desktop')['conversation_id']
    ids = [chat_runtime.event(db, conversation, 'message', {'number': number}) for number in range(3)]
    db.commit()
    path = Path(db.execute('PRAGMA database_list').fetchone()[2])
    monkeypatch.setattr(server, 'connect', lambda: connect(path))

    async def connected():
        return False

    async def read_one():
        request = SimpleNamespace(headers={'x-device-id': 'another-phone', 'last-event-id': str(ids[1])}, is_disconnected=connected)
        response = await server.chat_events(conversation, request, after=ids[0])
        try:
            return await anext(response.body_iterator)
        finally:
            await response.body_iterator.aclose()

    event = asyncio.run(read_one())
    assert event.startswith(f'id: {ids[2]}\nevent: message\n')
    assert '"number":2' in event


def test_marked_notification_test_targets_one_device_and_preserves_inventory(db, monkeypatch):
    from consumable_assistant import notifications
    from scripts.check_device_notification import queue

    item = make_item(db)
    for device in ('iphone', 'android'):
        db.execute('INSERT INTO push_subscriptions(endpoint,subscription,actor,device_id) VALUES (?,?,?,?)',
                   ('https://push.apple.com/' + device, '{}', 'Teacher', device))
    db.commit()
    queued = queue(db, 'iphone', 0)
    assert db.execute('SELECT COUNT(*) FROM push_deliveries').fetchone()[0] == 1
    assert db.execute('SELECT item_id FROM notification_events WHERE id=?', (queued['event_id'],)).fetchone()[0] is None
    path = Path(db.execute('PRAGMA database_list').fetchone()[2])
    monkeypatch.setattr(notifications, 'connect', lambda: connect(path))
    monkeypatch.setenv('VAPID_PRIVATE_KEY', 'test-key')
    monkeypatch.setenv('VAPID_SUBJECT', 'https://example.org/contact')
    sent = []
    monkeypatch.setattr(notifications, 'send', lambda subscription, **options: sent.append(options))
    notifications.tick()
    assert sent == [{'test': True}]
    assert db.execute('SELECT status FROM push_deliveries').fetchone()[0] == 'sent'
    assert stock.view(db, item)['ready'] == '100'
    assert db.execute('SELECT COUNT(*) FROM stock_events').fetchone()[0] == 0


def test_shared_task_list_is_read_only_paginated_and_cross_device(db, monkeypatch):
    from consumable_assistant import chat, server

    make_item(db)
    conversations = [chat.new_conversation(db, 'device-first')['conversation_id'] for _ in range(3)]
    for index, conversation in enumerate(conversations):
        message = db.execute(
            "INSERT INTO chat_messages(conversation_id,request_id,role,content) VALUES (?,?,?,?)",
            (conversation, uuid.uuid4().hex, 'user', f'待处理实验 {index}'),
        ).lastrowid
        db.execute(
            "INSERT INTO chat_tasks(id,conversation_id,message_id,status,kind,plan_json,plan_hash,preview_json,expires_at,initiator) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (f'ui-task-{index}', conversation, message,
             'completed' if index == 0 else 'pending_confirmation',
             'stock', '{}', f'plan-{index}', '{}', '2026-12-01T00:00:00+00:00', '测试教师'),
        )
    db.commit()
    database = Path(db.execute('PRAGMA database_list').fetchone()[2])
    from scripts.full_backup import database_digest

    monkeypatch.setattr(server, 'connect', lambda: connect(database))
    with TestClient(server.app) as client:
        before = database_digest(database)
        first = client.get('/api/chat/tasks?limit=1', headers={'X-Device-ID':'device-second'}).json()
        assert first['shared'] is True
        assert [row['id'] for row in first['tasks']] == ['ui-task-2']
        assert first['tasks'][0]['title'] == '待处理实验 2'
        second = client.get('/api/chat/tasks', params={'limit':1, 'before':first['next_before']}).json()
        assert [row['id'] for row in second['tasks']] == ['ui-task-1']
        assert second['next_before'] is None
        assert database_digest(database) == before


def test_shared_progress_only_contains_persisted_tool_summaries(db):
    from consumable_assistant import chat, chat_runtime
    from consumable_assistant.server import dispatch, history_rows

    conversation = chat.new_conversation(db, "desktop")["conversation_id"]
    request = chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="查询烧杯")
    queued = chat_runtime.enqueue(db, conversation, request, "教师", "desktop")
    run = chat_runtime.claim(db, queued["run_id"])
    assert chat.conversation_view(db, conversation)["activities"] == []
    chat_runtime.execute_tool(db, run["id"], run["callback_token"], "inventory_search",
                              {"q": "烧杯"}, dispatch, history_rows)
    view = chat.conversation_view(db, conversation)
    activity, = view["activities"]
    assert activity["run_id"] == run["id"]
    assert activity["name"] == "inventory_search"
    assert activity["error"] is None
    assert set(activity) == {"id", "run_id", "name", "created_at", "error"}
    assert db.execute("SELECT COUNT(*) FROM stock_events").fetchone()[0] == 0
    chat_runtime.finish(db, run, {"status": "completed", "reply": "查询完成"})
    assert chat.conversation_view(db, conversation)["activities"] == []


def test_conversation_event_cursor_matches_its_read_snapshot(db):
    from consumable_assistant import chat, chat_runtime

    conversation = chat.new_conversation(db, "desktop")["conversation_id"]
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    inserted = False

    def concurrent_message(statement):
        nonlocal inserted
        if inserted or "SELECT * FROM chat_tasks" not in statement:
            return
        inserted = True
        with connect(path) as writer:
            writer.execute(
                "INSERT INTO chat_messages(conversation_id,request_id,role,content) VALUES (?,?,'assistant','另一设备的新消息')",
                (conversation, uuid.uuid4().hex),
            )
            chat_runtime.event(writer, conversation, "message", {"source": "another-device"})
            writer.commit()

    db.set_trace_callback(concurrent_message)
    try:
        view = chat.conversation_view(db, conversation)
    finally:
        db.set_trace_callback(None)
    assert inserted
    assert view["messages"] == []
    assert view["last_event_id"] == 0, "Cursor must not skip a message absent from this snapshot"
    refreshed = chat.conversation_view(db, conversation)
    assert len(refreshed["messages"]) == 1
    assert refreshed["last_event_id"] > 0


def test_whole_cabinet_replaces_only_selected_subject_and_preserves_shared_reference(db, tmp_path):
    from consumable_assistant.teacher_uploads import batch_detail, references

    def item(name, cabinet, quantity, category="普通化学"):
        item_id = make_item(db, name, quantity=quantity, location=cabinet)
        db.execute("UPDATE inventory_items SET category=? WHERE id=?", (category, item_id))
        return item_id

    shared = item("烧杯", "A1、A2", 10)
    omitted = item("玻璃棒", "A1", 8)
    elsewhere = item("玻璃棒", "A2", 6)
    other_subject = item("漏斗", "A1", 7, "有机化学")
    path = tmp_path / "count.xlsx"
    sheet(path, ["耗材名称", "规格", "单位", "数量"], [["烧杯", "100mL", "个", 4]])
    scope = {"category": "普通化学", "lab": "实验室", "location_code": "A1"}
    partial = flow.preview_import(db, path, path.name, "count", **scope)
    assert [(row["id"], row["action"]) for row in partial["affected"]] == [(shared, "reference")]
    full = flow.preview_import(db, path, path.name, "count_full", **scope)
    assert {(row["id"], row["action"]) for row in full["affected"]} == {(shared, "reference"), (omitted, "zero")}
    assert stock.view(db, shared)["ready"] == "10"
    write(db, "import", {"preview_id": full["preview_id"]})
    matches = [row for row in references(db, "普通化学", "烧杯") if row["file_id"] is None]
    assert [(row["location_code"], row["original_quantity"], row["counted"]) for row in matches] == [
        ("A1", "10", True), ("A2", "10", False),
    ]
    assert stock.view(db, shared)["active"] == 0
    assert [stock.view(db, value)["ready"] for value in (shared, omitted, elsewhere, other_subject)] == ["0", "0", "6", "7"]
    details = {row["item_id"]: row for row in batch_detail(db, full["preview_id"])}
    assert details[shared]["status"] == "需重新清点" and details[omitted]["status"] == "可撤销"
    with pytest.raises(ValueError):
        write(db, "undo_batch", {"batch_id": full["preview_id"], "item_ids": [shared]})
    write(db, "undo_batch", {"batch_id": full["preview_id"], "item_ids": [omitted]})
    assert stock.view(db, omitted)["ready"] == "8"


def test_restore_directly_or_by_verified_partial_count(db, tmp_path):
    from consumable_assistant.teacher_uploads import archived_items

    scope = {"category": "普通化学", "lab": "实验室", "location_code": "A1"}
    item_id = flow.create_item(db, {**scope, "item_name": "烧杯", "spec": "100mL", "unit": "个"})
    db.commit()
    write(db, "archive_item", {"item_id": item_id, "version": 1, "note": "暂时停用"})
    assert [row["id"] for row in archived_items(db)] == [item_id]
    write(db, "restore_item", {"item_id": item_id, "version": 2, "note": "重新使用"})
    assert stock.view(db, item_id)["active"] == 1
    write(db, "archive_item", {"item_id": item_id, "version": 3, "note": "清点前停用"})
    path = tmp_path / "count.xlsx"
    sheet(path, ["耗材名称", "规格", "单位", "数量"], [["烧杯", "100毫升", "个", 4]])
    batch = flow.preview_import(db, path, path.name, "count", **scope)
    assert batch["rows"][0]["restore"]
    write(db, "import", {"preview_id": batch["preview_id"]})
    assert stock.view(db, item_id)["ready"] == "4"
    write(db, "undo_batch", {"batch_id": batch["preview_id"], "item_ids": [item_id]})
    assert stock.view(db, item_id)["active"] == 0


def test_empty_full_count_requires_headers_and_rejects_late_inventory(db, tmp_path):
    scope = {"category": "普通化学", "lab": "实验室", "location_code": "A1"}
    item_id = flow.create_item(db, {**scope, "item_name": "烧杯", "unit": "个"})
    operation(db, item_id, "inbound", 3)
    path = tmp_path / "empty.xlsx"
    sheet(path, ["耗材名称"], [])
    with pytest.raises(ValueError, match="表头"):
        flow.preview_import(db, path, path.name, "count_full", **scope)
    sheet(path, ["耗材名称", "数量", "数量单位"], [])
    batch = flow.preview_import(db, path, path.name, "count_full", **scope)
    assert [row["id"] for row in batch["affected"]] == [item_id]
    added = flow.create_item(db, {**scope, "item_name": "量筒", "unit": "个"})
    operation(db, added, "inbound", 4)
    with pytest.raises(stock.Conflict):
        write(db, "import", {"preview_id": batch["preview_id"]})
    assert stock.view(db, item_id)["ready"] == "3"
    latest = flow.preview_import(db, path, path.name, "count_full", **scope)
    write(db, "import", {"preview_id": latest["preview_id"]})
    assert [stock.view(db, value)["ready"] for value in (item_id, added)] == ["0", "0"]


def test_workbook_metadata_resave_warns_only_for_resolved_repeated_usage(db, tmp_path):
    from openpyxl import load_workbook

    item = make_item(db, quantity=18)
    path = tmp_path / "lesson.xlsx"
    sheet(path, ["耗材名称", "规格", "数量", "单位", "使用方式"], [
        ["玻璃烧杯", "100mL", 2, "个", "消耗"],
        ["不存在的耗材", "10mL", 4, "个", "消耗"],
    ])
    original = flow.preparation(db, path, "普通化学")
    assert original["rows"][1]["status"] == "需要确认匹配" and original["rows"][1]["purchase_quantity"] is None
    write(db, "prepare", {"preview_id": original["preview_id"], "selected_rows": [2]})
    book = load_workbook(path)
    book.properties.creator = "不同的工作簿属性"
    book.save(path)
    book.close()
    updated = flow.preparation(db, path, "普通化学")
    assert updated["rows"][0]["previously_consumed"]
    payload = {"preview_id": updated["preview_id"], "selected_rows": [2]}
    with pytest.raises(ValueError, match="再次登记原因"):
        write(db, "prepare", payload)
    write(db, "prepare", {**payload, "repeat_reason": "下一班学生实际取用"})
    assert stock.view(db, item)["ready"] == "14"


def test_chat_query_preserves_confirmation_and_text_requires_matching_visible_plan(db, monkeypatch):
    from consumable_assistant import chat, chat_runtime
    from consumable_assistant.server import dispatch, history_rows

    item, conversation, _, running, plan = queued_preview(db)
    chat_runtime.finish(db, running, plan)

    def send(message, attachments=(), bound=True):
        request = chat.ChatMessageRequest(
            message_id=uuid.uuid4().hex, text=message, attachments=list(attachments),
            task_id=plan["task_id"] if bound else None, plan_hash=plan["plan_hash"] if bound else None,
        )
        return chat.process_message(db, conversation, request, "另一位老师", "phone", dispatch, history_rows)

    scripted_dsh(monkeypatch, db, iter([
        {"calls": [{"name": "inventory_search", "arguments": {"query": "烧杯"}}]},
        {"reply": "{}", "calls": []},
    ]))
    assert send("请顺便查询烧杯库存", bound=False)["status"] == "answered"
    assert send("确认，按这个来", bound=False)["status"] == "needs_details"
    assert stock.view(db, item)["ready"] == "100"
    assert send("这个没问题，可以执行")["status"] == "completed"
    assert send("确认，按这个来")["status"] == "completed"
    assert stock.view(db, item)["ready"] == "98"
    assert db.execute("SELECT COUNT(*) FROM stock_events").fetchone()[0] == 1


def test_explicit_edit_revokes_old_plan_before_native_model_response(db):
    from consumable_assistant import chat, chat_runtime
    from consumable_assistant.server import dispatch

    item, conversation, _, running, plan = queued_preview(db)
    chat_runtime.finish(db, running, plan)
    request = chat.ChatMessageRequest(
        message_id=uuid.uuid4().hex, text="数量改成三个", task_id=plan["task_id"], plan_hash=plan["plan_hash"],
    )
    chat_runtime.enqueue(db, conversation, request, "另一位教师", "phone")
    old = db.execute("SELECT * FROM chat_tasks WHERE id=?", (plan["task_id"],)).fetchone()
    with pytest.raises(stock.Conflict):
        chat.confirm_task(db, old, "测试教师", "desktop", uuid.uuid4().hex, dispatch, expected_plan_hash=plan["plan_hash"])
    assert stock.view(db, item)["ready"] == "100"


def test_chat_checklist_editor_previews_edits_and_only_records_after_confirmation(db, monkeypatch):
    from consumable_assistant import chat, server

    item = make_item(db, quantity=12)
    conversation = chat.new_conversation(db, "old-device")["conversation_id"]
    another = chat.new_conversation(db, "other-device")["conversation_id"]
    preview = flow.checklist(db, [
        {"name": "玻璃烧杯", "spec": "100mL", "unit": "个", "required_quantity": 3, "row_number": 1},
        {"name": "玻璃烧杯", "spec": "100mL", "unit": "个", "required_quantity": 99, "row_number": 2},
    ], "课堂清单.xlsx")
    message = db.execute(
        "INSERT INTO chat_messages(conversation_id,request_id,role,content) VALUES (?,?,'user','核对清单')",
        (conversation, uuid.uuid4().hex),
    ).lastrowid
    chat._record_tool_call(db, conversation, message, "prepare_attachment", {}, preview, "tests")
    db.commit()
    database = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(database))
    headers = {"X-Device-ID": "phone", "X-Actor": "Teacher"}
    body = {"selected_rows": [1], "actions": {"1": "borrow"}, "edits": {"1": {"item_id": item, "required_quantity": "2.5"}},
            "borrower": "Teacher", "purpose": "普通化学实验", "destination": "实验台",
            "due_at": "2027-01-01T12:00:00+08:00"}
    with TestClient(server.app) as client:
        route = f"/checklists/{preview['preview_id']}/plan"
        invalid = client.post(f"/api/chat/conversations/{another}{route}",
                              headers={**headers, "X-Request-ID": uuid.uuid4().hex}, json=body)
        assert invalid.status_code == 400
        response = client.post(f"/api/chat/conversations/{conversation}{route}",
                               headers={**headers, "X-Request-ID": uuid.uuid4().hex}, json=body)
        assert response.status_code == 200, response.text
        task = response.json()
        assert task["preview"]["changes"][0]["after"]["available_quantity"] == "9.5"
        assert stock.view(db, item)["ready"] == "12"
        confirmed = client.post(f"/api/chat/tasks/{task['task_id']}/confirm", headers=headers,
                                json={"request_id": uuid.uuid4().hex, "plan_hash": task["plan_hash"]})
        assert confirmed.status_code == 200, confirmed.text
        assert stock.view(db, item)["ready"] == "9.5"
        assert db.execute("SELECT outstanding FROM loans").fetchone()[0] == "2.5"
        assert db.execute("SELECT action FROM stock_events").fetchone()[0] == "borrow"


def test_prompt_contracts_is_compact_and_covers_all_contracts():
    from consumable_assistant.chat_contracts import CONTRACTS, prompt_contracts

    spec = prompt_contracts()
    assert len(spec) < 5000
    for kind in CONTRACTS:
        assert kind in spec


def test_verified_reply_preserves_natural_reply_and_strips_internal_jargon():
    from consumable_assistant.chat_runtime import verified_reply

    tools = [{"tool": "inventory_search", "result": {"type": "inventory", "rows": [{"id": 1, "item_name": "烧杯", "available_quantity": "12"}]}}]
    natural = '{"reply": "通过 `inventory_search` 查到化学实验室 `location_code` A1 柜有 **100mL 烧杯** 可用 `12` 个。", "missing_fields": [], "explanation_topics": []}'
    rendered = verified_reply(natural, tools)
    assert "100mL 烧杯" in rendered and "12" in rendered
    assert "inventory_search" not in rendered and "location_code" not in rendered

    ask = '{"reply": "查到两个柜位都有该烧杯，请告知从哪个柜位取用。", "missing_fields": ["location_code", "quantity"], "explanation_topics": []}'
    rendered_ask = verified_reply(ask, tools)
    assert "两个柜位" in rendered_ask
    assert "数量" in rendered_ask


def test_multiturn_conversational_followup_and_natural_confirm_cancel(db, monkeypatch):
    from consumable_assistant import chat
    from consumable_assistant.server import dispatch, history_rows

    item = make_item(db, quantity=20, location="A1")
    conversation = chat.new_conversation(db, "device-ui")["conversation_id"]
    scripted_dsh(monkeypatch, db, iter([
        {"calls": [{"name": "inventory_search", "arguments": {"query": "烧杯"}}]},
        {"reply": '{"reply": "目前 A1 柜有 20 个可用。", "missing_fields": [], "explanation_topics": []}'},
    ]))
    first = chat.process_message(
        db, conversation, chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="查一下烧杯"),
        "教师", "device-ui", dispatch, history_rows,
    )
    assert first["status"] == "answered" and "20 个" in first["reply"]

    scripted_dsh(monkeypatch, db, iter([
        {"reply": '{"reply": "您可以直接告诉我要消耗还是借用，以及具体数量即可为您生成预览。", "missing_fields": [], "explanation_topics": []}'},
    ]))
    second = chat.process_message(
        db, conversation, chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="接下来我该怎么登记？"),
        "教师", "device-ui", dispatch, history_rows,
    )
    assert second["status"] == "answered"
    assert "消耗还是借用" in second["reply"]

    scripted_dsh(monkeypatch, db, iter([
        {"calls": [{"name": "business_preview", "arguments": {
            "kind": "stock", "payload": {"item_id": item, "action": "inbound", "quantity": 5, "lab": "化学实验室", "location_code": "A1"}
        }}]},
        {"reply": '{"reply": "已为您生成入库 5 个的预览。", "missing_fields": [], "explanation_topics": []}'},
    ]))
    preview = chat.process_message(
        db, conversation, chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="化学实验室A1柜入库5个"),
        "教师", "device-ui", dispatch, history_rows,
    )
    assert preview["status"] == "pending_confirmation"
    assert "20" in preview["reply"] and "25" in preview["reply"]

    confirmed = chat.process_message(
        db, conversation, chat.ChatMessageRequest(
            message_id=uuid.uuid4().hex, text="好的，确认执行！",
            task_id=preview["task_id"], plan_hash=preview["plan_hash"],
        ),
        "教师", "device-ui", dispatch, history_rows,
    )
    assert confirmed["status"] == "completed"
    assert stock.view(db, item)["available_quantity"] == "25"


def test_deployment_probe_conversations_hidden_from_shared_lists(db, monkeypatch):
    from consumable_assistant import chat, server

    monkeypatch.setattr(server, "connect", lambda: nullcontext_db(db))
    probe = chat.new_conversation(db, "ai-check-deadbeef")["conversation_id"]
    teacher = chat.new_conversation(db, "teacher-browser")["conversation_id"]
    listed = server.list_chat_conversations()
    ids = [row["id"] for row in listed["conversations"]]
    assert teacher in ids
    assert probe not in ids


class nullcontext_db:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *args):
        return False


def test_notifications_has_no_periodic_health_check_and_429_does_not_retry(monkeypatch):
    import inspect

    import httpx

    from consumable_assistant import genai, notifications

    source = inspect.getsource(notifications)
    assert "check_health" not in source

    calls = []

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, **kwargs):
            calls.append(url)
            request = httpx.Request("POST", url)
            response = httpx.Response(429, json={"error": "rate limit"}, request=request)
            raise httpx.HTTPStatusError("429", request=request, response=response)

    monkeypatch.setattr(genai, "GENAI_API_KEY", "test-key")
    monkeypatch.setattr(genai, "GENAI_BASE_URL", "https://llm.services.geekpie.club/v1")
    monkeypatch.setattr(genai, "GENAI_MODE", "responses")
    monkeypatch.setattr(genai, "GENAI_MODEL", "deepseek-flash")
    monkeypatch.setenv("GENAI_FALLBACK_PROVIDERS_JSON", "[]")
    monkeypatch.setattr(genai.httpx, "Client", Client)
    monkeypatch.setattr(genai, "record_health", lambda *args: None)
    monkeypatch.setattr(genai, "record_provider_check", lambda *args: None)
    with pytest.raises(genai.AIUnavailable):
        genai.parse_inventory_message("100mL烧杯入库1个")
    assert len(calls) == 1


def test_multiclause_transaction_preview_isolates_future_intent_and_specs(db, monkeypatch):
    from consumable_assistant import services

    beaker_100 = make_item(db, name="玻璃烧杯", spec="100mL", quantity=20)
    beaker_250 = make_item(db, name="玻璃烧杯", spec="250mL", quantity=15)
    cylinder_50 = make_item(db, name="量筒", spec="50mL", quantity=10)
    monkeypatch.setattr(services, "model_is_enabled", lambda: True)
    monkeypatch.setattr(
        services,
        "parse_inventory_message",
        lambda _text: {
            "provider": "TokenRouter",
            "model": "deepseek-flash",
            "operations": [
                {"action": "inbound", "item_query": "玻璃烧杯 100mL", "quantity": 10, "unit": "个"},
                {"action": "consume", "item_query": "玻璃烧杯 250mL", "quantity": 1, "unit": "个"},
                {"action": "borrow", "item_query": "量筒 50mL", "quantity": 2, "unit": "个"},
            ],
        },
    )
    preview = services.parse_transaction_preview(
        db, "计划下周采购10个100mL玻璃烧杯；今天实验课碎了1个250mL玻璃烧杯，另外借出2个50mL量筒"
    )
    ops = preview["operations"]
    assert [op["action"] for op in ops] == ["needs_review", "consume", "borrow"]
    assert [c["id"] for c in ops[0]["candidates"]] == [beaker_100]
    assert [c["id"] for c in ops[1]["candidates"]] == [beaker_250]
    assert [c["id"] for c in ops[2]["candidates"]] == [cylinder_50]
    for op in ops:
        assert "consume" not in op["raw_text"]
        assert "borrow" not in op["raw_text"]


def test_workflow_query_supports_chinese_loan_status_and_total_counts(db):
    from consumable_assistant import chat
    from consumable_assistant.server import history_rows

    item_low = make_item(db, name="容量瓶", spec="100mL", quantity=2)
    db.execute("UPDATE inventory_items SET threshold=5 WHERE id=?", (item_low,))
    item_loan = make_item(db, name="移液管", spec="10mL", quantity=20)
    loan = operation(
        db,
        item_loan,
        "borrow",
        3,
        borrower="张老师",
        purpose="分析化学实验",
        destination="205",
        due_at="2027-01-15T10:00:00+08:00",
    )
    item_returned = make_item(db, name="锥形瓶", spec="250mL", quantity=20)
    closed = operation(
        db,
        item_returned,
        "borrow",
        2,
        borrower="李老师",
        purpose="无机化学实验",
        destination="201",
        due_at="2027-01-15T10:00:00+08:00",
    )
    operation(
        db,
        item_returned,
        "return",
        2,
        loan_id=closed["loan_id"],
        return_state="ready",
    )
    alerts = chat._run_read_tool(db, "conv", "workflow_query", {"kind": "alerts", "query": "低库存"}, [], history_rows)
    assert alerts["total_count"] >= 1
    assert any(row["id"] == item_low for row in alerts["rows"])

    open_loans = chat._run_read_tool(db, "conv", "workflow_query", {"kind": "loans", "query": "未归还"}, [], history_rows)
    assert open_loans["total_count"] == 1
    assert open_loans["open_count"] == 2 - 1
    assert open_loans["rows"][0]["id"] == loan["loan_id"]
    assert open_loans["rows"][0]["status_label"] == "未归还"

    closed_loans = chat._run_read_tool(db, "conv", "workflow_query", {"kind": "loans", "query": "已归还"}, [], history_rows)
    assert closed_loans["total_count"] == 1
    assert closed_loans["rows"][0]["id"] == closed["loan_id"]


def test_natural_cancel_and_confirm_phrases_update_task_without_breaking_workflows(db):
    from consumable_assistant import chat, chat_runtime
    from consumable_assistant.server import dispatch, history_rows

    assert chat._is_cancel("取消这次入库")
    assert chat._is_cancel("算了，先不入库了")
    assert chat._is_cancel("暂不执行")
    assert not chat._edits_plan("暂不执行")
    assert not chat._is_cancel("取消实验预留")
    assert not chat._is_cancel("取消采购余量")

    assert chat._is_confirm("确认入库")
    assert chat._is_confirm("核对无误，确认执行")
    assert not chat._is_confirm("确认，但数量改成3个")
    assert not chat._is_confirm("确认采购10个烧杯")

    item, conversation, _, running, plan = queued_preview(db)
    chat_runtime.finish(db, running, plan)
    cancelled = chat.process_message(
        db,
        conversation,
        chat.ChatMessageRequest(
            message_id=uuid.uuid4().hex,
            text="算了，先不消耗了",
            task_id=plan["task_id"],
            plan_hash=plan["plan_hash"],
        ),
        "教师",
        "desktop",
        dispatch,
        history_rows,
    )
    assert cancelled["status"] == "cancelled"
    assert db.execute("SELECT status FROM chat_tasks WHERE id=?", (plan["task_id"],)).fetchone()[0] == "cancelled"
    assert stock.view(db, item)["ready"] == "100"


def test_synonym_clarification_dedup_and_preview_delta_tags():
    from consumable_assistant import chat_runtime

    deduped = chat_runtime.reply_guidance(
        '{"reply": "全校库存中未找到该物品。若需新建入库，请补充存放的房间、柜位，以及本次是入库还是借用。", '
        '"missing_fields": ["lab", "location_code", "action"]}'
    )
    assert "请补充以下资料" not in deduped

    preview_text = chat_runtime._preview_reply(
        {
            "changes": [
                {
                    "item_name": "烧杯",
                    "spec": "100mL",
                    "lab": "209",
                    "location_code": "B2",
                    "unit": "个",
                    "before": {"owned_quantity": "16", "borrowed_quantity": "0", "reserved_quantity": "0", "available_quantity": "16"},
                    "after": {"owned_quantity": "0", "borrowed_quantity": "0", "reserved_quantity": "0", "available_quantity": "0"},
                },
                {
                    "item_name": "烧杯",
                    "spec": "100mL",
                    "lab": "215",
                    "location_code": "C1",
                    "unit": "个",
                    "before": {"owned_quantity": "20", "borrowed_quantity": "0", "reserved_quantity": "0", "available_quantity": "20"},
                    "after": {"owned_quantity": "20", "borrowed_quantity": "14", "reserved_quantity": "0", "available_quantity": "6"},
                },
            ]
        }
    )
    assert "消耗扣减 16个" in preview_text
    assert "借出 14个，总库存不变" in preview_text


def test_batched_ledger_views_matches_single_view(db):
    item_a = make_item(db, name="量筒", spec="50mL", quantity=40)
    item_b = make_item(db, name="容量瓶", spec="250mL", quantity=25)
    operation(db, item_a, "consume", "3")
    loan_res = operation(
        db,
        item_a,
        "borrow",
        "5",
        borrower="陈老师",
        purpose="滴定实验",
        destination="203",
        due_at="2026-12-10T12:00:00+08:00",
    )
    operation(db, item_a, "return", "2", loan_id=loan_res["loan_id"], return_state="cleaning")
    operation(db, item_b, "inbound", "10")

    batched = stock.views(db, [item_a, item_b])
    assert batched[item_a] == stock.view(db, item_a)
    assert batched[item_b] == stock.view(db, item_b)
