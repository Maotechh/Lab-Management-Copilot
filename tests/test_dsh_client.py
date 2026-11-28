import httpx
import pytest

from consumable_assistant import chat, chat_runtime, dsh_client
from consumable_assistant.database import connect, init_db


def mock_client(monkeypatch, body):
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=body))
    client_type = dsh_client.httpx.Client

    def client(**kwargs):
        kwargs["transport"] = transport
        return client_type(**kwargs)

    monkeypatch.setattr(
        dsh_client.httpx,
        "Client",
        client,
    )


def test_run_dsh_accepts_a_completed_result(monkeypatch):
    mock_client(monkeypatch, {"runId": "run-1", "status": "completed", "reply": "ok"})

    assert dsh_client.run_dsh({"runId": "run-1"})["status"] == "completed"


def test_run_dsh_preserves_a_safe_failure_status(monkeypatch):
    result = {"runId": "run-1", "status": "MODEL_FAILED", "reply": ""}
    mock_client(monkeypatch, result)

    assert dsh_client.run_dsh({"runId": "run-1"}) == result
    assert dsh_client.result_error_code(result) == "MODEL_FAILED"


def test_run_dsh_rejects_a_result_without_status(monkeypatch):
    mock_client(monkeypatch, {"runId": "run-1", "reply": "ok"})

    with pytest.raises(dsh_client.DSHUnavailable) as error:
        dsh_client.run_dsh({"runId": "run-1"})

    assert error.value.code == "DSH_INVALID_RESPONSE"


def test_process_run_persists_model_failure_code(tmp_path, monkeypatch):
    with connect(tmp_path / "chat.db") as db:
        init_db(db)
        conversation = chat.new_conversation(db, "device")
        request = chat.ChatMessageRequest(message_id="message-1", text="查询库存")
        queued = chat_runtime.enqueue(db, conversation["conversation_id"], request, "Teacher", "device")
        run = chat_runtime.claim(db, queued["run_id"])
        monkeypatch.setattr(
            chat_runtime,
            "run_dsh",
            lambda payload: {"runId": payload["runId"], "status": "MODEL_FAILED", "reply": ""},
        )

        response = chat_runtime.process_run(db, run, lambda *_args: None, lambda *_args: [])

        assert response["status"] == "failed"
        assert response["error_code"] == "MODEL_FAILED"
        assert db.execute("SELECT error FROM chat_runs WHERE id=?", (run["id"],)).fetchone()[0] == "MODEL_FAILED"
def test_voice_repackages_wav_metadata_and_rejects_wrong_format():
    import io
    import wave

    import pytest

    from consumable_assistant.dsh_client import canonical_voice_wave

    output = io.BytesIO()
    with wave.open(output, "wb") as source:
        source.setparams((1, 2, 16000, 2, "NONE", ""))
        source.writeframes(b"\x01\x00\x02\x00")
    canonical = output.getvalue()
    extra = b"LIST\x04\x00\x00\x00INFO"
    with_metadata = canonical[:4] + (len(canonical) + len(extra) - 8).to_bytes(4, "little") + canonical[8:36] + extra + canonical[36:]
    assert canonical_voice_wave(with_metadata) == canonical
    with pytest.raises(ValueError, match="不完整"):
        canonical_voice_wave(canonical[:-2])


def test_run_dsh_distinguishes_timeout_and_disconnect(monkeypatch):
    client_type = dsh_client.httpx.Client

    def timeout_client(**kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda _req: (_ for _ in ()).throw(httpx.ReadTimeout("timed out"))
        )
        return client_type(**kwargs)

    monkeypatch.setattr(dsh_client.httpx, "Client", timeout_client)
    with pytest.raises(dsh_client.DSHUnavailable) as timeout_err:
        dsh_client.run_dsh({"runId": "run-timeout"})
    assert timeout_err.value.code == "DSH_TIMEOUT"
    assert "超时" in str(timeout_err.value)

    def disconnect_client(**kwargs):
        kwargs["transport"] = httpx.MockTransport(
            lambda _req: (_ for _ in ()).throw(httpx.RemoteProtocolError("peer closed"))
        )
        return client_type(**kwargs)

    monkeypatch.setattr(dsh_client.httpx, "Client", disconnect_client)
    with pytest.raises(dsh_client.DSHUnavailable) as disc_err:
        dsh_client.run_dsh({"runId": "run-disc"})
    assert disc_err.value.code == "DSH_DISCONNECTED"
    assert "断开" in str(disc_err.value)


def test_failed_run_preserves_tool_results_syncs_health_and_supports_retry(tmp_path, monkeypatch):
    import contextlib

    from consumable_assistant import ledger as stock
    from consumable_assistant import school_relay

    with contextlib.closing(connect(tmp_path / "chat_retry.db")) as db:
        init_db(db)
        conversation = chat.new_conversation(db, "device")
        conv_id = conversation["conversation_id"]
        request = chat.ChatMessageRequest(message_id="msg-drop-1", text="查询100mL烧杯库存")
        queued = chat_runtime.enqueue(db, conv_id, request, "李老师", "device")
        run = chat_runtime.claim(db, queued["run_id"])
        chat_runtime.execute_tool(
            db,
            run["id"],
            run["callback_token"],
            "inventory_search",
            {"query": "烧杯"},
            lambda *_a: None,
            lambda *_a: [],
        )
        school_relay.record_upstream_failure("stream_interrupted", "上游模型网关流式连接中断，生成未完成。")
        monkeypatch.setattr(
            chat_runtime,
            "run_dsh",
            lambda payload: {"runId": payload["runId"], "status": "MODEL_FAILED", "reply": ""},
        )

        failed = chat_runtime.process_run(db, run, lambda *_a: None, lambda *_a: [])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "MODEL_FAILED"
        assert "中断" in failed["reply"]
        assert "重新发送" in failed["reply"]
        assert len(failed["tool_results"]) == 1
        assert failed["tool_results"][0]["tool"] == "inventory_search"

        health = db.execute("SELECT status, detail FROM service_health WHERE name='ai'").fetchone()
        assert health is not None
        assert health["status"] == "unavailable"
        assert "中断" in health["detail"]

        retried = chat_runtime.retry_run(db, run["id"], "李老师", "device")
        assert retried["status"] in ("queued", "running")
        assert retried["run_id"] != run["id"]

        # Duplicate retry while a run is already queued/running is rejected cleanly
        with pytest.raises(stock.Conflict):
            chat_runtime.retry_run(db, run["id"], "李老师", "device")

        # Cancelling the newly queued run writes a visible assistant cancellation message
        cancelled = chat_runtime.cancel_run(db, retried["run_id"])
        assert cancelled["status"] == "cancelled"
        last_assistant = db.execute(
            "SELECT content, result_json FROM chat_messages WHERE conversation_id=? AND role='assistant' ORDER BY rowid DESC LIMIT 1",
            (conv_id,),
        ).fetchone()
        assert "已取消" in last_assistant["content"]
        school_relay.clear_upstream_failure()


def test_force_ai_health_check_bypasses_throttle(tmp_path, monkeypatch):
    from consumable_assistant import genai

    db_path = tmp_path / "health.db"
    with connect(db_path) as db:
        init_db(db)
    monkeypatch.setattr(genai, "DB_PATH", db_path, raising=False)
    import consumable_assistant.database as database_mod
    monkeypatch.setattr(database_mod, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(genai, "LAST_HEALTH_CHECK", 0.0)
    monkeypatch.setattr(
        genai,
        "provider_entries",
        lambda: [{"name": "TokenRouter", "model": "deepseek-flash", "base_url": "https://llm.example.invalid/v1", "mode": "openai", "api_key": "sk-test", "primary": True}],
    )

    calls = []

    def fail_429(*_args, **_kwargs):
        calls.append("fail")
        genai.record_provider_check({"name": "TokenRouter", "model": "deepseek-flash", "base_url": "https://llm.example.invalid/v1"}, "unavailable", 0.0, "HTTP_429")
        return None

    monkeypatch.setattr(genai, "request_json", fail_429)
    first = genai.check_health(force=False)
    assert first["status"] == "unavailable"
    assert "429" in (first["detail"] or "")
    assert len(calls) == 1

    # Regular check within 60s returns cached status without probing again
    throttled = genai.check_health(force=False)
    assert throttled["status"] == "unavailable"
    assert len(calls) == 1

    # Forced check after >2s anti-double-click guard probes immediately
    genai.LAST_HEALTH_CHECK -= 3.0
    monkeypatch.setattr(
        genai,
        "request_json",
        lambda *_a, **_kw: {"operations": [{"action": "inbound", "quantity": 1}], "_provider": "TokenRouter", "_model": "deepseek-flash"},
    )
    forced = genai.check_health(force=True)
    assert forced["status"] == "available"
    assert "TokenRouter" in (forced["detail"] or "")
