from __future__ import annotations

import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from .. import chat as chat_session
from .. import chat_runtime, dsh_client
from ..auth import AuthUser
from .deps import (
    chat_authorize,
    db_connect,
    get_dispatch,
    require_permission,
    require_user,
    save_chat_attachment,
)

router = APIRouter()


class ChatPrepareRequest(BaseModel):
    operations: list[dict] = Field(min_length=1, max_length=200)
    plan_hash: str = Field(min_length=64, max_length=64)


class ChatCancelRequest(BaseModel):
    plan_hash: str = Field(min_length=64, max_length=64)


class ChatConfirmRequest(BaseModel):
    request_id: str = Field(min_length=8, max_length=100)
    plan_hash: str = Field(min_length=64, max_length=64)


@router.post("/api/chat/conversations")
def create_chat_conversation(
    request: Request,
    user: AuthUser = Depends(require_permission("ai:chat")),
):
    device_id = request.headers.get("x-device-id", "").strip() or "web"
    with db_connect() as conn:
        # Clean up any abandoned empty conversations (0 messages, 0 attachments, 0 tasks) for this user
        conn.execute(
            """
            DELETE FROM chat_conversations
            WHERE owner_user_id=?
              AND NOT EXISTS (SELECT 1 FROM chat_messages m WHERE m.conversation_id=chat_conversations.id)
              AND NOT EXISTS (SELECT 1 FROM chat_attachments a WHERE a.conversation_id=chat_conversations.id)
              AND NOT EXISTS (SELECT 1 FROM chat_tasks t WHERE t.conversation_id=chat_conversations.id)
            """,
            (user.id,),
        )
        return chat_session.new_conversation(
            conn, device_id, owner_user_id=user.id
        )


@router.get("/api/chat/conversations")
def list_chat_conversations(
    before: int | None = None,
    limit: int = 100,
    scope: str = "mine",
    user: AuthUser = Depends(require_user),
):
    if not isinstance(user, AuthUser):
        raise ValueError("需要提供已认证用户上下文")
    page_size = min(max(limit, 1), 100)
    view_all = scope == "all" and user.has_permission("admin:users")
    with db_connect() as conn:
        if view_all:
            rows = conn.execute(
                """
                SELECT c.rowid AS cursor, c.id, c.owner_user_id, c.version, c.updated_at,
                       u.display_name AS owner_name,
                       (SELECT content FROM chat_messages m WHERE m.conversation_id=c.id ORDER BY m.id LIMIT 1) AS title
                FROM chat_conversations c
                LEFT JOIN users u ON u.id = c.owner_user_id
                WHERE c.device_id NOT LIKE 'ai-check-%'
                  AND c.device_id NOT LIKE 'form-preview-%'
                  AND EXISTS (SELECT 1 FROM chat_messages m WHERE m.conversation_id=c.id)
                  AND (? IS NULL OR c.rowid<?)
                ORDER BY c.rowid DESC LIMIT ?
                """,
                (before, before, page_size),
            )
        else:
            rows = conn.execute(
                """
                SELECT c.rowid AS cursor, c.id, c.owner_user_id, c.version, c.updated_at,
                       (SELECT content FROM chat_messages m WHERE m.conversation_id=c.id ORDER BY m.id LIMIT 1) AS title
                FROM chat_conversations c
                WHERE c.owner_user_id=?
                  AND c.device_id NOT LIKE 'ai-check-%'
                  AND c.device_id NOT LIKE 'form-preview-%'
                  AND EXISTS (SELECT 1 FROM chat_messages m WHERE m.conversation_id=c.id)
                  AND (? IS NULL OR c.rowid<?)
                ORDER BY c.rowid DESC LIMIT ?
                """,
                (user.id, before, before, page_size),
            )
        values = [dict(row) for row in rows]
        return {
            "conversations": values,
            "shared": view_all,
            "next_before": values[-1]["cursor"] if len(values) == page_size else None,
        }


@router.get("/api/chat/conversations/{conversation_id}")
def get_chat_conversation(
    conversation_id: str,
    request: Request,
    before: int | None = None,
    limit: int = 100,
    user: AuthUser = Depends(require_user),
):
    with db_connect() as conn:
        conn.execute("BEGIN")
        chat_authorize(conn, conversation_id, request, user=user)
        return chat_session.conversation_view(conn, conversation_id, before, limit)


