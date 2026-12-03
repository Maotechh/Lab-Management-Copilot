"""Command-line utility for creating and managing Lab-Management-Copilot user accounts."""
from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from consumable_assistant.auth import (  # noqa: E402
    ALL_PERMISSIONS,
    DEFAULT_USER_PERMISSIONS,
    count_active_admins,
    hash_password,
    normalize_permissions,
    record_auth_audit,
    revoke_user_sessions,
    row_to_auth_user,
    validate_display_name,
    validate_username,
)
from consumable_assistant.database import connect, init_db  # noqa: E402


def _prompt_password(supplied: str | None, prompt_label: str = "请输入密码（至少 8 位）: ") -> str:
    if supplied is not None:
        return supplied
    first = getpass.getpass(prompt_label)
    second = getpass.getpass("请再次确认密码: ")
    if first != second:
        raise ValueError("两次输入的密码不一致")
    return first


def cmd_create_user(args: argparse.Namespace, *, is_admin: bool) -> dict:
    username = validate_username(args.username)
    display_name = validate_display_name(args.display_name)
    raw_password = _prompt_password(args.password)
    pwd_hash = hash_password(raw_password)
    if is_admin:
        perms = normalize_permissions(ALL_PERMISSIONS)
    elif getattr(args, "permissions", None):
        perms = normalize_permissions(
            [item.strip() for item in args.permissions.split(",") if item.strip()]
        )
    else:
        perms = normalize_permissions(DEFAULT_USER_PERMISSIONS)

    with connect(args.database) as conn:
        init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT id FROM users WHERE username=? COLLATE NOCASE",
            (username,),
        ).fetchone()
        if existing:
            raise ValueError(f"账号已存在：{username}")
        cur = conn.execute(
            """
            INSERT INTO users(
                username, display_name, password_hash, is_admin,
                permissions_json, active, must_change_password
            )
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (
                username,
                display_name,
                pwd_hash,
                int(is_admin),
                json.dumps(perms, ensure_ascii=False),
                int(bool(getattr(args, "must_change_password", False))),
            ),
        )
        user_id = int(cur.lastrowid)
        record_auth_audit(
            conn,
            "cli_create_admin" if is_admin else "cli_create_user",
            target_user_id=user_id,
            detail={"username": username, "display_name": display_name, "is_admin": is_admin},
            ip_address="local-cli",
        )
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        conn.commit()
        return row_to_auth_user(row).to_public_dict()


def cmd_reset_password(args: argparse.Namespace) -> dict:
    username = args.username.strip()
    raw_password = _prompt_password(args.password, "请输入新密码（至少 8 位）: ")
    pwd_hash = hash_password(raw_password)
    with connect(args.database) as conn:
        init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM users WHERE username=? COLLATE NOCASE",
            (username,),
        ).fetchone()
        if not row:
            raise ValueError(f"未找到账号：{username}")
        user_id = int(row["id"])
        conn.execute(
            """
            UPDATE users
            SET password_hash=?, must_change_password=?, updated_at=CURRENT_TIMESTAMP
            WHERE id=?
            """,
            (pwd_hash, int(bool(args.must_change)), user_id),
        )
        revoked = revoke_user_sessions(conn, user_id)
        record_auth_audit(
            conn,
            "cli_reset_password",
            target_user_id=user_id,
            detail={"username": row["username"], "revoked_sessions": revoked},
            ip_address="local-cli",
        )
        conn.commit()
        return {"ok": True, "username": row["username"], "revoked_sessions": revoked}


def cmd_set_active(args: argparse.Namespace) -> dict:
    username = args.username.strip()
    next_active = bool(int(args.active))
    with connect(args.database) as conn:
        init_db(conn)
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM users WHERE username=? COLLATE NOCASE",
            (username,),
        ).fetchone()
        if not row:
            raise ValueError(f"未找到账号：{username}")
        user_id = int(row["id"])
        if bool(row["active"]) and bool(row["is_admin"]) and not next_active:
            if count_active_admins(conn, exclude_user_id=user_id) == 0:
                raise ValueError("系统至少需要保留一名启用状态的超级管理员")
        conn.execute(
            "UPDATE users SET active=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (int(next_active), user_id),
        )
        revoked = revoke_user_sessions(conn, user_id) if not next_active else 0
        record_auth_audit(
            conn,
            "cli_set_active",
            target_user_id=user_id,
            detail={"username": row["username"], "active": next_active, "revoked_sessions": revoked},
            ip_address="local-cli",
        )
        conn.commit()
        return {"ok": True, "username": row["username"], "active": next_active}


def cmd_list(args: argparse.Namespace) -> dict:
    with connect(args.database) as conn:
        init_db(conn)
        rows = conn.execute(
            "SELECT * FROM users ORDER BY is_admin DESC, id ASC"
        ).fetchall()
        return {"users": [row_to_auth_user(r).to_public_dict() for r in rows]}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="实验室耗材管理系统账号运维工具")
    parser.add_argument("--database", type=Path, default=None, help="指定 SQLite 数据库路径（默认按当前配置加载）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_admin = sub.add_parser("create-admin", help="创建超级管理员账号")
    p_admin.add_argument("--username", required=True, help="登录账号名")
    p_admin.add_argument("--display-name", required=True, help="操作人显示姓名")
    p_admin.add_argument("--password", default=None, help="登录密码（省略则安全交互输入）")

    p_user = sub.add_parser("create-user", help="创建普通用户账号")
    p_user.add_argument("--username", required=True, help="登录账号名")
    p_user.add_argument("--display-name", required=True, help="操作人显示姓名")
    p_user.add_argument("--password", default=None, help="初始登录密码（省略则安全交互输入）")
    p_user.add_argument("--permissions", default="", help="逗号分隔的权限编码列表（留空使用极简默认权限）")
    p_user.add_argument("--must-change-password", action="store_true", default=True)

    p_reset = sub.add_parser("reset-password", help="重置指定账号密码")
    p_reset.add_argument("--username", required=True, help="登录账号名")
    p_reset.add_argument("--password", default=None, help="新密码（省略则安全交互输入）")
    p_reset.add_argument("--must-change", type=int, choices=(0, 1), default=0)

    p_active = sub.add_parser("set-active", help="启用或停用指定账号")
    p_active.add_argument("--username", required=True, help="登录账号名")
    p_active.add_argument("--active", type=int, choices=(0, 1), required=True)

    sub.add_parser("list", help="列出全部账号及权限概况")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "create-admin":
        out = cmd_create_user(args, is_admin=True)
    elif args.command == "create-user":
        out = cmd_create_user(args, is_admin=False)
    elif args.command == "reset-password":
        out = cmd_reset_password(args)
    elif args.command == "set-active":
        out = cmd_set_active(args)
    else:
        out = cmd_list(args)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
