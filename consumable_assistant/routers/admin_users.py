"""Administrator endpoints for managing accounts, fine-grained permissions, and custom templates."""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .. import ledger as stock
from ..auth import (
    ALL_PERMISSIONS,
    DEFAULT_USER_PERMISSIONS,
    AuthUser,
    count_active_admins,
    grouped_permission_catalog,
    hash_password,
    load_user_by_id,
    normalize_permissions,
    record_auth_audit,
    revoke_user_sessions,
    row_to_auth_user,
    validate_display_name,
    validate_username,
)
from .deps import client_ip, db_connect, require_permission

router = APIRouter()

AdminDep = Depends(require_permission("admin:users"))


class CreateUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=2, max_length=64)
    display_name: str = Field(min_length=1, max_length=64)
    initial_password: str = Field(min_length=8, max_length=128)
    is_admin: bool = False
    template_id: int | None = None
    permissions: list[str] | None = None
    must_change_password: bool = True


class UpdateUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, min_length=1, max_length=64)
    active: bool | None = None
    is_admin: bool | None = None


class UpdateUserPermissionsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    permissions: list[str]
    template_id: int | None = None


class ResetPasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    new_password: str = Field(min_length=8, max_length=128)
    must_change_password: bool = True


class PermissionTemplateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=300)
    permissions: list[str]


class UpdatePermissionTemplateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=300)
    permissions: list[str] | None = None
    sync_users: bool = False


class ApplyTemplateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template_id: int = Field(gt=0)


def _format_user_row(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    auth_user = row_to_auth_user(row)
    template_name = row["template_name"] if "template_name" in row.keys() else None
    if template_name is None and auth_user.template_id is not None:
        tpl = conn.execute(
            "SELECT name FROM permission_templates WHERE id=?",
            (auth_user.template_id,),
        ).fetchone()
        template_name = str(tpl["name"]) if tpl else None
    out = auth_user.to_public_dict(template_name=template_name)
    out["created_at"] = row["created_at"]
    out["updated_at"] = row["updated_at"]
    out["last_seen_at"] = row["last_seen_at"] if "last_seen_at" in row.keys() else None
    return out


def _format_template_row(row: sqlite3.Row) -> dict[str, Any]:
    try:
        perms = normalize_permissions(json.loads(row["permissions_json"] or "[]"))
    except ValueError:
        perms = []
    return {
        "id": int(row["id"]),
        "name": str(row["name"]),
        "description": str(row["description"] or ""),
        "permissions": perms,
        "user_count": int(row["user_count"]) if "user_count" in row.keys() else 0,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _fetch_user_or_404(conn: sqlite3.Connection, user_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="账号不存在")
    return row


def _fetch_template_or_404(conn: sqlite3.Connection, template_id: int) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT t.*, (SELECT COUNT(*) FROM users u WHERE u.template_id = t.id) AS user_count
        FROM permission_templates t
        WHERE t.id = ?
        """,
        (template_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="权限模板不存在")
    return row


@router.get("/api/admin/permissions")
def list_permissions(_admin: AuthUser = AdminDep):
    return {
        "groups": grouped_permission_catalog(),
        "default_user_permissions": normalize_permissions(DEFAULT_USER_PERMISSIONS),
    }


@router.get("/api/admin/users")
def list_users(
    q: str = "",
    active: bool | None = None,
    is_admin: bool | None = None,
    _admin: AuthUser = AdminDep,
):
    clauses: list[str] = []
    params: list[Any] = []
    if q.strip():
        needle = f"%{q.strip()}%"
        clauses.append("(u.username LIKE ? OR u.display_name LIKE ?)")
        params.extend([needle, needle])
    if active is not None:
        clauses.append("u.active = ?")
        params.append(int(active))
    if is_admin is not None:
        clauses.append("u.is_admin = ?")
        params.append(int(is_admin))
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with db_connect() as conn:
        rows = conn.execute(
            f"""
            SELECT u.*,
                   t.name AS template_name,
                   (SELECT MAX(s.last_seen_at) FROM user_sessions s WHERE s.user_id = u.id) AS last_seen_at
            FROM users u
            LEFT JOIN permission_templates t ON t.id = u.template_id
            {where_sql}
            ORDER BY u.is_admin DESC, u.id ASC
            """,
            params,
        ).fetchall()
        return {"rows": [_format_user_row(conn, row) for row in rows]}


@router.post("/api/admin/users")
def create_user(
    payload: CreateUserRequest,
    request: Request,
    admin: AuthUser = AdminDep,
):
    if payload.is_admin and not admin.is_admin:
        raise HTTPException(
            status_code=403, detail="仅超级管理员可创建新的超级管理员账号"
        )
    username = validate_username(payload.username)
    display_name = validate_display_name(payload.display_name)
    pwd_hash = hash_password(payload.initial_password)
    ip = client_ip(request)

    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT 1 FROM users WHERE username=? COLLATE NOCASE",
                (username,),
            ).fetchone()
            if existing:
                raise stock.Conflict("该账号名已存在，请使用其他账号名")

            template_id = payload.template_id
            if payload.is_admin:
                resolved_perms = normalize_permissions(
                    payload.permissions
                    if payload.permissions is not None
                    else ALL_PERMISSIONS
                )
            elif payload.permissions is not None:
                if template_id is not None:
                    _fetch_template_or_404(conn, template_id)
                resolved_perms = normalize_permissions(payload.permissions)
            elif template_id is not None:
                tpl = _fetch_template_or_404(conn, template_id)
                resolved_perms = normalize_permissions(
                    json.loads(tpl["permissions_json"] or "[]")
                )
            else:
                resolved_perms = normalize_permissions(DEFAULT_USER_PERMISSIONS)

            cursor = conn.execute(
                """
                INSERT INTO users(
                    username, display_name, password_hash, is_admin,
                    permissions_json, template_id, active, must_change_password, created_by
                )
                VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    username,
                    display_name,
                    pwd_hash,
                    int(payload.is_admin),
                    json.dumps(resolved_perms, ensure_ascii=False),
                    template_id,
                    int(payload.must_change_password),
                    admin.id,
                ),
            )
            user_id = int(cursor.lastrowid)
            record_auth_audit(
                conn,
                "create_user",
                actor_user_id=admin.id,
                target_user_id=user_id,
                detail={
                    "username": username,
                    "display_name": display_name,
                    "is_admin": payload.is_admin,
                    "template_id": template_id,
                    "permissions": resolved_perms,
                },
                ip_address=ip,
            )
            created_row = _fetch_user_or_404(conn, user_id)
            formatted = _format_user_row(conn, created_row)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {"user": formatted}


