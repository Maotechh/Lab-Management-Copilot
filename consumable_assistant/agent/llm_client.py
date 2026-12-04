"""Native Python streaming client for the OpenAI-compatible Responses API."""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from .. import settings

LAST_UPSTREAM_FAILURE: dict[str, object] | None = None


class LLMError(RuntimeError):
    """Structured error raised when an LLM streaming turn cannot complete."""

    def __init__(self, message: str, code: str = "MODEL_FAILED", detail: str | None = None):
        super().__init__(message)
        self.code = code
        self.detail = detail or message


@dataclass
class TurnResult:
    text: str = ""
    tool_calls: list[dict[str, str]] = field(default_factory=list)
    raw_items: list[dict[str, Any]] = field(default_factory=list)


def record_upstream_failure(kind: str, reason: str, status_code: int | None = None) -> None:
    global LAST_UPSTREAM_FAILURE
    LAST_UPSTREAM_FAILURE = {
        "kind": kind,
        "reason": reason,
        "status_code": status_code,
        "recorded_at": time.monotonic(),
    }


def clear_upstream_failure() -> None:
    global LAST_UPSTREAM_FAILURE
    LAST_UPSTREAM_FAILURE = None


def recent_upstream_failure(max_age: float = 90.0) -> dict[str, object] | None:
    entry = LAST_UPSTREAM_FAILURE
    if not entry:
        return None
    recorded_at = entry.get("recorded_at")
    if not isinstance(recorded_at, (int, float)) or time.monotonic() - recorded_at > max_age:
        return None
    return {k: v for k, v in entry.items() if k != "recorded_at"}


def stream_client() -> httpx.Client:
    return httpx.Client(
        trust_env=False,
        follow_redirects=False,
        timeout=httpx.Timeout(settings.GENAI_PROVIDER_TIMEOUT, connect=8.0),
    )


def resolve_endpoint(base_url: str | None = None) -> str:
    candidate = base_url if base_url is not None else (settings.GENAI_BASE_URL or settings.GENAI_RESPONSE_URL)
    url = settings.resolve_response_gateway(candidate)
    if not url:
        record_upstream_failure("unconfigured", "模型网关地址未配置或未在允许列表中")
        raise LLMError(
            "AI 模型网关地址未配置或未在允许列表中，请联系管理员检查环境变量配置。",
            code="MODEL_UNCONFIGURED",
            detail="AI 网关地址未配置",
        )
    return url


def _raise_http_status_error(status_code: int) -> None:
    if status_code in (401, 403):
        detail = f"模型接口鉴权未通过（HTTP {status_code}）"
        record_upstream_failure("auth_failed", detail, status_code)
        raise LLMError(
            f"{detail}，请联系管理员检查 API 密钥配置。",
            code="MODEL_AUTH_FAILED",
            detail=detail,
        )
    if status_code == 429:
        detail = "模型接口请求过于频繁或额度受限（HTTP 429）"
        record_upstream_failure("rate_limited", detail, status_code)
        raise LLMError(
            f"{detail}，您的消息已保存，请稍候点击下方「重新发送」重试。",
            code="MODEL_RATE_LIMITED",
            detail=detail,
        )
    if 500 <= status_code < 600:
        detail = f"模型网关服务异常（HTTP {status_code}）"
        record_upstream_failure("upstream_5xx", detail, status_code)
        raise LLMError(
            f"{detail}，您的消息已保存，可直接点击下方「重新发送」重试。",
            code="MODEL_FAILED",
            detail=detail,
        )
    detail = f"模型网关返回异常状态（HTTP {status_code}）"
    record_upstream_failure("unexpected_status", detail, status_code)
    raise LLMError(
        f"{detail}，您的消息已保存，可直接点击下方「重新发送」重试。",
        code="MODEL_FAILED",
        detail=detail,
    )


def _extract_output_items(
    output_items: list[Any],
    text_parts: list[str],
    tool_calls: list[dict[str, str]],
    raw_items: list[dict[str, Any]],
    seen_call_ids: set[str],
) -> None:
    has_text = bool(text_parts)
    for item in output_items:
        if not isinstance(item, dict):
            continue
        raw_items.append(item)
        if item.get("type") == "function_call":
            call_id = str(item.get("call_id") or item.get("id") or f"call_{len(tool_calls) + 1}")
            name = str(item.get("name") or "")
            args_str = item.get("arguments")
            if not isinstance(args_str, str) or not args_str:
                args_str = "{}"
            if name and call_id not in seen_call_ids:
                seen_call_ids.add(call_id)
                tool_calls.append({"call_id": call_id, "name": name, "arguments": args_str})
        elif item.get("type") == "message" and not has_text:
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in {"output_text", "text"}:
                    txt = part.get("text")
                    if isinstance(txt, str) and txt:
                        text_parts.append(txt)


