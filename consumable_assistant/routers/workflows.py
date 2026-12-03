from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request

from ..auth import AuthUser, can_access_conversation
from ..chat_contracts import validate_payload
from ..domain.dispatcher import workflows_overview
from ..domain.history import export_prepare_workbook
from .deps import (
    db_connect,
    excel_response,
    form_preview,
    get_dispatch,
    require_permission,
    require_user,
)

router = APIRouter()


@router.get("/api/workflows")
def workflows(_user: AuthUser = Depends(require_permission("workflow:read"))):
    with db_connect() as conn:
        return workflows_overview(conn)


@router.post("/api/actions/{kind}")
def action(
    kind: str,
    payload: dict,
    request: Request,
    user: AuthUser = Depends(require_user),
):
    with db_connect() as conn:
        return form_preview(conn, kind, payload, request, user=user)


@router.post("/api/chat/conversations/{conversation_id}/checklists/{preview_id}/plan")
def checklist_plan(
    conversation_id: str,
    preview_id: str,
    payload: dict,
    request: Request,
    user: AuthUser = Depends(require_permission("lesson:prepare")),
):
    with db_connect() as conn:
        return form_preview(
            conn,
            "prepare",
            {**payload, "preview_id": preview_id},
            request,
            conversation_id,
            checklist_source=True,
            user=user,
        )


@router.post("/api/prepare/remap")
def remap_checklist(
    payload: dict,
    user: AuthUser = Depends(require_permission("lesson:prepare")),
):
    payload = validate_payload("prepare_remap", payload)
    dispatch_fn = get_dispatch()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return dispatch_fn(conn, "prepare_remap", payload, user.display_name)


@router.get("/api/operations/{request_id}")
def operation_result(
    request_id: str,
    request: Request,
    user: AuthUser = Depends(require_user),
):
    device_id = request.headers.get("x-device-id", "").strip() or "web"
    with db_connect() as conn:
        row = conn.execute(
            "SELECT * FROM operation_requests WHERE request_id=? AND device_id=?",
            (request_id, device_id),
        ).fetchone()
        if row and (
            not user.has_permission("admin:users")
            and row["actor_user_id"] is not None
            and int(row["actor_user_id"]) != user.id
        ):
            row = None
        if not row:
            task = conn.execute(
                """
                SELECT t.*, m.conversation_id, c.owner_user_id
                FROM chat_messages m
                JOIN chat_tasks t ON t.message_id=m.id
                JOIN chat_conversations c ON c.id=m.conversation_id
                WHERE m.request_id=? AND m.role='user' AND m.device_id=?
                """,
                (request_id, device_id),
            ).fetchone()
            if task and can_access_conversation(user, task):
                return {
                    "status": task["status"],
                    "task_id": task["id"],
                    "conversation_id": task["conversation_id"],
                    "plan_hash": task["plan_hash"],
                    "preview": json.loads(task["preview_json"]),
                    "result": json.loads(task["result_json"] or "null"),
                }
        return (
            {"status": "completed", "result": json.loads(row["result"])}
            if row
            else {"status": "unknown"}
        )


@router.post("/api/transactions/commit_bulk")
def commit_bulk(
    payload: dict,
    request: Request,
    user: AuthUser = Depends(require_user),
):
    return action("bulk", payload, request, user)


@router.post("/api/transactions/commit")
def commit(
    payload: dict,
    request: Request,
    user: AuthUser = Depends(require_user),
):
    return action("stock", payload, request, user)


@router.post("/api/transactions/{event_id}/undo")
def undo(
    event_id: int,
    payload: dict,
    request: Request,
    user: AuthUser = Depends(require_user),
):
    return action("undo", {**payload, "event_id": event_id}, request, user)


@router.post("/api/items/{item_id}/threshold")
def threshold(
    item_id: int,
    payload: dict,
    request: Request,
    user: AuthUser = Depends(require_permission("alert:write")),
):
    return action(
        "stock",
        {
            **{key: value for key, value in payload.items() if key != "threshold"},
            "item_id": item_id,
            "action": "threshold",
            "quantity": payload.get("threshold"),
        },
        request,
        user,
    )


@router.post("/api/prepare/consume")
def consume(
    payload: dict,
    request: Request,
    user: AuthUser = Depends(require_permission("lesson:prepare")),
):
    return action("prepare", payload, request, user)


@router.post("/api/prepare/export")
def export_prepare(
    payload: dict,
    _user: AuthUser = Depends(require_permission("data:export")),
):
    return excel_response(
        export_prepare_workbook(payload.get("rows") or []), "prepare.xlsx"
    )