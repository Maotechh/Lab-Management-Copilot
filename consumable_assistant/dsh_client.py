"""Compatibility wrapper around offline voice transcription (voice_client)."""
from __future__ import annotations

from .voice_client import (
    VoiceServiceUnavailable as DSHUnavailable,
)
from .voice_client import (
    canonical_voice_wave,
    transcribe,
)
from .voice_client import (
    voice_service_url as gateway_url,
)


def cancel_dsh(run_id: str) -> None:
    """No-op: Python Agent runs execute in-process and check cancel_requested directly."""
    return None


__all__ = [
    "DSHUnavailable",
    "cancel_dsh",
    "canonical_voice_wave",
    "gateway_url",
    "transcribe",
]