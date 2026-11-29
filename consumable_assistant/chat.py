"""Backward-compatible facade for conversation state, tasks, and tool contracts."""
from __future__ import annotations

from .agent.prompts import CHAT_SYSTEM
from .agent.runtime import (
    MAX_MESSAGE_LENGTH,
    ChatMessageRequest,
    _cached_tool_result,
    _recent_history,
    _record_tool_call,
    authorize,
    conversation_view,
    new_conversation,
    process_message,
)
from .agent.tasks import (
    PlanChanged,
    _assistant_message,
    _business_task,
    _collect_refs,
    _edits_plan,
    _is_cancel,
    _is_confirm,
    _record_task_event,
    _refresh_stale_plan,
    _transaction_task,
    _validate_record_references,
    cancel_task,
    confirm_task,
    event,
    prepare_transaction_task,
)
from .agent.tools import (
    ToolArguments,
    _attachments,
    _find_attachment,
    _inventory_summary,
    _mentioned_scope,
    _run_read_tool,
    bind_chat_scope,
    check_saved_classroom_scope,
    checklist_chat_scope,
    context_stock_rows,
    inventory_search_scope,
    json_text,
)
from .chat_contracts import prompt_contracts, validate_payload
from .domain.dispatcher import (
    BUSINESS_TABLES,
    _business_records,
    _state_summary,
)
from .domain.dispatcher import (
    context_hash as _context_hash,
)
from .domain.dispatcher import (
    fill_versions as _fill_versions,
)
from .domain.dispatcher import (
    item_ids as _item_ids,
)
from .domain.dispatcher import (
    preview_dispatch as _preview_dispatch,
)
from .domain.dispatcher import (
    safe_result as _safe_result,
)

__all__ = [
    "BUSINESS_TABLES",
    "CHAT_SYSTEM",
    "ChatMessageRequest",
    "MAX_MESSAGE_LENGTH",
    "PlanChanged",
    "ToolArguments",
    "_assistant_message",
    "_attachments",
    "_business_records",
    "_business_task",
    "_cached_tool_result",
    "_collect_refs",
    "_context_hash",
    "_edits_plan",
    "_fill_versions",
    "_find_attachment",
    "_inventory_summary",
    "_is_cancel",
    "_is_confirm",
    "_item_ids",
    "_mentioned_scope",
    "_preview_dispatch",
    "_recent_history",
    "_record_task_event",
    "_record_tool_call",
    "_refresh_stale_plan",
    "_run_read_tool",
    "_safe_result",
    "_state_summary",
    "_transaction_task",
    "_validate_record_references",
    "authorize",
    "bind_chat_scope",
    "cancel_task",
    "check_saved_classroom_scope",
    "checklist_chat_scope",
    "confirm_task",
    "context_stock_rows",
    "conversation_view",
    "event",
    "inventory_search_scope",
    "json_text",
    "new_conversation",
    "prepare_transaction_task",
    "process_message",
    "prompt_contracts",
    "validate_payload",
]