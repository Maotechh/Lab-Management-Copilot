"""Check stats, AI health, preview, and a read-only agent inventory query on the local release."""
from __future__ import annotations

import json
import sqlite3
import sys
import time
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from consumable_assistant.auth import create_session, hash_password  # noqa: E402
from consumable_assistant.database import connect  # noqa: E402


def _create_ephemeral_probe(database: Path, stamp: str) -> tuple[int, str]:
    username = f"ai-check-{stamp[:20]}"
    perms = json.dumps(
        ["inventory:read", "stock:inbound", "ai:chat", "admin:system"],
        ensure_ascii=False,
    )
    with connect(database) as conn:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            """
            INSERT INTO users(
                username, display_name, password_hash, is_admin,
                permissions_json, active, must_change_password
            )
            VALUES (?, ?, ?, 0, ?, 1, 0)
            """,
            (username, f"ai-check-{stamp}", hash_password(f"probe-{stamp}"), perms),
        )
        user_id = int(cur.lastrowid)
        _sid, raw_token, _exp = create_session(
            conn, user_id, device_id=f"ai-check-{stamp}", ip_address="127.0.0.1"
        )
        conn.commit()
    return user_id, raw_token


def _cleanup_ephemeral_probe(database: Path, user_id: int) -> None:
    with connect(database) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conv_ids = [
            str(r[0])
            for r in conn.execute(
                "SELECT id FROM chat_conversations WHERE owner_user_id=?",
                (user_id,),
            ).fetchall()
        ]
        for cid in conv_ids:
            conn.execute("DELETE FROM exported_files WHERE conversation_id=?", (cid,))
            conn.execute("DELETE FROM analysis_jobs WHERE conversation_id=?", (cid,))
            conn.execute("DELETE FROM chat_events WHERE conversation_id=?", (cid,))
            conn.execute("DELETE FROM chat_attachments WHERE conversation_id=?", (cid,))
            conn.execute("DELETE FROM chat_tool_calls WHERE conversation_id=?", (cid,))
            conn.execute(
                "DELETE FROM chat_task_events WHERE task_id IN "
                "(SELECT id FROM chat_tasks WHERE conversation_id=?)",
                (cid,),
            )
            conn.execute("DELETE FROM chat_tasks WHERE conversation_id=?", (cid,))
            conn.execute("DELETE FROM chat_runs WHERE conversation_id=?", (cid,))
            conn.execute("DELETE FROM chat_messages WHERE conversation_id=?", (cid,))
            conn.execute("DELETE FROM chat_conversations WHERE id=?", (cid,))
        conn.execute("DELETE FROM user_sessions WHERE user_id=?", (user_id,))
        conn.execute(
            "DELETE FROM auth_audit_logs WHERE actor_user_id=? OR target_user_id=?",
            (user_id, user_id),
        )
        conn.execute("DELETE FROM users WHERE id=?", (user_id,))
        conn.commit()


def verify(client: httpx.Client, database: Path) -> dict:
    stamp = uuid.uuid4().hex
    actor = f"ai-check-{stamp}"
    unauth = client.get("/api/stats")
    if unauth.status_code != 401:
        raise RuntimeError(f"Expected 401 on unauthenticated /api/stats, got {unauth.status_code}")

    probe_user_id, raw_token = _create_ephemeral_probe(database, stamp)
    headers = {
        "Authorization": f"Bearer {raw_token}",
        "X-Device-ID": actor,
    }
    try:
        stats = client.get("/api/stats", headers=headers).raise_for_status().json()
        ai_health = client.post("/api/ai/check", headers=headers).raise_for_status().json()
        if ai_health.get("status") != "available":
            raise RuntimeError(f"School model unavailable: {ai_health}")

        preview = client.post(
            "/api/transactions/preview",
            headers=headers,
            json={"text": "100mL烧杯入库2个"},
        ).raise_for_status().json()
        if (
            not preview.get("model_name")
            or preview.get("model_error")
            or not any(
                op.get("action") == "inbound" and op.get("quantity") == 2
                for op in preview.get("operations", [])
            )
        ):
            raise RuntimeError("Institutional inventory preview failed")
        conversation = (
            client.post("/api/chat/conversations", headers=headers)
            .raise_for_status()
            .json()["conversation_id"]
        )
        run = (
            client.post(
                f"/api/chat/conversations/{conversation}/messages",
                headers=headers,
                json={
                    "message_id": stamp,
                    "text": f"请调用 inventory_search 查询验证编号 AI-CHECK-{stamp}，只回答是否查到耗材，不要生成计划或修改库存。",
                },
            )
            .raise_for_status()
            .json()["run_id"]
        )
        deadline = time.monotonic() + 315
        while time.monotonic() < deadline:
            state = client.get(
                f"/api/chat/runs/{run}", headers=headers
            ).raise_for_status().json()
            if state["status"] not in {"running", "queued"}:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Read-only agent query timed out")
        result = state.get("result") or {}
        results = result.get("tool_results", [])
        tools = [item["tool"] for item in results]
        matched = any(
            item["result"].get("type") == "inventory"
            and stamp in str(item["result"].get("search", {}).get("q", "")).lower()
            for item in results
        )
        if (
            result.get("status") != "answered"
            or not result.get("reply")
            or set(tools) != {"inventory_search"}
            or not matched
        ):
            raise RuntimeError("No verified read-only agent inventory answer")
        with sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True) as conn:
            for table in ("stock_events", "operation_requests"):
                if conn.execute(
                    f"SELECT 1 FROM {table} WHERE actor=? LIMIT 1", (actor,)
                ).fetchone():
                    raise RuntimeError("Unexpected inventory write by deployment probe")
        return {
            "item_count": stats.get("item_count"),
            "ai_status": ai_health.get("status"),
            "preview": "passed",
            "dsh_run": run,
            "tools": tools,
            "inventory_writes_by_probe": 0,
        }
    finally:
        _cleanup_ephemeral_probe(database, probe_user_id)


if __name__ == "__main__":
    with httpx.Client(base_url="http://127.0.0.1:8000", trust_env=False, timeout=305) as client:
        print(json.dumps(verify(client, Path(sys.argv[1]))))
