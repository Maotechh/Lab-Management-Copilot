from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..normalization import (
    SPEC_UNITS,
    UNIT_WORDS,
    chinese_number_to_int,
    clean_cell,
    normalize_text,
    parse_float,
)
from .history import ACTION_LABELS
from .inventory_query import transaction_candidates


@dataclass
class QuantityMatch:
    value: float | None
    unit: str | None
    span: tuple[int, int] | None


CLAUSE_SPLIT_RE = re.compile(r"[，,；;。.!?！？\n\r]+")
CONSUME_ALL_WORDS = [
    "用光",
    "用完",
    "用尽",
    "耗尽",
    "全部用掉",
    "全用掉",
    "全部用完",
    "全用完",
]


def parse_local_operations(
    conn: sqlite3.Connection, text: str
) -> list[dict[str, Any]]:
    clauses = [
        segment.strip() for segment in CLAUSE_SPLIT_RE.split(text) if segment.strip()
    ]
    if not clauses and text.strip():
        clauses = [text.strip()]
    operations: list[dict[str, Any]] = []
    previous_item_query: str | None = None
    for idx, clause in enumerate(clauses):
        operation = parse_local_clause(conn, clause, idx, previous_item_query)
        if not operation:
            continue
        operations.append(operation)
        if operation.get("item_query"):
            previous_item_query = str(operation["item_query"])
    if not operations and text.strip():
        operation = parse_local_clause(conn, text.strip(), 0, None)
        if operation:
            operations.append(operation)
    return operations


def parse_local_clause(
    conn: sqlite3.Connection,
    clause: str,
    index: int,
    previous_item_query: str | None,
) -> dict[str, Any] | None:
    quantity_match = extract_quantity(clause)
    action = infer_action(clause)
    item_query = clean_item_query(clause, quantity_match.span)
    if not item_query and previous_item_query:
        item_query = previous_item_query
    if (
        item_query
        and previous_item_query
        and item_query in {"盒子", "盒", "箱", "袋", "包", "套", "瓶", "支", "个"}
    ):
        item_query = f"{previous_item_query} {item_query}"

    quantity_value = quantity_match.value
    threshold_value = quantity_value if action == "threshold" else None
    unit_value = quantity_match.unit
    candidates = transaction_candidates(conn, item_query or clause, limit=8)
    quantity_mode = None
    if (
        action == "consume"
        and is_consume_all_phrase(clause)
        and (quantity_value is None or quantity_value <= 0)
    ):
        quantity_mode = "all_available"
        if candidates:
            quantity_value = float(candidates[0].get("quantity") or 0)
            unit_value = unit_value or candidates[0].get("unit")
    needs_review = action == "needs_review" or not candidates
    if quantity_value is None and action not in {"borrow", "return", "threshold"}:
        needs_review = True
    if action in {"borrow", "return"} and quantity_value is None:
        needs_review = True
    if action == "threshold" and threshold_value is None:
        needs_review = True
    if action == "needs_review" and not item_query and quantity_value is None:
        return None

    return {
        "id": f"op-{index}",
        "raw_text": clause,
        "action": action,
        "action_label": ACTION_LABELS.get(action, action),
        "quantity": quantity_value,
        "unit": unit_value,
        "threshold": threshold_value,
        "item_query": item_query or clause,
        "candidates": candidates,
        "needs_review": needs_review,
        "message": build_preview_message(action, quantity_value, candidates),
        "confidence": None,
        "quantity_mode": quantity_mode,
    }


