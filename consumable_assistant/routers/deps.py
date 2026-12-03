from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fastapi import Depends, Request, Response, UploadFile

from .. import ledger as stock
from ..agent.runtime import (
    authorize as chat_authorize_token,
)
from ..agent.runtime import (
    expire_plans,
    new_conversation,
)
from ..agent.tasks import (
    _assistant_message as save_assistant_message,
)
from ..agent.tasks import (
    _business_task as build_business_task,
)
from ..agent.tasks import (
    _validate_record_references as validate_record_references,
)
from ..agent.tools import json_text
from ..auth import (
    AuthenticationRequiredError,
    AuthUser,
    PermissionDeniedError,
    can_access_conversation,
    check_operation_permissions,
    ensure_any_permission,
    ensure_permission,
    extract_request_token,
    resolve_session_user,
)
from ..domain.history import ACTION_LABELS, save_upload_to_temp
from ..settings import CHAT_UPLOAD_DIR

ALLOWED_CHAT_SUFFIXES = {
    ".xlsx",
    ".xls",
    ".csv",
    ".png",
    ".jpg",
    ".jpeg",
    ".webp",
    ".heic",
    ".heif",
}

IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".heif"}

OPERATION_LABELS = {
    "purchase": "采购处理",
    "schedule": "实验预留",
    "template": "实验模板",
    "execute_schedule": "执行实验安排",
    "cancel_schedule": "取消实验安排",
    "metadata": "修改耗材资料",
    "create_item": "新增耗材",
    "transfer": "位置转移",
    "location_details": "修改位置资料",
    "alert": "调整提醒",
    "import": "表格导入",
    "prepare": "清单处理",
    "undo": "撤销操作",
    "undo_batch": "撤销上传条目",
    "archive_item": "停用耗材",
    "restore_item": "恢复耗材",
    "save_reference": "保存历史参考",
    "remove_reference": "移除历史参考",
}


def db_connect():
    from .. import server

    return server.connect()


def get_dispatch():
    from .. import server

    return server.dispatch


def get_history_rows():
    from .. import server

    return server.history_rows


def client_ip(request: Request) -> str:
    host = request.client.host if request.client else ""
    if host in ("127.0.0.1", "::1", "testclient"):
        forwarded = request.headers.get("x-real-ip", "").strip()
        if forwarded:
            return forwarded[:100]
    return host[:100]


def is_secure_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    host = request.client.host if request.client else ""
    if host in ("127.0.0.1", "::1"):
        return request.headers.get("x-forwarded-proto", "").strip().lower() == "https"
    return False


def optional_user(request: Request) -> AuthUser | None:
    if hasattr(request.state, "auth_user"):
        return request.state.auth_user
    token = extract_request_token(request)
    if not token:
        request.state.auth_user = None
        return None
    with db_connect() as conn:
        user = resolve_session_user(conn, token)
    request.state.auth_user = user
    return user


def require_user(request: Request) -> AuthUser:
    user = optional_user(request)
    if user is None:
        raise AuthenticationRequiredError()
    return user


def require_permission(*codes: str):
    def _dependency(user: AuthUser = Depends(require_user)) -> AuthUser:
        ensure_permission(user, *codes)
        return user

    return _dependency


def require_any_permission(*codes: str):
    def _dependency(user: AuthUser = Depends(require_user)) -> AuthUser:
        ensure_any_permission(user, *codes)
        return user

    return _dependency


def actor_name(request: Request) -> str:
    user = optional_user(request)
    if user is not None:
        return user.display_name
    return unquote(request.headers.get("x-actor", ""))


def chat_authorize(
    conn: sqlite3.Connection,
    conversation_id: str,
    request: Request,
    user: AuthUser | None = None,
):
    current_user = user or require_user(request)
    row = chat_authorize_token(
        conn,
        conversation_id,
        request.headers.get("x-chat-token", ""),
        request.headers.get("x-device-id", ""),
    )
    if not can_access_conversation(current_user, row):
        raise PermissionDeniedError(["admin:users"], "无权访问其他账号的对话记录")
    return row


def mutation(
    request: Request,
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    fn,
    *,
    user: AuthUser | None = None,
):
    current_user = user or require_user(request)
    device_id = request.headers.get("x-device-id", "").strip() or "web"
    return stock.write(
        conn,
        request.headers.get("x-request-id", ""),
        current_user.display_name,
        device_id,
        {"path": request.url.path, "payload": payload},
        fn,
        actor_user_id=current_user.id,
    )


def excel_response(content: bytes, name: str) -> Response:
    return Response(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{name}"'},
    )


async def save_uploaded_sheet(file: UploadFile) -> Path:
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in (".xls", ".xlsx", ".csv"):
        raise ValueError("请使用 XLS、XLSX 或 CSV 文件")
    contents = await file.read(20 * 1024 * 1024 + 1)
    if len(contents) > 20 * 1024 * 1024:
        raise ValueError("文件不能超过二十兆字节")
    return save_upload_to_temp(contents, suffix)


