"""Comprehensive tests for account authentication, 22 fine-grained permissions, custom templates, and isolation."""
from __future__ import annotations

import uuid
from pathlib import Path
from urllib.parse import quote

import pytest
from conftest import auth_headers, make_item, make_user, scripted_agent, sheet
from fastapi.testclient import TestClient

from consumable_assistant import chat, server
from consumable_assistant import ledger as stock
from consumable_assistant.database import connect


def test_setup_route_removed_and_unauthenticated_endpoints_blocked(db, monkeypatch):
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))

    with TestClient(server.app) as client:
        # Public endpoints remain accessible without exposing any web setup flow
        assert client.get("/api/health").status_code == 200
        status = client.get("/api/auth/status").json()
        assert status == {"authenticated": False, "user": None}

        # Web setup bootstrap endpoint is removed (no self-registration or empty-DB web claim)
        setup = client.post(
            "/api/auth/setup",
            json={
                "username": "root_admin",
                "display_name": "系统管理员",
                "password": "AdminPassword123!",
            },
        )
        assert setup.status_code in {404, 405}

        # Business endpoints require authentication
        unauth = client.get("/api/items/search")
        assert unauth.status_code == 401
        assert unauth.json()["code"] == "AUTH_REQUIRED"
        assert client.get("/api/config").status_code == 401

        # Out-of-band provisioned admin can log in and log out cleanly
        make_user(
            db,
            username="root_admin",
            display_name="系统管理员",
            password="AdminPassword123!",
            is_admin=True,
        )
        login_res = client.post(
            "/api/auth/login",
            json={"username": "root_admin", "password": "AdminPassword123!"},
        )
        assert login_res.status_code == 200, login_res.text
        assert login_res.json()["user"]["is_admin"] is True

        authed_status = client.get("/api/auth/status").json()
        assert authed_status["authenticated"] is True
        assert "needs_setup" not in authed_status

        assert client.post("/api/auth/logout").status_code == 200
        assert client.get("/api/items/search").status_code == 401


def test_super_admin_cannot_demote_other_super_admin(db, monkeypatch):
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    _admin_a, token_a = make_user(db, username="super_a", display_name="超管甲", is_admin=True)
    admin_b, _token_b = make_user(db, username="super_b", display_name="超管乙", is_admin=True)
    normal_u, _token_u = make_user(db, username="teacher_u", display_name="普通老师", is_admin=False)

    with TestClient(server.app) as client:
        # Super admin CAN promote a normal user to super admin
        promote = client.patch(
            f"/api/admin/users/{normal_u.id}",
            headers=auth_headers(token_a),
            json={"is_admin": True},
        )
        assert promote.status_code == 200
        assert promote.json()["user"]["is_admin"] is True

        # Super admin CANNOT revoke another super admin's super-admin privilege
        demote_peer = client.patch(
            f"/api/admin/users/{admin_b.id}",
            headers=auth_headers(token_a),
            json={"is_admin": False},
        )
        assert demote_peer.status_code == 403
        assert "不能取消其他超级管理员" in demote_peer.json()["detail"]


def test_login_rate_limit_password_change_and_session_revocation(db, monkeypatch):
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    make_user(
        db,
        username="lab_user",
        display_name="王老师",
        password="InitialPass123!",
        must_change_password=True,
    )

    with TestClient(server.app) as client_a, TestClient(server.app) as client_b:
        login_a = client_a.post(
            "/api/auth/login",
            json={"username": "lab_user", "password": "InitialPass123!"},
        )
        assert login_a.status_code == 200
        assert login_a.json()["user"]["must_change_password"] is True

        login_b = client_b.post(
            "/api/auth/login",
            json={"username": "lab_user", "password": "InitialPass123!"},
        )
        assert login_b.status_code == 200
        assert client_b.get("/api/items/search").status_code == 200

        # Changing password clears must_change_password and revokes other device sessions
        changed = client_a.post(
            "/api/auth/password",
            json={
                "current_password": "InitialPass123!",
                "new_password": "UpdatedPass456!",
            },
        )
        assert changed.status_code == 200
        assert changed.json()["user"]["must_change_password"] is False
        assert client_a.get("/api/items/search").status_code == 200
        assert client_b.get("/api/items/search").status_code == 401

    # Brute-force login rate limit triggers HTTP 429 after 8 failures
    with TestClient(server.app) as attacker:
        for _ in range(8):
            res = attacker.post(
                "/api/auth/login",
                headers={"X-Real-IP": "10.99.88.77"},
                json={"username": "lab_user", "password": "wrong-password"},
            )
            assert res.status_code == 401
        blocked = attacker.post(
            "/api/auth/login",
            headers={"X-Real-IP": "10.99.88.77"},
            json={"username": "lab_user", "password": "UpdatedPass456!"},
        )
        assert blocked.status_code == 429
        assert blocked.json()["code"] == "RATE_LIMITED"


