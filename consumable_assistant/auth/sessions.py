"""User identity model, session persistence, login rate-limiting, and audit logging."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .permissions import (
    ALL_PERMISSIONS,
    PERMISSION_CATALOG,
    PERMISSION_MAP,
)

SESSION_COOKIE_NAME = "consumable_session"
SESSION_TTL_DAYS = 14
MAX_FAILED_LOGINS = 8
FAILED_LOGIN_WINDOW_MINUTES = 10

USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{2,64}$")


class AuthenticationRequiredError(Exception):
    """Raised when an endpoint requires an authenticated active user session."""

    def __init__(self, message: str = "请先登录账号后再执行此操作"):
        super().__init__(message)


class PermissionDeniedError(Exception):
    """Raised when the authenticated user lacks required fine-grained permissions."""

    def __init__(self, missing_permissions: Iterable[str], message: str | None = None):
        missing = [code for code in missing_permissions if code]
        self.missing_permissions = missing
        if message is None:
            labels = [
                f"{PERMISSION_MAP[code]['name']}（{code}）"
                if code in PERMISSION_MAP
                else code
                for code in missing
            ]
            joined = "、".join(labels) if labels else "所需管理权限"
            message = f"当前账号权限不足，缺少权限：{joined}"
        super().__init__(message)


class RateLimitExceededError(Exception):
    """Raised when too many failed login attempts occur within the rate-limit window."""

    def __init__(self, message: str = "登录失败次数过多，请稍候再试"):
        super().__init__(message)


@dataclass(frozen=True)
class AuthUser:
    id: int
    username: str
    display_name: str
    is_admin: bool
    permissions: frozenset[str]
    active: bool
    must_change_password: bool = False
    template_id: int | None = None
    session_id: str | None = None

    def has_permission(self, code: str) -> bool:
        return self.is_admin or (code in self.permissions)

    def has_any_permission(self, codes: Iterable[str]) -> bool:
        return self.is_admin or any(code in self.permissions for code in codes)

    def effective_permissions(self) -> list[str]:
        if self.is_admin:
            return [entry["code"] for entry in PERMISSION_CATALOG]
        return [entry["code"] for entry in PERMISSION_CATALOG if entry["code"] in self.permissions]

    def to_public_dict(self, *, template_name: str | None = None) -> dict[str, Any]:
        return {
            "id": self.id,
            "username": self.username,
            "display_name": self.display_name,
            "is_admin": self.is_admin,
            "permissions": self.effective_permissions(),
            "granted_permissions": [
                entry["code"] for entry in PERMISSION_CATALOG if entry["code"] in self.permissions
            ],
            "active": self.active,
            "must_change_password": self.must_change_password,
            "template_id": self.template_id,
            "template_name": template_name,
        }


def validate_username(username: str) -> str:
    cleaned = str(username or "").strip()
    if not USERNAME_PATTERN.fullmatch(cleaned):
        raise ValueError("账号名须为 2 至 64 位字母、数字、下划线、点或连字符")
    return cleaned


def validate_display_name(display_name: str) -> str:
    cleaned = str(display_name or "").strip()
    if not cleaned or len(cleaned) > 64:
        raise ValueError("请填写 1 至 64 字的显示姓名")
    return cleaned


def _parse_permissions(raw_json: str | None) -> frozenset[str]:
    try:
        items = json.loads(raw_json or "[]")
    except (TypeError, ValueError):
        return frozenset()
    if not isinstance(items, list):
        return frozenset()
    return frozenset(str(code) for code in items if str(code) in ALL_PERMISSIONS)


def row_to_auth_user(
    row: sqlite3.Row | dict[str, Any], *, session_id: str | None = None
) -> AuthUser:
    data = dict(row)
    return AuthUser(
        id=int(data["id"]),
        username=str(data["username"]),
        display_name=str(data["display_name"]),
        is_admin=bool(data["is_admin"]),
        permissions=_parse_permissions(data.get("permissions_json")),
        active=bool(data["active"]),
        must_change_password=bool(data.get("must_change_password", 0)),
        template_id=int(data["template_id"]) if data.get("template_id") is not None else None,
        session_id=session_id,
    )


def needs_initial_setup(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM users LIMIT 1").fetchone()
    return row is None


def load_user_by_id(
    conn: sqlite3.Connection, user_id: int, *, session_id: str | None = None
) -> AuthUser | None:
    row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        return None
    return row_to_auth_user(row, session_id=session_id)


def count_active_admins(conn: sqlite3.Connection, *, exclude_user_id: int | None = None) -> int:
    if exclude_user_id is None:
        row = conn.execute(
            "SELECT COUNT(*) FROM users WHERE active=1 AND is_admin=1"
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) FROM users WHERE active=1 AND is_admin=1 AND id<>?",
            (exclude_user_id,),
        ).fetchone()
    return int(row[0]) if row else 0


def record_auth_audit(
    conn: sqlite3.Connection,
    action: str,
    *,
    actor_user_id: int | None = None,
    target_user_id: int | None = None,
    detail: dict[str, Any] | None = None,
    ip_address: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO auth_audit_logs(actor_user_id, target_user_id, action, detail_json, ip_address)
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            actor_user_id,
            target_user_id,
            action,
            json.dumps(detail or {}, ensure_ascii=False, default=str),
            ip_address or "",
        ),
    )


def check_login_rate_limit(
    conn: sqlite3.Connection, username: str, ip_address: str | None = None
) -> None:
    cutoff = (
        datetime.now(UTC) - timedelta(minutes=FAILED_LOGIN_WINDOW_MINUTES)
    ).strftime("%Y-%m-%d %H:%M:%S")
    normalized = username.strip().casefold()
    rows = conn.execute(
        """
        SELECT detail_json, ip_address FROM auth_audit_logs
        WHERE action='login_failed' AND created_at >= ?
        ORDER BY id DESC LIMIT 200
        """,
        (cutoff,),
    ).fetchall()
    user_failures = 0
    ip_failures = 0
    clean_ip = (ip_address or "").strip()
    for row in rows:
        if clean_ip and row["ip_address"] == clean_ip:
            ip_failures += 1
        try:
            payload = json.loads(row["detail_json"] or "{}")
        except ValueError:
            payload = {}
        if str(payload.get("username") or "").casefold() == normalized:
            user_failures += 1
    if user_failures >= MAX_FAILED_LOGINS or ip_failures >= MAX_FAILED_LOGINS * 2:
        raise RateLimitExceededError("登录尝试过于频繁，请等待 10 分钟后再试或联系管理员")


def token_digest(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def create_session(
    conn: sqlite3.Connection,
    user_id: int,
    *,
    device_id: str = "",
    ip_address: str = "",
    user_agent: str = "",
    ttl_days: int = SESSION_TTL_DAYS,
) -> tuple[str, str, str]:
    session_id = uuid.uuid4().hex
    raw_token = secrets.token_urlsafe(32)
    expires_at = (datetime.now(UTC) + timedelta(days=ttl_days)).isoformat()
    conn.execute(
        """
        INSERT INTO user_sessions(id, user_id, token_hash, device_id, ip_address, user_agent, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_id,
            user_id,
            token_digest(raw_token),
            (device_id or "")[:100],
            (ip_address or "")[:100],
            (user_agent or "")[:300],
            expires_at,
        ),
    )
    return session_id, raw_token, expires_at