async def save_chat_attachment(
    conn: sqlite3.Connection,
    conversation_id: str,
    file: UploadFile,
) -> dict[str, Any]:
    filename = Path(file.filename or "attachment").name
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_CHAT_SUFFIXES:
        raise ValueError("聊天附件支持 XLS、XLSX、CSV 表格和清单照片")
    content = await file.read(20 * 1024 * 1024 + 1)
    if not content or len(content) > 20 * 1024 * 1024:
        raise ValueError("附件不能为空，且大小不能超过 20 MB")
    digest = hashlib.sha256(content).hexdigest()
    existing = conn.execute(
        """
        SELECT id, filename, content_type, size, sha256
        FROM chat_attachments
        WHERE conversation_id=? AND sha256=?
        ORDER BY created_at DESC LIMIT 1
        """,
        (conversation_id, digest),
    ).fetchone()
    if existing:
        return {**dict(existing), "reused": True}
    if suffix in IMAGE_SUFFIXES:
        if suffix in {".heic", ".heif"}:
            from pillow_heif import register_heif_opener

            register_heif_opener()
        from PIL import Image

        try:
            image = Image.open(io.BytesIO(content))
            if image.width * image.height > 20_000_000:
                raise ValueError("照片尺寸过大")
            image.verify()
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("图片文件无法读取") from exc

    attachment_id = uuid.uuid4().hex
    CHAT_UPLOAD_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    destination = CHAT_UPLOAD_DIR / f"{attachment_id}{suffix}"
    destination.write_bytes(content)
    content_type = {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
        ".heic": "image/heic",
        ".heif": "image/heif",
    }.get(suffix, "text/csv" if suffix == ".csv" else "application/vnd.ms-excel")
    conn.execute(
        """
        INSERT INTO chat_attachments(id, conversation_id, filename, content_type, size, sha256, path)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            attachment_id,
            conversation_id,
            filename[:250],
            content_type,
            len(content),
            digest,
            str(destination),
        ),
    )
    conn.commit()
    return {
        "id": attachment_id,
        "filename": filename[:250],
        "content_type": content_type,
        "size": len(content),
        "sha256": digest,
    }


def form_preview(
    conn: sqlite3.Connection,
    kind: str,
    payload: dict[str, Any],
    request: Request,
    conversation_id: str | None = None,
    *,
    checklist_source: bool = False,
    user: AuthUser | None = None,
) -> dict[str, Any]:
    current_user = user or require_user(request)
    check_operation_permissions(conn, kind, payload, current_user)
    request_id = request.headers.get("x-request-id", "")
    if not 8 <= len(request_id) <= 100:
        raise ValueError("请使用有效请求编号生成预览")
    digest = hashlib.sha256(
        json_text({"kind": kind, "payload": payload}).encode()
    ).hexdigest()
    device_id = request.headers.get("x-device-id", "").strip() or "web"
    dispatch_fn = get_dispatch()
    conn.execute("BEGIN IMMEDIATE")
    try:
        old = conn.execute(
            "SELECT * FROM chat_messages WHERE request_id=? AND role='user' AND device_id=?",
            (request_id, device_id),
        ).fetchone()
        if old:
            if old["request_hash"] != digest or old["actor"] != current_user.display_name:
                raise stock.Conflict("此请求编号已用于不同内容")
            conv_row = conn.execute(
                "SELECT * FROM chat_conversations WHERE id=?",
                (old["conversation_id"],),
            ).fetchone()
            if conv_row and not can_access_conversation(current_user, conv_row):
                raise PermissionDeniedError(["admin:users"], "无权访问其他账号的对话记录")
            saved = conn.execute(
                """
                SELECT result_json FROM chat_messages
                WHERE conversation_id=? AND request_id=? AND role='assistant'
                """,
                (old["conversation_id"], request_id),
            ).fetchone()
            result = json.loads(saved[0])
            task = conn.execute(
                "SELECT * FROM chat_tasks WHERE id=?",
                (result.get("task_id"),),
            ).fetchone()
            if task and task["status"] != "pending_confirmation":
                result = {
                    **result,
                    "status": task["status"],
                    "result": json.loads(task["result_json"] or "null"),
                }
            conn.commit()
            return result

        conversation_id = conversation_id or request.headers.get("x-conversation-id")
        if conversation_id:
            chat_authorize(conn, conversation_id, request, user=current_user)
        else:
            conn.commit()
            conversation_id = new_conversation(
                conn,
                f"form-preview-{device_id}"[:100],
                owner_user_id=current_user.id,
            )["conversation_id"]
            conn.execute("BEGIN IMMEDIATE")

        if checklist_source:
            validate_record_references(
                conn,
                conversation_id,
                kind,
                {"preview_id": payload["preview_id"]},
            )
        actor = current_user.display_name
        expire_plans(conn, conversation_id, request_id)
        operation_label = (
            ACTION_LABELS.get(str(payload.get("action", "")), "库存变更")
            if kind == "stock"
            else OPERATION_LABELS.get(kind, "业务变更")
        )
        cursor = conn.execute(
            """
            INSERT INTO chat_messages(conversation_id, request_id, role, content, request_hash, actor, device_id)
            VALUES (?, ?, 'user', ?, ?, ?, ?)
            """,
            (
                conversation_id,
                request_id,
                "通过表单登记" + operation_label,
                digest,
                actor,
                device_id,
            ),
        )
        attachments = [
            dict(row)
            for row in conn.execute(
                "SELECT * FROM chat_attachments WHERE conversation_id=?",
                (conversation_id,),
            )
        ]
        result = build_business_task(
            conn,
            conversation_id,
            int(cursor.lastrowid),
            request_id,
            {"kind": kind, "payload": payload},
            attachments,
            dispatch_fn,
            actor,
            validate_references=False,
            initiator_user_id=current_user.id,
        )
        result["conversation_id"] = conversation_id
        save_assistant_message(conn, conversation_id, request_id, result)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise