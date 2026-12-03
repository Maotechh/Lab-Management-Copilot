"""Task preview, optimistic-lock confirmation, reference validation, and cancellation."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from .. import ledger as stock
from ..auth import AuthUser, check_operation_permissions
from ..chat_contracts import validate_payload
from ..domain.dispatcher import (
    context_hash as _context_hash,
)
from ..domain.dispatcher import (
    fill_versions as _fill_versions,
)
from ..domain.dispatcher import (
    preview_dispatch as _preview_dispatch,
)
from .tools import (
    _find_attachment,
    bind_chat_scope,
    check_saved_classroom_scope,
    json_text,
)


class PlanChanged(stock.Conflict):
    """A stale preview was replaced or rejected without executing business writes."""

    def __init__(self, response: dict[str, Any]):
        super().__init__(response["reply"])
        self.response = response


def event(conn: sqlite3.Connection, conversation_id: str, kind: str, payload: dict[str, Any]) -> int:
    cursor = conn.execute(
        "INSERT INTO chat_events(conversation_id,kind,payload) VALUES (?,?,?)",
        (conversation_id, kind, json_text(payload)),
    )
    return int(cursor.lastrowid)


def _assistant_message(conn: sqlite3.Connection, conversation_id: str, request_id: str, response: dict[str, Any]) -> None:
    conn.execute(
        """
        INSERT INTO chat_messages(conversation_id,request_id,role,content,result_json)
        VALUES (?,?,?,?,?)
        ON CONFLICT(conversation_id,request_id,role) DO UPDATE SET
            content=excluded.content,
            result_json=excluded.result_json,
            created_at=CURRENT_TIMESTAMP
        """,
        (
            conversation_id,
            request_id,
            "assistant",
            str(response.get("reply") or ""),
            json_text(response),
        ),
    )
    event(conn, conversation_id, "message", {"request_id": request_id})


def _record_task_event(
    conn: sqlite3.Connection,
    task_id: str,
    from_status: str | None,
    to_status: str,
    event_type: str,
    request_id: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO chat_task_events(task_id,from_status,to_status,event_type,request_id) "
        "VALUES (?,?,?,?,?)",
        (task_id, from_status, to_status, event_type, request_id),
    )
    task = conn.execute("SELECT conversation_id FROM chat_tasks WHERE id=?", (task_id,)).fetchone()
    if task:
        event(conn, task[0], "task", {"task_id": task_id, "status": to_status})


def _collect_refs(value: Any, tool_name: str, surfaced: dict[str, set[str]]) -> None:
    if isinstance(value, dict):
        if tool_name == "inventory_search" and value.get("type") == "inventory":
            for row in value.get("rows", []):
                if row.get("id") is not None:
                    surfaced["item_id"].add(str(row["id"]))
        if tool_name == "workflow_query":
            kind = value.get("type")
            key = {
                "loans": "loan_id",
                "purchases": "order_id",
                "procurement": "demand_id",
                "schedules": "schedule_id",
                "templates": "template_id",
                "preparations": "preparation_id",
                "alerts": "event_id",
            }.get(kind)
            if kind == "upload_batch" and value.get("batch_id"):
                surfaced["batch_id"].add(str(value["batch_id"]))
            for row in value.get("rows", []):
                if kind == "reference_files" and row.get("file_id") is not None:
                    surfaced["file_id"].add(str(row["file_id"]))
                if kind == "archived_items" and row.get("id") is not None:
                    surfaced["item_id"].add(str(row["id"]))
                record_id = row.get("event_id") if kind == "alerts" else row.get("id")
                if key and record_id is not None:
                    surfaced[key].add(str(record_id))
                if row.get("item_id") is not None:
                    surfaced["item_id"].add(str(row["item_id"]))
                if isinstance(row.get("item"), dict) and row["item"].get("item_id") is not None:
                    surfaced["item_id"].add(str(row["item"]["item_id"]))
        if tool_name == "workflow_query" and value.get("item_id") is not None:
            surfaced["item_id"].add(str(value["item_id"]))
        if tool_name in {"prepare_attachment", "inventory_import_preview"}:
            if value.get("preview_id") is not None:
                surfaced["preview_id"].add(str(value["preview_id"]))
            if tool_name == "prepare_attachment":
                for row in value.get("rows", []):
                    for location in row.get("locations", []):
                        if location.get("item_id") is not None:
                            surfaced["item_id"].add(str(location["item_id"]))
                    for candidate in row.get("candidates", []):
                        if candidate.get("id") is not None:
                            surfaced["item_id"].add(str(candidate["id"]))
        if tool_name == "history_search":
            for row in value.get("rows", []):
                if row.get("id") is not None:
                    surfaced["event_id"].add(str(row["id"]))
        for item in value.values():
            _collect_refs(item, tool_name, surfaced)
    elif isinstance(value, list):
        for item in value:
            _collect_refs(item, tool_name, surfaced)


def _validate_record_references(
    conn: sqlite3.Connection, conversation_id: str, kind: str, payload: dict[str, Any]
) -> None:
    references = {
        "item_id": {"inventory_search", "workflow_query"},
        "loan_id": {"workflow_query"},
        "order_id": {"workflow_query"},
        "demand_id": {"workflow_query"},
        "schedule_id": {"workflow_query"},
        "preparation_id": {"workflow_query"},
        "template_id": {"workflow_query"},
        "event_id": {"history_search", "workflow_query"},
        "preview_id": {"prepare_attachment", "inventory_import_preview"},
        "file_id": {"workflow_query"},
        "batch_id": {"workflow_query"},
    }
    surfaced: dict[str, set[str]] = {key: set() for key in references}
    for call in conn.execute(
        "SELECT name, result_json FROM chat_tool_calls WHERE conversation_id=?",
        (conversation_id,),
    ):
        try:
            result = json.loads(call["result_json"])
        except (TypeError, json.JSONDecodeError):
            continue
        _collect_refs(result, call["name"], surfaced)
    for row in conn.execute(
        "SELECT preview_json FROM chat_tasks WHERE conversation_id=? AND kind='transaction'",
        (conversation_id,),
    ):
        for operation in json.loads(row["preview_json"]).get("operations", []):
            for candidate in operation.get("candidates", []):
                surfaced["item_id"].add(str(candidate["id"]))

    def visit(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key in references and item not in (None, ""):
                    if str(item) not in surfaced[key]:
                        raise ValueError(f"{key} 必须来自当前对话已查询的记录")
                elif key == "item_ids":
                    if any(str(v) not in surfaced["item_id"] for v in item):
                        raise ValueError("物品编号必须来自当前对话已经查询的记录")
                else:
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(payload)


def _business_task(
    conn: sqlite3.Connection,
    conversation_id: str,
    message_id: int,
    request_id: str,
    arguments: dict[str, Any],
    attachments: list[dict[str, Any]],
    dispatch_fn,
    actor: str,
    *,
    validate_references: bool = True,
    initiator_user_id: int | None = None,
) -> dict[str, Any]:
    kind = str(arguments.get("kind") or "")
    payload = arguments.get("payload")
    allowed = {
        "stock",
        "bulk",
        "purchase",
        "procurement",
        "schedule",
        "preparation",
        "preparation_update",
        "mixed",
        "execute_schedule",
        "cancel_schedule",
        "template",
        "count",
        "state",
        "metadata",
        "create_item",
        "transfer",
        "archive_location",
        "location_details",
        "alert",
        "import",
        "prepare",
        "prepare_remap",
        "undo",
        "undo_batch",
        "archive_item",
        "restore_item",
        "save_reference",
        "remove_reference",
    }
    if kind not in allowed or not isinstance(payload, dict):
        raise ValueError("业务操作类型或参数无效")
    if kind in {"count", "state"}:
        payload = {**payload, "action": kind}
        kind = "stock"
    payload = validate_payload(kind, payload)
    if validate_references:
        _validate_record_references(conn, conversation_id, kind, payload)
        message = conn.execute(
            "SELECT content FROM chat_messages WHERE id=? AND conversation_id=?",
            (message_id, conversation_id),
        ).fetchone()
        if message:
            bind_chat_scope(conn, kind, payload, message["content"], conversation_id, message_id)
            check_saved_classroom_scope(conn, kind, payload, message["content"])
    payload = _fill_versions(conn, kind, payload)
    if kind == "location_details":
        photo_id = str(payload.pop("photo_attachment_id", "") or "")
        if photo_id:
            image = _find_attachment(attachments, photo_id)
            if not image or not image["content_type"].startswith("image/"):
                raise ValueError("位置照片必须是当前对话中已经上传的图片")
            payload["photo_attachment_id"] = photo_id
    summary = _preview_dispatch(conn, kind, payload, actor, dispatch_fn)
    task_id = uuid.uuid4().hex
    expires = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
    body = {"kind": kind, "payload": payload, "context_hash": _context_hash(conn, kind, payload)}
    digest = hashlib.sha256(json_text(body).encode()).hexdigest()
    conn.execute(
        "INSERT INTO chat_tasks(id,conversation_id,message_id,status,kind,plan_json,plan_hash,preview_json,expires_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (
            task_id,
            conversation_id,
            message_id,
            "pending_confirmation",
            kind,
            json_text(body),
            digest,
            json_text(summary),
            expires,
        ),
    )
    _record_task_event(conn, task_id, None, "pending_confirmation", "created", request_id)
    conn.execute(
        "UPDATE chat_tasks SET initiator=?, initiator_user_id=? WHERE id=?",
        (actor, initiator_user_id, task_id),
    )
    return {
        "reply": "已按当前数据生成预览。请核对物品、位置、数量和状态，再确认执行。",
        "status": "pending_confirmation",
        "task_id": task_id,
        "preview": summary,
        "expires_at": expires,
        "plan_hash": digest,
    }


def prepare_transaction_task(
    conn: sqlite3.Connection,
    conversation_id: str,
    task_id: str,
    operations: list[dict[str, Any]],
    actor: str,
    dispatch_fn,
    expected_plan_hash: str | None = None,
    *,
    user: AuthUser | None = None,
) -> dict[str, Any]:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    task = conn.execute(
        "SELECT * FROM chat_tasks WHERE id=? AND conversation_id=?",
        (task_id, conversation_id),
    ).fetchone()
    if not task or task["status"] != "awaiting_details":
        raise ValueError("此库存预览已失效，请重新输入操作")
    if expected_plan_hash is not None and expected_plan_hash != task["plan_hash"]:
        raise stock.Conflict("候选物品已经变化，请刷新对话后重新选择")
    current = json.loads(task["preview_json"])
    if hashlib.sha256(json_text(current).encode()).hexdigest() != task["plan_hash"]:
        raise stock.Conflict("库存候选预览已经变化，请重新输入操作")
    if datetime.fromisoformat(task["expires_at"]) <= datetime.now(UTC):
        raise ValueError("此库存预览已过期，请重新输入操作")
    prepared = []
    cursor = 0
    for original in current["operations"]:
        candidate_ids = {int(item["id"]) for item in original["candidates"]}
        group = []
        if original["action"] == "inbound":
            while cursor < len(operations):
                supplied = operations[cursor]
                item_id = int(supplied.get("item_id") or 0)
                if supplied.get("action") != "inbound" or item_id not in candidate_ids:
                    break
                group.append(supplied)
                cursor += 1
        elif cursor < len(operations):
            group.append(operations[cursor])
            cursor += 1
        if not group:
            raise ValueError("每项库存操作都需要选择对应物品")
        for supplied in group:
            action = str(supplied.get("action") or original["action"])
            if original["needs_review"] or original["action"] == "needs_review":
                raise ValueError("原输入包含否定、条件或未确认意图，请先用新消息说明实际操作")
            if action != original["action"]:
                raise ValueError("请用新消息说明不同的库存操作，不能在原预览中改变动作")
            item_id = int(supplied.get("item_id") or 0)
            if item_id not in candidate_ids:
                raise ValueError("选定物品不属于本次聊天预览")
            amount = supplied.get("quantity", original.get("quantity"))
            item = stock.ensure_balance(conn, item_id)
            row: dict[str, Any] = {
                "item_id": item_id,
                "version": int(item["version"]),
                "action": action,
                "quantity": amount,
                "unit": supplied.get("unit") or original.get("unit") or item["unit"],
                "note": original.get("raw_text") or "聊天库存操作",
            }
            if action == "borrow":
                for key in ("borrower", "purpose", "destination", "due_at"):
                    row[key] = supplied.get(key)
                    if not row[key]:
                        raise ValueError("借用需要填写借用人、用途、目标位置和预计归还时间")
            elif action == "return":
                row["loan_id"] = supplied.get("loan_id")
                row["return_state"] = supplied.get("return_state")
                if not row["loan_id"] or not row["return_state"]:
                    raise ValueError("归还需要选择对应借用记录和归还后的状态")
            if action in ("adjust", "count") and not str(supplied.get("note") or "").strip():
                raise ValueError("数量修正或清点需要说明原因")
            prepared.append(row)
    if cursor != len(operations):
        raise ValueError("操作条目与原始库存预览不匹配")
    kind = "bulk" if len(prepared) > 1 else "stock"
    payload: dict[str, Any] = {"operations": prepared} if kind == "bulk" else prepared[0]
    if user is not None:
        check_operation_permissions(conn, kind, payload, user)
    summary = _preview_dispatch(conn, kind, payload, actor, dispatch_fn)
    body = {"kind": kind, "payload": payload, "context_hash": _context_hash(conn, kind, payload)}
    digest = hashlib.sha256(json_text(body).encode()).hexdigest()
    expires = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
    conn.execute(
        "UPDATE chat_tasks SET status='pending_confirmation',kind=?,plan_json=?,plan_hash=?,preview_json=?,expires_at=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (kind, json_text(body), digest, json_text(summary), expires, task_id),
    )
    _record_task_event(
        conn,
        task_id,
        "awaiting_details",
        "pending_confirmation",
        "prepared",
    )
    return {
        "task_id": task_id,
        "status": "pending_confirmation",
        "preview": summary,
        "expires_at": expires,
        "plan_hash": digest,
    }


def _transaction_task(
    conn: sqlite3.Connection,
    conversation_id: str,
    message_id: int,
    request_id: str,
    text: str,
    preview: dict[str, Any],
    attachments: list[dict[str, Any]],
) -> dict[str, Any]:
    operations = preview.get("operations") or []
    if not operations:
        return {
            "reply": "我没有找到明确的物品和库存操作。请补充物品名称、规格或实验室位置。",
            "status": "needs_details",
            "preview": preview,
        }
    review = any(op.get("needs_review") or op.get("action") == "needs_review" for op in operations)
    if review:
        return {
            "reply": "这句话包含计划、条件、更正或尚未确认的意图，因此没有建立库存操作计划。请另发一条消息说明已经发生的实际操作。",
            "status": "needs_details",
            "preview": preview,
        }
    task_id = uuid.uuid4().hex
    expires = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
    if not conn.execute("SELECT 1 FROM chat_messages WHERE id=?", (message_id,)).fetchone():
        conn.execute(
            "INSERT INTO chat_messages(id,conversation_id,request_id,role,content) VALUES (?,?,?,?,?)",
            (message_id, conversation_id, request_id, "user", text),
        )
    response: dict[str, Any] = {
        "reply": "我已找到候选物品。请选择具体位置并补齐必要信息，再生成确认预览。",
        "status": "awaiting_details",
        "task_id": task_id,
        "preview": preview,
        "expires_at": expires,
        "plan_hash": hashlib.sha256(json_text(preview).encode()).hexdigest(),
    }
    conn.execute(
        "INSERT INTO chat_tasks(id,conversation_id,message_id,status,kind,plan_json,plan_hash,preview_json,expires_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (
            task_id,
            conversation_id,
            message_id,
            "awaiting_details",
            "transaction",
            json_text({"text": text, "attachments": [item["id"] for item in attachments]}),
            response["plan_hash"],
            json_text(preview),
            expires,
        ),
    )
    _record_task_event(conn, task_id, None, "awaiting_details", "created", request_id)
    return response


def _refresh_stale_plan(
    conn: sqlite3.Connection,
    task: Any,
    plan: dict[str, Any],
    actor: str,
    request_id: str,
    dispatch_fn,
) -> dict[str, Any]:
    old_preview = json.loads(task["preview_json"])
    conn.execute("UPDATE chat_tasks SET status='expired',updated_at=CURRENT_TIMESTAMP WHERE id=?", (task["id"],))
    _record_task_event(conn, task["id"], "pending_confirmation", "expired", "stale_plan", request_id)
    conn.execute("SAVEPOINT refreshed_preview")
    try:
        response = _business_task(
            conn,
            task["conversation_id"],
            task["message_id"],
            request_id,
            {"kind": plan["kind"], "payload": plan["payload"]},
            [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM chat_attachments WHERE conversation_id=?",
                    (task["conversation_id"],),
                )
            ],
            dispatch_fn,
            task["initiator"] or actor,
            validate_references=False,
            initiator_user_id=task["initiator_user_id"] if "initiator_user_id" in task.keys() else None,
        )
    except ValueError as exc:
        conn.execute("ROLLBACK TO refreshed_preview")
        response = {
            "status": "needs_details",
            "reply": f"相关数据已经变化，原计划未执行。当前无法生成相同操作的预览：{exc}",
        }
    else:
        response["reply"] = "相关数据已经变化，原计划未执行。请核对原预览和当前预览的差异，再重新确认。"
    finally:
        conn.execute("RELEASE refreshed_preview")
    response["previous_task_id"] = task["id"]
    response["previous_preview"] = old_preview
    _assistant_message(conn, task["conversation_id"], f"refresh-{task['id']}", response)
    conn.commit()
    return response


def confirm_task(
    conn: sqlite3.Connection,
    task: Any,
    actor: str,
    device_id: str,
    request_id: str,
    dispatch_fn,
    expected_plan_hash: str | None = None,
    run_id: str | None = None,
    record_message: bool = False,
    *,
    confirmer_user: AuthUser | None = None,
) -> dict[str, Any]:
    effective_actor = confirmer_user.display_name if confirmer_user is not None else actor
    if not effective_actor.strip():
        raise ValueError("请先登录并确认操作人身份")
    if not device_id:
        raise ValueError("设备编号无效")
    conn.execute("BEGIN IMMEDIATE")
    dispatch_started = False
    try:
        if run_id:
            run = conn.execute(
                "SELECT status, cancel_requested FROM chat_runs WHERE id=?",
                (run_id,),
            ).fetchone()
            if not run or run["status"] != "running" or run["cancel_requested"]:
                raise stock.Conflict("该运行已经取消，未执行此确认")
        live = conn.execute("SELECT * FROM chat_tasks WHERE id=?", (task["id"],)).fetchone()
        if not live:
            raise ValueError("聊天计划不存在")
        if expected_plan_hash is not None and expected_plan_hash != live["plan_hash"]:
            raise stock.Conflict("当前计划与所查看的预览不同，请重新查看后确认")
        if live["status"] == "completed" and live["result_json"]:
            result = json.loads(live["result_json"])
            conn.rollback()
            return result
        if live["status"] != "pending_confirmation":
            raise stock.Conflict("此计划已经变化，请重新预览")
        if datetime.fromisoformat(live["expires_at"]) <= datetime.now(UTC):
            conn.execute(
                "UPDATE chat_tasks SET status='expired',updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (live["id"],),
            )
            _record_task_event(conn, live["id"], live["status"], "expired", "preview_expired", request_id)
            conn.commit()
            raise ValueError("预览已超过三十分钟，请重新查询并生成计划")
        live_plan = json.loads(live["plan_json"])
        live_digest = hashlib.sha256(json_text(live_plan).encode()).hexdigest()
        if live_digest != live["plan_hash"]:
            raise stock.Conflict("待确认内容已经变化，请重新预览")
        if confirmer_user is not None:
            check_operation_permissions(
                conn, live_plan["kind"], live_plan["payload"], confirmer_user
            )
        if live_plan.get("context_hash") and live_plan["context_hash"] != _context_hash(
            conn, live_plan["kind"], live_plan["payload"]
        ):
            raise PlanChanged(
                _refresh_stale_plan(
                    conn, live, live_plan, effective_actor, request_id, dispatch_fn
                )
            )
        if live_plan["kind"] in {"prepare", "mixed"}:
            message = conn.execute(
                "SELECT content FROM chat_messages WHERE id=?",
                (live["message_id"],),
            ).fetchone()
            if message:
                check_saved_classroom_scope(conn, live_plan["kind"], live_plan["payload"], message["content"])
        dispatch_started = True
        actor_uid = confirmer_user.id if confirmer_user is not None else None
        result = stock.write_in_transaction(
            conn,
            request_id,
            effective_actor,
            device_id,
            {"path": "/api/chat/confirm", "task_id": live["id"], "plan_hash": live_digest},
            lambda: dispatch_fn(conn, live_plan["kind"], live_plan["payload"], effective_actor),
            actor_user_id=actor_uid,
        )
        conn.execute(
            "UPDATE chat_tasks SET status='completed',request_id=?,result_json=?,updated_at=CURRENT_TIMESTAMP "
            "WHERE id=? AND status='pending_confirmation'",
            (request_id, json_text(result), live["id"]),
        )
        _record_task_event(
            conn,
            live["id"],
            "pending_confirmation",
            "completed",
            "confirmed",
            request_id,
        )
        conn.execute(
            "UPDATE chat_tasks SET confirmer=?,confirmer_user_id=?,confirm_device=? WHERE id=?",
            (effective_actor, actor_uid, device_id, live["id"]),
        )
        if record_message:
            _assistant_message(
                conn,
                live["conversation_id"],
                f"confirm-{request_id}",
                {
                    "status": "completed",
                    "task_id": live["id"],
                    "result": result,
                    "reply": "已完成确认的操作。以下结果来自实际业务记录。",
                },
            )
        conn.commit()
        return result
    except PlanChanged:
        raise
    except stock.Conflict:
        conn.rollback()
        if dispatch_started:
            conn.execute(
                "UPDATE chat_tasks SET status='expired',updated_at=CURRENT_TIMESTAMP "
                "WHERE id=? AND status='pending_confirmation'",
                (task["id"],),
            )
            _record_task_event(
                conn,
                task["id"],
                "pending_confirmation",
                "expired",
                "stale_plan",
                request_id,
            )
            conn.commit()
        raise
    except Exception:
        conn.rollback()
        raise


def cancel_task(
    conn: sqlite3.Connection,
    task_id: str,
    request_id: str | None = None,
    expected_plan_hash: str | None = None,
) -> dict[str, Any]:
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    task = conn.execute("SELECT * FROM chat_tasks WHERE id=?", (task_id,)).fetchone()
    if not task or task["status"] not in ("awaiting_details", "pending_confirmation"):
        raise stock.Conflict("此计划已经变化，不能取消")
    if expected_plan_hash is not None and expected_plan_hash != task["plan_hash"]:
        raise stock.Conflict("当前计划与此页面显示的内容不同，请刷新对话后再取消")
    conn.execute("UPDATE chat_tasks SET status='cancelled',updated_at=CURRENT_TIMESTAMP WHERE id=?", (task_id,))
    _record_task_event(conn, task_id, task["status"], "cancelled", "cancelled_by_user", request_id)
    return {"status": "cancelled", "task_id": task_id}


def _is_confirm(text: str) -> bool:
    if re.search(r"[？?]|吗|呢|\d", text):
        return False
    phrase = re.sub(r"[，,。！!；;：:\s]+", "", text)
    if phrase in {
        "确认",
        "确认执行",
        "执行",
        "确认按这个来",
        "按这个来",
        "这个没问题可以执行",
        "确认可以执行",
        "可以执行",
        "同意执行",
        "确认无误",
        "确认无误执行",
        "没问题执行",
        "没问题确认执行",
        "好的确认",
        "好的确认执行",
        "好确认执行",
        "确定执行",
        "确认提交",
    }:
        return True
    return bool(
        re.fullmatch(
            r"(?:好的?|行|嗯|可以|没问题|没有问题|核对无误|确认无误)?"
            r"(?:请|现在|直接|立即)?(?:确认|确定|同意)"
            r"(?:执行|提交|办理|登记|入库|出库|消耗|借用|借出|归还|预留|采购|转移|清点|修改|变更|"
            r"本次操作|这次操作|该操作|当前计划|这项计划|这个计划|本次计划|这次计划)?",
            phrase,
        )
    )


def _edits_plan(text: str) -> bool:
    if _is_cancel(text):
        return False
    return bool(
        re.match(
            r"^\s*(?:请\s*)?(?:改成|改为|更正|重做|重新预览|暂不执行|先别执行|先不要执行|"
            r"(?:不对|等一下|确认)[，,。 ]*(?:但|还是|请|先)?(?:改成|改为|调整|暂不执行)|"
            r"(?:把|将)?(?:刚才|上一个|当前|这)(?:的|个|项)?(?:计划|预览).{0,15}(?:改|调整|取消)|"
            r"(?:把|将).{1,20}(?:改成|改为|改到|换成|换到|调整为)|"
            r"(?:人数|用量|数量|规格|科目|时间|房间|柜子|柜位|位置|范围|借用人|负责人).{0,8}(?:改成|改为|改到|换成|换到|调整为|不对|有误))",
            text,
        )
    )


def _is_cancel(text: str) -> bool:
    if re.search(r"[？?]|吗|呢|\d", text):
        return False
    phrase = re.sub(r"[，,。！!；;：:\s]+", "", text).casefold()
    if phrase in {
        "取消",
        "取消计划",
        "不要了",
        "算了",
        "不执行了",
        "先取消",
        "取消执行",
        "取消预览",
        "取消当前计划",
        "取消这项计划",
        "取消这项待确认计划",
        "暂不执行",
        "先不执行",
        "先不执行了",
        "先别执行",
        "先不要执行",
        "放弃执行",
    }:
        return True
    return bool(
        re.fullmatch(
            r"(?:算了|那算了|还是算了|好吧算了)?"
            r"(?:(?:先|暂时|暂)?(?:取消|放弃)(?:这次|本次|当前|这项|这个)?(?:待确认)?(?:计划|预览|执行|操作|登记|入库|出库|消耗|借用|借出|归还)了?|"
            r"(?:先|暂时|暂)?(?:不|不用|不要)(?:执行|办理|登记|入库|出库|消耗|借用|借出|归还)了?)",
            phrase,
        )
    )