def run_responses_turn(
    *,
    instructions: str,
    inputs: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    on_text_delta: Callable[[str], None] | None = None,
    on_thinking: Callable[[], None] | None = None,
    on_tool_call_delta: Callable[[str, str, str], None] | None = None,
    endpoint_url: str | None = None,
) -> TurnResult:
    if not settings.GENAI_API_KEY:
        detail = "AI 模型密钥未配置"
        record_upstream_failure("unconfigured", detail)
        raise LLMError(
            "AI 模型密钥未配置，请联系管理员检查服务器配置。",
            code="MODEL_UNCONFIGURED",
            detail=detail,
        )
    if should_cancel and should_cancel():
        raise LLMError("该运行已取消", code="RUN_CANCELLED", detail="用户已取消")

    url = endpoint_url or resolve_endpoint()
    payload: dict[str, Any] = {
        "model": settings.GENAI_MODEL,
        "instructions": instructions,
        "input": inputs,
        "stream": True,
        "max_output_tokens": settings.GENAI_MAX_OUTPUT_TOKENS,
        "temperature": settings.GENAI_TEMPERATURE,
    }
    if tools:
        payload["tools"] = tools

    headers = {
        "Authorization": f"Bearer {settings.GENAI_API_KEY}",
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }

    text_parts: list[str] = []
    arg_buffers: dict[str, list[str]] = {}
    added_calls: dict[str, dict[str, str]] = {}
    tool_calls: list[dict[str, str]] = []
    raw_items: list[dict[str, Any]] = []
    seen_call_ids: set[str] = set()
    completed = False

    try:
        with stream_client() as client:
            with client.stream("POST", url, headers=headers, json=payload) as response:
                if response.status_code != 200:
                    _raise_http_status_error(response.status_code)
                content_type = response.headers.get("content-type", "").lower()
                if "text/event-stream" not in content_type:
                    if "application/json" in content_type:
                        raw_body = response.read()
                        try:
                            doc = json.loads(raw_body)
                        except ValueError:
                            doc = None
                        if isinstance(doc, dict) and isinstance(doc.get("output"), list):
                            _extract_output_items(
                                doc["output"], text_parts, tool_calls, raw_items, seen_call_ids
                            )
                            if not text_parts and isinstance(doc.get("output_text"), str) and doc["output_text"]:
                                text_parts.append(doc["output_text"])
                            clear_upstream_failure()
                            return TurnResult(
                                text="".join(text_parts).strip(),
                                tool_calls=tool_calls,
                                raw_items=raw_items,
                            )
                    detail = "模型网关未返回有效的流式事件响应"
                    record_upstream_failure("unexpected_media", detail, response.status_code)
                    raise LLMError(
                        "模型网关响应格式异常，您的消息已保存，可直接点击下方「重新发送」重试。",
                        code="MODEL_FAILED",
                        detail=detail,
                    )

                data_lines: list[str] = []
                notified_thinking = False

                def handle_payload(raw_data: str) -> bool:
                    nonlocal completed, notified_thinking
                    if raw_data == "[DONE]":
                        completed = True
                        return True
                    try:
                        event = json.loads(raw_data)
                    except ValueError:
                        return False
                    if not isinstance(event, dict):
                        return False
                    ev_type = event.get("type")
                    if ev_type == "response.output_text.delta":
                        delta = event.get("delta")
                        if isinstance(delta, str) and delta:
                            text_parts.append(delta)
                            if on_text_delta:
                                on_text_delta(delta)
                    elif ev_type in {
                        "response.reasoning_summary_text.delta",
                        "response.reasoning_text.delta",
                        "response.reasoning.delta",
                    }:
                        # Signal thinking state without exposing internal chain-of-thought text
                        if not notified_thinking and on_thinking:
                            notified_thinking = True
                            on_thinking()
                    elif ev_type == "response.output_item.added":
                        item = event.get("item")
                        if isinstance(item, dict) and item.get("type") == "function_call":
                            key = str(item.get("id") or event.get("output_index") or "")
                            if key:
                                call_id_val = str(item.get("call_id") or item.get("id") or key)
                                name_val = str(item.get("name") or "")
                                added_calls[key] = {
                                    "call_id": call_id_val,
                                    "name": name_val,
                                }
                                arg_buffers.setdefault(key, [])
                                if name_val and on_tool_call_delta:
                                    on_tool_call_delta(call_id_val, name_val, "")
                    elif ev_type == "response.function_call_arguments.delta":
                        key = str(event.get("item_id") or event.get("output_index") or "")
                        delta = event.get("delta")
                        if key and isinstance(delta, str):
                            arg_buffers.setdefault(key, []).append(delta)
                    elif ev_type == "response.function_call_arguments.done":
                        key = str(event.get("item_id") or event.get("output_index") or "")
                        arguments = event.get("arguments")
                        if key and isinstance(arguments, str):
                            arg_buffers[key] = [arguments]
                            meta = added_calls.get(key, {})
                            if meta.get("name") and on_tool_call_delta:
                                on_tool_call_delta(
                                    meta.get("call_id") or key,
                                    meta["name"],
                                    arguments,
                                )
                    elif ev_type == "response.output_item.done":
                        item = event.get("item")
                        if isinstance(item, dict):
                            raw_items.append(item)
                            if item.get("type") == "function_call":
                                key = str(item.get("id") or event.get("output_index") or "")
                                meta = added_calls.get(key, {})
                                call_id = str(
                                    item.get("call_id")
                                    or meta.get("call_id")
                                    or key
                                    or f"call_{len(tool_calls) + 1}"
                                )
                                name = str(item.get("name") or meta.get("name") or "")
                                args_str = item.get("arguments")
                                if not isinstance(args_str, str) or not args_str:
                                    args_str = "".join(arg_buffers.get(key, [])) or "{}"
                                if name and call_id not in seen_call_ids:
                                    seen_call_ids.add(call_id)
                                    tool_calls.append(
                                        {
                                            "call_id": call_id,
                                            "name": name,
                                            "arguments": args_str,
                                        }
                                    )
                            elif item.get("type") == "message" and not text_parts:
                                for part in item.get("content") or []:
                                    if isinstance(part, dict) and part.get("type") in {"output_text", "text"}:
                                        txt = part.get("text")
                                        if isinstance(txt, str) and txt:
                                            text_parts.append(txt)
                    elif ev_type in {"response.failed", "response.incomplete", "error"}:
                        detail = "模型流式生成中途返回失败事件"
                        record_upstream_failure("stream_error", detail)
                        raise LLMError(
                            "模型生成响应时返回错误事件，您的消息已保存，可直接点击下方「重新发送」重试。",
                            code="MODEL_FAILED",
                            detail=detail,
                        )
                    elif ev_type == "response.completed":
                        resp_obj = event.get("response")
                        if isinstance(resp_obj, dict) and isinstance(resp_obj.get("output"), list):
                            _extract_output_items(
                                resp_obj["output"], text_parts, tool_calls, raw_items, seen_call_ids
                            )
                        completed = True
                        return True
                    return False

                for line in response.iter_lines():
                    if should_cancel and should_cancel():
                        raise LLMError("该运行已取消", code="RUN_CANCELLED", detail="用户已取消")
                    stripped = line.strip()
                    if not stripped:
                        if data_lines:
                            raw_block = "\n".join(data_lines).strip()
                            data_lines.clear()
                            if raw_block and handle_payload(raw_block):
                                break
                        continue
                    if stripped.startswith("data:"):
                        payload_line = stripped[5:].strip()
                        if payload_line == "[DONE]":
                            completed = True
                            break
                        try:
                            json.loads(payload_line)
                        except ValueError:
                            data_lines.append(payload_line)
                        else:
                            data_lines.clear()
                            if handle_payload(payload_line):
                                break

                if not completed and data_lines:
                    raw_block = "\n".join(data_lines).strip()
                    data_lines.clear()
                    if raw_block:
                        handle_payload(raw_block)

    except LLMError:
        raise
    except httpx.TimeoutException as exc:
        detail = "连接或等待模型网关响应超时"
        record_upstream_failure("timeout", detail)
        raise LLMError(
            "等待模型响应超时，您的消息已保存，可直接点击下方「重新发送」重试。",
            code="MODEL_TIMEOUT",
            detail=detail,
        ) from exc
    except httpx.ConnectError as exc:
        detail = "无法连接到模型网关服务"
        record_upstream_failure("connect_error", detail)
        raise LLMError(
            "无法连接到模型网关服务，您的消息已保存，请稍候点击下方「重新发送」重试。",
            code="MODEL_DISCONNECTED",
            detail=detail,
        ) from exc
    except (httpx.RemoteProtocolError, httpx.ReadError, httpx.HTTPError) as exc:
        detail = "模型响应流在完成前中途断开"
        record_upstream_failure("stream_interrupted", detail)
        raise LLMError(
            "与模型网关的连接中途断开，您的消息已保存，可直接点击下方「重新发送」重试。",
            code="MODEL_DISCONNECTED",
            detail=detail,
        ) from exc

    if not completed:
        detail = "模型响应流未收到完成事件即结束"
        record_upstream_failure("stream_interrupted", detail)
        raise LLMError(
            "模型响应在完成前提前结束，您的消息已保存，可直接点击下方「重新发送」重试。",
            code="MODEL_DISCONNECTED",
            detail=detail,
        )

    clear_upstream_failure()
    return TurnResult(
        text="".join(text_parts).strip(),
        tool_calls=tool_calls,
        raw_items=raw_items,
    )