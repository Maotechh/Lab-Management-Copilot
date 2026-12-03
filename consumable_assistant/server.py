from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from . import chat as chat_session
from . import chat_runtime
from . import ledger as stock
from .auth import (
    AuthenticationRequiredError,
    PermissionDeniedError,
    RateLimitExceededError,
)
from .database import connect, init_db, inventory_is_empty
from .domain.dispatcher import dispatch
from .domain.history import history_rows
from .importer import import_all_sources
from .routers import (
    admin_users_router,
    auth_router,
    chat_router,
    inventory_router,
    system_router,
    uploads_router,
    workflows_router,
)
from .routers.chat import chat_events, list_chat_conversations
from .settings import AUTO_SEED, STATIC_DIR


@asynccontextmanager
async def lifespan(_: FastAPI):
    with connect() as conn:
        init_db(conn)
        if AUTO_SEED and inventory_is_empty(conn):
            import_all_sources(conn)
        for row in conn.execute(
            "SELECT id FROM inventory_items WHERE active=1"
        ).fetchall():
            stock.alerts_changed(conn, row["id"])
        conn.commit()
    with connect() as conn:
        chat_runtime.recover(conn)
    stopping = asyncio.Event()
    worker = asyncio.create_task(chat_worker(stopping))
    try:
        yield
    finally:
        stopping.set()
        await worker


def process_queued_run(run: dict) -> None:
    with connect() as conn:
        try:
            chat_runtime.process_run(conn, run, dispatch, history_rows)
        except Exception:
            conn.rollback()
            logging.exception("Agent run failed: %s", run["id"])
            chat_runtime.finish(
                conn,
                run,
                {
                    "status": "failed",
                    "reply": "本次运行发生异常中断，您的消息已保存，可直接点击下方「重新发送」重试。",
                    "error_detail": "服务内部处理异常",
                },
            )


async def chat_worker(stopping: asyncio.Event) -> None:
    active: set[asyncio.Task] = set()
    while not stopping.is_set():
        active = {task for task in active if not task.done()}
        if len(active) < 4:
            with connect() as conn:
                run = chat_runtime.claim(conn)
            if run:
                active.add(
                    asyncio.create_task(asyncio.to_thread(process_queued_run, run))
                )
                continue
        try:
            await asyncio.wait_for(stopping.wait(), timeout=0.2)
        except TimeoutError:
            pass
    with connect() as conn:
        ids = [
            row[0]
            for row in conn.execute("SELECT id FROM chat_runs WHERE status='running'")
        ]
        for run_id in ids:
            chat_runtime.cancel_run(conn, run_id)
    await asyncio.gather(*active, return_exceptions=True)


app = FastAPI(title="耗材智能管理助手", version="0.3.0", lifespan=lifespan)


@app.middleware("http")
async def same_origin(request: Request, call_next):
    origin = request.headers.get("origin")
    if (
        request.method not in ("GET", "HEAD", "OPTIONS")
        and origin
        and urlsplit(origin).netloc != request.headers.get("host")
    ):
        return JSONResponse({"detail": "只允许同源网页提交操作"}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(AuthenticationRequiredError)
async def authentication_required_error(
    request: Request, exc: AuthenticationRequiredError
):
    del request
    return JSONResponse(
        {"detail": str(exc), "code": "AUTH_REQUIRED"},
        status_code=401,
    )


@app.exception_handler(PermissionDeniedError)
async def permission_denied_error(request: Request, exc: PermissionDeniedError):
    del request
    return JSONResponse(
        {
            "detail": str(exc),
            "code": "PERMISSION_DENIED",
            "missing_permissions": exc.missing_permissions,
        },
        status_code=403,
    )


@app.exception_handler(RateLimitExceededError)
async def rate_limit_error(request: Request, exc: RateLimitExceededError):
    del request
    return JSONResponse(
        {"detail": str(exc), "code": "RATE_LIMITED"},
        status_code=429,
    )


@app.exception_handler(ValueError)
async def validation_error(request: Request, exc: ValueError):
    del request
    return JSONResponse(
        {
            "detail": str(exc),
            **(
                {"refreshed_plan": exc.response}
                if isinstance(exc, chat_session.PlanChanged)
                else {}
            ),
        },
        status_code=409 if isinstance(exc, stock.Conflict) else 400,
    )


@app.exception_handler(sqlite3.OperationalError)
async def database_error(request: Request, exc: sqlite3.OperationalError):
    del request, exc
    return JSONResponse(
        {"detail": "数据库暂时忙碌，请查询原请求结果后重试"}, status_code=503
    )


app.include_router(auth_router)
app.include_router(admin_users_router)
app.include_router(system_router)
app.include_router(chat_router)
app.include_router(inventory_router)
app.include_router(workflows_router)
app.include_router(uploads_router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

__all__ = [
    "app",
    "chat_events",
    "chat_worker",
    "connect",
    "dispatch",
    "history_rows",
    "lifespan",
    "list_chat_conversations",
    "process_queued_run",
]