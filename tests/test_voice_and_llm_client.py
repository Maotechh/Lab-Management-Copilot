"""Unit tests for local SenseVoice client, native Python Responses SSE client, and run recovery."""
from __future__ import annotations

import contextlib
import io
import json
import wave
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest

from consumable_assistant import chat, chat_runtime, genai, settings, voice_client
from consumable_assistant import ledger as stock
from consumable_assistant.agent import llm_client
from consumable_assistant.agent import runtime as agent_runtime
from consumable_assistant.database import connect, init_db
from scripts import configure_environment as environment


def _make_wav_bytes(frames_bytes: bytes = b"\x01\x00\x02\x00", nframes: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as source:
        source.setparams((1, 2, 16000, nframes, "NONE", ""))
        source.writeframes(frames_bytes)
    return buf.getvalue()


def _mock_llm_stream(monkeypatch, handler):
    monkeypatch.setattr(settings, "GENAI_API_KEY", "sk-test-fixture-only")
    monkeypatch.setattr(settings, "GENAI_BASE_URL", "https://llm.services.geekpie.club/v1")
    monkeypatch.setattr(settings, "GENAI_MODEL", "deepseek-flash")
    client_cls = httpx.Client
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        llm_client,
        "stream_client",
        lambda: client_cls(trust_env=False, transport=transport),
    )


def test_voice_repackages_wav_metadata_and_rejects_invalid_audio():
    canonical = _make_wav_bytes()
    extra = b"LIST\x04\x00\x00\x00INFO"
    with_metadata = (
        canonical[:4]
        + (len(canonical) + len(extra) - 8).to_bytes(4, "little")
        + canonical[8:36]
        + extra
        + canonical[36:]
    )
    assert voice_client.canonical_voice_wave(with_metadata) == canonical
    with pytest.raises(ValueError, match="不完整"):
        voice_client.canonical_voice_wave(canonical[:-2])
    with pytest.raises(ValueError, match="WAV"):
        voice_client.canonical_voice_wave(b"NOT_A_WAV")


def test_voice_transcribe_handles_success_and_transport_errors(monkeypatch):
    canonical = _make_wav_bytes()
    client_cls = voice_client.httpx.Client

    monkeypatch.setattr(
        voice_client.httpx,
        "Client",
        lambda **kw: client_cls(
            transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"text": "100mL烧杯两个"})),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    assert voice_client.transcribe(canonical)["text"] == "100mL烧杯两个"

    monkeypatch.setattr(
        voice_client.httpx,
        "Client",
        lambda **kw: client_cls(
            transport=httpx.MockTransport(
                lambda _r: (_ for _ in ()).throw(httpx.ReadTimeout("voice timeout"))
            ),
            **{k: v for k, v in kw.items() if k != "transport"},
        ),
    )
    with pytest.raises(voice_client.VoiceServiceUnavailable):
        voice_client.transcribe(canonical)

    monkeypatch.setenv("LAB_VOICE_URL", "https://remote.example.invalid/voice")
    with pytest.raises(ValueError, match="服务器本机"):
        voice_client.voice_service_url()