@router.post("/api/chat/conversations/{conversation_id}/messages")
def send_chat_message(
    conversation_id: str,
    payload: chat_session.ChatMessageRequest,
    request: Request,
    user: AuthUser = Depends(require_permission("ai:chat")),
):
    device_id = request.headers.get("x-device-id", "").strip() or "web"
    with db_connect() as conn:
        chat_authorize(conn, conversation_id, request, user=user)
        return chat_runtime.enqueue(
            conn,
            conversation_id,
            payload,
            user.display_name,
            device_id,
            user_id=user.id,
        )


@router.get("/api/chat/conversations/{conversation_id}/events")
async def chat_events(
    conversation_id: str,
    request: Request,
    after: int = 0,
    user: AuthUser = Depends(require_user),
):
    current_user = user if isinstance(user, AuthUser) else require_user(request)
    try:
        cursor = max(after, int(request.headers.get("last-event-id", "0")))
    except ValueError as exc:
        raise HTTPException(400, "事件编号无效") from exc
    with db_connect() as conn:
        chat_authorize(conn, conversation_id, request, user=current_user)

    async def stream():
        nonlocal cursor
        idle_ticks = 0
        while not await request.is_disconnected():
            with db_connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, kind, payload FROM chat_events
                    WHERE conversation_id=? AND id>?
                    ORDER BY id LIMIT 100
                    """,
                    (conversation_id, cursor),
                ).fetchall()
            if rows:
                idle_ticks = 0
                for row in rows:
                    cursor = row["id"]
                    yield f"id: {cursor}\nevent: {row['kind']}\ndata: {row['payload']}\n\n"
            else:
                idle_ticks += 1
                if idle_ticks >= 60:
                    idle_ticks = 0
                    yield ": keep-alive\n\n"
            await asyncio.sleep(0.2)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@router.post("/api/chat/conversations/{conversation_id}/attachments")
async def upload_chat_attachment(
    conversation_id: str,
    request: Request,
    file: Annotated[UploadFile, File()],
    user: AuthUser = Depends(require_permission("ai:chat")),
):
    with db_connect() as conn:
        chat_authorize(conn, conversation_id, request, user=user)
        return await save_chat_attachment(conn, conversation_id, file)


@router.get("/api/chat/tasks")
def list_shared_chat_tasks(
    before: int | None = None,
    limit: int = 100,
    scope: str | None = None,
    user: AuthUser = Depends(require_user),
):
    page_size = min(max(limit, 1), 100)
    can_view_all = user.has_permission("admin:users")
    view_all = can_view_all if scope is None else (scope == "all" and can_view_all)
    with db_connect() as conn:
        if view_all:
            rows = conn.execute(
                """
                SELECT t.rowid AS cursor, t.id, t.conversation_id, t.status, t.kind,
                       t.initiator, t.expires_at, t.created_at, c.owner_user_id, m.content AS title
                FROM chat_tasks t
                JOIN chat_messages m ON m.id=t.message_id
                JOIN chat_conversations c ON c.id=t.conversation_id
                WHERE c.device_id NOT LIKE 'ai-check-%'
                  AND c.device_id NOT LIKE 'form-preview-%'
                  AND t.status IN ('awaiting_details', 'pending_confirmation')
                  AND (? IS NULL OR t.rowid<?)
                ORDER BY t.rowid DESC LIMIT ?
                """,
                (before, before, page_size + 1),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT t.rowid AS cursor, t.id, t.conversation_id, t.status, t.kind,
                       t.initiator, t.expires_at, t.created_at, c.owner_user_id, m.content AS title
                FROM chat_tasks t
                JOIN chat_messages m ON m.id=t.message_id
                JOIN chat_conversations c ON c.id=t.conversation_id
                WHERE c.owner_user_id=?
                  AND c.device_id NOT LIKE 'ai-check-%'
                  AND c.device_id NOT LIKE 'form-preview-%'
                  AND t.status IN ('awaiting_details', 'pending_confirmation')
                  AND (? IS NULL OR t.rowid<?)
                ORDER BY t.rowid DESC LIMIT ?
                """,
                (user.id, before, before, page_size + 1),
            ).fetchall()
        values = [dict(row) for row in rows[:page_size]]
        return {
            "tasks": values,
            "shared": view_all,
            "next_before": values[-1]["cursor"] if len(rows) > page_size else None,
        }


