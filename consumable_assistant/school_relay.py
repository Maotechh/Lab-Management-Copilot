"""Private streaming adapter for the pinned DSH Responses provider."""
from __future__ import annotations

import os
import secrets
import time
from contextlib import AsyncExitStack

import anyio
import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from . import settings

router = APIRouter()


LAST_UPSTREAM_FAILURE: dict[str, object] | None = None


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


def _classify_gateway_status(status_code: int) -> tuple[str, str]:
    if status_code in (401, 403):
        return ("auth_failed", f"模型接口鉴权未通过（HTTP {status_code}）")
    if status_code == 429:
        return ("rate_limited", "模型接口请求过于频繁或额度受限（HTTP 429）")
    if 500 <= status_code < 600:
        return ("upstream_5xx", f"模型网关服务异常（HTTP {status_code}）")
    if status_code != 200:
        return ("unexpected_status", f"模型网关返回异常状态（HTTP {status_code}）")
    return ("unexpected_media", "模型网关未返回有效的流式事件响应")


def stream_client():
    return httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=httpx.Timeout(300, connect=5))


class SchoolStream(Response):
    def __init__(self, payload: dict, url: str | None = None):
        super().__init__()
        self.payload = payload
        self.url = url or settings.resolve_response_gateway() or settings.SCHOOL_RESPONSE_URL

    async def __call__(self, scope, receive, send):
        stack = AsyncExitStack()
        try:
            async with anyio.create_task_group() as tasks:
                async def disconnect():
                    while (await receive())["type"] != "http.disconnect":
                        pass
                    tasks.cancel_scope.cancel()

                tasks.start_soon(disconnect)
                try:
                    client = await stack.enter_async_context(stream_client())
                    upstream = await stack.enter_async_context(client.stream(
                        "POST", self.url, json=self.payload,
                        headers={"Authorization": f"Bearer {settings.GENAI_API_KEY}", "Accept": "text/event-stream"},
                    ))
                    media = upstream.headers.get("content-type", "").split(";")[0].strip().lower()
                    if upstream.status_code != 200 or media != "text/event-stream":
                        kind, reason = _classify_gateway_status(upstream.status_code)
                        record_upstream_failure(kind, reason, upstream.status_code)
                        raise ValueError("Unexpected school gateway response")
                except httpx.TimeoutException:
                    record_upstream_failure("timeout", "连接或等待模型网关响应超时")
                    await JSONResponse({"detail": "School streaming gateway unavailable"}, 502)(scope, receive, send)
                except httpx.ConnectError:
                    record_upstream_failure("connect_error", "无法连接到模型网关服务")
                    await JSONResponse({"detail": "School streaming gateway unavailable"}, 502)(scope, receive, send)
                except (httpx.HTTPError, ValueError) as exc:
                    if not isinstance(exc, ValueError):
                        record_upstream_failure("network_error", "模型网关网络请求异常")
                    await JSONResponse({"detail": "School streaming gateway unavailable"}, 502)(scope, receive, send)
                else:
                    async def chunks():
                        completed = False
                        failed_event = False
                        tail = b""
                        try:
                            async for chunk in upstream.aiter_bytes():
                                window = tail + chunk
                                if b'"response.completed"' in window or b"data: [DONE]" in window:
                                    completed = True
                                if (
                                    b'"response.failed"' in window
                                    or b'"response.incomplete"' in window
                                    or b"event: error" in window
                                    or b'"type":"error"' in window
                                    or b'"type": "error"' in window
                                ):
                                    failed_event = True
                                tail = window[-128:]
                                yield chunk
                        except httpx.TimeoutException:
                            record_upstream_failure("stream_timeout", "模型生成过程中响应超时中断")
                            yield b'\n\nevent: error\ndata: {"type":"error","code":"upstream_disconnected","message":"School stream interrupted"}\n\n'
                        except httpx.HTTPError:
                            record_upstream_failure("stream_interrupted", "模型流式输出连接中途断开")
                            yield b'\n\nevent: error\ndata: {"type":"error","code":"upstream_disconnected","message":"School stream interrupted"}\n\n'
                        else:
                            if failed_event:
                                record_upstream_failure("stream_error", "模型流式生成中途返回错误或未完成")
                            elif not completed:
                                record_upstream_failure("stream_interrupted", "模型流式输出连接中途断开")
                            else:
                                clear_upstream_failure()

                    stream = StreamingResponse(chunks(), media_type="text/event-stream",
                                               headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
                    await stream.stream_response(send)
                finally:
                    tasks.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                await stack.aclose()


@router.post("/api/internal/school/responses", include_in_schema=False)
async def relay(request: Request):
    expected = os.environ.get("LAB_DSH_RELAY_TOKEN", "")
    authorization = request.headers.get("authorization", "").encode()
    if (not request.client or request.client.host not in {"127.0.0.1", "::1"} or not expected
            or not secrets.compare_digest(authorization, f"Bearer {expected}".encode())):
        raise HTTPException(403, "Local DSH authentication required")
    upstream_url = settings.resolve_response_gateway()
    if not settings.GENAI_API_KEY or not upstream_url:
        raise HTTPException(503, "School gateway not configured")
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "Invalid Responses request") from None
    if (not isinstance(body, dict) or body.get("model") not in settings.QUALIFIED_MODELS or body.get("stream") is not True
            or not isinstance(body.get("input"), (str, list))):
        raise HTTPException(400, "Expected a streaming qualified Responses request")
    payload = {key: body[key] for key in ("model", "input", "instructions", "stream", "tools", "tool_choice") if key in body}
    payload["model"] = settings.GENAI_MODEL
    inputs = payload["input"]
    if isinstance(inputs, list) and inputs and isinstance(inputs[0], dict) and inputs[0].get("role") in {"system", "developer"}:
        system = inputs[0].get("content")
        if isinstance(system, list) and all(isinstance(part, dict) and part.get("type") == "input_text" and isinstance(part.get("text"), str) for part in system):
            system = "\n".join(part["text"] for part in system)
        if isinstance(system, str) and not payload.get("instructions"):
            payload.update(instructions=system, input=inputs[1:])
    if not isinstance(payload.get("tools", []), list) or any(
        not isinstance(tool, dict) or tool.get("type") != "function" for tool in payload.get("tools", [])
    ):
        raise HTTPException(400, "Only application function tools are supported")
    payload.update(max_output_tokens=settings.GENAI_MAX_OUTPUT_TOKENS, temperature=settings.GENAI_TEMPERATURE)
    return SchoolStream(payload, url=upstream_url)