def test_last_admin_lockout_protection_and_disable_revokes_session(db, monkeypatch):
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    admin, admin_token = make_user(db, username="sole_admin", display_name="主管理员", is_admin=True)
    headers = auth_headers(admin_token)

    with TestClient(server.app) as client:
        # Cannot disable or demote the sole active super-admin
        assert (
            client.patch(
                f"/api/admin/users/{admin.id}",
                headers=headers,
                json={"active": False},
            ).status_code
            == 400
        )
        assert (
            client.patch(
                f"/api/admin/users/{admin.id}",
                headers=headers,
                json={"is_admin": False},
            ).status_code
            == 400
        )

        # Create normal user, verify active session, then disable account
        created = client.post(
            "/api/admin/users",
            headers=headers,
            json={
                "username": "student_a",
                "display_name": "张三",
                "initial_password": "StudentPass123!",
            },
        )
        assert created.status_code == 200, created.text
        student_id = created.json()["user"]["id"]

        with TestClient(server.app) as student_client:
            assert (
                student_client.post(
                    "/api/auth/login",
                    json={"username": "student_a", "password": "StudentPass123!"},
                ).status_code
                == 200
            )
            assert student_client.get("/api/items/search").status_code == 200

            # Admin disables student_a -> session immediately revoked
            disabled = client.patch(
                f"/api/admin/users/{student_id}",
                headers=headers,
                json={"active": False},
            )
            assert disabled.status_code == 200
            assert student_client.get("/api/items/search").status_code == 401
            assert (
                student_client.post(
                    "/api/auth/login",
                    json={"username": "student_a", "password": "StudentPass123!"},
                ).status_code
                == 401
            )


