from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response, StreamingResponse

from ..settings import CONSUMABLE_PROFILE, PHOTO_DIR, STATIC_DIR
from .deps import actor_name, db_connect, mutation

router = APIRouter()


@router.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@router.get("/sw.js")
def worker_script():
    return FileResponse(
        STATIC_DIR / "sw.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@router.get("/api/health")
def app_health():
    return {"status": "ok"}


@router.get("/api/config")
def app_config():
    notifications_configured = all(
        os.environ.get(key)
        for key in ("VAPID_PRIVATE_KEY", "VAPID_PUBLIC_KEY", "VAPID_SUBJECT")
    ) and os.environ.get("PUBLIC_BASE_URL", "").startswith("https://")
    return {
        "profile": CONSUMABLE_PROFILE,
        "simulated": CONSUMABLE_PROFILE == "simulation",
        "write_access": True,
        "inventory_confirmed": os.environ.get("CONSUMABLE_INVENTORY_CONFIRMED", "0") == "1",
        "notifications_configured": bool(notifications_configured),
    }


@router.get("/api/events")
async def events(request: Request):
    async def stream():
        previous = None
        while not await request.is_disconnected():
            with db_connect() as conn:
                current = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM stock_events"
                ).fetchone()[0]
                alert = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM notification_events"
                ).fetchone()[0]
                chat_messages = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM chat_messages"
                ).fetchone()[0]
                chat_tasks = conn.execute(
                    "SELECT COALESCE(MAX(updated_at), '') FROM chat_tasks"
                ).fetchone()[0]
            marker = f"{current}:{alert}:{chat_messages}:{chat_tasks}"
            if marker != previous:
                previous = marker
                yield f"id: {current}\ndata: {json.dumps({'revision': marker})}\n\n"
            else:
                yield ": heartbeat\n\n"
            await asyncio.sleep(2)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"X-Accel-Buffering": "no"},
    )


@router.get("/api/ai/status")
def ai_status():
    from ..genai import status

    return status()


@router.post("/api/ai/check")
def ai_check():
    from ..genai import check_health

    return check_health(force=True)


@router.get("/api/notifications/config")
def notification_config():
    configured = all(
        os.environ.get(key)
        for key in ("VAPID_PRIVATE_KEY", "VAPID_PUBLIC_KEY", "VAPID_SUBJECT")
    ) and os.environ.get("PUBLIC_BASE_URL", "").startswith("https://")
    return {
        "public_key": os.environ.get("VAPID_PUBLIC_KEY", ""),
        "configured": bool(configured),
        "public_url": os.environ.get("PUBLIC_BASE_URL", ""),
    }


@router.get("/api/notifications/device")
def notification_device(request: Request):
    device_id = request.headers.get("x-device-id", "")
    with db_connect() as conn:
        rows = [
            dict(row)
            for row in conn.execute(
                """
                SELECT s.device_id, s.actor, s.active, s.created_at,
                       d.status, d.attempts, d.error, d.next_attempt,
                       e.kind, e.created_at AS event_created_at
                FROM push_subscriptions s
                LEFT JOIN push_deliveries d ON d.subscription_id=s.id
                LEFT JOIN notification_events e ON e.id=d.event_id
                WHERE s.device_id=?
                ORDER BY d.event_id DESC LIMIT 20
                """,
                (device_id,),
            )
        ]
        return {
            "device_id": device_id,
            "subscribed": any(row["active"] for row in rows),
            "deliveries": rows,
        }


@router.post("/api/notifications/test")
def notification_test(request: Request):
    from scripts.check_device_notification import queue

    device_id = request.headers.get("x-device-id", "")
    with db_connect() as conn:
        return queue(conn, device_id, 0)


@router.post("/api/notifications/subscribe")
def subscribe(payload: dict, request: Request):
    from ..notifications import validate_subscription

    validate_subscription(payload)

    def execute():
        conn.execute(
            """
            INSERT INTO push_subscriptions(endpoint, subscription, actor, device_id)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(endpoint) DO UPDATE SET
                subscription=excluded.subscription,
                actor=excluded.actor,
                device_id=excluded.device_id,
                active=1
            """,
            (
                payload["endpoint"],
                json.dumps(payload),
                actor_name(request),
                request.headers.get("x-device-id", ""),
            ),
        )
        subscription_id = conn.execute(
            "SELECT id FROM push_subscriptions WHERE endpoint=?",
            (payload["endpoint"],),
        ).fetchone()[0]
        conn.execute(
            """
            INSERT OR IGNORE INTO push_deliveries(event_id, subscription_id)
            SELECT event_id, ? FROM alert_states
            WHERE is_low=1 AND acknowledged=0 AND event_id IS NOT NULL
            """,
            (subscription_id,),
        )
        return {"ok": True}

    with db_connect() as conn:
        return mutation(request, conn, payload, execute)


@router.get("/api/media/{name}")
def media(name: str):
    if re.fullmatch(r"attachment:[0-9a-f]{32}", name):
        from ..attachments import image_payload

        with db_connect() as conn:
            row = conn.execute(
                "SELECT path, filename FROM chat_attachments WHERE id=?",
                (name[11:],),
            ).fetchone()
            if not row:
                raise HTTPException(404, "照片不存在")
            payload = image_payload(Path(row["path"]), row["filename"])
            return Response(base64.b64decode(payload["data"]), media_type="image/jpeg")
    if not re.fullmatch(r"(?:[0-9a-f]{32}|chat-[0-9a-f]{32})\.jpg", name):
        raise HTTPException(status_code=404)
    return FileResponse(PHOTO_DIR / name, media_type="image/jpeg")


@router.get("/api/downloads/{file_id}")
def download(file_id: str):
    with db_connect() as conn:
        row = conn.execute(
            "SELECT * FROM exported_files WHERE id=?",
            (file_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "导出文件不存在")
        path = Path(row["path"])
        if not path.is_file():
            raise HTTPException(404, "导出文件不存在")
        content = path.read_bytes()
        if (
            len(content) != row["size"]
            or hashlib.sha256(content).hexdigest() != row["sha256"]
        ):
            raise HTTPException(409, "导出文件校验失败，请重新导出")
        return Response(
            content,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(row["filename"]),
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )