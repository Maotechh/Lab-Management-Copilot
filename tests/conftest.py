from __future__ import annotations

import json
import os
import sys
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

os.environ["GENAI_REQUIRED"] = "0"
os.environ["GENAI_BASE_URL"] = ""
os.environ["GENAI_FALLBACK_PROVIDERS_JSON"] = "[]"
os.environ["GENAI_FALLBACK_MODELS"] = ""
os.environ["CONSUMABLE_AUTO_SEED"] = "0"

from consumable_assistant import ledger as stock  # noqa: E402
from consumable_assistant import workflows as flow  # noqa: E402
from consumable_assistant.auth import (  # noqa: E402
    ALL_PERMISSIONS,
    DEFAULT_USER_PERMISSIONS,
    AuthUser,
    create_session,
    hash_password,
    load_user_by_id,
    normalize_permissions,
)
from consumable_assistant.database import connect, init_db  # noqa: E402


def make_user(
    conn,
    username: str = "teacher",
    display_name: str = "测试教师",
    password: str = "TestPass123!",
    *,
    is_admin: bool = False,
    permissions: list[str] | set[str] | frozenset[str] | None = None,
    active: bool = True,
    must_change_password: bool = False,
    template_id: int | None = None,
) -> tuple[AuthUser, str]:
    resolved_perms = normalize_permissions(
        ALL_PERMISSIONS
        if is_admin and permissions is None
        else (permissions if permissions is not None else DEFAULT_USER_PERMISSIONS)
    )
    cur = conn.execute(
        """
        INSERT INTO users(
            username, display_name, password_hash, is_admin,
            permissions_json, template_id, active, must_change_password
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            username,
            display_name,
            hash_password(password),
            int(is_admin),
            json.dumps(resolved_perms, ensure_ascii=False),
            template_id,
            int(active),
            int(must_change_password),
        ),
    )
    user_id = int(cur.lastrowid)
    session_id, raw_token, _exp = create_session(
        conn, user_id, device_id="pytest-device", ip_address="127.0.0.1"
    )
    conn.commit()
    user = load_user_by_id(conn, user_id, session_id=session_id)
    assert user is not None
    return user, raw_token


def auth_headers(token: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", **extra}


@pytest.fixture
def db(tmp_path):
    with connect(tmp_path / "test.db") as conn:
        init_db(conn)
        yield conn


def scripted_agent(monkeypatch, plans):
    """Drive native Python run_agent_loop without contacting a live LLM."""
    from consumable_assistant.agent import runtime as agent_runtime
    from consumable_assistant.agent.llm_client import LLMError, TurnResult

    seq = iter(plans)
    counter = 0

    def fake_turn(**kwargs):
        nonlocal counter
        plan = next(seq)
        if plan is None:
            raise LLMError(
                "测试模型暂时不可用",
                code="MODEL_DISCONNECTED",
                detail="测试模型暂时不可用",
            )
        if callable(plan):
            return plan(**kwargs)
        calls = []
        for call in plan.get("calls", []):
            counter += 1
            args = call.get("arguments", {})
            raw_args = (
                args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
            )
            calls.append(
                {
                    "call_id": call.get("call_id") or f"call_{counter}",
                    "name": call["name"],
                    "arguments": raw_args,
                }
            )
        return TurnResult(text=str(plan.get("reply", "")), tool_calls=calls)

    monkeypatch.setattr(agent_runtime, "run_responses_turn", fake_turn)


def make_item(
    conn, name="玻璃烧杯", quantity=100, spec="100mL", unit="个", location="A1"
):
    item_id = flow.create_item(
        conn,
        {
            "item_name": name,
            "spec": spec,
            "unit": unit,
            "lab": "实验室",
            "location_code": location,
        },
    )
    qty_dec = Decimal(str(quantity))
    if qty_dec < 0:
        conn.execute(
            """
            UPDATE inventory_items
            SET ready='0', original_quantity=?, review_reason='原台账数量异常，需实物清点'
            WHERE id=?
            """,
            (str(float(quantity)), item_id),
        )
    else:
        conn.execute(
            "UPDATE inventory_items SET ready=?, original_quantity=? WHERE id=?",
            (stock.text(qty_dec), stock.text(qty_dec), item_id),
        )
    conn.commit()
    return item_id


def write(conn, kind, data, request_id=None):
    from consumable_assistant.server import dispatch

    return stock.write(
        conn,
        request_id or uuid.uuid4().hex,
        "测试教师",
        "test-device",
        {"kind": kind, "data": data},
        lambda: dispatch(conn, kind, data, "测试教师"),
    )


def operation(conn, item_id, action, quantity, **extra):
    data = {
        "item_id": item_id,
        "version": stock.ensure_balance(conn, item_id)["version"],
        "action": action,
        "quantity": str(quantity),
        **extra,
    }
    conn.commit()
    return write(conn, "stock", data)


def sheet(path, headers, rows):
    wb = Workbook()
    ws = wb.active
    ws.append(headers)
    for row in rows:
        ws.append(row)
    wb.save(path)


def schedule_payload(conn, item, start, end, quantity=8, action="borrow"):
    return {
        "name": "实验一",
        "course": "测试课程",
        "venue": "教学实验室",
        "starts_at": start,
        "ends_at": end,
        "people": 30,
        "group_size": 2,
        "lines": [
            {
                "item_id": item,
                "version": stock.view(conn, item)["version"],
                "quantity": str(quantity),
                "action": action,
            }
        ],
    }


def preparation_data(ids, **extra):
    return {
        "name": "容量测量",
        "course": "化学实验",
        "venue": "实验室",
        "starts_at": "2026-12-01T08:00:00+08:00",
        "ends_at": "2026-12-01T12:00:00+08:00",
        "people": 5,
        "group_size": 2,
        "lines": [
            {"item_ids": ids, "action": "borrow", "per_group": "2", "spare": "1"}
        ],
        **extra,
    }


def queued_preview(db):
    from consumable_assistant import chat, chat_runtime
    from consumable_assistant.server import dispatch, history_rows

    item = make_item(db)
    conversation = chat.new_conversation(db, "desktop")["conversation_id"]
    request = chat.ChatMessageRequest(
        message_id=uuid.uuid4().hex, text="预览消耗两个烧杯"
    )
    queued = chat_runtime.enqueue(db, conversation, request, "发起教师", "desktop")
    run = chat_runtime.claim(db, queued["run_id"])
    chat_runtime.execute_tool(
        db,
        run["id"],
        run["callback_token"],
        "inventory_search",
        {"query": "玻璃烧杯"},
        dispatch,
        history_rows,
    )
    preview = chat_runtime.execute_tool(
        db,
        run["id"],
        run["callback_token"],
        "business_preview",
        {
            "kind": "stock",
            "payload": {"item_id": item, "action": "consume", "quantity": "2"},
        },
        dispatch,
        history_rows,
    )
    assert preview["status"] == "pending_confirmation"
    return item, conversation, request, run, preview


class nullcontext_db:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, *args):
        return False