def test_llm_client_streams_text_and_tool_calls_and_clears_failure_state(monkeypatch):
    llm_client.record_upstream_failure("rate_limited", "previous 429", 429)
    assert llm_client.recent_upstream_failure() is not None

    args_json = json.dumps({"query": "烧杯"}, ensure_ascii=False)
    events = [
        {"type": "response.reasoning_text.delta", "delta": "内部思维链不应暴露"},
        {
            "type": "response.output_item.added",
            "item": {"id": "fc_1", "call_id": "call_abc", "type": "function_call", "name": "inventory_search"},
        },
        {"type": "response.function_call_arguments.delta", "item_id": "fc_1", "delta": args_json},
        {
            "type": "response.output_item.done",
            "item": {
                "id": "fc_1",
                "call_id": "call_abc",
                "type": "function_call",
                "name": "inventory_search",
                "arguments": args_json,
            },
        },
        {"type": "response.output_text.delta", "delta": "正在查询"},
        {"type": "response.output_text.delta", "delta": "库存..."},
        {"type": "response.completed", "response": {"output": []}},
    ]
    sse_body = "".join(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n" for ev in events).encode("utf-8")
    deltas: list[str] = []
    thinking_signals: list[bool] = []
    _mock_llm_stream(
        monkeypatch,
        lambda _req: httpx.Response(
            200,
            content=sse_body,
            headers={"Content-Type": "text/event-stream"},
        ),
    )

    turn = llm_client.run_responses_turn(
        instructions="你是助手",
        inputs=[{"role": "user", "content": "查询烧杯"}],
        tools=[{"type": "function", "name": "inventory_search", "parameters": {"type": "object"}}],
        on_text_delta=deltas.append,
        on_thinking=lambda: thinking_signals.append(True),
    )
    assert turn.text == "正在查询库存..."
    assert "内部思维链" not in turn.text
    assert deltas == ["正在查询", "库存..."]
    assert thinking_signals == [True]
    assert turn.tool_calls == [
        {"call_id": "call_abc", "name": "inventory_search", "arguments": args_json}
    ]
    assert llm_client.recent_upstream_failure() is None


def test_llm_client_redacts_upstream_errors_and_detects_truncated_streams(monkeypatch):
    llm_client.clear_upstream_failure()

    # 1. HTTP 429 rate limit: secret body never leaked
    _mock_llm_stream(
        monkeypatch,
        lambda _req: httpx.Response(
            429,
            content=b'{"error":"sk-secret-upstream-detail"}',
            headers={"Content-Type": "application/json"},
        ),
    )
    with pytest.raises(llm_client.LLMError) as err_429:
        llm_client.run_responses_turn(instructions="sys", inputs=[{"role": "user", "content": "hi"}])
    assert err_429.value.code == "MODEL_RATE_LIMITED"
    assert "secret" not in str(err_429.value)
    rec_429 = llm_client.recent_upstream_failure()
    assert rec_429 is not None and rec_429["kind"] == "rate_limited"
    assert "secret" not in str(rec_429["reason"])

    # 2. Truncated SSE stream without response.completed / [DONE]
    _mock_llm_stream(
        monkeypatch,
        lambda _req: httpx.Response(
            200,
            content=b'data: {"type":"response.created"}\n\n',
            headers={"Content-Type": "text/event-stream"},
        ),
    )
    with pytest.raises(llm_client.LLMError) as err_trunc:
        llm_client.run_responses_turn(instructions="sys", inputs=[{"role": "user", "content": "hi"}])
    assert err_trunc.value.code == "MODEL_DISCONNECTED"
    rec_trunc = llm_client.recent_upstream_failure()
    assert rec_trunc is not None and rec_trunc["kind"] == "stream_interrupted"

    # 3. Upstream response.failed event redacts sensitive message
    _mock_llm_stream(
        monkeypatch,
        lambda _req: httpx.Response(
            200,
            content=b'data: {"type":"response.failed","error":{"message":"sensitive-token-detail"}}\n\n',
            headers={"Content-Type": "text/event-stream"},
        ),
    )
    with pytest.raises(llm_client.LLMError) as err_failed:
        llm_client.run_responses_turn(instructions="sys", inputs=[{"role": "user", "content": "hi"}])
    assert err_failed.value.code == "MODEL_FAILED"
    assert "sensitive" not in str(err_failed.value)

    # 4. Timeout classification
    _mock_llm_stream(
        monkeypatch,
        lambda _req: (_ for _ in ()).throw(httpx.ReadTimeout("upstream timed out")),
    )
    with pytest.raises(llm_client.LLMError) as err_timeout:
        llm_client.run_responses_turn(instructions="sys", inputs=[{"role": "user", "content": "hi"}])
    assert err_timeout.value.code == "MODEL_TIMEOUT"


def test_failed_run_preserves_tool_results_syncs_health_and_supports_retry(tmp_path, monkeypatch):
    with contextlib.closing(connect(tmp_path / "chat_retry.db")) as db:
        init_db(db)
        conversation = chat.new_conversation(db, "device")
        conv_id = conversation["conversation_id"]
        request = chat.ChatMessageRequest(message_id="msg-drop-1", text="查询100mL烧杯库存")
        queued = chat_runtime.enqueue(db, conv_id, request, "李老师", "device")
        run = chat_runtime.claim(db, queued["run_id"])

        turns = iter(
            [
                llm_client.TurnResult(
                    text="",
                    tool_calls=[
                        {"call_id": "call_1", "name": "inventory_search", "arguments": '{"query":"烧杯"}'}
                    ],
                ),
                None,
            ]
        )

        def scripted_turn(**_kwargs):
            step = next(turns)
            if step is None:
                llm_client.record_upstream_failure("stream_interrupted", "模型响应流在完成前中途断开")
                raise llm_client.LLMError(
                    "与模型网关的连接中途断开，您的消息已保存，可直接点击下方「重新发送」重试。",
                    code="MODEL_DISCONNECTED",
                    detail="模型响应流在完成前中途断开",
                )
            return step

        monkeypatch.setattr(agent_runtime, "run_responses_turn", scripted_turn)

        failed = chat_runtime.process_run(db, run, lambda *_a: None, lambda *_a: [])
        assert failed["status"] == "failed"
        assert failed["error_code"] == "MODEL_DISCONNECTED"
        assert "断开" in failed["reply"]
        assert "重新发送" in failed["reply"]
        assert len(failed["tool_results"]) == 1
        assert failed["tool_results"][0]["tool"] == "inventory_search"
        assert failed["tool_trace"][0]["label"] == "查询耗材库存"
        assert "烧杯" in failed["tool_trace"][0]["query_summary"]
        step_events = [
            json.loads(r["payload"])
            for r in db.execute(
                "SELECT payload FROM chat_events WHERE conversation_id=? AND kind='tool_step' ORDER BY id",
                (conv_id,),
            ).fetchall()
        ]
        assert any(ev["status"] == "running" and "烧杯" in ev["query_summary"] for ev in step_events)
        assert any(ev["status"] == "done" and ev["name"] == "inventory_search" for ev in step_events)
        assert db.execute("SELECT error FROM chat_runs WHERE id=?", (run["id"],)).fetchone()[0] == "MODEL_DISCONNECTED"

        health = db.execute("SELECT status, detail FROM service_health WHERE name='ai'").fetchone()
        assert health is not None
        assert health["status"] == "unavailable"
        assert "断开" in health["detail"]

        retried = chat_runtime.retry_run(db, run["id"], "李老师", "device")
        assert retried["status"] in ("queued", "running")
        assert retried["run_id"] != run["id"]

        with pytest.raises(stock.Conflict):
            chat_runtime.retry_run(db, run["id"], "李老师", "device")

        cancelled = chat_runtime.cancel_run(db, retried["run_id"])
        assert cancelled["status"] == "cancelled"
        last_assistant = db.execute(
            "SELECT content FROM chat_messages WHERE conversation_id=? AND role='assistant' ORDER BY rowid DESC LIMIT 1",
            (conv_id,),
        ).fetchone()
        assert "已取消" in last_assistant["content"]
        llm_client.clear_upstream_failure()


@pytest.mark.parametrize(
    "endpoint,key,status,expected_path",
    [
        ("http://retired.invalid", "test", None, None),
        (settings.SCHOOL_RESPONSE_URL, "", None, None),
        (settings.SCHOOL_RESPONSE_URL, "test", 401, "/v1/responses"),
        (settings.SCHOOL_RESPONSE_URL, "test", 200, "/v1/responses"),
        (settings.DEFAULT_BASE_URL, "test", 200, "/v1/responses"),
        (settings.LEGACY_SCHOOL_RESPONSE_URL, "test", 200, "/api/v1/response"),
    ],
)
def test_deployment_preflight_is_read_only(tmp_path, monkeypatch, endpoint, key, status, expected_path):
    path = tmp_path / "environment"
    original = f"GENAI_BASE_URL={endpoint}\nGENAI_API_KEY={key}\n"
    path.write_text(original, encoding="utf-8")
    calls = []
    connection = SimpleNamespace(
        request=lambda *args: calls.append(args),
        close=lambda: None,
        getresponse=lambda: nullcontext(SimpleNamespace(status=status)),
    )
    monkeypatch.setattr(environment.http.client, "HTTPSConnection", lambda *args, **kw: connection)
    with nullcontext() if status == 200 else pytest.raises(SystemExit):
        environment.preflight(path)
    assert path.read_text(encoding="utf-8") == original
    if status:
        assert calls[0][:2] == ("POST", expected_path)
        assert calls[0][3]["Authorization"] == "Bearer test"
    else:
        assert not calls


def test_force_ai_health_check_bypasses_throttle(tmp_path, monkeypatch):
    import consumable_assistant.database as database_mod

    db_path = tmp_path / "health.db"
    with connect(db_path) as db:
        init_db(db)
    monkeypatch.setattr(genai, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(database_mod, "DB_PATH", db_path, raising=False)
    monkeypatch.setattr(genai, "LAST_HEALTH_CHECK", 0.0)
    monkeypatch.setattr(
        genai,
        "provider_entries",
        lambda: [
            {
                "name": "TokenRouter",
                "model": "deepseek-flash",
                "base_url": "https://llm.example.invalid/v1",
                "mode": "openai",
                "api_key": "sk-test",
                "primary": True,
            }
        ],
    )

    calls = []

    def fail_429(*_args, **_kwargs):
        calls.append("fail")
        genai.record_provider_check(
            {"name": "TokenRouter", "model": "deepseek-flash", "base_url": "https://llm.example.invalid/v1"},
            "unavailable",
            0.0,
            "HTTP_429",
        )
        return None

    monkeypatch.setattr(genai, "request_json", fail_429)
    first = genai.check_health(force=False)
    assert first["status"] == "unavailable"
    assert "429" in (first["detail"] or "")
    assert len(calls) == 1

    throttled = genai.check_health(force=False)
    assert throttled["status"] == "unavailable"
    assert len(calls) == 1

    genai.LAST_HEALTH_CHECK -= 3.0
    monkeypatch.setattr(
        genai,
        "request_json",
        lambda *_a, **_kw: {
            "operations": [{"action": "inbound", "quantity": 1}],
            "_provider": "TokenRouter",
            "_model": "deepseek-flash",
        },
    )
    forced = genai.check_health(force=True)
    assert forced["status"] == "available"
    assert "TokenRouter" in (forced["detail"] or "")