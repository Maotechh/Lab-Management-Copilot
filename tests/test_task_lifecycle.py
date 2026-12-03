from __future__ import annotations

import threading
import uuid
from pathlib import Path

import pytest
from conftest import (
    make_item,
    operation,
    queued_preview,
    scripted_agent,
)
from fastapi.testclient import TestClient

from consumable_assistant import ledger as stock
from consumable_assistant import workflows as flow
from consumable_assistant.database import connect


def test_chat_serializes_concurrent_messages_per_conversation(db, monkeypatch):
    from consumable_assistant import chat, chat_runtime
    from consumable_assistant.agent import runtime as agent_runtime
    from consumable_assistant.agent.llm_client import TurnResult

    conversation = chat.new_conversation(db, "device")
    model_started = threading.Event()
    release_model = threading.Event()

    def fake_model(*args, **kwargs):
        model_started.set()
        assert release_model.wait(timeout=5)
        return TurnResult(text="已查询", tool_calls=[])

    monkeypatch.setattr(agent_runtime, "run_responses_turn", fake_model)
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


def test_form_preview_cross_device_confirmation_and_retry(db, monkeypatch):
    from conftest import auth_headers, make_user

    from consumable_assistant import server

    item = make_item(db)
    _initiator, initiator_token = make_user(db, username="initiator_t", display_name="发起教师")
    _confirmer, confirmer_token = make_user(db, username="confirmer_t", display_name="确认教师", is_admin=True)
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    headers = auth_headers(
        initiator_token,
        **{"X-Request-ID": uuid.uuid4().hex, "X-Device-ID": "desktop"},
    )
    payload = {"item_id": item, "action": "consume", "quantity": "2"}
    with TestClient(server.app) as client:
        response = client.post("/api/actions/stock", json=payload, headers=headers)
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview["status"] == "pending_confirmation"
        assert stock.view(db, item)["ready"] == "100"
        confirm = client.post(
            f"/api/chat/tasks/{preview['task_id']}/confirm",
            headers=auth_headers(confirmer_token, **{"X-Device-ID": "phone"}),
            json={"request_id": uuid.uuid4().hex, "plan_hash": preview["plan_hash"]},
        )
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

    scripted_agent(monkeypatch, iter([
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
    from conftest import auth_headers, make_user

    from consumable_assistant import chat, server

    item = make_item(db, quantity=12)
    teacher, token = make_user(
        db,
        username="checklist_teacher",
        display_name="Teacher",
        permissions=["inventory:read", "stock:borrow", "lesson:prepare", "ai:chat"],
    )
    conversation = chat.new_conversation(db, "old-device", owner_user_id=teacher.id)["conversation_id"]
    another = chat.new_conversation(db, "other-device", owner_user_id=teacher.id)["conversation_id"]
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
    headers = auth_headers(token, **{"X-Device-ID": "phone"})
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
    scripted_agent(monkeypatch, iter([
        {"calls": [{"name": "inventory_search", "arguments": {"query": "烧杯"}}]},
        {"reply": '{"reply": "目前 A1 柜有 20 个可用。", "missing_fields": [], "explanation_topics": []}'},
    ]))
    first = chat.process_message(
        db, conversation, chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="查一下烧杯"),
        "教师", "device-ui", dispatch, history_rows,
    )
    assert first["status"] == "answered" and "20 个" in first["reply"]

    scripted_agent(monkeypatch, iter([
        {"reply": '{"reply": "您可以直接告诉我要消耗还是借用，以及具体数量即可为您生成预览。", "missing_fields": [], "explanation_topics": []}'},
    ]))
    second = chat.process_message(
        db, conversation, chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="接下来我该怎么登记？"),
        "教师", "device-ui", dispatch, history_rows,
    )
    assert second["status"] == "answered"
    assert "消耗还是借用" in second["reply"]

    scripted_agent(monkeypatch, iter([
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
