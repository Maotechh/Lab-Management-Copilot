from __future__ import annotations

import sqlite3
import threading
import uuid
from pathlib import Path

import pytest
from conftest import (
    make_item,
    operation,
    schedule_payload,
    write,
)
from fastapi.testclient import TestClient

from consumable_assistant import ledger as stock
from consumable_assistant.database import connect, init_db
from consumable_assistant.services import infer_action, parse_transaction_preview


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


def test_inventory_summary_counts_all_records_and_preserves_units_without_writes(db):
    from consumable_assistant.chat import _run_read_tool

    for index in range(105):
        make_item(db, name="铜粉", quantity="0.1", unit="克", location=f"P{index:03d}")
    beaker = make_item(db, quantity=10)
    db.execute("UPDATE inventory_items SET lab=?,threshold=6 WHERE id=?", ("第二实验室", beaker))
    retired = make_item(db, name="已停用材料", quantity=999, unit="克")
    db.execute("UPDATE inventory_items SET active=0 WHERE id=?", (retired,))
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
    """A v1 legacy database migrates cleanly to Schema v20 while preserving source rows and history."""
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
            CREATE TABLE purchase_orders(
                id INTEGER PRIMARY KEY,
                item_id INTEGER NOT NULL,
                quantity TEXT NOT NULL DEFAULT '1',
                actor TEXT NOT NULL DEFAULT '教师',
                status TEXT NOT NULL DEFAULT 'ordered'
            );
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
                item_id,action,delta_quantity,quantity_before,quantity_after,unit,actor
            ) VALUES (1,'inbound',7,0,7,'个','教师');
            """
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
        assert conn.execute("SELECT ready, threshold FROM inventory_items").fetchone() == ("7", "2")
        assert conn.execute("SELECT COUNT(*) FROM stock_events WHERE legacy_transaction_id=1").fetchone()[0] == 1
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name IN ('stock_balances','inventory_transactions')"
        ).fetchone()
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert report["preserved"]["source_rows"]["count"] == 1
    assert report["preserved"]["source_rows"]["columns"][-1] == "imported_at"
    assert report["migrated_legacy_transactions"] == 1
    assert "stock_balances" in report["dropped_legacy_tables"]
    assert "inventory_transactions" in report["dropped_legacy_tables"]


def test_migration_rejects_changed_existing_balance(db, monkeypatch):
    from scripts import migrate_database

    item = make_item(db)
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    original = migrate_database.initialize_balances

    def corrupt(conn):
        original(conn)
        conn.execute("UPDATE inventory_items SET ready='99' WHERE id=?", (item,))

    monkeypatch.setattr(migrate_database, "initialize_balances", corrupt)
    with pytest.raises(RuntimeError, match="preservation"):
        migrate_database.migrate(path)


def test_location_totals_exclude_invalid_legacy_quantity(db):
    from consumable_assistant.services import list_locations, preview_location

    item = make_item(db, quantity=-2)
    db.commit()
    assert list_locations(db)[0]["total_quantity"] == "0"
    assert preview_location(db, "实验室", "A1")["total_quantity"] == "0"
    assert (
        db.execute(
            "SELECT original_quantity FROM inventory_items WHERE id=?", (item,)
        ).fetchone()[0]
        == "-2.0"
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
    from conftest import auth_headers, make_user

    from consumable_assistant import server

    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    item = make_item(db)
    _user, token = make_user(db, username="retry_teacher", display_name="teacher")
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    with TestClient(server.app) as client:
        payload = {"item_id": item, "version": 1, "action": "consume", "quantity": "10"}
        assert client.post("/api/actions/stock", json=payload).status_code == 401
        assert (
            client.post(
                "/api/actions/stock", json=payload, headers=auth_headers(token)
            ).status_code
            == 400
        )
        headers = auth_headers(
            token,
            **{
                "X-Request-ID": uuid.uuid4().hex,
                "X-Device-ID": "device",
            },
        )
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


def test_v4_migration_preserves_source_rows_and_expires_older_active_tasks(db):
    from conftest import make_user

    from consumable_assistant.database import SCHEMA_VERSION
    from consumable_assistant.migrations import migrate_runtime

    owner, _token = make_user(db, username="migration_owner")
    conversation = __import__("consumable_assistant.chat", fromlist=["new_conversation"]).new_conversation(
        db, "migration-device", owner_user_id=owner.id
    )
    legacy_unauth = __import__("consumable_assistant.chat", fromlist=["new_conversation"]).new_conversation(
        db, "legacy-unauth-device"
    )
    db.execute(
        "INSERT INTO chat_messages(conversation_id,request_id,role,content) VALUES (?,?,?,?)",
        (legacy_unauth["conversation_id"], "unauth-msg", "user", "无登录测试对话"),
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
    db.execute("DELETE FROM schema_migrations WHERE version=?", (SCHEMA_VERSION,))
    db.execute("CREATE UNIQUE INDEX legacy_source_rows_hash ON source_rows(row_hash)")
    db.commit()
    report = migrate_runtime(db)
    assert report["purged_conversations"] == 1
    assert not db.execute(
        "SELECT 1 FROM chat_conversations WHERE id=?",
        (legacy_unauth["conversation_id"],),
    ).fetchone()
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
                "SELECT ready FROM inventory_items WHERE id=?", (item,)
            ).fetchone()[0]
            == "99.75"
        )
        assert (
            restored.execute("SELECT COUNT(*) FROM operation_requests").fetchone()[0]
            == 1
        )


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