def resolve_session_user(conn: sqlite3.Connection, raw_token: str) -> AuthUser | None:
    cleaned = str(raw_token or "").strip()
    if not cleaned or len(cleaned) > 256:
        return None
    row = conn.execute(
        """
        SELECT s.id AS session_id, s.expires_at, u.*
        FROM user_sessions s
        JOIN users u ON u.id = s.user_id
        WHERE s.token_hash = ?
        """,
        (token_digest(cleaned),),
    ).fetchone()
    if not row:
        return None
    try:
        expires = datetime.fromisoformat(row["expires_at"])
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
    except ValueError:
        return None
    if expires <= datetime.now(UTC) or not row["active"]:
        return None
    return row_to_auth_user(row, session_id=str(row["session_id"]))


def revoke_session(conn: sqlite3.Connection, raw_token: str) -> bool:
    cleaned = str(raw_token or "").strip()
    if not cleaned:
        return False
    cur = conn.execute(
        "DELETE FROM user_sessions WHERE token_hash=?",
        (token_digest(cleaned),),
    )
    return cur.rowcount > 0


def revoke_user_sessions(
    conn: sqlite3.Connection, user_id: int, *, except_session_id: str | None = None
) -> int:
    if except_session_id:
        cur = conn.execute(
            "DELETE FROM user_sessions WHERE user_id=? AND id<>?",
            (user_id, except_session_id),
        )
    else:
        cur = conn.execute("DELETE FROM user_sessions WHERE user_id=?", (user_id,))
    return int(cur.rowcount)


def extract_request_token(request: Any) -> str:
    auth_header = str(request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    return str(request.cookies.get(SESSION_COOKIE_NAME) or "").strip()