@router.post("/api/chat/tasks/{task_id}/prepare")
def prepare_chat_task(
    task_id: str,
    payload: ChatPrepareRequest,
    request: Request,
    user: AuthUser = Depends(require_user),
):
    dispatch_fn = get_dispatch()
    with db_connect() as conn:
        task = conn.execute(
            "SELECT * FROM chat_tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        if not task:
            raise ValueError("聊天计划不存在")
        chat_authorize(conn, task["conversation_id"], request, user=user)
        result = chat_session.prepare_transaction_task(
            conn,
            task["conversation_id"],
            task_id,
            payload.operations,
            user.display_name,
            dispatch_fn,
            expected_plan_hash=payload.plan_hash,
            user=user,
        )
        conn.commit()
        return result


@router.post("/api/chat/tasks/{task_id}/confirm")
def confirm_chat_task(
    task_id: str,
    payload: ChatConfirmRequest,
    request: Request,
    user: AuthUser = Depends(require_user),
):
    dispatch_fn = get_dispatch()
    device_id = request.headers.get("x-device-id", "").strip() or "web"
    with db_connect() as conn:
        task = conn.execute(
            "SELECT * FROM chat_tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        if not task:
            raise ValueError("聊天计划不存在")
        chat_authorize(conn, task["conversation_id"], request, user=user)
        result = chat_session.confirm_task(
            conn,
            task,
            user.display_name,
            device_id,
            payload.request_id,
            dispatch_fn,
            expected_plan_hash=payload.plan_hash,
            record_message=True,
            confirmer_user=user,
        )
        return {"status": "completed", "task_id": task_id, "result": result}


@router.post("/api/chat/tasks/{task_id}/cancel")
def cancel_chat_task(
    task_id: str,
    payload: ChatCancelRequest,
    request: Request,
    user: AuthUser = Depends(require_user),
):
    with db_connect() as conn:
        task = conn.execute(
            "SELECT * FROM chat_tasks WHERE id=?",
            (task_id,),
        ).fetchone()
        if not task:
            raise ValueError("聊天计划不存在")
        chat_authorize(conn, task["conversation_id"], request, user=user)
        result = chat_session.cancel_task(
            conn,
            task_id,
            request.headers.get("x-request-id"),
            expected_plan_hash=payload.plan_hash,
        )
        conn.commit()
        return result


@router.get("/api/chat/runs/{run_id}")
def get_chat_run(
    run_id: str,
    request: Request,
    user: AuthUser = Depends(require_user),
):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT * FROM chat_runs WHERE id=?",
            (run_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "运行不存在")
        chat_authorize(conn, row["conversation_id"], request, user=user)
        return chat_runtime.run_view(row)


@router.post("/api/chat/runs/{run_id}/cancel")
async def cancel_chat_run(
    run_id: str,
    request: Request,
    user: AuthUser = Depends(require_user),
):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT conversation_id FROM chat_runs WHERE id=?",
            (run_id,),
        ).fetchone()
        if not row:
            raise ValueError("运行不存在")
        chat_authorize(conn, row["conversation_id"], request, user=user)
        return chat_runtime.cancel_run(conn, run_id)


@router.post("/api/chat/runs/{run_id}/retry")
def retry_chat_run(
    run_id: str,
    request: Request,
    user: AuthUser = Depends(require_permission("ai:chat")),
):
    device_id = request.headers.get("x-device-id", "").strip() or "web"
    with db_connect() as conn:
        row = conn.execute(
            "SELECT conversation_id FROM chat_runs WHERE id=?",
            (run_id,),
        ).fetchone()
        if not row:
            raise ValueError("运行不存在")
        chat_authorize(conn, row["conversation_id"], request, user=user)
        return chat_runtime.retry_run(
            conn,
            run_id,
            user.display_name,
            device_id,
            user_id=user.id,
        )


@router.post("/api/voice/transcribe")
async def transcribe_voice(
    request: Request,
    _user: AuthUser = Depends(require_permission("ai:chat")),
):
    audio = bytearray()
    async for chunk in request.stream():
        audio.extend(chunk)
        if len(audio) > 4 * 1024 * 1024:
            raise HTTPException(413, "录音不能超过两分钟")
    try:
        canonical = dsh_client.canonical_voice_wave(bytes(audio))
        return await asyncio.to_thread(dsh_client.transcribe, canonical)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except dsh_client.DSHUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    finally:
        audio.clear()