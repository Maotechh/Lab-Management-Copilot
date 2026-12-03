from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile

from .. import chat as chat_session
from .. import ledger as stock
from ..auth import STOCK_WRITE_PERMISSIONS, AuthUser
from ..domain.history import (
    attach_latest_transactions,
    export_inventory_workbook,
    normalize_history_filters,
)
from ..domain.intent_parser import parse_transaction_preview
from ..domain.inventory_query import (
    get_stats,
    list_alerts,
    list_locations,
    list_rooms_and_categories,
    preview_location,
    search_items,
)
from .deps import (
    chat_authorize,
    db_connect,
    excel_response,
    form_preview,
    get_history_rows,
    require_any_permission,
    require_permission,
    save_chat_attachment,
)

router = APIRouter()


@router.get("/api/stats")
def stats(_user: AuthUser = Depends(require_permission("inventory:read"))):
    with db_connect() as conn:
        return get_stats(conn)


@router.get("/api/rooms")
def rooms(_user: AuthUser = Depends(require_permission("inventory:read"))):
    with db_connect() as conn:
        return list_rooms_and_categories(conn)


@router.get("/api/items/search")
def search(
    q: str = "",
    category: str | None = None,
    lab: str | None = None,
    low_stock: bool = False,
    limit: int = 80,
    offset: int = 0,
    starts_at: str | None = None,
    ends_at: str | None = None,
    location_code: str = "",
    missing_threshold: bool = False,
    _user: AuthUser = Depends(require_permission("inventory:read")),
):
    with db_connect() as conn:
        start = stock.moment(starts_at) if starts_at else None
        end = stock.moment(ends_at) if ends_at else None
        if bool(start) != bool(end) or (start and start >= end):
            raise ValueError("请填写有效的开始和结束时间")

        all_rows = search_items(
            conn,
            q,
            category,
            lab,
            low_stock,
            1_000_000,
            start,
            end,
            location_code=location_code,
            include_details=False,
        )
        if missing_threshold:
            all_rows = [
                row for row in all_rows if stock.number(row["threshold"]) <= 0
            ]
        offset, limit = max(offset, 0), min(max(limit, 1), 2000)
        rows = all_rows[offset : offset + limit]
        if rows:
            counted = {
                row[0]
                for row in conn.execute(
                    """
                    SELECT DISTINCT c.item_id
                    FROM stock_counts c
                    JOIN stock_events e ON e.id=c.event_id
                    WHERE e.action='count' AND e.reversed_by IS NULL
                    """
                )
            }
            for row in rows:
                row["count_status"] = (
                    "待核对"
                    if row["review_reason"]
                    else "已实盘"
                    if row["id"] in counted
                    else "未实盘"
                )
            attach_latest_transactions(conn, rows)
        units: dict[str, Decimal] = {}
        for row in all_rows:
            unit = row.get("unit") or ""
            units[unit] = units.get(unit, Decimal(0)) + stock.number(
                row["available_quantity"]
            )
        return {
            "rows": rows,
            "row_count": len(all_rows),
            "displayed_count": len(rows),
            "offset": offset,
            "has_more": offset + len(rows) < len(all_rows),
            "location_count": len(
                {(row["lab"], row["location_code"]) for row in all_rows}
            ),
            "quantity_by_unit": {
                unit: stock.text(value) for unit, value in units.items()
            },
        }


@router.get("/api/items/{item_id}")
def item(
    item_id: int,
    starts_at: str | None = None,
    ends_at: str | None = None,
    _user: AuthUser = Depends(require_permission("inventory:read")),
):
    with db_connect() as conn:
        start = stock.moment(starts_at) if starts_at else None
        end = stock.moment(ends_at) if ends_at else None
        if bool(start) != bool(end) or (start and start >= end):
            raise ValueError("请填写有效的开始和结束时间")
        return stock.view(conn, item_id, start, end)


@router.get("/api/alerts")
def alerts(_user: AuthUser = Depends(require_permission("inventory:read"))):
    with db_connect() as conn:
        rows = list_alerts(conn)
        states_map = {
            int(row["item_id"]): dict(row)
            for row in conn.execute("SELECT * FROM alert_states").fetchall()
        }
        for row in rows:
            row["alert_state"] = states_map.get(int(row["id"]))
        unset = search_items(conn, limit=2000, include_details=False)
        return {
            "rows": rows,
            "row_count": len(rows),
            "unset_rows": [
                row for row in unset if stock.number(row["threshold"]) <= 0
            ],
        }


@router.get("/api/locations")
def locations(_user: AuthUser = Depends(require_permission("inventory:read"))):
    with db_connect() as conn:
        rows = list_locations(conn)
        details_map = {
            (row["lab"] or "", row["location_code"] or ""): dict(row)
            for row in conn.execute("SELECT * FROM location_details").fetchall()
        }
        for row in rows:
            row["details"] = details_map.get(
                (row["lab"] or "", row["location_code"] or "")
            )
        return {"rows": rows}


