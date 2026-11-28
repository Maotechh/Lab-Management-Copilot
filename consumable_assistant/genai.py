from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from .settings import (
    DEFAULT_PROVIDER_NAME,
    GENAI_API_KEY,
    GENAI_BASE_URL,
    GENAI_COMPLETION_URL,
    GENAI_MAX_OUTPUT_TOKENS,
    GENAI_MODE,
    GENAI_MODEL,
    GENAI_PROVIDER_TIMEOUT,
    GENAI_RESPONSE_URL,
    GENAI_TEMPERATURE,
    GENAI_TOTAL_TIMEOUT,
    QUALIFIED_MODELS,
)

AI_REQUIRED = os.environ.get("GENAI_REQUIRED", "1") != "0"
HEALTH_LOCK = threading.Lock()
LAST_HEALTH_CHECK = 0.0
LOGGER = logging.getLogger(__name__)
MAX_PROVIDER_CALLS = 8
HEALTH_INTERVAL = 300


class AIUnavailable(RuntimeError):
    pass


def record_health(state: str, detail: str) -> None:
    from .database import connect

    try:
        with connect() as conn:
            conn.execute(
                "INSERT INTO service_health(name,status,detail) VALUES ('ai',?,?) ON CONFLICT(name) DO UPDATE SET status=excluded.status,detail=excluded.detail,checked_at=CURRENT_TIMESTAMP",
                (state, detail),
            )
    except sqlite3.Error:
        LOGGER.warning("Unable to persist AI health status")


def status() -> dict[str, Any]:
    from .database import connect

    result = {
        "configured": model_is_enabled(),
        "required": AI_REQUIRED,
        "model": GENAI_MODEL,
        "status": "unknown",
        "checked_at": None,
        "provider": None,
        "providers": [],
    }
    try:
        with connect() as conn:
            row = conn.execute(
                "SELECT * FROM service_health WHERE name='ai'"
            ).fetchone()
        if row:
            result.update(dict(row))
    except (sqlite3.Error, ValueError):
        LOGGER.warning("Unable to read AI health status")
    if not result["configured"]:
        result["status"] = "unconfigured"
    try:
        configured_names = {entry["name"] for entry in provider_entries()}
        with connect() as conn:
            all_checks = [
                dict(row)
                for row in conn.execute(
                    "SELECT provider,model,status,checked_at,elapsed_ms,error_type FROM ai_provider_checks ORDER BY checked_at DESC"
                )
            ]
        active_checks = [item for item in all_checks if item["provider"] in configured_names] if configured_names else all_checks
        result["providers"] = active_checks or all_checks
        available = [item for item in result["providers"] if item["status"] == "available"]
        if available:
            result["provider"] = available[0]["provider"]
    except sqlite3.Error:
        LOGGER.warning("Unable to read model provider checks")
    return result


def _describe_provider_error(error_type: str | None) -> str:
    if not error_type:
        return "模型请求未成功"
    if error_type in {"ConnectTimeout", "ReadTimeout", "PoolTimeout", "WriteTimeout", "TimeoutException"}:
        return "连接或等待模型响应超时"
    if error_type in {"ConnectError", "NetworkError"}:
        return "无法连接到模型网关"
    if error_type in {"RemoteProtocolError", "ReadError"}:
        return "模型响应连接中途断开"
    if error_type.startswith("HTTP_401") or error_type.startswith("HTTP_403"):
        return f"模型接口鉴权未通过（{error_type.replace('_', ' ')}）"
    if error_type.startswith("HTTP_429"):
        return "模型接口请求过于频繁或额度受限（HTTP 429）"
    if error_type.startswith("HTTP_5"):
        return f"模型网关服务异常（{error_type.replace('_', ' ')}）"
    if error_type.startswith("HTTP_"):
        return f"模型网关返回异常（{error_type.replace('_', ' ')}）"
    if error_type == "AIUnavailable":
        return "模型返回内容未通过格式检查"
    return f"模型连接异常（{error_type}）"


def check_health(force: bool = False) -> dict[str, Any]:
    global LAST_HEALTH_CHECK
    with HEALTH_LOCK:
        cooldown = 2.0 if force else 60.0
        if LAST_HEALTH_CHECK and time.monotonic() - LAST_HEALTH_CHECK < cooldown:
            return status()
        result = _check_health()
        LAST_HEALTH_CHECK = time.monotonic()
        return result


