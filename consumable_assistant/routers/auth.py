"""Authentication routes: session status, one-time initial admin setup, login, logout, password change."""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from ..auth import (
    ALL_PERMISSIONS,
    SESSION_COOKIE_NAME,
    SESSION_TTL_DAYS,
    AuthenticationRequiredError,
    AuthUser,
    PermissionDeniedError,
    check_login_rate_limit,
    create_session,
    extract_request_token,
    grouped_permission_catalog,
    hash_password,
    load_user_by_id,
    needs_initial_setup,
    normalize_permissions,
    record_auth_audit,
    revoke_session,
    revoke_user_sessions,
    row_to_auth_user,
    validate_display_name,
    validate_username,
    verify_password,
)
from .deps import client_ip, db_connect, is_secure_request, optional_user, require_user

router = APIRouter()

# Constant dummy hash to equalize scrypt verification latency on missing usernames
_DUMMY_SCRYPT_HASH = hash_password("dummy-anti-enumeration-secret")


class SetupAdminRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=2, max_length=64)
    display_name: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=8, max_length=128)


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=8, max_length=128)


def _set_session_cookie(response: Response, request: Request, raw_token: str) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        max_age=SESSION_TTL_DAYS * 86400,
        httponly=True,
        samesite="lax",
        secure=is_secure_request(request),
        path="/",
    )


def _lookup_template_name(conn, template_id: int | None) -> str | None:
    if template_id is None:
        return None
    row = conn.execute(
        "SELECT name FROM permission_templates WHERE id=?",
        (template_id,),
    ).fetchone()
    return str(row["name"]) if row else None


@router.get("/api/auth/status")
def auth_status(request: Request):
    user = optional_user(request)
    with db_connect() as conn:
        needs_setup = needs_initial_setup(conn)
        if user is None:
            return {
                "authenticated": False,
                "needs_setup": needs_setup,
                "user": None,
            }
        template_name = _lookup_template_name(conn, user.template_id)
        return {
            "authenticated": True,
            "needs_setup": False,
            "user": user.to_public_dict(template_name=template_name),
            "permission_catalog": grouped_permission_catalog(),
        }


@router.post("/api/auth/setup")
def setup_initial_admin(
    payload: SetupAdminRequest, request: Request, response: Response
):
    username = validate_username(payload.username)
    display_name = validate_display_name(payload.display_name)
    pwd_hash = hash_password(payload.password)
    perms_json = json.dumps(normalize_permissions(ALL_PERMISSIONS), ensure_ascii=False)
    ip = client_ip(request)
    device_id = request.headers.get("x-device-id", "").strip()
    user_agent = request.headers.get("user-agent", "").strip()

    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not needs_initial_setup(conn):
                raise PermissionDeniedError(
                    ["admin:users"],
                    "系统已完成初始管理员配置，不开放自助注册；请联系管理员创建账号",
                )
            cursor = conn.execute(
                """
                INSERT INTO users(
                    username, display_name, password_hash, is_admin,
                    permissions_json, active, must_change_password
                )
                VALUES (?, ?, ?, 1, ?, 1, 0)
                """,
                (username, display_name, pwd_hash, perms_json),
            )
            user_id = int(cursor.lastrowid)
            session_id, raw_token, _expires = create_session(
                conn,
                user_id,
                device_id=device_id,
                ip_address=ip,
                user_agent=user_agent,
            )
            record_auth_audit(
                conn,
                "setup_admin",
                actor_user_id=user_id,
                target_user_id=user_id,
                detail={"username": username, "display_name": display_name},
                ip_address=ip,
            )
            user = load_user_by_id(conn, user_id, session_id=session_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    assert user is not None
    _set_session_cookie(response, request, raw_token)
    return {"ok": True, "user": user.to_public_dict()}


@router.post("/api/auth/login")
def login(payload: LoginRequest, request: Request, response: Response):
    username = payload.username.strip()
    ip = client_ip(request)
    device_id = request.headers.get("x-device-id", "").strip()
    user_agent = request.headers.get("user-agent", "").strip()

    with db_connect() as conn:
        check_login_rate_limit(conn, username, ip)
        row = conn.execute(
            "SELECT * FROM users WHERE username=? COLLATE NOCASE",
            (username,),
        ).fetchone()
        target_hash = str(row["password_hash"]) if row else _DUMMY_SCRYPT_HASH
        password_ok = verify_password(payload.password, target_hash)

        if not row or not password_ok or not row["active"]:
            reason = (
                "disabled"
                if (row and password_ok and not row["active"])
                else "invalid_credentials"
            )
            conn.execute("BEGIN IMMEDIATE")
            record_auth_audit(
                conn,
                "login_failed",
                target_user_id=int(row["id"]) if row else None,
                detail={"username": username, "reason": reason},
                ip_address=ip,
            )
            conn.commit()
            if reason == "disabled":
                raise AuthenticationRequiredError("该账号已被管理员停用，请联系管理员")
            raise AuthenticationRequiredError("账号或密码错误")

        user_id = int(row["id"])
        conn.execute("BEGIN IMMEDIATE")
        session_id, raw_token, _expires = create_session(
            conn,
            user_id,
            device_id=device_id,
            ip_address=ip,
            user_agent=user_agent,
        )
        record_auth_audit(
            conn,
            "login",
            actor_user_id=user_id,
            target_user_id=user_id,
            detail={"username": row["username"], "device_id": device_id},
            ip_address=ip,
        )
        template_name = _lookup_template_name(conn, row["template_id"])
        user = row_to_auth_user(row, session_id=session_id)
        conn.commit()

    _set_session_cookie(response, request, raw_token)
    return {"ok": True, "user": user.to_public_dict(template_name=template_name)}


@router.post("/api/auth/logout")
def logout(request: Request, response: Response):
    token = extract_request_token(request)
    user = optional_user(request)
    ip = client_ip(request)
    if token:
        with db_connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            revoked = revoke_session(conn, token)
            if revoked and user is not None:
                record_auth_audit(
                    conn,
                    "logout",
                    actor_user_id=user.id,
                    target_user_id=user.id,
                    ip_address=ip,
                )
            conn.commit()
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


@router.post("/api/auth/password")
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    user: AuthUser = Depends(require_user),
):
    ip = client_ip(request)
    with db_connect() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE id=?",
            (user.id,),
        ).fetchone()
        if not row or not verify_password(payload.current_password, row["password_hash"]):
            raise ValueError("当前密码不正确")
        if verify_password(payload.new_password, row["password_hash"]):
            raise ValueError("新密码不能与当前密码相同")
        new_hash = hash_password(payload.new_password)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            UPDATE users
            SET password_hash=?, must_change_password=0, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (new_hash, user.id),
        )
        revoked_count = revoke_user_sessions(
            conn, user.id, except_session_id=user.session_id
        )
        record_auth_audit(
            conn,
            "change_password",
            actor_user_id=user.id,
            target_user_id=user.id,
            detail={"revoked_other_sessions": revoked_count},
            ip_address=ip,
        )
        updated = load_user_by_id(conn, user.id, session_id=user.session_id)
        template_name = _lookup_template_name(conn, updated.template_id if updated else None)
        conn.commit()

    assert updated is not None
    return {"ok": True, "user": updated.to_public_dict(template_name=template_name)}