@router.post("/api/locations/preview")
def location_preview(
    payload: dict,
    _user: AuthUser = Depends(require_permission("inventory:read")),
):
    with db_connect() as conn:
        result = preview_location(
            conn, payload.get("lab"), payload.get("location_code")
        )
        all_views = stock.views(conn)
        enriched = []
        for row in result["rows"]:
            current = all_views.get(row["id"]) or stock.view(conn, row["id"])
            if current.get("active"):
                enriched.append({**row, **current})
        result["rows"] = enriched
        result["row_count"] = len(enriched)
        result["versions"] = {
            str(row["id"]): row["version"] for row in enriched
        }
        return result


@router.post("/api/locations/photo")
async def location_photo(
    request: Request,
    file: Annotated[UploadFile, File()],
    lab: str = Form(...),
    location_code: str = Form(...),
    version: int = Form(0),
    user: AuthUser = Depends(require_permission("location:write")),
):
    del version
    with db_connect() as conn:
        conversation_id = request.headers.get("x-conversation-id")
        if conversation_id:
            chat_authorize(conn, conversation_id, request, user=user)
        else:
            raw_dev = request.headers.get("x-device-id", "").strip() or "web"
            conversation_id = chat_session.new_conversation(
                conn,
                f"form-preview-{raw_dev}"[:100],
                owner_user_id=user.id,
            )["conversation_id"]
        attachment = await save_chat_attachment(conn, conversation_id, file)
    with db_connect() as conn:
        return form_preview(
            conn,
            "location_details",
            {
                "lab": lab,
                "location_code": location_code,
                "photo_attachment_id": attachment["id"],
            },
            request,
            conversation_id,
            user=user,
        )


@router.post("/api/locations/delete")
def archive_location_route(
    payload: dict,
    request: Request,
    user: AuthUser = Depends(require_permission("location:write")),
):
    if not payload.get("confirmed"):
        raise ValueError("请确认停用位置")
    with db_connect() as conn:
        return form_preview(
            conn,
            "archive_location",
            {
                "lab": payload.get("source_lab"),
                "location_code": payload.get("source_location"),
                "note": payload.get("note") or "停用位置",
            },
            request,
            user=user,
        )


@router.post("/api/locations/move")
def move_location_route(
    payload: dict,
    request: Request,
    user: AuthUser = Depends(require_permission("location:write")),
):
    with db_connect() as conn:
        rows = preview_location(
            conn, payload.get("source_lab"), payload.get("source_location")
        )["rows"]
        all_views = stock.views(conn)
        operations = []
        for row in rows:
            current = all_views.get(row["id"]) or stock.view(conn, row["id"])
            if not current["active"]:
                continue
            if stock.number(current["borrowed_quantity"]) or current["review_reason"]:
                raise ValueError("位置包含未归还或待核对物品，请先处理")
            for state in stock.STATES:
                if stock.number(current[state]):
                    operations.append(
                        {
                            "kind": "transfer",
                            "payload": {
                                "item_id": current["id"],
                                "state": state,
                                "quantity": current[state],
                                "target_lab": payload.get("target_lab"),
                                "target_location": payload.get("target_location"),
                                "note": payload.get("note"),
                            },
                        }
                    )
        operations.append(
            {
                "kind": "archive_location",
                "payload": {
                    "lab": payload.get("source_lab"),
                    "location_code": payload.get("source_location"),
                    "note": payload.get("note") or "位置转移后停用",
                },
            }
        )
        return form_preview(
            conn, "mixed", {"operations": operations}, request, user=user
        )


@router.post("/api/transactions/preview")
def transaction_preview(
    payload: dict,
    _user: AuthUser = Depends(require_any_permission(*STOCK_WRITE_PERMISSIONS)),
):
    from ..genai import AIUnavailable

    message = str(payload.get("text") or "").strip()
    if not message or len(message) > 8000:
        raise ValueError("请输入不超过八千字的库存变更内容")
    try:
        with db_connect() as conn:
            return parse_transaction_preview(conn, message)
    except AIUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@router.get("/api/transactions")
def history(
    request: Request,
    _user: AuthUser = Depends(require_permission("workflow:read")),
):
    history_fn = get_history_rows()
    with db_connect() as conn:
        return {"rows": history_fn(conn, dict(request.query_params))}


@router.get("/api/export/history")
def export_history(
    request: Request,
    _user: AuthUser = Depends(require_permission("workflow:read", "data:export")),
):
    from ..exports import history_workbook

    history_fn = get_history_rows()
    with db_connect() as conn:
        filters = normalize_history_filters(dict(request.query_params))
        rows = history_fn(conn, filters, all_rows=True)
    return excel_response(history_workbook(rows, filters), "history.xlsx")


@router.get("/api/export/inventory")
def export_inventory(
    q: str = "",
    category: str = "",
    lab: str = "",
    _user: AuthUser = Depends(require_permission("inventory:read", "data:export")),
):
    with db_connect() as conn:
        return excel_response(
            export_inventory_workbook(
                conn, q=q, category=category or None, lab=lab or None
            ),
            "inventory.xlsx",
        )