def _check_health() -> dict[str, Any]:
    if not model_is_enabled():
        record_health("unconfigured", "AI 凭据尚未配置")
    else:
        try:
            parsed = request_json(
                SYSTEM_PROMPT,
                build_prompt("100mL烧杯入库1个"),
                validator=lambda value: bool(
                    isinstance(value.get("operations"), list)
                    and any(
                        op.get("action") == "inbound"
                        and str(op.get("quantity")) in ("1", "1.0")
                        for op in value["operations"]
                        if isinstance(op, dict)
                    )
                ),
                max_output_tokens=GENAI_MAX_OUTPUT_TOKENS,
            )
            if not parsed:
                current = status()
                latest_err = current["providers"][0].get("error_type") if current.get("providers") else None
                record_health("unavailable", _describe_provider_error(latest_err))
            else:
                provider_label = str(parsed.get("_provider") or parsed.get("_model") or GENAI_MODEL)
                model_label = str(parsed.get("_model") or GENAI_MODEL)
                detail = f"{provider_label} ({model_label})" if provider_label != model_label else provider_label
                record_health("available", detail)
        except (AIUnavailable, httpx.HTTPError, ValueError) as exc:
            record_health("unavailable", _describe_provider_error(type(exc).__name__))
    return status()


def model_is_enabled() -> bool:
    return bool(provider_entries())


def parse_inventory_message(text: str) -> dict[str, Any] | None:
    if not model_is_enabled():
        return None
    parsed = request_json(
        SYSTEM_PROMPT,
        build_prompt(text),
        validator=valid_inventory_result,
        max_output_tokens=GENAI_MAX_OUTPUT_TOKENS,
    )
    if not parsed:
        record_health("unavailable", "校内模型请求在有限重试后未成功")
        raise AIUnavailable("校内 AI 暂时不可用，请稍后重试")
    model = str(parsed.pop("_model", GENAI_MODEL))
    provider = str(parsed.pop("_provider", ""))
    parsed["model"] = model
    parsed["provider"] = provider
    record_health("available", f"{provider} ({model})")
    return parsed


def valid_inventory_result(value: dict[str, Any]) -> bool:
    operations = value.get("operations")
    return bool(
        isinstance(operations, list)
        and operations
        and len(operations) <= 200
        and all(
            isinstance(op, dict)
            and op.get("action")
            in (
                "inbound",
                "consume",
                "borrow",
                "return",
                "adjust",
                "threshold",
                "needs_review",
            )
            for op in operations
        )
    )


def provider_entries() -> list[dict[str, Any]]:
    primary = {
        "name": os.environ.get("GENAI_PRIMARY_NAME", DEFAULT_PROVIDER_NAME),
        "model": GENAI_MODEL,
        "base_url": GENAI_BASE_URL,
        "mode": GENAI_MODE,
        "api_key": GENAI_API_KEY,
        "primary": True,
    }
    url = primary["base_url"].strip().rstrip("/")
    entries = [primary] if url and (not url.startswith("https://") or primary["api_key"].strip()) else []
    raw = os.environ.get("GENAI_FALLBACK_PROVIDERS_JSON", "").strip()
    try:
        fallbacks = json.loads(raw) if raw else []
    except json.JSONDecodeError as exc:
        raise AIUnavailable("GENAI_FALLBACK_PROVIDERS_JSON 格式无效") from exc
    if fallbacks or os.environ.get("GENAI_FALLBACK_MODELS", "").strip():
        raise AIUnavailable("备用模型尚未完成工具调用与图片能力验证，请使用已验证主模型")
    if GENAI_MODEL not in QUALIFIED_MODELS:
        raise AIUnavailable("本版本仅使用已经验证的 deepseek-flash 或 deepseek-pro 模型")
    return entries


