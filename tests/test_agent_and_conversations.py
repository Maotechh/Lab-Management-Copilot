from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from conftest import (
    make_item,
    operation,
    scripted_agent,
    sheet,
)
from fastapi.testclient import TestClient

from consumable_assistant import ledger as stock
from consumable_assistant.database import connect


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
    scripted_agent(monkeypatch, plans)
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
            {"reply": "", "calls": []},
        ]
    )
    scripted_agent(monkeypatch, plans)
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

    from consumable_assistant import chat
    from consumable_assistant.agent import runtime as agent_runtime
    from consumable_assistant.agent.llm_client import TurnResult
    from consumable_assistant.server import dispatch, history_rows

    physical = make_item(db, quantity=16, location="A1")
    organic = make_item(db, quantity=25, location="B2")
    db.executemany(
        "UPDATE inventory_items SET category=? WHERE id=?",
        [("物理化学", physical), ("有机化学", organic)],
    )
    db.commit()
    conversation = chat.new_conversation(db, "device")["conversation_id"]
    question = "上课需要30个100ml玻璃烧杯，去哪里找？"
    selection = "物理化学的16个用于消耗，剩下的借用有机化学的，帮我登记"
    extra = "借用人王老师，用于物理化学课，带到314，2030年12月1日17点归还"

    def send(message):
        return chat.process_message(
            db,
            conversation,
            chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text=message),
            "教师",
            "device",
            dispatch,
            history_rows,
        )

    search = {"name": "inventory_search", "arguments": {"query": "100ml玻璃烧杯"}}
    scripted_agent(monkeypatch, iter([{"calls": [search]}, {"reply": ""}]))
    assert send(question)["tool_results"][0]["result"]["total_count"] == 2
    scripted_agent(
        monkeypatch,
        iter(
            [
                {"reply": '{"explanation_topics":["confirmation"]}'},
                {"reply": '{"missing_fields":["borrower","destination","due_at"]}'},
            ]
        ),
    )
    followup = send(selection)
    assert [tool["tool"] for tool in followup["tool_results"]] == ["inventory_search"]
    assert "借用人" in followup["reply"]

    def preview_turn(**kwargs):
        context = json.loads(kwargs["inputs"][0]["content"])
        assert [turn["teacher"] for turn in context["history"]] == [question, selection]
        assert context["current_message"] == extra
        rows = context["history"][0]["tool_results"][0]["result"]["rows"]
        assert {row["id"] for row in rows} == {physical, organic}
        operations = [
            {
                "item_id": physical,
                "category": "物理化学",
                "action": "consume",
                "quantity": 16,
            },
            {
                "item_id": organic,
                "category": "有机化学",
                "action": "borrow",
                "quantity": 14,
                "borrower": "王老师",
                "purpose": "物理化学课",
                "destination": "314",
                "due_at": "2030-12-01T17:00:00+08:00",
            },
        ]
        return TurnResult(
            text="",
            tool_calls=[
                {
                    "call_id": "call_mixed",
                    "name": "business_preview",
                    "arguments": json.dumps(
                        {
                            "kind": "mixed",
                            "payload": {
                                "operations": [
                                    {"kind": "stock", "payload": line}
                                    for line in operations
                                ]
                            },
                        },
                        ensure_ascii=False,
                    ),
                }
            ],
        )

    monkeypatch.setattr(agent_runtime, "run_responses_turn", preview_turn)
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
    scripted_agent(monkeypatch, plans)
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


def test_chat_conversation_preview_confirm_is_idempotent(db, monkeypatch):
    from conftest import auth_headers, make_user

    from consumable_assistant import server

    item = make_item(db)
    _user, token = make_user(db, username="chat_teacher", display_name="Teacher")
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    scripted_agent(monkeypatch, iter([
        {"calls": [{"name": "inventory_search", "arguments": {"query": "玻璃烧杯"}}]},
        {"calls": [{"name": "business_preview", "arguments": {"kind": "stock", "payload": {"item_id": item, "action": "consume", "quantity": "2", "unit": "个"}}}]},
    ]))
    with TestClient(server.app) as client:
        headers = auth_headers(token, **{"X-Device-ID": "chat-device"})
        created = client.post("/api/chat/conversations", headers=headers)
        assert created.status_code == 200, created.text
        identity = created.json()
        auth = {**headers, "X-Chat-Token": identity["token"]}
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
            run = client.get(f"/api/chat/runs/{queued['run_id']}", headers=auth).json()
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
            headers=auth_headers(token, **{"X-Device-ID": "another-device"}),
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
    scripted_agent(monkeypatch, replies)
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
    scripted_agent(monkeypatch, iter([{"reply": "已查询", "calls": []}]))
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
