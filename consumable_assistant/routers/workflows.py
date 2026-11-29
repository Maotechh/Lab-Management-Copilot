from __future__ import annotations

import json

from fastapi import APIRouter, Request

from ..chat_contracts import validate_payload
from ..domain.dispatcher import workflows_overview
from ..domain.history import export_prepare_workbook
from .deps import db_connect, excel_response, form_preview, get_dispatch

router = APIRouter()


@router.get("/api/workflows")
def workflows():
    with db_connect() as conn:
        return workflows_overview(conn)


@router.post("/api/actions/{kind}")
def action(kind: str, payload: dict, request: Request):
    with db_connect() as conn:
        return form_preview(conn, kind, payload, request)


@router.post("/api/chat/conversations/{conversation_id}/checklists/{preview_id}/plan")
def checklist_plan(
    conversation_id: str,
    preview_id: str,
    payload: dict,
    request: Request,
):
    with db_connect() as conn:
        return form_preview(
            conn,
            "prepare",
            {**payload, "preview_id": preview_id},
            request,
            conversation_id,
            checklist_source=True,
        )


@router.post("/api/prepare/remap")
def remap_checklist(payload: dict):
    payload = validate_payload("prepare_remap", payload)
    dispatch_fn = get_dispatch()
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        return dispatch_fn(conn, "prepare_remap", payload, "清单核对")


@router.get("/api/operations/{request_id}")
def operation_result(request_id: str, request: Request):
    device_id = request.headers.get("x-device-id", "")
    with db_connect() as conn:
        row = conn.execute(
            "SELECT * FROM operation_requests WHERE request_id=? AND device_id=?",
            (request_id, device_id),
        ).fetchone()
        if not row:
            task = conn.execute(
                """
                SELECT t.*, m.conversation_id
                FROM chat_messages m
                JOIN chat_tasks t ON t.message_id=m.id
                WHERE m.request_id=? AND m.role='user' AND m.device_id=?
                """,
                (request_id, device_id),
            ).fetchone()
            if task:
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
def commit_bulk(payload: dict, request: Request):
    return action("bulk", payload, request)


@router.post("/api/transactions/commit")
def commit(payload: dict, request: Request):
    return action("stock", payload, request)


@router.post("/api/transactions/{event_id}/undo")
def undo(event_id: int, payload: dict, request: Request):
    return action("undo", {**payload, "event_id": event_id}, request)


@router.post("/api/items/{item_id}/threshold")
def threshold(item_id: int, payload: dict, request: Request):
    return action(
        "stock",
        {
            **{key: value for key, value in payload.items() if key != "threshold"},
            "item_id": item_id,
            "action": "threshold",
            "quantity": payload.get("threshold"),
        },
        request,
    )


@router.post("/api/prepare/consume")
def consume(payload: dict, request: Request):
    return action("prepare", payload, request)


@router.post("/api/prepare/export")
def export_prepare(payload: dict):
    return excel_response(
        export_prepare_workbook(payload.get("rows") or []), "prepare.xlsx"
    )