@router.patch("/api/admin/users/{user_id}")
def update_user(
    user_id: int,
    payload: UpdateUserRequest,
    request: Request,
    admin: AuthUser = AdminDep,
):
    ip = client_ip(request)
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = _fetch_user_or_404(conn, user_id)
            if (bool(current["is_admin"]) or payload.is_admin is not None) and not admin.is_admin:
                raise HTTPException(
                    status_code=403, detail="仅超级管理员可修改超级管理员账号属性"
                )
            if bool(current["is_admin"]) and payload.is_admin is False and user_id != admin.id:
                raise HTTPException(
                    status_code=403, detail="不能取消其他超级管理员的超级管理员权限"
                )
            if user_id == admin.id and payload.active is False:
                raise ValueError("不能停用当前正在使用的管理员账号")

            next_display = (
                validate_display_name(payload.display_name)
                if payload.display_name is not None
                else str(current["display_name"])
            )
            next_active = (
                bool(payload.active)
                if payload.active is not None
                else bool(current["active"])
            )
            next_admin = (
                bool(payload.is_admin)
                if payload.is_admin is not None
                else bool(current["is_admin"])
            )

            if bool(current["active"]) and bool(current["is_admin"]) and (
                not next_active or not next_admin
            ):
                if count_active_admins(conn, exclude_user_id=user_id) == 0:
                    raise ValueError("系统至少需要保留一名启用状态的超级管理员")

            conn.execute(
                """
                UPDATE users
                SET display_name=?, active=?, is_admin=?, updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (next_display, int(next_active), int(next_admin), user_id),
            )
            revoked = 0
            if not next_active:
                revoked = revoke_user_sessions(conn, user_id)
            record_auth_audit(
                conn,
                "update_user",
                actor_user_id=admin.id,
                target_user_id=user_id,
                detail={
                    "display_name": next_display,
                    "active": next_active,
                    "is_admin": next_admin,
                    "revoked_sessions": revoked,
                },
                ip_address=ip,
            )
            updated_row = _fetch_user_or_404(conn, user_id)
            formatted = _format_user_row(conn, updated_row)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {"user": formatted}


@router.put("/api/admin/users/{user_id}/permissions")
def update_user_permissions(
    user_id: int,
    payload: UpdateUserPermissionsRequest,
    request: Request,
    admin: AuthUser = AdminDep,
):
    perms = normalize_permissions(payload.permissions)
    ip = client_ip(request)
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = _fetch_user_or_404(conn, user_id)
            if bool(current["is_admin"]) and not admin.is_admin:
                raise HTTPException(
                    status_code=403, detail="仅超级管理员可调整超级管理员账号权限"
                )
            if user_id == admin.id and not admin.is_admin and "admin:users" not in perms:
                raise ValueError("不能移除当前登录账号自身的「账号与权限管理」权限")
            if payload.template_id is not None:
                _fetch_template_or_404(conn, payload.template_id)

            conn.execute(
                """
                UPDATE users
                SET permissions_json=?, template_id=?, updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (
                    json.dumps(perms, ensure_ascii=False),
                    payload.template_id,
                    user_id,
                ),
            )
            record_auth_audit(
                conn,
                "update_permissions",
                actor_user_id=admin.id,
                target_user_id=user_id,
                detail={"permissions": perms, "template_id": payload.template_id},
                ip_address=ip,
            )
            updated_row = _fetch_user_or_404(conn, user_id)
            formatted = _format_user_row(conn, updated_row)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {"user": formatted}