def request_json(
    system: str,
    prompt: str,
    validator=None,
    max_output_tokens: int | None = None,
    deadline_at: float | None = None,
) -> dict[str, Any] | None:
    providers = provider_entries()
    if not providers:
        return None
    deadline = time.monotonic() + GENAI_TOTAL_TIMEOUT
    if deadline_at is not None:
        deadline = min(deadline, deadline_at)
    max_tokens = max_output_tokens or GENAI_MAX_OUTPUT_TOKENS
    errors = []
    calls = 0
    attempted = []

    for pass_index in range(2):
        for provider in providers:
            if calls >= MAX_PROVIDER_CALLS:
                break
            if pass_index and provider not in attempted:
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0.25:
                break
            calls += 1
            if not pass_index:
                attempted.append(provider)
            started = time.monotonic()
            try:
                payload = provider_request(provider, system, prompt, max_tokens)
                provider_timeout = max(
                    0.25,
                    min(float(provider.get("timeout", GENAI_PROVIDER_TIMEOUT)), remaining),
                )
                with httpx.Client(
                    trust_env=False,
                    timeout=httpx.Timeout(
                        provider_timeout,
                        connect=min(3.0, provider_timeout),
                    )
                ) as client:
                    response = client.post(
                        payload["url"],
                        json=payload["body"],
                        headers=payload["headers"],
                    )
                    response.raise_for_status()
                    body = response.json()
                parsed = parse_model_json(extract_text(body) or "")
                if not parsed or validator and not validator(parsed):
                    raise AIUnavailable("模型返回内容未通过格式检查")
                parsed["_model"] = extract_model(body) or provider["model"]
                parsed["_provider"] = provider["name"]
                record_provider_check(provider, "available", started, None)
                record_health("available", str(provider["name"]))
                return parsed
            except (httpx.HTTPError, ValueError, AIUnavailable) as exc:
                err_tag = (
                    f"HTTP_{exc.response.status_code}"
                    if isinstance(exc, httpx.HTTPStatusError)
                    else type(exc).__name__
                )
                errors.append(err_tag)
                record_provider_check(provider, "unavailable", started, err_tag)
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403, 429):
                    LOGGER.warning("Model rejected credentials or rate-limited (%s) for %s", exc.response.status_code, provider["name"])
                    if provider in attempted:
                        attempted.remove(provider)
            if time.monotonic() >= deadline:
                break
        if calls >= MAX_PROVIDER_CALLS or time.monotonic() >= deadline:
            break
    LOGGER.warning("All configured school model providers failed: %s", ",".join(errors[-8:]))
    record_health("unavailable", _describe_provider_error(errors[-1] if errors else None))
    return None


def provider_request(
    provider: dict[str, Any], system: str, prompt: str, max_tokens: int
) -> dict[str, Any]:
    mode = provider.get("mode", "openai")
    if mode in {"response", "responses"}:
        base_url = provider["base_url"].rstrip("/")
        body = {
            "model": provider["model"],
            "input": prompt,
            "instructions": system,
            "max_output_tokens": max_tokens,
            "stream": False,
        }
        if base_url.endswith("/response"):
            if not provider.get("api_key"):
                raise AIUnavailable("学校网关未配置 API key")
            url = base_url
            body["temperature"] = GENAI_TEMPERATURE
        else:
            url = base_url if base_url.endswith("/responses") else base_url + "/responses"
            body.update(reasoning={"effort": "high"}, store=False)
    elif mode == "completion":
        body = {
            "model": provider["model"],
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": GENAI_TEMPERATURE,
            "max_tokens": max_tokens,
            "stream": False,
        }
        url = provider["base_url"]
    else:
        url = provider["base_url"].rstrip("/") + "/chat/completions"
        body = {
            "model": provider["model"],
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "temperature": GENAI_TEMPERATURE,
            "max_tokens": max_tokens,
            "stream": False,
            "response_format": {"type": "json_object"},
        }
    headers = {"Content-Type": "application/json"}
    if provider.get("api_key"):
        endpoint = httpx.URL(url)
        if endpoint.scheme != "https" or not endpoint.host or endpoint.userinfo or endpoint.query or endpoint.fragment:
            raise AIUnavailable("An authenticated model requires an explicit HTTPS endpoint without credentials or query parameters")
        headers["Authorization"] = f"Bearer {provider['api_key']}"
    return {"url": url, "body": body, "headers": headers}


def record_provider_check(
    provider: dict[str, Any], state: str, started: float, error_type: str | None
) -> None:
    from .database import connect

    elapsed = int((time.monotonic() - started) * 1000)
    checked_at = datetime.now(UTC).isoformat(timespec="microseconds")
    try:
        with connect() as conn:
            conn.execute(
                "INSERT INTO ai_provider_checks(provider,model,status,checked_at,elapsed_ms,error_type) VALUES (?,?,?,?,?,?) ON CONFLICT(provider) DO UPDATE SET model=excluded.model,status=excluded.status,checked_at=excluded.checked_at,elapsed_ms=excluded.elapsed_ms,error_type=excluded.error_type",
                (provider["name"], provider["model"], state, checked_at, elapsed, error_type),
            )
    except sqlite3.Error:
        LOGGER.warning("Unable to persist model provider status")


