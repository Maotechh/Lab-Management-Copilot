"""Agent tool schemas, scope binding, and read-only/preview tool execution."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .. import ledger as stock
from ..domain import checklists as uploads
from ..domain.history import export_inventory_workbook, normalize_history_filters
from ..domain.inventory_query import list_alerts, search_items
from ..matching import (
    SCOPE_FIELDS,
    cabinet_codes,
    in_scope,
    physical_room,
    require_scope,
)

TOOL_NAMES = frozenset(
    {
        "inventory_search",
        "workflow_query",
        "history_search",
        "prepare_attachment",
        "inventory_import_preview",
        "business_preview",
        "export_inventory",
        "read_attachment",
        "analyze_attachments",
        "export_task",
        "export_history",
    }
)

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "name": "inventory_search",
        "description": "查询实验室耗材库存明细、各柜位可用量或按单位汇总统计。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "耗材名称或规格关键词；查询全部库存时留空"},
                "category": {"type": "string", "description": "所属科目（如有机化学、无机化学、物理化学、分析化学）"},
                "lab": {"type": "string", "description": "实验室房间号（如 307、310），不含柜位编号"},
                "location_code": {"type": "string", "description": "具体柜位编号（如 A1、07-Ad3）"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "单次返回条数上限，默认 30"},
                "offset": {"type": "integer", "minimum": 0, "description": "分页起始偏移量"},
                "summary": {"type": "boolean", "description": "为 true 时仅返回按单位汇总统计"},
                "starts_at": {"type": "string", "description": "实验开始时间（ISO 8601），用于扣除该时段预留量"},
                "ends_at": {"type": "string", "description": "实验结束时间（ISO 8601）"},
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "workflow_query",
        "description": "查询借用记录、实验安排、实验准备单、已建档采购订单、新耗材采购需求、课程模板、清点记录、低库存预警、上传批次或已停用耗材。",
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": [
                        "loans",
                        "schedules",
                        "preparations",
                        "purchases",
                        "procurement",
                        "templates",
                        "counts",
                        "alerts",
                        "upload_batches",
                        "upload_batch",
                        "reference_files",
                        "archived_items",
                    ],
                    "description": "业务记录类别",
                },
                "query": {"type": "string", "description": "筛选关键词（如耗材名、借用人、未归还、已逾期）"},
                "overdue_only": {"type": "boolean", "description": "查询借用记录时是否只看已逾期未归还"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "batch_id": {"type": "string", "description": "kind 为 upload_batch 时的上传批次编号"},
            },
            "required": ["kind"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "history_search",
        "description": "查询库存变动与业务操作流水历史。",
        "parameters": {
            "type": "object",
            "properties": {
                "q": {"type": "string", "description": "耗材名称或备注关键词"},
                "actor": {"type": "string", "description": "操作人姓名"},
                "action": {"type": "string", "description": "动作类型，如 consume、borrow、return、inbound"},
                "from_date": {"type": "string", "description": "起始日期 YYYY-MM-DD"},
                "to_date": {"type": "string", "description": "截止日期 YYYY-MM-DD"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "read_attachment",
        "description": "读取当前对话已上传的表格或图片附件说明。",
        "parameters": {
            "type": "object",
            "properties": {
                "attachment_id": {"type": "string", "description": "对话中的附件 ID"},
            },
            "required": ["attachment_id"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "prepare_attachment",
        "description": "将表格或已识别的图片清单与当前库存比对，生成实验准备或清单核对预览。",
        "parameters": {
            "type": "object",
            "properties": {
                "attachment_id": {"type": "string", "description": "附件 ID"},
                "course": {"type": "string", "description": "课程或实验名称"},
                "category": {"type": "string", "description": "限定取用科目"},
                "lab": {"type": "string", "description": "限定取用房间"},
                "location_code": {"type": "string", "description": "限定取用柜位"},
                "starts_at": {"type": "string", "description": "实验开始时间"},
                "ends_at": {"type": "string", "description": "实验结束时间"},
                "payload": {"type": "object", "description": "图片清单识别行 rows 等附加参数"},
            },
            "required": ["attachment_id"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "inventory_import_preview",
        "description": "预览 Excel/CSV 库存导入、实盘清点或保存历史参考表。",
        "parameters": {
            "type": "object",
            "properties": {
                "attachment_id": {"type": "string", "description": "Excel/CSV 附件 ID"},
                "mode": {
                    "type": "string",
                    "enum": ["add", "replace", "count", "count_add", "count_full", "reference"],
                    "description": "导入或清点模式",
                },
                "category": {"type": "string", "description": "所属科目"},
                "lab": {"type": "string", "description": "所属房间"},
                "location_code": {"type": "string", "description": "所属柜位"},
                "sum_parts": {"type": "boolean", "description": "同一表内重复行是否累加合并"},
            },
            "required": ["attachment_id"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "business_preview",
        "description": "生成待教师确认的业务变更预览（不会直接修改数据库，需教师点击确认后才执行）。",
        "parameters": {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "description": "业务操作类型，如 stock、bulk、mixed、purchase、procurement、schedule、preparation、preparation_update、execute_schedule、cancel_schedule、template、metadata、create_item、transfer、archive_location、location_details、alert、import、prepare、prepare_remap、undo、undo_batch、archive_item、restore_item、save_reference、remove_reference",
                },
                "payload": {
                    "type": "object",
                    "description": "与 kind 对应的结构化业务参数",
                },
            },
            "required": ["kind", "payload"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "analyze_attachments",
        "description": "在受限沙箱中对当前对话附件运行只读 Python 统计分析脚本。",
        "parameters": {
            "type": "object",
            "properties": {
                "attachment_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "要分析的附件 ID 列表",
                },
                "code": {"type": "string", "description": "只读 Python 分析代码"},
            },
            "required": ["attachment_ids", "code"],
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "export_inventory",
        "description": "按筛选条件导出库存 Excel 文件并返回下载链接。",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "category": {"type": "string"},
                "lab": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "export_history",
        "description": "按筛选条件导出历史流水 Excel 文件并返回下载链接。",
        "parameters": {
            "type": "object",
            "properties": {
                "q": {"type": "string"},
                "actor": {"type": "string"},
                "action": {"type": "string"},
                "from_date": {"type": "string"},
                "to_date": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    {
        "type": "function",
        "name": "export_task",
        "description": "导出指定任务预览或执行结果的报告表格。",
        "parameters": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "任务 ID"},
            },
            "required": ["task_id"],
            "additionalProperties": False,
        },
    },
]


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str | None = Field(default=None, max_length=300)
    q: str | None = Field(default=None, max_length=300)
    category: str | None = Field(default=None, max_length=100)
    lab: str | None = Field(default=None, max_length=50)
    location_code: str | None = Field(default=None, max_length=150)
    limit: int | None = Field(default=None, ge=1, le=2000)
    summary: bool = False
    offset: int = Field(default=0, ge=0, le=1000000)
    starts_at: str | None = Field(default=None, max_length=40)
    ends_at: str | None = Field(default=None, max_length=40)
    kind: str | None = Field(default=None, max_length=50)
    overdue_only: bool = False
    actor: str | None = Field(default=None, max_length=100)
    action: str | None = Field(default=None, max_length=50)
    from_date: str | None = Field(default=None, max_length=10)
    to_date: str | None = Field(default=None, max_length=10)
    attachment_id: str | None = Field(default=None, max_length=100)
    mode: str | None = Field(default=None, max_length=30)
    course: str | None = Field(default=None, max_length=200)
    payload: dict[str, Any] | None = None
    attachment_ids: list[str] = Field(default_factory=list, max_length=8)
    code: str | None = Field(default=None, max_length=50000)
    task_id: str | None = Field(default=None, max_length=100)
    batch_id: str | None = Field(default=None, max_length=100)
    sum_parts: bool = False


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def context_stock_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    fields = (
        "id",
        "item_name",
        "spec",
        "category",
        "lab",
        "physical_room",
        "location_code",
        "unit",
        "available_quantity",
    )
    return [{key: row.get(key) for key in fields} for row in rows[:30]]


def _inventory_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    fields = (
        "owned_quantity",
        "ready_quantity",
        "available_quantity",
        "borrowed_quantity",
        "reserved_quantity",
        "cleaning",
        "repair",
        "quarantine",
    )
    units: dict[str, dict[str, Any]] = {}
    for row in rows:
        unit = row.get("unit") or ""
        group = units.setdefault(unit, {"item_count": 0, **dict.fromkeys(fields, Decimal(0))})
        group["item_count"] += 1
        for field in fields:
            group[field] += stock.number(row.get(field) or "0")
    return {
        "type": "inventory_summary",
        "item_count": len(rows),
        "lab_count": len({physical_room(row) for row in rows}),
        "location_count": len({(row["lab"], row["location_code"]) for row in rows}),
        "low_stock_count": sum(bool(row["low_stock"]) for row in rows),
        "units": [
            {
                "unit": unit,
                "item_count": group["item_count"],
                **{field: format((Decimal(0) if group[field] == 0 else group[field].normalize()), "f") for field in fields},
            }
            for unit, group in sorted(units.items())
        ],
    }


def _attachments(conn: sqlite3.Connection, conversation_id: str, attachment_ids: list[str]) -> list[dict[str, Any]]:
    output = []
    for attachment_id in attachment_ids:
        row = conn.execute(
            "SELECT * FROM chat_attachments WHERE id=? AND conversation_id=?",
            (attachment_id, conversation_id),
        ).fetchone()
        if not row:
            raise ValueError("附件不属于当前对话")
        output.append(dict(row))
    return output


def _find_attachment(attachments: list[dict[str, Any]], attachment_id: str) -> dict[str, Any] | None:
    return next((row for row in attachments if row["id"] == attachment_id), None)


def inventory_search_scope(conn: sqlite3.Connection, category: str | None, lab: str | None) -> tuple[str | None, str | None]:
    if not lab:
        return category, lab
    for row in conn.execute("SELECT DISTINCT category FROM inventory_items WHERE category IS NOT NULL"):
        subject = row["category"]
        match = re.fullmatch(re.escape(subject) + r"\s*(\d{3})\s*(?:房间|实验室)?", lab)
        if match and (not category or category == subject):
            return subject, match[1]
    match = re.fullmatch(r"(\d{3})\s*(?:房间|实验室)", lab)
    return category, match[1] if match else lab


def checklist_chat_scope(conn: sqlite3.Connection, message: str) -> dict[str, str]:
    clauses = re.findall(r"(?:从|取自|取用科目[为是：:]?)\s*([^。！？；;]+)", message)
    source = clauses[-1] if clauses else message
    rooms = set(re.findall(r"(\d{3})\s*(?:房间|实验室)", source))
    rooms.update(re.findall(r"(?:房间|实验室)\s*(\d{3})(?![A-Za-z0-9-])", source))
    cabinets = {
        match.casefold()
        for match in re.findall(r"(?<![A-Za-z0-9-])([A-Za-z0-9][A-Za-z0-9-]*)\s*(?:号\s*)?柜", source)
    }
    if not clauses and not (rooms or cabinets):
        return {}
    sites = conn.execute("SELECT DISTINCT category, location_code FROM inventory_items")
    subjects: set[str] = set()
    codes: set[str] = set()
    for site in sites:
        if clauses and site["category"] and site["category"] in source:
            subjects.add(site["category"])
        codes.update(code for code in cabinet_codes(site["location_code"]) if code.casefold() in cabinets)
    scope: dict[str, str] = {}
    if len(subjects) == 1:
        scope["category"] = next(iter(subjects))
    if len(rooms) == 1:
        scope["lab"] = next(iter(rooms))
    if len(cabinets) == 1:
        scope["location_code"] = next(iter(codes)) if len(codes) == 1 else next(iter(cabinets))
    return scope


def check_saved_classroom_scope(conn: sqlite3.Connection, kind: str, payload: dict[str, Any], message: str) -> None:
    if kind == "mixed":
        for step in payload["operations"]:
            check_saved_classroom_scope(conn, step["kind"], step["payload"], message)
    if kind != "prepare":
        return
    scope = checklist_chat_scope(conn, message)
    if not scope:
        return
    preview = conn.execute(
        "SELECT rows FROM upload_previews WHERE id=? AND mode='prepare'",
        (payload["preview_id"],),
    ).fetchone()
    if not preview:
        return
    for row in json.loads(preview["rows"]):
        if row["row_number"] in payload["selected_rows"]:
            for location in row["locations"]:
                require_scope(stock.ensure_balance(conn, location["item_id"]), scope)


def _mentioned_scope(field: str, names: set[str], text: str) -> set[str]:
    if field == "category":
        return {name for name in names if re.search(re.escape(name) + r"(?!课)", text)}
    return {
        name
        for name in names
        if re.search(r"(?<![a-zA-Z0-9])" + re.escape(name) + r"(?![a-zA-Z0-9])", text, re.I)
    }


def bind_chat_scope(
    conn: sqlite3.Connection,
    kind: str,
    payload: dict[str, Any],
    message: str,
    conversation_id: str | None = None,
    message_id: int | None = None,
) -> None:
    if kind == "prepare":
        for field, value in checklist_chat_scope(conn, message).items():
            if payload.get(field) and payload[field] != value:
                raise ValueError("清单参数与消息中指定的取用范围不一致")
            payload[field] = value
        return
    if kind == "mixed":
        for step in payload["operations"]:
            bind_chat_scope(conn, step["kind"], step["payload"], message, conversation_id, message_id)
        return

    lines = (
        payload.get("operations", [])
        if kind == "bulk"
        else [payload]
        if kind == "stock"
        else payload.get("lines", [])
        if kind in ("preparation", "preparation_update", "schedule")
        else []
    )

    prior_messages: list[str] = []
    if conversation_id is not None and message_id is not None:
        prior_messages = [
            str(turn["content"])
            for turn in conn.execute(
                """
                SELECT content FROM chat_messages
                WHERE conversation_id=? AND role='user' AND id<?
                ORDER BY id DESC LIMIT 8
                """,
                (conversation_id, message_id),
            ).fetchall()
        ]

    for line in lines:
        line.pop("source_quote", None)
        if line.get("action") not in ("consume", "borrow"):
            continue
        ids = line.get("item_ids", [line.get("item_id")])
        if not ids or ids[0] is None:
            continue
        item = stock.ensure_balance(conn, ids[0])
        if line.get("lab"):
            category, lab = inventory_search_scope(conn, line.get("category"), line["lab"])
            line.update(lab=lab)
            if category:
                line.update(category=category)
        siblings = [
            dict(row)
            for row in conn.execute(
                """
                SELECT category, lab, location_code
                FROM inventory_items
                WHERE active=1 AND normalized_name=? AND coalesce(spec,'')=coalesce(?,'')
                """,
                (item["normalized_name"], item["spec"]),
            ).fetchall()
        ]
        sites = {tuple(row[field] for field in SCOPE_FIELDS) for row in siblings}
        grounded: dict[str, Any] = {}
        for field in SCOPE_FIELDS:
            names = {row[field] for row in siblings if row[field]}
            if field == "lab":
                names.update(physical_room(row) for row in siblings if row["lab"])
            mentioned = _mentioned_scope(field, names, message)
            if len(mentioned) == 1:
                requested = next(iter(mentioned))
                same_room = (
                    field == "lab"
                    and line.get(field) == item["lab"]
                    and requested == physical_room(item)
                )
                if line.get(field) and line[field] != requested and not same_room:
                    raise ValueError("选定的库存与消息中的取用范围不一致，请核对科目和柜位")
                line[field] = requested
                grounded[field] = requested
            elif len(mentioned) > 1:
                target_val = line.get(field) or item.get(field)
                if target_val in mentioned:
                    line[field] = target_val
                    grounded[field] = target_val
                elif field == "lab" and physical_room(item) in mentioned:
                    line[field] = physical_room(item)
                    grounded[field] = physical_room(item)
            elif prior_messages:
                for prior_msg in prior_messages:
                    prior_mentioned = _mentioned_scope(field, names, prior_msg)
                    if not prior_mentioned:
                        continue
                    if len(prior_mentioned) == 1:
                        requested = next(iter(prior_mentioned))
                        same_room = (
                            field == "lab"
                            and line.get(field) == item["lab"]
                            and requested == physical_room(item)
                        )
                        if not line.get(field) or line.get(field) == requested or same_room:
                            line[field] = requested
                            grounded[field] = requested
                    else:
                        target_val = line.get(field) or item.get(field)
                        if target_val in prior_mentioned:
                            line[field] = target_val
                            grounded[field] = target_val
                        elif field == "lab" and physical_room(item) in prior_mentioned:
                            line[field] = physical_room(item)
                            grounded[field] = physical_room(item)
                    break

        for key in ids:
            require_scope(stock.ensure_balance(conn, key), line)
        if len(sites) > 1:
            matching_sites = {
                tuple(row[field] for field in SCOPE_FIELDS)
                for row in siblings
                if in_scope(row, grounded)
            }
            if len(matching_sites) != 1:
                raise ValueError("此耗材有多个存放位置，请说明本次实际取用的科目、房间和柜位")


def _run_read_tool(
    conn: sqlite3.Connection,
    conversation_id: str,
    name: str,
    args: dict[str, Any],
    attachments: list[dict[str, Any]],
    history_fn,
) -> dict[str, Any]:
    from ..domain import catalog

    if name == "inventory_search":
        query = str(args.get("query") or "")
        category, lab = inventory_search_scope(conn, args.get("category"), args.get("lab"))
        limit = min(max(int(args.get("limit") or 30), 1), 100)
        starts_at = args.get("starts_at")
        ends_at = args.get("ends_at")
        if args.get("summary"):
            return _inventory_summary(
                search_items(
                    conn,
                    query,
                    category,
                    lab,
                    limit=1_000_000,
                    starts_at=starts_at,
                    ends_at=ends_at,
                    location_code=args.get("location_code"),
                )
            )
        all_rows = search_items(
            conn,
            query,
            category,
            lab,
            limit=1_000_000,
            starts_at=starts_at,
            ends_at=ends_at,
            location_code=args.get("location_code"),
        )
        offset = max(int(args.get("offset") or 0), 0)
        rows = all_rows[offset : offset + limit]
        result: dict[str, Any] = {
            "type": "inventory",
            "rows": rows,
            "total_count": len(all_rows),
            "offset": offset,
            "next_offset": offset + len(rows) if offset + len(rows) < len(all_rows) else None,
            "summary": _inventory_summary(all_rows),
            "search": {
                "q": query,
                "category": category,
                "lab": lab,
                "starts_at": starts_at,
                "ends_at": ends_at,
                "location_code": args.get("location_code"),
            },
        }
        reference_rows = catalog.references(
            conn, category or "", query, lab or "", args.get("location_code") or ""
        )
        result["reference_count"] = len(reference_rows)
        result["reference_rows"] = reference_rows[offset : offset + limit]
        if not rows and lab and not args.get("location_code"):
            result["available_labs"] = [
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT lab FROM inventory_items WHERE lab IS NOT NULL ORDER BY lab"
                )
            ]
            supplied_lab = str(lab).strip()
            if supplied_lab not in result["available_labs"]:
                candidates = conn.execute(
                    "SELECT DISTINCT lab, location_code FROM inventory_items "
                    "WHERE lab IS NOT NULL AND location_code IS NOT NULL"
                ).fetchall()
                matches = [
                    (row["lab"], row["location_code"])
                    for row in candidates
                    if supplied_lab.casefold() == f'{row["lab"]}{row["location_code"]}'.strip().casefold()
                ]
                if len(matches) == 1:
                    actual_lab, location_code = matches[0]
                    scoped = _run_read_tool(
                        conn,
                        conversation_id,
                        name,
                        {**args, "lab": actual_lab, "location_code": location_code},
                        attachments,
                        history_fn,
                    )
                    if scoped["total_count"]:
                        result = scoped
                        result["resolved_scope"] = {
                            "lab": actual_lab,
                            "location_code": location_code,
                            "source": "exact_database_name_and_location_match",
                        }
            if not result["rows"]:
                result["query_guidance"] = (
                    "请保留完整耗材名称，使用 available_labs 中的实际实验室名称重新查询。柜子编号不属于实验室名称。"
                )
        return result

    if name == "workflow_query":
        kind = str(args.get("kind") or "")
        limit = min(max(int(args.get("limit") or 40), 1), 100)
        needle = str(args.get("query") or "").casefold()
        if kind == "alerts":
            data = list_alerts(conn)
            for item in data:
                alert = conn.execute(
                    "SELECT event_id, acknowledged, snooze_until FROM alert_states WHERE item_id=?",
                    (item["id"],),
                ).fetchone()
                if alert:
                    item.update(dict(alert))
            if needle and needle not in {
                "预警",
                "低库存",
                "库存预警",
                "缺货",
                "不足",
                "告警",
                "alerts",
                "low_stock",
            }:
                data = [item for item in data if needle in json_text(item).casefold()]
            return {"type": "alerts", "total_count": len(data), "rows": data[:limit]}

        if kind == "upload_batch":
            batch = next((row for row in uploads.batches(conn) if row["id"] == args.get("batch_id")), None)
            if not batch:
                raise ValueError("请先查询上传批次，再填写实际批次编号")
            return {
                "type": kind,
                "batch_id": batch["id"],
                "filename": batch["filename"],
                "rows": uploads.batch_detail(conn, batch["id"]),
            }

        if kind in {"upload_batches", "reference_files", "archived_items"}:
            records = {
                "upload_batches": uploads.batches,
                "reference_files": catalog.reference_files,
                "archived_items": catalog.archived_items,
            }[kind](conn)
            return {
                "type": kind,
                "rows": [row for row in records if needle in json_text(row).casefold()][:limit],
            }

        sql_map = {
            "loans": ("SELECT * FROM loans ORDER BY id DESC LIMIT 1000", "item_id"),
            "schedules": ("SELECT * FROM schedules ORDER BY id DESC LIMIT 1000", None),
            "purchases": ("SELECT * FROM purchase_orders WHERE item_id IS NOT NULL ORDER BY id DESC LIMIT 1000", "item_id"),
            "procurement": ("SELECT * FROM purchase_orders WHERE item_id IS NULL ORDER BY id DESC LIMIT 1000", None),
            "templates": ("SELECT * FROM lesson_templates ORDER BY id DESC LIMIT 1000", None),
            "counts": ("SELECT * FROM stock_counts ORDER BY id DESC LIMIT 1000", "item_id"),
            "preparations": ("SELECT * FROM preparations ORDER BY id DESC LIMIT 1000", None),
        }
        if kind not in sql_map:
            raise ValueError("请选择借还、实验安排、采购、模板、清点或预警记录")
        sql, item_field = sql_map[kind]
        rows = [dict(row) for row in conn.execute(sql).fetchall()]
        item_map: dict[int, dict[str, Any]] = {}
        if item_field and rows:
            ids = {int(row[item_field]) for row in rows if row.get(item_field) is not None}
            if ids:
                item_map = stock.views(conn, ids)

        receipts_by_order: dict[int, list[dict[str, Any]]] = {}
        if kind == "procurement" and rows:
            order_ids = [int(row["id"]) for row in rows]
            placeholders = ",".join("?" for _ in order_ids)
            for rec in conn.execute(
                f"SELECT * FROM purchase_receipts WHERE order_id IN ({placeholders}) ORDER BY id",
                order_ids,
            ).fetchall():
                receipts_by_order.setdefault(int(rec["order_id"]), []).append(dict(rec))

        matched = []
        open_loans = 0
        now_iso = datetime.now(UTC).isoformat()
        loan_open_terms = {"未归还", "未还", "待归还", "借出中", "在借", "open", "unreturned"}
        loan_closed_terms = {"已归还", "已还", "returned"}
        loan_overdue_terms = {"逾期", "超期", "已逾期", "overdue"}

        for row in rows:
            if kind in ("templates", "schedules", "preparations") and row.get("lines"):
                row["lines"] = json.loads(row["lines"])
            if kind == "procurement":
                row["receipts"] = receipts_by_order.get(int(row["id"]), [])
            if item_field and row.get(item_field) is not None:
                iid = int(row[item_field])
                row["item"] = item_map.get(iid) or stock.view(conn, iid)
                if kind == "loans":
                    is_open = stock.number(row["outstanding"]) > 0
                    row["is_open"] = is_open
                    row["overdue"] = is_open and stock.moment(row["due_at"]) < now_iso
                    row["status_label"] = (
                        "已逾期未归还" if row["overdue"] else ("未归还" if is_open else "已归还")
                    )
                    if is_open:
                        open_loans += 1
            if kind == "loans" and args.get("overdue_only") and not row.get("overdue"):
                continue
            if needle:
                if kind == "loans" and needle in loan_open_terms:
                    if not row.get("is_open"):
                        continue
                elif kind == "loans" and needle in loan_closed_terms:
                    if row.get("is_open"):
                        continue
                elif kind == "loans" and needle in loan_overdue_terms:
                    if not row.get("overdue"):
                        continue
                elif needle not in json_text(row).casefold():
                    continue
            matched.append(row)

        payload_out: dict[str, Any] = {"type": kind, "total_count": len(matched), "rows": matched[:limit]}
        if kind == "loans":
            payload_out["open_count"] = open_loans
        return payload_out

    if name == "history_search":
        query_filters = {
            key: args.get(key)
            for key in ("q", "actor", "action", "from_date", "to_date")
            if args.get(key)
        }
        query_filters["limit"] = min(max(int(args.get("limit") or 40), 1), 100)
        if args.get("query") and not query_filters.get("q"):
            query_filters["q"] = args["query"]
        return {"type": "history", "rows": history_fn(conn, query_filters)}

    if name == "read_attachment":
        from ..attachments import tables

        attachment = _find_attachment(attachments, str(args.get("attachment_id") or ""))
        if not attachment:
            raise ValueError("附件不存在，请选择此对话中的附件")
        if attachment["content_type"].startswith("image/"):
            return {
                "type": "image_attachment",
                "attachment_id": attachment["id"],
                "filename": attachment["filename"],
                "instruction": (
                    "使用当前图片输入识别完整清单，调用 prepare_attachment，payload.rows 填写 "
                    "name、spec、unit、required_quantity、action、source_row。看不清的数量使用 null，"
                    "名称看不清时填“名称待核对”。请教师更正，不猜测。"
                ),
            }
        data = tables(Path(attachment["path"]), arithmetic=True)
        encoded = json_text(data)
        if len(encoded.encode()) > 500_000:
            raise ValueError("表格内容过多，请选择较小的工作表，或使用临时分析程序整理")
        return {
            "type": "attachment",
            "attachment_id": attachment["id"],
            "filename": attachment["filename"],
            "sheets": data,
        }

    if name in {"prepare_attachment", "inventory_import_preview"}:
        attachment = _find_attachment(attachments, str(args.get("attachment_id") or ""))
        if not attachment:
            raise ValueError("请先在此对话附加 Excel 文件")
        path = Path(attachment["path"])
        if name == "prepare_attachment":
            if attachment["content_type"].startswith("image/") or (args.get("payload") or {}).get("rows"):
                result = uploads.checklist(
                    conn,
                    (args.get("payload") or {}).get("rows") or [],
                    attachment["filename"],
                    attachment_id=attachment["id"],
                    scope=args,
                    file_hash=attachment.get("sha256") or hashlib.sha256(path.read_bytes()).hexdigest(),
                )
            else:
                result = uploads.preparation(
                    conn,
                    path,
                    str(args.get("course") or ""),
                    commit=False,
                    scope=args,
                    filename=attachment["filename"],
                )
                result["attachment_id"] = attachment["id"]
            return {"type": "preparation", **result}

        mode = str(args.get("mode") or "add")
        if attachment["content_type"].startswith("image/"):
            raise ValueError("库存实盘和历史参考请使用 XLS、XLSX 或 CSV 文件")
        if mode == "reference":
            result = catalog.preview_reference(
                conn,
                path,
                attachment["filename"],
                args.get("category") or "",
                args.get("lab") or "",
                commit=False,
            )
            return {"type": "inventory_import", **result}
        result = uploads.preview_import(
            conn,
            path,
            attachment["filename"],
            mode,
            str(args.get("category") or ""),
            commit=False,
            lab=args.get("lab"),
            location_code=args.get("location_code"),
            sum_parts=args.get("sum_parts", False),
        )
        return {"type": "inventory_import", **result}

    if name == "export_inventory":
        from .. import exports

        content = export_inventory_workbook(
            conn,
            q=str(args.get("query") or ""),
            lab=args.get("lab") or None,
            category=args.get("category") or None,
        )
        return {
            "type": "export",
            **exports.save(
                conn,
                conversation_id,
                content,
                "inventory.xlsx",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ),
        }

    if name == "export_history":
        from .. import exports

        filters = normalize_history_filters(
            {key: args[key] for key in ("q", "actor", "action", "from_date", "to_date") if args.get(key)}
        )
        if args.get("query") and not filters.get("q"):
            filters["q"] = args["query"]
        rows = history_fn(conn, filters, all_rows=True)
        content = exports.history_workbook(rows, filters)
        return {
            "type": "export",
            "row_count": len(rows),
            "filters": filters,
            **exports.save(
                conn,
                conversation_id,
                content,
                "history.xlsx",
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            ),
        }

    if name == "export_task":
        from ..exports import task_report

        return task_report(conn, conversation_id, str(args.get("task_id") or ""))

    raise ValueError("不支持此查询")


run_read_tool = _run_read_tool
inventory_summary = _inventory_summary
attachments_for_conversation = _attachments
find_attachment = _find_attachment
