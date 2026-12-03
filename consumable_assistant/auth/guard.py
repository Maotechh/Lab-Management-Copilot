"""Centralized operation-level, tool-level, and conversation-level permission guards."""
from __future__ import annotations

import sqlite3
from typing import Any

from .sessions import AuthUser, PermissionDeniedError

STOCK_WRITE_PERMISSIONS: tuple[str, ...] = (
    "stock:inbound",
    "stock:consume",
    "stock:borrow",
    "stock:return",
    "stock:adjust",
    "alert:write",
)

STOCK_ACTION_PERMISSION: dict[str, str] = {
    "inbound": "stock:inbound",
    "consume": "stock:consume",
    "borrow": "stock:borrow",
    "return": "stock:return",
    "count": "stock:adjust",
    "adjust": "stock:adjust",
    "state": "stock:adjust",
    "threshold": "alert:write",
}

COUNT_IMPORT_MODES = frozenset({"count", "count_add", "count_full"})


def ensure_permission(user: AuthUser, *required: str) -> None:
    if user.is_admin:
        return
    missing = [code for code in required if not user.has_permission(code)]
    if missing:
        raise PermissionDeniedError(missing)


def ensure_any_permission(user: AuthUser, *candidates: str) -> None:
    if user.is_admin:
        return
    if not user.has_any_permission(candidates):
        raise PermissionDeniedError(candidates)


def can_access_conversation(
    user: AuthUser, conversation_row: sqlite3.Row | dict[str, Any]
) -> bool:
    if user.has_permission("admin:users"):
        return True
    data = dict(conversation_row)
    owner_id = data.get("owner_user_id")
    return owner_id is not None and int(owner_id) == user.id


def _check_undo_permission(
    conn: sqlite3.Connection, payload: dict[str, Any], user: AuthUser
) -> None:
    if user.has_permission("history:undo"):
        return
    if not user.has_permission("history:undo_own"):
        raise PermissionDeniedError(["history:undo"])

    event_id = payload.get("event_id")
    if event_id in (None, ""):
        raise PermissionDeniedError(["history:undo"])
    row = conn.execute(
        "SELECT actor_user_id, action FROM stock_events WHERE id=?",
        (int(event_id),),
    ).fetchone()
    if not row:
        raise ValueError("要撤销的操作记录不存在")
    if (
        row["actor_user_id"] is None
        or int(row["actor_user_id"]) != user.id
        or row["action"] not in ("inbound", "consume")
    ):
        raise PermissionDeniedError(
            ["history:undo"],
            "当前账号仅可撤销本人提交的常规入库或消耗出库记录；撤销其他记录需具备「撤销任意流水与批次（history:undo）」权限",
        )


def _check_import_commit_permission(
    conn: sqlite3.Connection, payload: dict[str, Any], user: AuthUser
) -> None:
    preview_id = str(payload.get("preview_id") or "")
    row = (
        conn.execute(
            "SELECT mode FROM upload_previews WHERE id=?",
            (preview_id,),
        ).fetchone()
        if preview_id
        else None
    )
    mode = str(row["mode"] or "add") if row else str(payload.get("mode") or "add")
    if mode in COUNT_IMPORT_MODES:
        ensure_permission(user, "import:stocktake")
    else:
        ensure_permission(user, "import:add")


def check_operation_permissions(
    conn: sqlite3.Connection,
    kind: str,
    payload: dict[str, Any],
    user: AuthUser,
) -> None:
    """Validate that `user` holds every atomic permission needed for `(kind, payload)`."""
    if user.is_admin:
        return

    if kind in ("count", "state"):
        ensure_permission(user, "stock:adjust")
        return

    if kind == "stock":
        action = str(payload.get("action") or "")
        perm = STOCK_ACTION_PERMISSION.get(action)
        if not perm:
            raise ValueError("不支持的库存动作")
        ensure_permission(user, perm)
        return

    if kind == "bulk":
        operations = payload.get("operations") or []
        if not operations:
            ensure_any_permission(user, *STOCK_WRITE_PERMISSIONS)
            return
        missing: list[str] = []
        for op in operations:
            if not isinstance(op, dict):
                continue
            action = str(op.get("action") or "")
            perm = STOCK_ACTION_PERMISSION.get(action)
            if perm and not user.has_permission(perm) and perm not in missing:
                missing.append(perm)
        if missing:
            raise PermissionDeniedError(missing)
        return

    if kind == "mixed":
        steps = payload.get("operations") or []
        missing_steps: list[str] = []
        for step in steps:
            if not isinstance(step, dict):
                continue
            try:
                check_operation_permissions(
                    conn,
                    str(step.get("kind") or ""),
                    step.get("payload") if isinstance(step.get("payload"), dict) else {},
                    user,
                )
            except PermissionDeniedError as exc:
                for code in exc.missing_permissions:
                    if code not in missing_steps:
                        missing_steps.append(code)
        if missing_steps:
            raise PermissionDeniedError(missing_steps)
        return

    if kind in ("prepare", "prepare_remap", "preparation", "preparation_update"):
        ensure_permission(user, "lesson:prepare")
        return

    if kind in ("schedule", "execute_schedule", "cancel_schedule", "template"):
        ensure_permission(user, "lesson:schedule")
        return

    if kind in ("purchase", "procurement"):
        action = str(payload.get("action") or "order")
        if action == "receive":
            ensure_permission(user, "purchase:receive")
        else:
            ensure_permission(user, "purchase:request")
        return

    if kind == "import":
        _check_import_commit_permission(conn, payload, user)
        return

    if kind in ("save_reference", "remove_reference"):
        ensure_permission(user, "import:add")
        return

    if kind == "undo_batch":
        ensure_permission(user, "history:undo")
        return

    if kind == "undo":
        _check_undo_permission(conn, payload, user)
        return

    if kind in ("create_item", "metadata", "archive_item", "restore_item"):
        ensure_permission(user, "catalog:write")
        return

    if kind in ("transfer", "location_details", "archive_location"):
        ensure_permission(user, "location:write")
        return

    if kind == "alert":
        ensure_permission(user, "alert:write")
        return

    raise ValueError("未知操作")


def check_tool_permissions(
    conn: sqlite3.Connection,
    tool_name: str,
    args: dict[str, Any],
    user: AuthUser,
) -> None:
    """Validate that `user` holds the permissions needed to invoke an AI Agent tool."""
    if user.is_admin:
        return

    if tool_name == "inventory_search":
        ensure_permission(user, "inventory:read")
        return

    if tool_name in ("workflow_query", "history_search"):
        ensure_permission(user, "workflow:read")
        return

    if tool_name == "export_inventory":
        ensure_permission(user, "inventory:read", "data:export")
        return

    if tool_name == "export_history":
        ensure_permission(user, "workflow:read", "data:export")
        return

    if tool_name == "export_task":
        ensure_permission(user, "data:export")
        return

    if tool_name in ("read_attachment", "analyze_attachments"):
        ensure_permission(user, "ai:chat")
        return

    if tool_name == "prepare_attachment":
        ensure_permission(user, "lesson:prepare")
        return

    if tool_name == "inventory_import_preview":
        mode = str(args.get("mode") or "add")
        if mode in COUNT_IMPORT_MODES:
            ensure_permission(user, "import:stocktake")
        else:
            ensure_permission(user, "import:add")
        return

    if tool_name == "business_preview":
        kind = str(args.get("kind") or "")
        payload = args.get("payload")
        check_operation_permissions(
            conn,
            kind,
            payload if isinstance(payload, dict) else {},
            user,
        )
        return