@router.post("/api/admin/users/{user_id}/reset-password")
def admin_reset_password(
    user_id: int,
    payload: ResetPasswordRequest,
    request: Request,
    admin: AuthUser = AdminDep,
):
    pwd_hash = hash_password(payload.new_password)
    ip = client_ip(request)
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = _fetch_user_or_404(conn, user_id)
            if bool(current["is_admin"]) and not admin.is_admin:
                raise HTTPException(
                    status_code=403, detail="仅超级管理员可重置超级管理员密码"
                )
            conn.execute(
                """
                UPDATE users
                SET password_hash=?, must_change_password=?, updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (pwd_hash, int(payload.must_change_password), user_id),
            )
            revoked = revoke_user_sessions(
                conn,
                user_id,
                except_session_id=admin.session_id if user_id == admin.id else None,
            )
            record_auth_audit(
                conn,
                "reset_password",
                actor_user_id=admin.id,
                target_user_id=user_id,
                detail={
                    "must_change_password": payload.must_change_password,
                    "revoked_sessions": revoked,
                },
                ip_address=ip,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {"ok": True, "revoked_sessions": revoked}


@router.get("/api/admin/permission-templates")
def list_permission_templates(_admin: AuthUser = AdminDep):
    with db_connect() as conn:
        rows = conn.execute(
            """
            SELECT t.*, (SELECT COUNT(*) FROM users u WHERE u.template_id = t.id) AS user_count
            FROM permission_templates t
            ORDER BY t.id ASC
            """
        ).fetchall()
        return {"rows": [_format_template_row(row) for row in rows]}


@router.post("/api/admin/permission-templates")
def create_permission_template(
    payload: PermissionTemplateRequest,
    request: Request,
    admin: AuthUser = AdminDep,
):
    name = payload.name.strip()
    if not name:
        raise ValueError("请填写权限模板名称")
    description = payload.description.strip()
    perms = normalize_permissions(payload.permissions)
    ip = client_ip(request)

    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            dup = conn.execute(
                "SELECT 1 FROM permission_templates WHERE name=?",
                (name,),
            ).fetchone()
            if dup:
                raise stock.Conflict("同名权限模板已存在")
            cursor = conn.execute(
                """
                INSERT INTO permission_templates(name, description, permissions_json, created_by)
                VALUES (?, ?, ?, ?)
                """,
                (name, description, json.dumps(perms, ensure_ascii=False), admin.id),
            )
            tpl_id = int(cursor.lastrowid)
            record_auth_audit(
                conn,
                "template_create",
                actor_user_id=admin.id,
                detail={"template_id": tpl_id, "name": name, "permissions": perms},
                ip_address=ip,
            )
            row = _fetch_template_or_404(conn, tpl_id)
            formatted = _format_template_row(row)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {"template": formatted}


@router.put("/api/admin/permission-templates/{template_id}")
def update_permission_template(
    template_id: int,
    payload: UpdatePermissionTemplateRequest,
    request: Request,
    admin: AuthUser = AdminDep,
):
    ip = client_ip(request)
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = _fetch_template_or_404(conn, template_id)
            next_name = (
                payload.name.strip()
                if payload.name is not None
                else str(current["name"])
            )
            if not next_name:
                raise ValueError("请填写权限模板名称")
            if next_name != current["name"]:
                dup = conn.execute(
                    "SELECT 1 FROM permission_templates WHERE name=? AND id<>?",
                    (next_name, template_id),
                ).fetchone()
                if dup:
                    raise stock.Conflict("同名权限模板已存在")
            next_desc = (
                payload.description.strip()
                if payload.description is not None
                else str(current["description"] or "")
            )
            next_perms = (
                normalize_permissions(payload.permissions)
                if payload.permissions is not None
                else normalize_permissions(json.loads(current["permissions_json"] or "[]"))
            )
            perms_json = json.dumps(next_perms, ensure_ascii=False)
            conn.execute(
                """
                UPDATE permission_templates
                SET name=?, description=?, permissions_json=?, updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (next_name, next_desc, perms_json, template_id),
            )
            synced_count = 0
            if payload.sync_users:
                if not admin.is_admin and "admin:users" not in next_perms:
                    linked_self = conn.execute(
                        "SELECT 1 FROM users WHERE id=? AND template_id=?",
                        (admin.id, template_id),
                    ).fetchone()
                    if linked_self:
                        raise ValueError("同步此模板会移除您自身的「账号与权限管理」权限")
                cur = conn.execute(
                    """
                    UPDATE users
                    SET permissions_json=?, updated_at=CURRENT_TIMESTAMP
                    WHERE template_id=? AND is_admin=0
                    """,
                    (perms_json, template_id),
                )
                synced_count = int(cur.rowcount)
            record_auth_audit(
                conn,
                "template_update",
                actor_user_id=admin.id,
                detail={
                    "template_id": template_id,
                    "name": next_name,
                    "permissions": next_perms,
                    "sync_users": payload.sync_users,
                    "synced_user_count": synced_count,
                },
                ip_address=ip,
            )
            updated_row = _fetch_template_or_404(conn, template_id)
            formatted = _format_template_row(updated_row)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {"template": formatted, "synced_user_count": synced_count}


