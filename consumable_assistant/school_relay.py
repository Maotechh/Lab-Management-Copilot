"""Compatibility wrapper for upstream gateway diagnostics (replaces old HTTP relay)."""
from __future__ import annotations

from fastapi import APIRouter

from .agent.llm_client import (
    clear_upstream_failure,
    recent_upstream_failure,
    record_upstream_failure,
    stream_client,
)

router = APIRouter()

__all__ = [
    "clear_upstream_failure",
    "recent_upstream_failure",
    "record_upstream_failure",
    "router",
    "stream_client",
]