"""Conversation lifecycle, authorization, views, history, and enqueueing."""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .. import ledger as stock
from .tasks import _edits_plan, _record_task_event, event
from .tool_summaries import summarize_tool_call
from .tools import _attachments, context_stock_rows, json_text

MAX_MESSAGE_LENGTH = 10000


class ChatMessageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message_id: str = Field(min_length=8, max_length=100)
    text: str = Field(default="", max_length=MAX_MESSAGE_LENGTH)
    attachments: list[str] = Field(default_factory=list, max_length=8)
    task_id: str | None = Field(default=None, max_length=100)
    plan_hash: str | None = Field(default=None, max_length=64)


def new_conversation(
    conn: sqlite3.Connection,
    device_id: str,
    *,
    owner_user_id: int | None = None,
) -> dict[str, Any]:
    if not device_id or len(device_id) > 100:
        raise ValueError("设备编号无效")
    conversation_id = uuid.uuid4().hex
    token = secrets.token_urlsafe(32)
    conn.execute(
        "INSERT INTO chat_conversations(id,token_hash,device_id,owner_user_id) VALUES (?,?,?,?)",
        (
            conversation_id,
            hashlib.sha256(token.encode()).hexdigest(),
            device_id,
            owner_user_id,
        ),
    )
    conn.commit()
    return {
        "conversation_id": conversation_id,
        "token": token,
        "version": 1,
        "owner_user_id": owner_user_id,
    }


def authorize(
    conn: sqlite3.Connection, conversation_id: str, token: str, device_id: str
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM chat_conversations WHERE id=?", (conversation_id,)
    ).fetchone()
    if not row:
        raise ValueError("对话不存在")
    return dict(row)