@router.delete("/api/admin/permission-templates/{template_id}")
def delete_permission_template(
    template_id: int,
    request: Request,
    admin: AuthUser = AdminDep,
):
    ip = client_ip(request)
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            current = _fetch_template_or_404(conn, template_id)
            conn.execute(
                "DELETE FROM permission_templates WHERE id=?",
                (template_id,),
            )
            record_auth_audit(
                conn,
                "template_delete",
                actor_user_id=admin.id,
                detail={"template_id": template_id, "name": current["name"]},
                ip_address=ip,
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {"ok": True}


@router.post("/api/admin/users/{user_id}/apply-template")
def apply_template_to_user(
    user_id: int,
    payload: ApplyTemplateRequest,
    request: Request,
    admin: AuthUser = AdminDep,
):
    ip = client_ip(request)
    with db_connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            user_row = _fetch_user_or_404(conn, user_id)
            if bool(user_row["is_admin"]) and not admin.is_admin:
                raise HTTPException(
                    status_code=403, detail="仅超级管理员可修改超级管理员账号权限"
                )
            tpl = _fetch_template_or_404(conn, payload.template_id)
            perms = normalize_permissions(json.loads(tpl["permissions_json"] or "[]"))
            if user_id == admin.id and not admin.is_admin and "admin:users" not in perms:
                raise ValueError("不能套用会移除您自身「账号与权限管理」权限的模板")
            conn.execute(
                """
                UPDATE users
                SET permissions_json=?, template_id=?, updated_at=CURRENT_TIMESTAMP
                WHERE id=?
                """,
                (json.dumps(perms, ensure_ascii=False), payload.template_id, user_id),
            )
            record_auth_audit(
                conn,
                "apply_template",
                actor_user_id=admin.id,
                target_user_id=user_id,
                detail={
                    "template_id": payload.template_id,
                    "template_name": tpl["name"],
                    "permissions": perms,
                },
                ip_address=ip,
            )
            updated = _fetch_user_or_404(conn, user_id)
            formatted = _format_user_row(conn, updated)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

    return {"user": formatted, "user_active": bool(load_user_by_id(conn, user_id))}


@router.get("/api/admin/audit-logs")
def list_audit_logs(
    limit: int = 100,
    action: str = "",
    _admin: AuthUser = AdminDep,
):
    bounded = min(max(limit, 1), 500)
    clauses: list[str] = []
    params: list[Any] = []
    if action.strip():
        clauses.append("l.action = ?")
        params.append(action.strip())
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(bounded)
    with db_connect() as conn:
        rows = conn.execute(
            f"""
            SELECT l.id, l.action, l.detail_json, l.ip_address, l.created_at,
                   l.actor_user_id, au.username AS actor_username, au.display_name AS actor_display_name,
                   l.target_user_id, tu.username AS target_username, tu.display_name AS target_display_name
            FROM auth_audit_logs l
            LEFT JOIN users au ON au.id = l.actor_user_id
            LEFT JOIN users tu ON tu.id = l.target_user_id
            {where_sql}
            ORDER BY l.id DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            try:
                item["detail"] = json.loads(item.pop("detail_json") or "{}")
            except ValueError:
                item["detail"] = {}
            out.append(item)
        return {"rows": out}
