from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from conftest import (
    auth_headers,
    make_item,
    make_user,
    nullcontext_db,
    operation,
)
from fastapi.testclient import TestClient

from consumable_assistant import ledger as stock
from consumable_assistant.database import connect


def test_search_alert_and_history_quantities_keep_decimal_text(db, monkeypatch):
    from consumable_assistant import server
    from consumable_assistant.services import list_alerts

    item = make_item(db, quantity="0.3")
    operation(db, item, "threshold", "0.5")
    assert list_alerts(db)[0]["missing_quantity"] == "0.2"
    _user, token = make_user(db, username="reader")
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    with TestClient(server.app) as client:
        result = client.get("/api/items/search?q=烧杯", headers=auth_headers(token)).json()
        assert result["quantity_by_unit"]["个"] == "0.3"
    operation(db, item, "consume", "0.1")
    history = server.history_rows(db, {})
    assert next(row for row in history if row["action"] == "consume")["delta_quantity"] == "-0.1"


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
    exporter, token = make_user(
        db,
        username="exporter",
        permissions=["inventory:read", "workflow:read", "data:export", "ai:chat"],
    )
    conversation = chat.new_conversation(db, 'desktop', owner_user_id=exporter.id)['conversation_id']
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
        headers = auth_headers(token)
        download = client.get(result['url'], headers=headers)
        assert download.status_code == 200 and download.content == content
        direct = client.get('/api/export/history', params=filters, headers=headers)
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
    exporter, token = make_user(
        db, username="bulk_exporter", permissions=["workflow:read", "data:export"]
    )
    conversation = chat.new_conversation(db, 'history-export-device', owner_user_id=exporter.id)['conversation_id']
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
        direct = client.get('/api/export/history', params={'limit': 1}, headers=auth_headers(token))
        assert direct.status_code == 200
        exported = load_workbook(io.BytesIO(direct.content), read_only=True)
        assert sum(1 for _ in exported['业务历史'].values) == 10002


def test_shared_event_stream_resumes_after_the_last_delivered_event(db, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from consumable_assistant import chat, chat_runtime, server

    user, token = make_user(db, username='stream_owner')
    conversation = chat.new_conversation(db, 'desktop', owner_user_id=user.id)['conversation_id']
    ids = [chat_runtime.event(db, conversation, 'message', {'number': number}) for number in range(3)]
    db.commit()
    path = Path(db.execute('PRAGMA database_list').fetchone()[2])
    monkeypatch.setattr(server, 'connect', lambda: connect(path))

    async def connected():
        return False

    async def read_one():
        request = SimpleNamespace(
            headers={'authorization': f'Bearer {token}', 'x-device-id': 'another-phone', 'last-event-id': str(ids[1])},
            cookies={},
            state=SimpleNamespace(),
            is_disconnected=connected,
        )
        response = await server.chat_events(conversation, request, after=ids[0], user=user)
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
    admin_user, token = make_user(db, username='task_admin', is_admin=True)
    conversations = [chat.new_conversation(db, 'device-first', owner_user_id=admin_user.id)['conversation_id'] for _ in range(3)]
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
        headers = auth_headers(token, **{'X-Device-ID': 'device-second'})
        first = client.get('/api/chat/tasks?limit=1', headers=headers).json()
        assert first['shared'] is True
        assert [row['id'] for row in first['tasks']] == ['ui-task-2']
        assert first['tasks'][0]['title'] == '待处理实验 2'
        second = client.get('/api/chat/tasks', params={'limit': 1, 'before': first['next_before']}, headers=headers).json()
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


def test_deployment_probe_conversations_hidden_from_shared_lists(db, monkeypatch):
    from consumable_assistant import chat, server

    monkeypatch.setattr(server, "connect", lambda: nullcontext_db(db))
    user, _token = make_user(db, username="probe_viewer", is_admin=True)
    probe = chat.new_conversation(db, "ai-check-deadbeef", owner_user_id=user.id)["conversation_id"]
    empty_draft = chat.new_conversation(db, "teacher-browser", owner_user_id=user.id)["conversation_id"]
    teacher = chat.new_conversation(db, "teacher-browser", owner_user_id=user.id)["conversation_id"]
    for cid, text in ((probe, "健康检查探针"), (teacher, "查询烧杯库存")):
        db.execute(
            "INSERT INTO chat_messages(conversation_id,request_id,role,content) VALUES (?,?,'user',?)",
            (cid, uuid.uuid4().hex, text),
        )
    db.commit()
    listed = server.list_chat_conversations(scope="all", user=user)
    ids = [row["id"] for row in listed["conversations"]]
    assert teacher in ids
    assert probe not in ids
    assert empty_draft not in ids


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