def parse_transaction_preview(
    conn: sqlite3.Connection,
    text: str,
    *,
    enabled_fn: Callable[[], bool] | None = None,
    parser_fn: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    from .. import services
    from ..genai import AI_REQUIRED, AIUnavailable

    check_enabled = enabled_fn or services.model_is_enabled
    run_parser = parser_fn or services.parse_inventory_message

    if AI_REQUIRED and not check_enabled():
        raise AIUnavailable("AI 凭据尚未配置，输入已保留，请联系管理员")
    model_result = None
    model_name = None
    model_error = None
    engine = "institutional"
    if check_enabled():
        try:
            model_result = run_parser(text)
        except Exception as exc:
            model_error = str(exc)[:160]
            model_result = None
            if AI_REQUIRED:
                raise AIUnavailable(
                    "校内 AI 暂时不可用，输入已保留，请重试或使用明确的库存操作表单"
                ) from exc
        if model_result:
            model_name = str(model_result.get("model") or "")
            engine = str(model_result.get("provider") or model_name or "institutional")

    local_operations = parse_local_operations(conn, text)
    local_split_used = False
    if not model_result:
        return {
            "operations": local_operations,
            "engine": engine,
            "model_name": None,
            "model_enabled": check_enabled(),
            "model_error": model_error,
            "local_split_used": len(local_operations) > 1,
        }

    if (
        model_result
        and isinstance(model_result.get("operations"), list)
        and model_result["operations"]
    ):
        operations_data = model_result["operations"]
    else:
        operations_data = [model_result or {}]

    clauses = [
        segment.strip() for segment in CLAUSE_SPLIT_RE.split(text) if segment.strip()
    ]
    global_conditional = bool(re.search(r"^\s*(?:如果|假如)|(?:不是|改口)\s*$", text))
    operations = []
    for idx, op in enumerate(operations_data):
        if not isinstance(op, dict):
            op = {}
        raw_item_query = (
            clean_cell(op.get("item_query")) or clean_cell(op.get("item_name")) or text
        )
        if len(operations_data) == 1:
            clause_text = text
        elif len(clauses) == len(operations_data):
            clause_text = clauses[idx]
        else:
            needle = normalize_text(raw_item_query)
            matched = [c for c in clauses if needle and needle in normalize_text(c)]
            if len(matched) != 1:
                tokens = [
                    tok
                    for tok in re.findall(r"[a-z0-9.]+|[\u4e00-\u9fff]+", needle)
                    if tok
                ]
                if tokens:
                    matched = [
                        c
                        for c in clauses
                        if all(tok in normalize_text(c) for tok in tokens)
                    ]
            clause_text = matched[0] if len(matched) == 1 else ""
        action = normalize_action(
            op.get("action") if "action" in op else infer_action(clause_text or text)
        )
        review_scope = text if (global_conditional or not clause_text) else clause_text
        if requires_intent_review(review_scope):
            action = "needs_review"
        item_query = clean_item_query(raw_item_query, None)
        quantity_value = parse_number_value(op.get("quantity")) if op else None
        threshold_value = parse_number_value(op.get("threshold")) if op else None

        local_quantity_match = (
            extract_quantity(clause_text or text)
            if not op
            else QuantityMatch(None, None, None)
        )
        if quantity_value is None and not op:
            quantity_value = local_quantity_match.value
            if not item_query:
                item_query = clean_item_query(
                    clause_text or text, local_quantity_match.span
                )

        unit_value = normalize_unit(op.get("unit")) if op else None
        if not unit_value and not op:
            unit_value = local_quantity_match.unit

        candidates = transaction_candidates(conn, item_query or text, limit=8)
        spec_source = (
            text
            if len(operations_data) == 1
            else f"{clause_text} {raw_item_query} {clean_cell(op.get('item_name')) or ''}"
        )
        specifications = set(
            re.findall(
                r"\d+(?:\.\d+)?(?:ml|mm|cm|kg|g|l)", normalize_text(spec_source)
            )
        )
        if specifications:
            candidates = [
                item
                for item in candidates
                if specifications.issubset(
                    set(
                        re.findall(
                            r"\d+(?:\.\d+)?(?:ml|mm|cm|kg|g|l)",
                            normalize_text(
                                str(item["item_name"])
                                + " "
                                + str(item.get("spec") or "")
                            ),
                        )
                    )
                )
            ]
        quantity_mode = None
        op_text = " ".join(
            clean_cell(part) or ""
            for part in [
                op.get("item_query"),
                op.get("item_name"),
                op.get("note"),
                clause_text or (text if len(operations_data) == 1 else ""),
            ]
        )
        if (
            action == "consume"
            and is_consume_all_phrase(op_text)
            and (quantity_value is None or quantity_value <= 0)
        ):
            quantity_mode = "all_available"
            if candidates:
                quantity_value = float(candidates[0].get("quantity") or 0)
                unit_value = unit_value or candidates[0].get("unit")
        needs_review = bool(op.get("needs_review")) if op else False
        if action == "needs_review" or not candidates:
            needs_review = True
        if quantity_value is None and action not in {"borrow", "return", "threshold"}:
            needs_review = True
        if action in {"borrow", "return"} and quantity_value is None:
            needs_review = True
        if action == "threshold" and threshold_value is not None:
            quantity_value = threshold_value

        action_label = ACTION_LABELS.get(action, action)
        qty_display = (
            f"{int(quantity_value) if quantity_value == int(quantity_value) else quantity_value}{unit_value or ''}"
            if quantity_value is not None
            else ""
        )
        display_raw = (
            text
            if len(operations_data) == 1
            else (
                clause_text
                or f"{action_label}：{item_query or raw_item_query}"
                + (f" × {qty_display}" if qty_display else "")
            )
        )
        operations.append(
            {
                "id": f"op-{idx}",
                "raw_text": display_raw,
                "action": action,
                "action_label": ACTION_LABELS.get(action, action),
                "quantity": quantity_value,
                "unit": unit_value,
                "threshold": threshold_value,
                "item_query": item_query or text,
                "candidates": candidates,
                "needs_review": needs_review,
                "message": build_preview_message(action, quantity_value, candidates),
                "confidence": op.get("confidence") if op else None,
                "quantity_mode": quantity_mode,
            }
        )

    if len(local_operations) > 1 and len(operations) <= 1:
        operations = local_operations
        local_split_used = True
    elif not operations:
        operations = local_operations or []

    return {
        "operations": operations,
        "engine": engine,
        "model_name": model_name or None,
        "model_enabled": check_enabled(),
        "model_error": model_error,
        "local_split_used": local_split_used,
    }


def infer_action(text: str) -> str:
    compact = normalize_text(text)
    if requires_intent_review(text):
        return "needs_review"
    if "不放回" in compact:
        return "consume"
    if any(word in compact for word in ["预警", "阈值", "最低库存", "安全库存"]):
        return "threshold"
    if any(word in compact for word in ["修正为", "改成", "调整为", "校正为", "改为"]):
        return "adjust"
    if any(word in compact for word in ["归还", "还回", "放回"]):
        return "return"
    if any(
        word in compact
        for word in ["入库", "买了", "采购", "补充", "新增", "到货", "增加", "添置"]
    ):
        return "inbound"
    if any(
        word in compact
        for word in [
            "不放回",
            "消耗",
            "用了",
            "用掉",
            "用完",
            "用光",
            "用尽",
            "耗尽",
            "使用了",
            "领用",
            "报废",
            "破损",
            "碎了",
            "出库",
            "减少",
        ]
    ):
        return "consume"
    if any(word in compact for word in ["借出", "借用", "借给", "暂借"]):
        return "borrow"
    if any(word in compact for word in ["取出", "拿走"]) and any(
        word in compact for word in ["回头", "之后", "稍后"]
    ):
        return "borrow"
    return "needs_review"


def requires_intent_review(text: str) -> bool:
    return bool(
        re.search(
            r"准备|计划|打算|如果|假如|预计|明天|下周|将要|需要买|要买|尚未|还没|未到货|(?:没有|没|未)(?:用|消耗|借|归还|采购)|不是|改口",
            text,
        )
    )


def is_consume_all_phrase(text: str) -> bool:
    compact = normalize_text(text)
    return any(word in compact for word in CONSUME_ALL_WORDS)


def normalize_action(value: Any) -> str:
    action = normalize_text(value)
    mapping = {
        "入库": "inbound",
        "新增": "inbound",
        "inbound": "inbound",
        "consume": "consume",
        "消耗": "consume",
        "用掉": "consume",
        "用完": "consume",
        "borrow": "borrow",
        "借出": "borrow",
        "return": "return",
        "归还": "return",
        "adjust": "adjust",
        "修正": "adjust",
        "threshold": "threshold",
        "预警": "threshold",
        "needs_review": "needs_review",
        "需要确认": "needs_review",
    }
    return mapping.get(action, "needs_review")


def parse_number_value(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, int | float):
        if isinstance(value, float) and math.isnan(value):
            return None
        return float(value)
    return parse_float(value)


def normalize_unit(value: Any) -> str | None:
    unit = clean_cell(value)
    return unit or None


def extract_quantity(text: str) -> QuantityMatch:
    unit_pattern = "|".join(
        re.escape(unit) for unit in sorted(UNIT_WORDS, key=len, reverse=True)
    )
    numeric_matches: list[QuantityMatch] = []
    for match in re.finditer(r"\d+(?:\.\d+)?", text):
        after = text[match.end() : match.end() + 8].strip().lower()
        if after.startswith((*SPEC_UNITS, "m ")):
            continue
        unit_match = re.match(rf"\s*({unit_pattern})", text[match.end() :])
        unit = unit_match.group(1) if unit_match else None
        end = match.end() + (unit_match.end() if unit_match else 0)
        numeric_matches.append(
            QuantityMatch(float(match.group(0)), unit, (match.start(), end))
        )
    if numeric_matches:
        with_unit = [item for item in numeric_matches if item.unit]
        return (with_unit or numeric_matches)[-1]
    chinese_match = re.search(
        rf"([零一二两三四五六七八九十百]+)\s*({unit_pattern})", text
    )
    if chinese_match:
        value = chinese_number_to_int(chinese_match.group(1))
        if value is not None:
            return QuantityMatch(
                float(value), chinese_match.group(2), chinese_match.span()
            )
    return QuantityMatch(None, None, None)


def clean_item_query(text: str, quantity_span: tuple[int, int] | None) -> str:
    working = text
    if quantity_span:
        start, end = quantity_span
        working = working[:start] + " " + working[end:]
    remove_words = [
        "我",
        "我们",
        "老师",
        "已经",
        "需要",
        "帮忙",
        "请",
        "入库",
        "买了",
        "采购",
        "补充",
        "补充了",
        "新增",
        "新增了",
        "到货",
        "增加",
        "增加了",
        "不放回",
        "消耗",
        "消耗了",
        "用了",
        "用掉",
        "用掉了",
        "用光",
        "用光了",
        "用完",
        "用完了",
        "用尽",
        "用尽了",
        "耗尽",
        "耗尽了",
        "使用了",
        "报废",
        "破损",
        "碎了",
        "出库",
        "减少",
        "借出",
        "借用",
        "借给",
        "暂借",
        "归还",
        "归还了",
        "还回",
        "放回",
        "放回了",
        "修正为",
        "修正了",
        "调整为",
        "校正为",
        "改成",
        "改成了",
        "改为",
        "预警",
        "阈值",
        "最低库存",
        "安全库存",
        "的",
        "了",
    ]
    for word in remove_words:
        working = working.replace(word, " ")
    working = re.sub(r"[，。,.；;：:\n\r]+", " ", working)
    return re.sub(r"\s+", " ", working).strip()


def build_preview_message(
    action: str, quantity: float | None, candidates: list[dict[str, Any]]
) -> str:
    if action == "needs_review":
        return "没有识别到明确的库存动作。"
    if quantity is None:
        return "没有识别到明确的数量。"
    if not candidates:
        return "没有找到匹配耗材。"
    return "已生成可确认的库存变更。"