def build_request(text: str) -> tuple[str, dict[str, Any]]:
    if GENAI_MODE in {"response", "responses"}:
        request = provider_request(
            {"model": GENAI_MODEL, "mode": GENAI_MODE, "base_url": GENAI_BASE_URL or GENAI_RESPONSE_URL,
             "api_key": GENAI_API_KEY},
            SYSTEM_PROMPT, build_prompt(text), GENAI_MAX_OUTPUT_TOKENS,
        )
        return request["url"], request["body"]
    endpoint = GENAI_BASE_URL or GENAI_COMPLETION_URL
    payload = {
        "model": GENAI_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_prompt(text)},
        ],
        "temperature": GENAI_TEMPERATURE,
        "stream": False,
    }
    return endpoint, payload


def build_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if GENAI_API_KEY:
        headers["Authorization"] = f"Bearer {GENAI_API_KEY}"
    return headers


SYSTEM_PROMPT = """
你是一个严格的化学实验耗材库存解析器。
只返回一个合法 JSON 对象，不要解释，不要输出代码块。

返回字段：
{
  "operations": [
    {
      "action": "inbound|consume|borrow|return|adjust|threshold|needs_review",
      "item_query": "用于检索的精简关键词",
      "item_name": "识别到的耗材名称，无法确定时为 null",
      "quantity": 数字或 null,
      "unit": "单位或 null",
      "threshold": 数字或 null,
      "note": "补充说明或 null",
      "needs_review": true 或 false,
      "confidence": 0 到 1 之间的小数
    }
  ]
}

规则：
1. 明确表示已经到货或入库时，action 用 inbound。“准备采购、计划购买、预计到货”用 needs_review，不能增加库存。
2. 说“用了、消耗、出库、报废、碎了、破损、不放回、用光、用完、用尽、耗尽”时，action 用 consume。
3. 说“借出、借用、暂借”时，action 用 borrow。
4. 说“归还、还回、放回”时，action 用 return。
5. 说“预警、阈值、少于、低于”时，action 用 threshold。
6. 说“修正、改成、调整为、校正为”时，action 用 adjust。
7. 如果耗材名称不明确或数量不明确，needs_review 设为 true。
8. 不要编造内容。item_query 只保留适合检索的简短关键词。
9. 如果输入里有多条库存动作，请按原顺序分别输出多条 operations，不要合并成一条。
10. 如果用户说“用光了、用完了、用尽了、耗尽了”但没有给出数字，quantity 保持 null，由库存系统按当前库存自动填写。
11. 否定、条件、未来计划或更正指令用 needs_review。“不放回”属于 consume，不能解析为 return。保留名称中的容量与型号，不得将不同规格合并。
""".strip()


def build_prompt(text: str) -> str:
    return (
        "请解析下面这条库存操作输入，并按要求输出 JSON。"
        "如果输入里有多条库存动作，请分别输出多条 operations，顺序与原文一致。\n"
        f"{text}\n"
    )


def extract_text(payload: Any) -> str | None:
    if payload is None:
        return None
    if isinstance(payload, str):
        return payload.strip() or None
    if isinstance(payload, list):
        for item in payload:
            text = extract_text(item)
            if text:
                return text
        return None
    if isinstance(payload, dict):
        # Responses places reasoning before the assistant's output. Reasoning
        # and tool arguments are not a final answer, even if they contain JSON.
        if payload.get('type') in ('reasoning', 'reasoning_text', 'function_call', 'function_call_output', 'tool_call'):
            return None
        for key in ("output_text", "text", "content", "response", "message", "answer"):
            if key in payload:
                text = extract_text(payload[key])
                if text:
                    return text
        for key in ("output", "choices", "data", "result"):
            if key in payload:
                text = extract_text(payload[key])
                if text:
                    return text
        return None
    return str(payload).strip() or None


def parse_model_json(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    if not stripped:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, re.DOTALL)
    if fenced:
        stripped = fenced.group(1)
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start == -1 or end == -1 or end <= start:
            return None
        try:
            data = json.loads(stripped[start : end + 1])
        except json.JSONDecodeError:
            return None
    if not isinstance(data, dict):
        return None
    return data


def extract_model(payload: Any) -> str | None:
    if isinstance(payload, dict):
        if isinstance(payload.get("model"), str):
            return payload["model"]
        data = payload.get("data")
        if isinstance(data, dict) and isinstance(data.get("model"), str):
            return data["model"]
    return None