def run_view(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    keys = (
        "id",
        "conversation_id",
        "message_id",
        "status",
        "actor",
        "device_id",
        "error",
        "started_at",
        "completed_at",
        "created_at",
        "cancel_requested",
    )
    value = {key: row[key] for key in keys}
    value["run_id"] = value.pop("id")
    value["result"] = json.loads(row["result_json"] or "null")
    return value


def conversation_view(
    conn: sqlite3.Connection,
    conversation_id: str,
    before: int | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    try:
        return _conversation_view(conn, conversation_id, before, limit)
    finally:
        if own_transaction:
            conn.rollback()


def _conversation_view(
    conn: sqlite3.Connection,
    conversation_id: str,
    before: int | None,
    limit: int,
) -> dict[str, Any]:
    bounded = min(max(limit, 1), 1000)
    messages = []
    for row in conn.execute(
        "SELECT id,request_id,role,content,result_json,actor,device_id,created_at "
        "FROM chat_messages WHERE conversation_id=? AND (? IS NULL OR id<?) "
        "ORDER BY id DESC LIMIT ?",
        (conversation_id, before, before, bounded + 1),
    ):
        entry = dict(row)
        entry["result"] = json.loads(entry.pop("result_json") or "null")
        messages.append(entry)
    has_more = len(messages) > bounded
    if has_more:
        messages.pop()
    messages.reverse()
    tasks = [
        {
            "id": row["id"],
            "status": row["status"],
            "kind": row["kind"],
            "initiator": row["initiator"],
            "confirmer": row["confirmer"],
            "confirm_device": row["confirm_device"],
            "preview": json.loads(row["preview_json"]),
            "result": json.loads(row["result_json"] or "null"),
            "expires_at": row["expires_at"],
            "plan_hash": row["plan_hash"],
        }
        for row in conn.execute(
            "SELECT * FROM chat_tasks WHERE conversation_id=? ORDER BY created_at DESC LIMIT 100",
            (conversation_id,),
        )
    ]
    runs = [
        run_view(row)
        for row in conn.execute(
            "SELECT * FROM chat_runs WHERE conversation_id=? ORDER BY message_id DESC LIMIT 100",
            (conversation_id,),
        )
    ]
    active_ids = [
        run["run_id"]
        for run in runs
        if run["status"] in {"queued", "running", "failed", "cancelled"}
    ][:8]
    activities = []
    tool_steps = []
    if active_ids:
        placeholders = ",".join("?" for _ in active_ids)
        for row in conn.execute(
            f"SELECT id,run_id,name,arguments_json,result_json,created_at FROM chat_tool_calls "
            f"WHERE conversation_id=? AND run_id IN ({placeholders}) ORDER BY id DESC LIMIT 40",
            (conversation_id, *active_ids),
        ):
            args_obj = json.loads(row["arguments_json"] or "{}")
            result = json.loads(row["result_json"] or "{}")
            activities.append(
                {
                    "id": row["id"],
                    "run_id": row["run_id"],
                    "name": row["name"],
                    "created_at": row["created_at"],
                    "error": result.get("error"),
                }
            )
            summary = summarize_tool_call(row["name"], args_obj, result)
            tool_steps.append(
                {
                    "id": row["id"],
                    "run_id": row["run_id"],
                    "status": "error" if result.get("error") else "done",
                    "created_at": row["created_at"],
                    **summary,
                }
            )
        activities.reverse()
        tool_steps.reverse()
    attachments = [
        dict(row)
        for row in conn.execute(
            "SELECT id,filename,content_type,size,sha256,created_at "
            "FROM chat_attachments WHERE conversation_id=? ORDER BY created_at",
            (conversation_id,),
        )
    ]
    last_event = conn.execute(
        "SELECT COALESCE(MAX(id),0) FROM chat_events WHERE conversation_id=?",
        (conversation_id,),
    ).fetchone()[0]
    return {
        "messages": messages,
        "tasks": tasks,
        "runs": runs,
        "activities": activities,
        "tool_steps": tool_steps,
        "attachments": attachments,
        "last_event_id": last_event,
        "next_before": messages[0]["id"] if has_more else None,
    }


def _recent_history(
    conn: sqlite3.Connection, conversation_id: str, message_id: int
) -> list[dict[str, Any]]:
    turns = conn.execute(
        """SELECT u.content AS teacher, a.content AS reply, a.result_json
           FROM chat_messages u
           LEFT JOIN chat_messages a
             ON a.conversation_id=u.conversation_id
            AND a.request_id=u.request_id
            AND a.role='assistant'
           WHERE u.conversation_id=? AND u.role='user' AND u.id<?
           ORDER BY u.id DESC LIMIT 8""",
        (conversation_id, message_id),
    ).fetchall()
    history: list[dict[str, Any]] = []
    for turn in reversed(turns):
        entry: dict[str, Any] = {"teacher": turn["teacher"], "reply": turn["reply"]}
        result = json.loads(turn["result_json"] or "null") or {}
        entry["status"] = result.get("status")
        if result.get("task_id"):
            entry["task_id"] = result["task_id"]
        evidence: list[dict[str, Any]] = []
        for call in result.get("tool_results", []):
            data = call["result"]
            if isinstance(data, dict) and data.get("type") == "inventory":
                data = {
                    "search": data.get("search"),
                    "total_count": data.get("total_count"),
                    "rows": context_stock_rows(data.get("rows", [])),
                }
            record = {"tool": call["tool"], "result": data}
            if len(json_text([*evidence, record])) <= 10000:
                evidence.append(record)
            else:
                evidence.append({"tool": call["tool"], "detail": "较长结果请按需重新查询"})
        entry["tool_results"] = evidence
        history.append(entry)
    return history


def _record_tool_call(
    conn: sqlite3.Connection,
    conversation_id: str,
    message_id: int,
    name: str,
    arguments: dict[str, Any],
    result: dict[str, Any],
    provider: str | None,
    run_id: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO chat_tool_calls(conversation_id,message_id,name,arguments_json,result_json,provider,run_id) "
        "VALUES (?,?,?,?,?,?,?)",
        (
            conversation_id,
            message_id,
            name,
            json_text(arguments),
            json_text(result),
            provider,
            run_id,
        ),
    )


def _cached_tool_result(
    conn: sqlite3.Connection, message_id: int, name: str, arguments: dict[str, Any]
) -> dict[str, Any] | None:
    rows = conn.execute(
        "SELECT arguments_json,result_json FROM chat_tool_calls "
        "WHERE message_id=? AND name=? ORDER BY id DESC",
        (message_id, name),
    )
    for row in rows:
        if json.loads(row["arguments_json"]) == arguments:
            return json.loads(row["result_json"])
    return None


def expire_plans(
    conn: sqlite3.Connection,
    conversation_id: str,
    request_id: str,
    *,
    through: int | None = None,
) -> None:
    tasks = conn.execute(
        "SELECT id,status FROM chat_tasks "
        "WHERE conversation_id=? AND status IN ('pending_confirmation','awaiting_details') "
        "AND (? IS NULL OR message_id<=?)",
        (conversation_id, through, through),
    ).fetchall()
    for task in tasks:
        conn.execute(
            "UPDATE chat_tasks SET status='expired',updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (task["id"],),
        )
        _record_task_event(
            conn, task["id"], task["status"], "expired", "superseded_by_message", request_id
        )


def enqueue(
    conn: sqlite3.Connection,
    conversation_id: str,
    request: ChatMessageRequest,
    actor: str,
    device_id: str,
    *,
    user_id: int | None = None,
) -> dict[str, Any]:
    if not request.text.strip() and not request.attachments:
        raise ValueError("请输入内容或添加附件")
    if not device_id or len(device_id) > 100:
        raise ValueError("设备编号无效")
    payload = request.model_dump()
    digest = hashlib.sha256(
        json_text({key: value for key, value in payload.items() if key != "message_id"}).encode()
    ).hexdigest()
    conn.execute("BEGIN IMMEDIATE")
    try:
        authorize(conn, conversation_id, "", device_id)
        attachments = _attachments(conn, conversation_id, request.attachments)
        old = conn.execute(
            "SELECT * FROM chat_messages WHERE conversation_id=? AND request_id=? AND role='user'",
            (conversation_id, request.message_id),
        ).fetchone()
        if old:
            if old["request_hash"] and old["request_hash"] != digest:
                raise stock.Conflict("此消息编号已用于不同内容，请使用新的消息编号")
            run = conn.execute(
                "SELECT * FROM chat_runs WHERE message_id=?", (old["id"],)
            ).fetchone()
            if run:
                conn.commit()
                return run_view(run)
            reply = conn.execute(
                "SELECT result_json FROM chat_messages "
                "WHERE conversation_id=? AND request_id=? AND role='assistant'",
                (conversation_id, request.message_id),
            ).fetchone()
            if reply:
                conn.commit()
                return {"status": "completed", "result": json.loads(reply[0])}
            raise stock.Conflict("旧消息缺少运行记录，请发送新的继续说明")
        label = request.text.strip()
        if attachments:
            label += ("\n" if label else "") + "附件：" + "、".join(
                row["filename"] for row in attachments
            )
        cursor = conn.execute(
            "INSERT INTO chat_messages(conversation_id,request_id,role,content,request_hash,actor,device_id) "
            "VALUES (?,?,?,?,?,?,?)",
            (conversation_id, request.message_id, "user", label, digest, actor, device_id),
        )
        run_id = uuid.uuid4().hex
        conn.execute(
            "INSERT INTO chat_runs(id,conversation_id,message_id,status,request_json,actor,user_id,device_id) "
            "VALUES (?,?,?,'queued',?,?,?,?)",
            (
                run_id,
                conversation_id,
                cursor.lastrowid,
                json_text(payload),
                actor,
                user_id,
                device_id,
            ),
        )
        if _edits_plan(request.text):
            expire_plans(conn, conversation_id, request.message_id, through=cursor.lastrowid)
        conn.execute(
            "UPDATE chat_conversations SET version=version+1,updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (conversation_id,),
        )
        event(conn, conversation_id, "message", {"message_id": cursor.lastrowid, "run_id": run_id})
        event(conn, conversation_id, "run", {"run_id": run_id, "status": "queued"})
        row = conn.execute("SELECT * FROM chat_runs WHERE id=?", (run_id,)).fetchone()
        conn.commit()
        return run_view(row)
    except Exception:
        conn.rollback()
        raise