def test_default_normal_user_minimal_permissions_matrix(db, monkeypatch, tmp_path):
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    item = make_item(db, quantity=50)
    _admin, admin_token = make_user(db, username="admin_m", is_admin=True)

    with TestClient(server.app) as client:
        created = client.post(
            "/api/admin/users",
            headers=auth_headers(admin_token),
            json={
                "username": "basic_user",
                "display_name": "李同学",
                "initial_password": "BasicUser123!",
            },
        )
        assert created.status_code == 200
        user_info = created.json()["user"]
        assert set(user_info["permissions"]) == {
            "inventory:read",
            "stock:inbound",
            "stock:consume",
            "ai:chat",
        }

        login = client.post(
            "/api/auth/login",
            json={"username": "basic_user", "password": "BasicUser123!"},
        )
        assert login.status_code == 200

        # 1. Allowed: read inventory + inbound/consume + bulk inbound/consume
        assert client.get("/api/items/search?q=烧杯").status_code == 200
        assert client.get("/api/stats").status_code == 200
        assert client.get("/api/locations").status_code == 200

        # Forged X-Actor header is ignored; authenticated display_name & user_id are recorded
        preview = client.post(
            "/api/actions/stock",
            headers={"X-Request-ID": uuid.uuid4().hex, "X-Actor": quote("伪造姓名")},
            json={"item_id": item, "action": "inbound", "quantity": "5"},
        )
        assert preview.status_code == 200, preview.text
        task = preview.json()
        confirmed = client.post(
            f"/api/chat/tasks/{task['task_id']}/confirm",
            headers={"X-Actor": quote("伪造确认人")},
            json={"request_id": uuid.uuid4().hex, "plan_hash": task["plan_hash"]},
        )
        assert confirmed.status_code == 200
        ev = db.execute("SELECT actor, actor_user_id FROM stock_events ORDER BY id DESC LIMIT 1").fetchone()
        assert ev["actor"] == "李同学"
        assert ev["actor_user_id"] == user_info["id"]
        # Form-originated preview does NOT pollute the user's AI chat conversation list
        assert client.get("/api/chat/conversations").json()["conversations"] == []

        # Bulk with inbound + consume succeeds
        bulk_ok = client.post(
            "/api/transactions/commit_bulk",
            headers={"X-Request-ID": uuid.uuid4().hex},
            json={
                "operations": [
                    {"item_id": item, "action": "inbound", "quantity": "2"},
                    {"item_id": item, "action": "consume", "quantity": "1"},
                ]
            },
        )
        assert bulk_ok.status_code == 200

        # 2. Denied (403): workflow/history read, exports, borrow/return, adjust/count, catalog, location, imports, admin
        assert client.get("/api/transactions").status_code == 403
        assert client.get("/api/workflows").status_code == 403
        assert client.get("/api/export/inventory").status_code == 403
        assert client.get("/api/admin/users").status_code == 403
        assert client.post("/api/ai/check").status_code == 403

        for forbidden_payload, expected_perm in [
            (
                {
                    "item_id": item,
                    "action": "borrow",
                    "quantity": "1",
                    "borrower": "李同学",
                    "purpose": "实验",
                    "destination": "301",
                    "due_at": "2027-01-01T12:00:00+08:00",
                },
                "stock:borrow",
            ),
            (
                {"item_id": item, "action": "adjust", "quantity": "10", "note": "修正"},
                "stock:adjust",
            ),
            (
                {"item_id": item, "action": "count", "quantity": "10", "note": "清点"},
                "stock:adjust",
            ),
            (
                {"item_id": item, "action": "threshold", "quantity": "5"},
                "alert:write",
            ),
        ]:
            denied = client.post(
                "/api/actions/stock",
                headers={"X-Request-ID": uuid.uuid4().hex},
                json=forbidden_payload,
            )
            assert denied.status_code == 403
            assert expected_perm in denied.json()["missing_permissions"]

        # Bulk mixing allowed consume + forbidden adjust is rejected
        bulk_denied = client.post(
            "/api/transactions/commit_bulk",
            headers={"X-Request-ID": uuid.uuid4().hex},
            json={
                "operations": [
                    {"item_id": item, "action": "consume", "quantity": "1"},
                    {"item_id": item, "action": "adjust", "quantity": "99", "note": "夹带越权修改"},
                ]
            },
        )
        assert bulk_denied.status_code == 403
        assert "stock:adjust" in bulk_denied.json()["missing_permissions"]

        # Catalog & location modifications rejected
        assert (
            client.post(
                "/api/actions/create_item",
                headers={"X-Request-ID": uuid.uuid4().hex},
                json={"item_name": "新试剂", "unit": "瓶", "lab": "实验室", "location_code": "B1"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/locations/delete",
                headers={"X-Request-ID": uuid.uuid4().hex},
                json={"confirmed": True, "source_lab": "实验室", "source_location": "A1"},
            ).status_code
            == 403
        )

        # Spreadsheet upload rejected for both add and count
        xlsx_path = tmp_path / "batch.xlsx"
        sheet(xlsx_path, ["耗材名称", "数量"], [["玻璃烧杯", 10]])
        for mode, needed in (("add", "import:add"), ("count", "import:stocktake")):
            up = client.post(
                "/api/import/preview",
                data={"mode": mode},
                files={"file": ("batch.xlsx", xlsx_path.read_bytes(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
            )
            assert up.status_code == 403
            assert needed in up.json()["missing_permissions"]


def test_custom_permission_templates_lifecycle_without_presets(db, monkeypatch):
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    _admin, admin_token = make_user(db, username="tpl_admin", is_admin=True)
    headers = auth_headers(admin_token)

    with TestClient(server.app) as client:
        # Initially empty: no hardcoded preset templates
        initial = client.get("/api/admin/permission-templates", headers=headers).json()
        assert initial == {"rows": []}

        # Create custom template
        tpl_res = client.post(
            "/api/admin/permission-templates",
            headers=headers,
            json={
                "name": "实验课教师",
                "description": "负责借还与排课准备",
                "permissions": [
                    "inventory:read",
                    "workflow:read",
                    "stock:borrow",
                    "stock:return",
                    "lesson:prepare",
                    "lesson:schedule",
                    "ai:chat",
                ],
            },
        )
        assert tpl_res.status_code == 200, tpl_res.text
        tpl = tpl_res.json()["template"]
        tpl_id = tpl["id"]

        # Create user directly from custom template
        u1 = client.post(
            "/api/admin/users",
            headers=headers,
            json={
                "username": "teacher_zhou",
                "display_name": "周老师",
                "initial_password": "ZhouPassword123!",
                "template_id": tpl_id,
            },
        ).json()["user"]
        assert u1["template_id"] == tpl_id
        assert u1["template_name"] == "实验课教师"
        assert "lesson:schedule" in u1["permissions"]
        assert "data:export" not in u1["permissions"]

        # Update template with sync_users=False -> existing user keeps prior permissions
        upd_no_sync = client.put(
            f"/api/admin/permission-templates/{tpl_id}",
            headers=headers,
            json={
                "permissions": [*tpl["permissions"], "data:export"],
                "sync_users": False,
            },
        )
        assert upd_no_sync.status_code == 200
        assert upd_no_sync.json()["synced_user_count"] == 0
        u1_before = next(
            r for r in client.get("/api/admin/users?q=teacher_zhou", headers=headers).json()["rows"]
        )
        assert "data:export" not in u1_before["permissions"]

        # Update template with sync_users=True -> linked user receives updated permissions
        upd_sync = client.put(
            f"/api/admin/permission-templates/{tpl_id}",
            headers=headers,
            json={
                "permissions": [*tpl["permissions"], "data:export"],
                "sync_users": True,
            },
        )
        assert upd_sync.status_code == 200
        assert upd_sync.json()["synced_user_count"] == 1
        u1_after = next(
            r for r in client.get("/api/admin/users?q=teacher_zhou", headers=headers).json()["rows"]
        )
        assert "data:export" in u1_after["permissions"]

        # Apply template to an existing minimal user, then customize individual permissions
        u2 = client.post(
            "/api/admin/users",
            headers=headers,
            json={
                "username": "assistant_wu",
                "display_name": "吴助教",
                "initial_password": "WuPassword123!",
            },
        ).json()["user"]
        applied = client.post(
            f"/api/admin/users/{u2['id']}/apply-template",
            headers=headers,
            json={"template_id": tpl_id},
        )
        assert applied.status_code == 200
        assert "lesson:prepare" in applied.json()["user"]["permissions"]

        # Delete template -> template_id becomes None on users, granted permissions remain intact
        assert client.delete(f"/api/admin/permission-templates/{tpl_id}", headers=headers).status_code == 200
        u1_post_del = next(
            r for r in client.get("/api/admin/users?q=teacher_zhou", headers=headers).json()["rows"]
        )
        assert u1_post_del["template_id"] is None
        assert "data:export" in u1_post_del["permissions"]


def test_history_undo_own_vs_full_history_undo(db, monkeypatch):
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    item_a = make_item(db, name="烧杯甲", quantity=30, location="A1")
    item_b = make_item(db, name="烧杯乙", quantity=30, location="A2")

    _user_a, token_a = make_user(
        db,
        username="user_a",
        display_name="张老师",
        permissions=["inventory:read", "stock:consume", "history:undo_own"],
    )
    _user_b, token_b = make_user(
        db,
        username="user_b",
        display_name="张老师",  # Same display_name! Must still distinguish by actor_user_id!
        permissions=["inventory:read", "stock:consume", "stock:adjust"],
    )
    _supervisor, token_sup = make_user(
        db,
        username="supervisor",
        display_name="主管老师",
        permissions=["inventory:read", "history:undo"],
    )

    with TestClient(server.app) as client:
        # User A consumes from item_a
        p_a = client.post(
            "/api/actions/stock",
            headers=auth_headers(token_a, **{"X-Request-ID": uuid.uuid4().hex}),
            json={"item_id": item_a, "action": "consume", "quantity": "3"},
        ).json()
        res_a = client.post(
            f"/api/chat/tasks/{p_a['task_id']}/confirm",
            headers=auth_headers(token_a),
            json={"request_id": uuid.uuid4().hex, "plan_hash": p_a["plan_hash"]},
        ).json()["result"]

        # User B consumes from item_b (with identical display_name!)
        p_b = client.post(
            "/api/actions/stock",
            headers=auth_headers(token_b, **{"X-Request-ID": uuid.uuid4().hex}),
            json={"item_id": item_b, "action": "consume", "quantity": "4"},
        ).json()
        res_b = client.post(
            f"/api/chat/tasks/{p_b['task_id']}/confirm",
            headers=auth_headers(token_b),
            json={"request_id": uuid.uuid4().hex, "plan_hash": p_b["plan_hash"]},
        ).json()["result"]

        # User A CAN undo own consume on item_a
        undo_own = client.post(
            f"/api/transactions/{res_a['id']}/undo",
            headers=auth_headers(token_a, **{"X-Request-ID": uuid.uuid4().hex}),
            json={},
        )
        assert undo_own.status_code == 200, undo_own.text

        # User A CANNOT undo User B's consume even though display_name matches
        undo_other = client.post(
            f"/api/transactions/{res_b['id']}/undo",
            headers=auth_headers(token_a, **{"X-Request-ID": uuid.uuid4().hex}),
            json={},
        )
        assert undo_other.status_code == 403

        # Supervisor with history:undo CAN undo User B's consume
        undo_sup = client.post(
            f"/api/transactions/{res_b['id']}/undo",
            headers=auth_headers(token_sup, **{"X-Request-ID": uuid.uuid4().hex}),
            json={},
        )
        assert undo_sup.status_code == 200


def test_ai_agent_tool_permission_guard_and_revoke_before_confirm(db, monkeypatch):
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    item = make_item(db, quantity=20)
    user, token = make_user(db, username="chat_basic", display_name="赵助教")
    _admin, admin_token = make_user(db, username="chat_admin", is_admin=True)

    # 1. Agent attempts unauthorized workflow_query and adjust preview -> blocked by execute_tool
    scripted_agent(
        monkeypatch,
        iter(
            [
                {
                    "calls": [
                        {"name": "workflow_query", "arguments": {"kind": "loans"}},
                        {"name": "inventory_search", "arguments": {"query": "玻璃烧杯"}},
                    ]
                },
                {
                    "calls": [
                        {
                            "name": "business_preview",
                            "arguments": {
                                "kind": "stock",
                                "payload": {
                                    "item_id": item,
                                    "action": "adjust",
                                    "quantity": "99",
                                    "note": "越权修改",
                                },
                            },
                        }
                    ]
                },
                {"reply": "抱歉，您的账号暂无查看借还记录与清点修正库存的权限。"},
            ]
        ),
    )
    conv = chat.new_conversation(db, "web", owner_user_id=user.id)["conversation_id"]
    out = chat.process_message(
        db,
        conv,
        chat.ChatMessageRequest(message_id=uuid.uuid4().hex, text="帮我查借还记录并把烧杯改成99个"),
        user.display_name,
        "web",
        server.dispatch,
        server.history_rows,
        user_id=user.id,
    )
    assert out["status"] == "answered"
    tool_statuses = {entry["tool"]: entry["result"].get("status") for entry in out["tool_results"]}
    assert tool_statuses["workflow_query"] == "permission_denied"
    assert tool_statuses["business_preview"] == "permission_denied"
    assert db.execute("SELECT COUNT(*) FROM chat_tasks WHERE conversation_id=?", (conv,)).fetchone()[0] == 0
    assert stock.view(db, item)["ready"] == "20"

    # 2. Valid consume preview created, then admin revokes stock:consume BEFORE user clicks confirm
    with TestClient(server.app) as client:
        preview = client.post(
            "/api/actions/stock",
            headers=auth_headers(token, **{"X-Request-ID": uuid.uuid4().hex}),
            json={"item_id": item, "action": "consume", "quantity": "2"},
        )
        assert preview.status_code == 200
        task = preview.json()

        # Admin revokes stock:consume
        assert (
            client.put(
                f"/api/admin/users/{user.id}/permissions",
                headers=auth_headers(admin_token),
                json={"permissions": ["inventory:read", "ai:chat"]},
            ).status_code
            == 200
        )

        # Confirm is now blocked with 403 and stock remains 20
        confirm = client.post(
            f"/api/chat/tasks/{task['task_id']}/confirm",
            headers=auth_headers(token),
            json={"request_id": uuid.uuid4().hex, "plan_hash": task["plan_hash"]},
        )
        assert confirm.status_code == 403
        assert "stock:consume" in confirm.json()["missing_permissions"]
        assert stock.view(db, item)["ready"] == "20"


def test_conversation_task_and_download_isolation_per_account(db, monkeypatch, tmp_path):
    monkeypatch.setenv("CONSUMABLE_EXPORT_DIR", str(tmp_path / "exports"))
    path = Path(db.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setattr(server, "connect", lambda: connect(path))
    item = make_item(db, quantity=25)

    user_a, token_a = make_user(
        db,
        username="iso_a",
        display_name="甲老师",
        permissions=["inventory:read", "data:export", "stock:consume", "ai:chat"],
    )
    _user_b, token_b = make_user(
        db,
        username="iso_b",
        display_name="乙老师",
        permissions=["inventory:read", "data:export", "stock:consume", "ai:chat"],
    )
    _admin, token_admin = make_user(db, username="iso_admin", is_admin=True)

    with TestClient(server.app) as client:
        # User A creates a conversation, a pending task, and an exported file
        conv_a = client.post("/api/chat/conversations", headers=auth_headers(token_a)).json()[
            "conversation_id"
        ]
        task_a = client.post(
            "/api/actions/stock",
            headers=auth_headers(
                token_a,
                **{"X-Request-ID": uuid.uuid4().hex, "X-Conversation-ID": conv_a},
            ),
            json={"item_id": item, "action": "consume", "quantity": "1"},
        ).json()
        export_info = chat._run_read_tool(
            db, conv_a, "export_inventory", {}, [], server.history_rows
        )
        db.commit()

        # User B sees zero conversations and zero tasks from User A
        assert client.get("/api/chat/conversations", headers=auth_headers(token_b)).json()[
            "conversations"
        ] == []
        assert client.get("/api/chat/tasks", headers=auth_headers(token_b)).json()["tasks"] == []

        # User B cannot read, confirm, cancel, or download User A's resources
        assert (
            client.get(f"/api/chat/conversations/{conv_a}", headers=auth_headers(token_b)).status_code
            == 403
        )
        assert (
            client.post(
                f"/api/chat/tasks/{task_a['task_id']}/confirm",
                headers=auth_headers(token_b),
                json={"request_id": uuid.uuid4().hex, "plan_hash": task_a["plan_hash"]},
            ).status_code
            == 403
        )
        assert (
            client.get(export_info["url"], headers=auth_headers(token_b)).status_code
            == 403
        )

        # User A and Admin can access them as expected
        assert client.get(export_info["url"], headers=auth_headers(token_a)).status_code == 200
        admin_tasks = client.get("/api/chat/tasks", headers=auth_headers(token_admin)).json()
        assert [t["id"] for t in admin_tasks["tasks"]] == [task_a["task_id"]]


def test_manage_users_cli_commands(tmp_path):
    from scripts import manage_users

    db_path = tmp_path / "cli_users.db"
    assert (
        manage_users.main(
            [
                "--database",
                str(db_path),
                "create-admin",
                "--username",
                "cli_admin",
                "--display-name",
                "运维管理员",
                "--password",
                "CliAdminPass123!",
            ]
        )
        == 0
    )
    assert (
        manage_users.main(
            [
                "--database",
                str(db_path),
                "create-user",
                "--username",
                "cli_user",
                "--display-name",
                "普通成员",
                "--password",
                "CliUserPass123!",
            ]
        )
        == 0
    )
    assert (
        manage_users.main(
            [
                "--database",
                str(db_path),
                "reset-password",
                "--username",
                "cli_user",
                "--password",
                "NewUserPass456!",
            ]
        )
        == 0
    )
    assert (
        manage_users.main(
            [
                "--database",
                str(db_path),
                "set-active",
                "--username",
                "cli_user",
                "--active",
                "0",
            ]
        )
        == 0
    )
    # Disabling the sole active admin via CLI raises ValueError
    with pytest.raises(ValueError, match="超级管理员"):
        manage_users.main(
            [
                "--database",
                str(db_path),
                "set-active",
                "--username",
                "cli_admin",
                "--active",
                "0",
            ]
        )
    with connect(db_path) as conn:
        rows = {
            r["username"]: dict(r)
            for r in conn.execute("SELECT * FROM users").fetchall()
        }
        assert rows["cli_admin"]["is_admin"] == 1
        assert rows["cli_user"]["active"] == 0
