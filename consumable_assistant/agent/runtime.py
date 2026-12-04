"""In-process Python Agent runtime and durable run execution."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from .. import ledger as stock
from .. import settings
from ..auth import PermissionDeniedError, check_tool_permissions, load_user_by_id
from ..domain.sheet_imports import COUNT_MODES
from .conversations import (
    MAX_MESSAGE_LENGTH,
    ChatMessageRequest,
    _cached_tool_result,
    _conversation_view,
    _recent_history,
    _record_tool_call,
    authorize,
    conversation_view,
    enqueue,
    expire_plans,
    new_conversation,
    run_view,
)
from .llm_client import LLMError, TurnResult, run_responses_turn
from .prompts import (
    CHAT_SYSTEM,
    describe_run_failure,
    preview_reply,
    reply_guidance,
    verified_reply,
)
from .tasks import (
    PlanChanged,
    _assistant_message,
    _business_task,
    _edits_plan,
    _is_cancel,
    _is_confirm,
    _record_task_event,
    cancel_task,
    confirm_task,
    event,
)
from .tool_summaries import summarize_tool_call
from .tools import (
    TOOL_DEFINITIONS,
    TOOL_NAMES,
    ToolArguments,
    _attachments,
    _find_attachment,
    _run_read_tool,
    checklist_chat_scope,
    context_stock_rows,
    json_text,
)

MAX_TOOL_CALLS_PER_RUN = 40
MAX_AGENT_ROUNDS = 16


class _RunLimitReached(ValueError):
    """Raised when a single run exceeds MAX_TOOL_CALLS_PER_RUN."""


def claim(conn: sqlite3.Connection, run_id: str | None = None) -> dict[str, Any] | None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT r.* FROM chat_runs r WHERE r.status='queued' AND (? IS NULL OR r.id=?) "
            "AND NOT EXISTS (SELECT 1 FROM chat_runs a WHERE a.conversation_id=r.conversation_id AND a.status='running') "
            "AND NOT EXISTS (SELECT 1 FROM chat_runs q WHERE q.conversation_id=r.conversation_id AND q.status='queued' AND q.message_id<r.message_id) "
            "ORDER BY r.message_id LIMIT 1",
            (run_id, run_id),
        ).fetchone()
        if row is None:
            conn.commit()
            return None
        token = secrets.token_urlsafe(32)
        conn.execute(
            "UPDATE chat_runs SET status='running',started_at=CURRENT_TIMESTAMP,callback_hash=? WHERE id=?",
            (hashlib.sha256(token.encode()).hexdigest(), row["id"]),
        )
        event(conn, row["conversation_id"], "run", {"run_id": row["id"], "status": "running"})
        result = dict(conn.execute("SELECT * FROM chat_runs WHERE id=?", (row["id"],)).fetchone())
        result["callback_token"] = token
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise

def execute_tool(
    conn: sqlite3.Connection,
    run_id: str,
    token: str,
    name: str,
    arguments: dict[str, Any],
    dispatch_fn: Callable[..., Any],
    history_fn: Callable[..., Any],
) -> dict[str, Any]:
    """Authenticate the run and persist tool effects and results atomically."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM chat_runs WHERE id=?", (run_id,)).fetchone()
        if (
            not row
            or not row["callback_hash"]
            or not hmac.compare_digest(
                row["callback_hash"], hashlib.sha256(token.encode()).hexdigest()
            )
        ):
            raise PermissionError("运行凭据无效")
        if row["status"] != "running" or row["cancel_requested"]:
            raise stock.Conflict("该运行已经结束或正在取消")
        if name not in TOOL_NAMES:
            raise ValueError("此工具未获允许")
        if row["tool_calls"] >= MAX_TOOL_CALLS_PER_RUN:
            raise _RunLimitReached("运行已达到四十次工具调用限制，请发送继续说明")
        run_user = (
            load_user_by_id(conn, int(row["user_id"]))
            if row["user_id"] is not None
            else None
        )
        if row["user_id"] is not None and (not run_user or not run_user.active):
            raise PermissionError("当前账号已停用或不存在")
        conn.execute("UPDATE chat_runs SET tool_calls=tool_calls+1 WHERE id=?", (run_id,))
        summary_args: dict[str, Any] = arguments if isinstance(arguments, dict) else {}
        try:
            args = ToolArguments.model_validate(arguments).model_dump(exclude_none=True)
            summary_args = args
            if run_user is not None:
                check_tool_permissions(conn, name, args, run_user)
            attachments = [
                dict(value)
                for value in conn.execute(
                    "SELECT * FROM chat_attachments WHERE conversation_id=?",
                    (row["conversation_id"],),
                )
            ]
            request = ChatMessageRequest.model_validate_json(row["request_json"])
            if name in {"read_attachment", "prepare_attachment"}:
                attachment = _find_attachment(attachments, args.get("attachment_id") or "")
                if (
                    attachment
                    and attachment["content_type"].startswith("image/")
                    and attachment["id"] not in request.attachments
                ):
                    raise ValueError("请把要识别的照片随当前消息一起发送")
            if name == "inventory_import_preview" and args.get("mode") == "count_full":
                if not re.search(
                    r"整柜|全柜|整个柜|全部清点|表外.*(?:归零|为零|没有)|未列.*(?:归零|为零)",
                    request.text,
                ):
                    raise ValueError("整柜实盘会把表外同科目库存归零，请在消息中明确说明已经清点整个柜位")
                if re.search(r"不要|不能|暂不|只清点部分|部分实盘", request.text):
                    raise ValueError("这条消息未明确要求整柜实盘，请说明本次清点范围")
            if name == "prepare_attachment" or (
                name == "inventory_import_preview" and args.get("mode") in COUNT_MODES
            ):
                for field, value in checklist_chat_scope(conn, request.text).items():
                    if args.get(field) and str(args[field]).strip().casefold() != str(value).casefold():
                        raise ValueError("清单参数与消息中指定的取用科目、房间或柜位不一致，请重新核对")
                    args[field] = value
            cached = _cached_tool_result(conn, row["message_id"], name, args)
            if cached is not None:
                result = cached
            elif name == "business_preview":
                newer = conn.execute(
                    "SELECT request_json FROM chat_runs WHERE conversation_id=? AND message_id>? "
                    "AND status IN ('queued','running')",
                    (row["conversation_id"], row["message_id"]),
                )
                if any(
                    _edits_plan(json.loads(other["request_json"])["text"]) for other in newer
                ):
                    raise stock.Conflict("已有更新的修改说明，本条消息的计划已失效")
                if conn.execute(
                    "SELECT 1 FROM chat_tasks WHERE conversation_id=? AND message_id>? "
                    "AND status='pending_confirmation'",
                    (row["conversation_id"], row["message_id"]),
                ).fetchone():
                    raise stock.Conflict("已有较新的确认计划，请查看当前计划")
                steps = (
                    (args.get("payload") or {}).get("operations", [])
                    if args.get("kind") == "mixed"
                    else [args]
                )
                selected = _attachments(conn, row["conversation_id"], request.attachments)
                if selected and any(
                    step.get("kind") == "stock"
                    and (step.get("payload") or {}).get("action") == "consume"
                    or step.get("kind") == "bulk"
                    and any(
                        operation.get("action") == "consume"
                        for operation in (step.get("payload") or {}).get("operations", [])
                    )
                    for step in steps
                ):
                    raise ValueError("附件中的课堂消耗须先核对清单，再由 prepare 登记原表条目")
                for step in steps:
                    if step.get("kind") == "prepare":
                        reason = str((step.get("payload") or {}).get("repeat_reason") or "").strip()
                        if reason and reason not in request.text:
                            raise ValueError("请在本条消息中说明再次登记的实际原因")
                conn.execute("SAVEPOINT replace_plan")
                try:
                    expire_plans(
                        conn,
                        row["conversation_id"],
                        request.message_id,
                        through=row["message_id"],
                    )
                    result = _business_task(
                        conn,
                        row["conversation_id"],
                        row["message_id"],
                        request.message_id,
                        args,
                        attachments,
                        dispatch_fn,
                        run_user.display_name if run_user is not None else row["actor"],
                        initiator_user_id=run_user.id if run_user is not None else None,
                    )
                except Exception:
                    conn.execute("ROLLBACK TO replace_plan")
                    raise
                finally:
                    conn.execute("RELEASE replace_plan")
            elif name == "analyze_attachments":
                from .. import analysis

                selected = _attachments(
                    conn, row["conversation_id"], args.get("attachment_ids") or []
                )
                digest = hashlib.sha256(json_text(args).encode()).hexdigest()
                conn.commit()
                result = analysis.run(
                    conn,
                    row["conversation_id"],
                    args.get("code") or "",
                    selected,
                    run_id=run_id,
                    arguments_hash=digest,
                )
                conn.execute("BEGIN IMMEDIATE")
                live = conn.execute(
                    "SELECT status,cancel_requested FROM chat_runs WHERE id=?", (run_id,)
                ).fetchone()
                if live["status"] != "running" or live["cancel_requested"]:
                    result = {
                        "status": "cancelled",
                        "reply": "运行已取消，分析记录保留，未修改业务数据。",
                        "job_id": result["job_id"],
                    }
            else:
                result = _run_read_tool(
                    conn, row["conversation_id"], name, args, attachments, history_fn
                )
            if cached is None:
                _record_tool_call(
                    conn,
                    row["conversation_id"],
                    row["message_id"],
                    name,
                    args,
                    result,
                    f"python/{settings.GENAI_MODEL}",
                    run_id=run_id,
                )
        except PermissionDeniedError as exc:
            result = {
                "status": "permission_denied",
                "error": str(exc),
                "missing_permissions": exc.missing_permissions,
                "reply": str(exc),
            }
            _record_tool_call(
                conn,
                row["conversation_id"],
                row["message_id"],
                name,
                arguments,
                result,
                f"python/{settings.GENAI_MODEL}",
                run_id=run_id,
            )
        except (ValueError, ValidationError, KeyError, TypeError) as exc:
            result = {"status": "needs_details", "error": str(exc), "reply": str(exc)}
            _record_tool_call(
                conn,
                row["conversation_id"],
                row["message_id"],
                name,
                arguments,
                result,
                f"python/{settings.GENAI_MODEL}",
                run_id=run_id,
            )
        event(conn, row["conversation_id"], "tool", {"run_id": run_id, "name": name, "result": result})
        step_summary = summarize_tool_call(name, summary_args, result)
        event(
            conn,
            row["conversation_id"],
            "tool_step",
            {
                "run_id": run_id,
                "status": "error" if result.get("error") else "done",
                **step_summary,
            },
        )
        conn.commit()
        return result
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def _registration_lookup(text: str, history: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not re.search(
        r"(?:(?:帮我|请|需要|我要|现在|继续|确认要|直接)(?:把这笔|给我)?(?:登记|办理|生成预览)|"
        r"帮我记录|(?:就|先)?从这里(?:拿|取|借|领|消耗)|帮我(?:借|领|入库|出库|消耗))",
        text,
    ):
        return None
    if re.search(r"如何|怎样|怎么|不要|不用|先不|暂不", text):
        return None
    for turn in reversed(history):
        if turn["status"] in {"completed", "pending_confirmation", "cancelled"}:
            break
        searches = [
            entry["result"].get("search")
            for entry in turn["tool_results"]
            if entry["tool"] == "inventory_search"
            and isinstance(entry.get("result"), dict)
            and entry["result"].get("rows")
        ]
        if searches:
            if len(searches) != 1 or not searches[0] or not searches[0].get("q"):
                return None
            search = searches[0]
            return {
                "query": search["q"],
                **{
                    field: search[field]
                    for field in ("category", "lab", "location_code", "starts_at", "ends_at")
                    if search.get(field)
                },
            }
        if turn["tool_results"]:
            break
    return None

def _build_user_input(context_text: str, images: list[dict[str, str]]) -> dict[str, Any]:
    if not images:
        return {"role": "user", "content": context_text}
    content: list[dict[str, Any]] = [{"type": "input_text", "text": context_text}]
    for img in images:
        content.append({"type": "input_text", "text": f"附件照片：{img['name']}"})
        content.append(
            {
                "type": "input_image",
                "image_url": f"data:image/jpeg;base64,{img['data']}",
            }
        )
    return {"role": "user", "content": content}


def _make_cancel_checker(conn: sqlite3.Connection, run_id: str) -> Callable[[], bool]:
    last_checked = 0.0
    cancelled = False

    def check() -> bool:
        nonlocal last_checked, cancelled
        if cancelled:
            return True
        now = time.monotonic()
        if now - last_checked < 0.25:
            return False
        last_checked = now
        row = conn.execute(
            "SELECT status, cancel_requested FROM chat_runs WHERE id=?", (run_id,)
        ).fetchone()
        if not row or row["status"] != "running" or bool(row["cancel_requested"]):
            cancelled = True
            return True
        return False

    return check


def run_agent_loop(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    callback_token: str,
    system_prompt: str,
    context_text: str,
    images: list[dict[str, str]],
    dispatch_fn: Callable[..., Any],
    history_fn: Callable[..., Any],
    conversation_id: str | None = None,
) -> dict[str, Any]:
    should_cancel = _make_cancel_checker(conn, run_id)
    inputs: list[dict[str, Any]] = [_build_user_input(context_text, images)]

    for round_idx in range(MAX_AGENT_ROUNDS):
        thinking_parts: list[str] = []
        reply_parts: list[str] = []
        last_stream_emit = 0.0

        def _flush_stream(phase: str, force: bool = False) -> None:
            nonlocal last_stream_emit
            if not conversation_id or conn.in_transaction:
                return
            now = time.monotonic()
            if not force and now - last_stream_emit < 0.18:
                return
            reply_so_far = "".join(reply_parts)
            # Suppress raw JSON envelope previews from legacy structured fixtures
            safe_reply = "" if reply_so_far.lstrip().startswith("{") else reply_so_far
            thinking_so_far = "".join(thinking_parts)[-1500:]
            event(
                conn,
                conversation_id,
                "stream",
                {
                    "run_id": run_id,
                    "round": round_idx + 1,
                    "phase": phase,
                    "thinking": thinking_so_far,
                    "reply": safe_reply,
                },
            )
            conn.commit()
            last_stream_emit = now

        def _on_reasoning_delta(delta: str) -> None:
            thinking_parts.append(delta)
            _flush_stream("thinking")

        def _on_text_delta(delta: str) -> None:
            reply_parts.append(delta)
            _flush_stream("answering")

        def _on_tool_call_delta(call_id: str, name: str, raw_args: str) -> None:
            if not conversation_id or conn.in_transaction:
                return
            parsed: dict[str, Any] = {}
            if raw_args:
                try:
                    cand = json.loads(raw_args)
                    if isinstance(cand, dict):
                        parsed = cand
                except ValueError:
                    pass
            summary = summarize_tool_call(name, parsed, None)
            event(
                conn,
                conversation_id,
                "tool_step",
                {
                    "run_id": run_id,
                    "call_id": call_id,
                    "status": "running",
                    **summary,
                },
            )
            conn.commit()

        turn: TurnResult = run_responses_turn(
            instructions=system_prompt,
            inputs=inputs,
            tools=TOOL_DEFINITIONS,
            should_cancel=should_cancel,
            on_text_delta=_on_text_delta,
            on_reasoning_delta=_on_reasoning_delta,
            on_tool_call_delta=_on_tool_call_delta,
        )
        if reply_parts or thinking_parts:
            _flush_stream("answering" if reply_parts else "thinking", force=True)
        if not turn.tool_calls:
            return {"status": "completed", "reply": turn.text}

        preview_created = False
        for call in turn.tool_calls:
            if should_cancel():
                raise LLMError("该运行已取消", code="RUN_CANCELLED", detail="用户已取消")
            call_id = call["call_id"]
            name = call["name"]
            raw_args = call["arguments"]
            inputs.append(
                {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": raw_args,
                }
            )
            try:
                parsed_args = json.loads(raw_args) if raw_args else {}
                if not isinstance(parsed_args, dict):
                    raise ValueError("工具参数须为 JSON 对象")
            except ValueError:
                tool_result: dict[str, Any] = {
                    "status": "needs_details",
                    "error": "工具参数格式无效，请提供 JSON 对象",
                    "reply": "工具参数格式无效",
                }
            else:
                if conversation_id and not conn.in_transaction:
                    start_summary = summarize_tool_call(name, parsed_args, None)
                    event(
                        conn,
                        conversation_id,
                        "tool_step",
                        {
                            "run_id": run_id,
                            "call_id": call_id,
                            "status": "running",
                            **start_summary,
                        },
                    )
                    conn.commit()
                try:
                    tool_result = execute_tool(
                        conn,
                        run_id,
                        callback_token,
                        name,
                        parsed_args,
                        dispatch_fn,
                        history_fn,
                    )
                except _RunLimitReached as exc:
                    raise LLMError(str(exc), code="RUN_LIMIT", detail="达到单轮工具调用上限") from exc
                except stock.Conflict as exc:
                    if should_cancel():
                        raise LLMError("该运行已取消", code="RUN_CANCELLED", detail="用户已取消") from exc
                    tool_result = {"status": "needs_details", "error": str(exc), "reply": str(exc)}

            if tool_result.get("status") == "pending_confirmation":
                preview_created = True
                break

            output_str = json_text(tool_result)
            if len(output_str) > 120_000:
                output_str = output_str[:120_000] + "...(结果已截断，请缩小查询范围)"
            inputs.append(
                {
                    "type": "function_call_output",
                    "call_id": call_id,
                    "output": output_str,
                }
            )

        if preview_created:
            return {"status": "completed", "reply": turn.text, "preview": True}

    raise LLMError("单轮对话工具调用轮次超过上限", code="RUN_LIMIT", detail="达到单轮工具调用上限")


def process_run(
    conn: sqlite3.Connection,
    run: dict[str, Any],
    dispatch_fn: Callable[..., Any],
    history_fn: Callable[..., Any],
) -> dict[str, Any]:
    request = ChatMessageRequest.model_validate_json(run["request_json"])
    conversation_id = run["conversation_id"]
    pending = conn.execute(
        "SELECT * FROM chat_tasks WHERE conversation_id=? AND id=?",
        (conversation_id, request.task_id),
    ).fetchone()
    run_user = (
        load_user_by_id(conn, int(run["user_id"]))
        if run.get("user_id") is not None
        else None
    )
    if run.get("user_id") is not None and (not run_user or not run_user.active):
        return finish(
            conn,
            run,
            {
                "status": "failed",
                "reply": "当前账号已被停用，无法继续执行此对话请求。",
                "error_detail": "账号已停用",
            },
        )
    try:
        if _is_confirm(request.text):
            if request.attachments or not pending or request.plan_hash != pending["plan_hash"]:
                response: dict[str, Any] = {
                    "status": "needs_details",
                    "reply": "请先查看当前完整预览，再单独发送确认文字或使用确认按钮。",
                }
            else:
                result = confirm_task(
                    conn,
                    pending,
                    run["actor"],
                    run["device_id"],
                    request.message_id,
                    dispatch_fn,
                    expected_plan_hash=request.plan_hash,
                    run_id=run["id"],
                    confirmer_user=run_user,
                )
                response = {
                    "status": "completed",
                    "task_id": pending["id"],
                    "result": result,
                    "reply": "已完成确认的操作。以下结果来自实际业务记录。",
                }
        elif _is_cancel(request.text):
            if request.attachments or not pending or request.plan_hash != pending["plan_hash"]:
                response = {
                    "status": "needs_details",
                    "reply": "请查看要取消的计划，再使用该计划的取消按钮。",
                }
            else:
                response = cancel_task(conn, pending["id"], request.message_id, request.plan_hash)
                conn.commit()
                response["reply"] = "已取消待确认计划，没有修改库存。"
        else:
            if conn.in_transaction:
                conn.commit()
            selected = _attachments(conn, conversation_id, request.attachments)
            history = _recent_history(conn, conversation_id, run["message_id"])
            context_obj: dict[str, Any] = {
                "current_attachment_ids": request.attachments,
                "history": history,
                "current_plan": json.loads(pending["plan_json"])
                if pending and pending["status"] == "pending_confirmation"
                else None,
                "plan_to_revise": json.loads(pending["plan_json"])
                if pending and pending["status"] == "expired" and _edits_plan(request.text)
                else None,
                "attachments": [
                    {key: value for key, value in dict(item).items() if key != "path"}
                    for item in conn.execute(
                        "SELECT * FROM chat_attachments WHERE conversation_id=?",
                        (conversation_id,),
                    )
                ],
                "current_time": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(),
                "current_message": request.text,
            }
            if run_user is not None:
                context_obj["current_user"] = {
                    "display_name": run_user.display_name,
                    "is_admin": run_user.is_admin,
                    "permissions": run_user.effective_permissions(),
                }
            from ..attachments import image_payload

            images = [
                image_payload(Path(item["path"]), item["filename"])
                for item in selected
                if item["content_type"].startswith("image/")
            ]
            loop_result = run_agent_loop(
                conn,
                run_id=run["id"],
                callback_token=run["callback_token"],
                system_prompt=CHAT_SYSTEM,
                context_text=json_text(context_obj),
                images=images,
                dispatch_fn=dispatch_fn,
                history_fn=history_fn,
                conversation_id=conversation_id,
            )
            lookup = _registration_lookup(request.text, history)
            refreshed = False
            if history and loop_result.get("status") == "completed":
                calls, cancelled = conn.execute(
                    "SELECT tool_calls,cancel_requested FROM chat_runs WHERE id=?",
                    (run["id"],),
                ).fetchone()
                if not calls and not cancelled and (
                    lookup or not reply_guidance(loop_result.get("reply", ""))
                ):
                    retry_context = dict(context_obj)
                    if lookup and (
                        run_user is None or run_user.has_permission("inventory:read")
                    ):
                        fresh = execute_tool(
                            conn,
                            run["id"],
                            run["callback_token"],
                            "inventory_search",
                            lookup,
                            dispatch_fn,
                            history_fn,
                        )
                        refreshed = True
                        retry_context["previous_search_rechecked"] = {
                            "search": fresh.get("search"),
                            "total_count": fresh.get("total_count"),
                            "rows": context_stock_rows(fresh.get("rows", [])),
                        }
                    loop_result = run_agent_loop(
                        conn,
                        run_id=run["id"],
                        callback_token=run["callback_token"],
                        system_prompt=CHAT_SYSTEM
                        + "\n上次处理没有产生业务工具结果。"
                        "请结合 history 和 current_message 接续任务，使用与本次业务对应的工具。对取用登记先核实各来源，"
                        "已有 previous_search_rechecked 时可直接使用与本次要求相符的记录。"
                        "生成 business_preview；资料不足时明确告知教师需要补充的字段。",
                        context_text=json_text(retry_context),
                        images=images,
                        dispatch_fn=dispatch_fn,
                        history_fn=history_fn,
                        conversation_id=conversation_id,
                    )
            saved = conn.execute(
                "SELECT * FROM chat_tasks WHERE message_id=? AND status='pending_confirmation' ORDER BY rowid DESC LIMIT 1",
                (run["message_id"],),
            ).fetchone()
            tool_rows = conn.execute(
                "SELECT name,arguments_json,result_json FROM chat_tool_calls WHERE run_id=? ORDER BY id",
                (run["id"],),
            ).fetchall()
            tools = [
                {"tool": item["name"], "result": json.loads(item["result_json"])}
                for item in tool_rows
            ]
            tool_trace = [
                summarize_tool_call(
                    item["name"],
                    json.loads(item["arguments_json"] or "{}"),
                    json.loads(item["result_json"] or "{}"),
                )
                for item in tool_rows
            ]
            if saved:
                preview_data = json.loads(saved["preview_json"])
                response = {
                    "status": "pending_confirmation",
                    "task_id": saved["id"],
                    "plan_hash": saved["plan_hash"],
                    "expires_at": saved["expires_at"],
                    "preview": preview_data,
                    "tool_results": [
                        tool
                        for tool in tools
                        if tool["tool"] in {"prepare_attachment", "inventory_import_preview"}
                    ],
                    "reply": preview_reply(preview_data, loop_result.get("reply") or ""),
                }
            else:
                reply = loop_result.get("reply") or ""
                if refreshed and not reply_guidance(reply, tools) and len(tools) == 1:
                    response = {
                        "status": "needs_details",
                        "tool_results": tools,
                        "reply": "已复核上次查询的库存。请补充具体取用柜位，或说明是消耗还是借用（借用需借用人、用途、使用地点及预计归还时间）后继续登记。",
                    }
                elif history and not tools and not reply_guidance(reply):
                    response = {
                        "status": "needs_details",
                        "tool_results": [],
                        "reply": "本轮暂未生成新的查询或变更预览。请补充具体耗材名称、规格、位置或要办理的操作，我会继续为您处理。",
                    }
                else:
                    response = {
                        "status": "answered",
                        "reply": verified_reply(reply, tools),
                        "tool_results": tools,
                    }
            if tool_trace:
                response["tool_trace"] = tool_trace
        return finish(conn, run, response)
    except PlanChanged as exc:
        return finish(conn, run, exc.response)
    except PermissionDeniedError as exc:
        if conn.in_transaction:
            conn.rollback()
        return finish(
            conn,
            run,
            {"status": "needs_details", "reply": str(exc)},
        )
    except LLMError as exc:
        if conn.in_transaction:
            conn.rollback()
        if exc.code == "RUN_CANCELLED":
            return finish(
                conn,
                run,
                {
                    "status": "cancelled",
                    "reply": "该运行已取消。已确认的业务记录保留，未确认的计划不执行。",
                },
            )
        fail_rows = conn.execute(
            "SELECT name,arguments_json,result_json FROM chat_tool_calls WHERE run_id=? ORDER BY id",
            (run["id"],),
        ).fetchall()
        prior_tools = [
            {"tool": item["name"], "result": json.loads(item["result_json"])}
            for item in fail_rows
        ]
        failure_reply, health_detail = describe_run_failure(exc.code, prior_tools, exc.detail)
        response = {"status": "failed", "reply": failure_reply, "error_code": exc.code}
        if health_detail:
            response["error_detail"] = health_detail
        if prior_tools:
            response["tool_results"] = prior_tools
            response["tool_trace"] = [
                summarize_tool_call(
                    item["name"],
                    json.loads(item["arguments_json"] or "{}"),
                    json.loads(item["result_json"] or "{}"),
                )
                for item in fail_rows
            ]
        return finish(conn, run, response, health_detail=health_detail)
    except ValueError as exc:
        if conn.in_transaction:
            conn.rollback()
        err_rows = conn.execute(
            "SELECT name,arguments_json,result_json FROM chat_tool_calls WHERE run_id=? ORDER BY id",
            (run["id"],),
        ).fetchall()
        prior_tools = [
            {"tool": item["name"], "result": json.loads(item["result_json"])}
            for item in err_rows
        ]
        response = {"status": "failed", "reply": str(exc)}
        if prior_tools:
            response["tool_results"] = prior_tools
            response["tool_trace"] = [
                summarize_tool_call(
                    item["name"],
                    json.loads(item["arguments_json"] or "{}"),
                    json.loads(item["result_json"] or "{}"),
                )
                for item in err_rows
            ]
        return finish(conn, run, response)

def process_message(
    conn: sqlite3.Connection,
    conversation_id: str,
    request: ChatMessageRequest,
    actor: str,
    device_id: str,
    dispatch_fn: Callable[..., Any],
    history_fn: Callable[..., Any],
    *,
    user_id: int | None = None,
) -> dict[str, Any]:
    """Synchronous adapter for maintenance and tests; HTTP uses the durable queue."""
    queued = enqueue(
        conn, conversation_id, request, actor, device_id, user_id=user_id
    )
    if queued["status"] not in {"queued", "running"}:
        return queued.get("result") or queued
    run = claim(conn, queued["run_id"])
    if run is None:
        return queued
    return process_run(conn, run, dispatch_fn, history_fn)


_HEALTH_ERROR_CODES = frozenset(
    {
        "MODEL_FAILED",
        "MODEL_UNCONFIGURED",
        "MODEL_AUTH_FAILED",
        "MODEL_RATE_LIMITED",
        "MODEL_TIMEOUT",
        "MODEL_DISCONNECTED",
        "DSH_UNAVAILABLE",
        "DSH_TIMEOUT",
        "DSH_DISCONNECTED",
        "DSH_CONFIGURATION",
        "DSH_INVALID_RESPONSE",
    }
)


def _sync_ai_health_from_run(
    conn: sqlite3.Connection,
    status: str,
    response: dict[str, Any],
    health_detail: str | None = None,
) -> None:
    state: str | None = None
    detail: str | None = None
    if status == "completed" and response.get("status") in {
        "answered",
        "pending_confirmation",
        "needs_details",
    }:
        state = "available"
        detail = "对话模型响应正常"
    elif status == "failed":
        code = str(response.get("error_code") or "")
        if code in _HEALTH_ERROR_CODES:
            state = "unavailable"
            detail = health_detail or describe_run_failure(code, [])[1] or "对话模型响应异常"
    if not state or not detail:
        return
    try:
        conn.execute(
            "INSERT INTO service_health(name,status,detail) VALUES ('ai',?,?) "
            "ON CONFLICT(name) DO UPDATE SET status=excluded.status,detail=excluded.detail,checked_at=CURRENT_TIMESTAMP",
            (state, detail),
        )
    except Exception:
        pass


def finish(
    conn: sqlite3.Connection,
    run: dict[str, Any],
    response: dict[str, Any],
    *,
    health_detail: str | None = None,
) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        live = conn.execute("SELECT * FROM chat_runs WHERE id=?", (run["id"],)).fetchone()
        executed = response.get("status") == "completed" and "result" in response
        if live["cancel_requested"] and not executed:
            response = {
                "status": "cancelled",
                "reply": "该运行已取消。已确认的业务记录保留，未确认的计划不执行。",
            }
        response["run_id"] = run["id"]
        status = (
            "cancelled"
            if response["status"] == "cancelled"
            else "failed"
            if response["status"] == "failed"
            else "completed"
        )
        if status in {"cancelled", "failed"}:
            for task in conn.execute(
                "SELECT id,status FROM chat_tasks "
                "WHERE message_id=? AND status IN ('pending_confirmation','awaiting_details')",
                (run["message_id"],),
            ).fetchall():
                conn.execute(
                    "UPDATE chat_tasks SET status='expired',updated_at=CURRENT_TIMESTAMP WHERE id=?",
                    (task["id"],),
                )
                _record_task_event(conn, task["id"], task["status"], "expired", "run_interrupted")
        request = json.loads(run["request_json"])
        _assistant_message(conn, run["conversation_id"], request["message_id"], response)
        error = (
            (response.get("error_code") or response.get("reply")) if status == "failed" else None
        )
        conn.execute(
            "UPDATE chat_runs SET status=?,result_json=?,callback_hash=NULL,error=?,completed_at=CURRENT_TIMESTAMP WHERE id=?",
            (status, json_text(response), error, run["id"]),
        )
        _sync_ai_health_from_run(conn, status, response, health_detail)
        event(conn, run["conversation_id"], "run", {"run_id": run["id"], "status": status})
        conn.commit()
        return response
    except Exception:
        conn.rollback()
        raise


def cancel_run(conn: sqlite3.Connection, run_id: str) -> dict[str, Any]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute("SELECT * FROM chat_runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise ValueError("运行不存在")
        if row["status"] == "running":
            conn.execute("UPDATE chat_runs SET cancel_requested=1 WHERE id=?", (run_id,))
            for task in conn.execute(
                "SELECT * FROM chat_tasks WHERE message_id=? AND status='pending_confirmation'",
                (row["message_id"],),
            ).fetchall():
                cancel_task(conn, task["id"], expected_plan_hash=task["plan_hash"])
            event(conn, row["conversation_id"], "run", {"run_id": run_id, "status": "cancelling"})
            conn.commit()
            return {"run_id": run_id, "status": "cancelling"}
        if row["status"] == "queued":
            for task in conn.execute(
                "SELECT * FROM chat_tasks "
                "WHERE message_id=? AND status IN ('pending_confirmation','awaiting_details')",
                (row["message_id"],),
            ).fetchall():
                if task["status"] == "pending_confirmation":
                    cancel_task(conn, task["id"], expected_plan_hash=task["plan_hash"])
                else:
                    conn.execute(
                        "UPDATE chat_tasks SET status='expired',updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (task["id"],),
                    )
                    _record_task_event(conn, task["id"], task["status"], "expired", "run_cancelled")
            response = {
                "status": "cancelled",
                "run_id": run_id,
                "reply": "该运行已取消。已确认的业务记录保留，未确认的计划不执行。",
            }
            request = json.loads(row["request_json"])
            _assistant_message(conn, row["conversation_id"], request["message_id"], response)
            conn.execute(
                "UPDATE chat_runs SET cancel_requested=1,status='cancelled',result_json=?,callback_hash=NULL,completed_at=CURRENT_TIMESTAMP WHERE id=?",
                (json_text(response), run_id),
            )
            conn.execute(
                "UPDATE chat_conversations SET version=version+1,updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (row["conversation_id"],),
            )
            event(conn, row["conversation_id"], "run", {"run_id": run_id, "status": "cancelled"})
            conn.commit()
            return {"run_id": run_id, "status": "cancelled"}
        conn.commit()
        return {"run_id": run_id, "status": row["status"]}
    except Exception:
        conn.rollback()
        raise


def retry_run(
    conn: sqlite3.Connection,
    run_id: str,
    actor: str,
    device_id: str,
    *,
    user_id: int | None = None,
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM chat_runs WHERE id=?", (run_id,)).fetchone()
    if not row:
        raise ValueError("运行不存在")
    authorize(conn, row["conversation_id"], "", device_id)
    if row["status"] not in {"failed", "cancelled"}:
        raise stock.Conflict("当前运行未处于失败或已取消状态，无需重发")
    if conn.execute(
        "SELECT 1 FROM chat_runs WHERE conversation_id=? AND status IN ('queued','running')",
        (row["conversation_id"],),
    ).fetchone():
        raise stock.Conflict("当前对话已有正在处理的请求，请等待其完成后再试")
    old_req = json.loads(row["request_json"] or "{}")
    task_id = old_req.get("task_id")
    plan_hash = old_req.get("plan_hash")
    if task_id:
        live_task = conn.execute(
            "SELECT status,plan_hash FROM chat_tasks WHERE id=? AND conversation_id=?",
            (task_id, row["conversation_id"]),
        ).fetchone()
        if (
            not live_task
            or live_task["status"] not in {"pending_confirmation", "awaiting_details"}
            or (plan_hash and live_task["plan_hash"] != plan_hash)
        ):
            task_id = None
            plan_hash = None
    else:
        plan_hash = None
    request = ChatMessageRequest(
        message_id=uuid.uuid4().hex,
        text=str(old_req.get("text") or ""),
        attachments=list(old_req.get("attachments") or []),
        task_id=task_id,
        plan_hash=plan_hash,
    )
    resolved_uid = user_id if user_id is not None else row["user_id"]
    return enqueue(
        conn,
        row["conversation_id"],
        request,
        actor or row["actor"] or "",
        device_id,
        user_id=resolved_uid,
    )


def recover(conn: sqlite3.Connection) -> None:
    """Keep queued inputs; mark interrupted runs visible, without replaying them."""
    rows = conn.execute("SELECT * FROM chat_runs WHERE status='running'").fetchall()
    for row in rows:
        finish(
            conn,
            dict(row),
            {
                "status": "failed",
                "reply": "服务器重启导致本次处理中断，您的消息和任务已保留，可直接点击下方「重新发送」重试。",
                "error_detail": "服务器重启导致运行中断",
            },
        )
    conn.execute(
        "UPDATE analysis_jobs SET status='interrupted',result_json=? WHERE status='running'",
        (
            json_text(
                {
                    "status": "interrupted",
                    "reply": "分析因服务器重新启动而中断，请发送新的分析请求。",
                }
            ),
        ),
    )
    conn.commit()

__all__ = [
    "ChatMessageRequest",
    "MAX_AGENT_ROUNDS",
    "MAX_MESSAGE_LENGTH",
    "MAX_TOOL_CALLS_PER_RUN",
    "_cached_tool_result",
    "_conversation_view",
    "_recent_history",
    "_record_tool_call",
    "_registration_lookup",
    "_sync_ai_health_from_run",
    "authorize",
    "cancel_run",
    "claim",
    "conversation_view",
    "enqueue",
    "execute_tool",
    "expire_plans",
    "finish",
    "new_conversation",
    "process_message",
    "process_run",
    "recover",
    "retry_run",
    "run_agent_loop",
    "run_view",
]
