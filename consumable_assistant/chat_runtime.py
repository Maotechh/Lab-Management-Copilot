"""Backward-compatible facade for the in-process Python Agent runtime."""
from __future__ import annotations

from .agent.llm_client import LLMError as DSHUnavailable
from .agent.prompts import (
    CLARIFICATION_FIELDS,
    EXPLANATIONS,
    reply_guidance,
    verified_reply,
)
from .agent.prompts import (
    describe_run_failure as _describe_run_failure,
)
from .agent.prompts import (
    preview_reply as _preview_reply,
)
from .agent.prompts import (
    sanitize_model_reply as _sanitize_model_reply,
)
from .agent.runtime import (
    _registration_lookup,
    _sync_ai_health_from_run,
    cancel_run,
    claim,
    enqueue,
    execute_tool,
    expire_plans,
    finish,
    process_run,
    recover,
    retry_run,
    run_agent_loop,
    run_view,
)
from .agent.tasks import event
from .agent.tools import TOOL_NAMES

__all__ = [
    "CLARIFICATION_FIELDS",
    "DSHUnavailable",
    "EXPLANATIONS",
    "TOOL_NAMES",
    "_describe_run_failure",
    "_preview_reply",
    "_registration_lookup",
    "_sanitize_model_reply",
    "_sync_ai_health_from_run",
    "cancel_run",
    "claim",
    "enqueue",
    "event",
    "execute_tool",
    "expire_plans",
    "finish",
    "process_run",
    "recover",
    "reply_guidance",
    "retry_run",
    "run_agent_loop",
    "run_view",
    "verified_reply",
]