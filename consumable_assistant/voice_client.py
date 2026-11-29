"""Local offline SenseVoice transcription client (127.0.0.1:8766/voice)."""
from __future__ import annotations

import io
import os
import wave
from urllib.parse import urlsplit

import httpx


class VoiceServiceUnavailable(RuntimeError):
    """Raised when the local offline voice transcription service is unavailable."""

    def __init__(self, message: str, code: str = "VOICE_UNAVAILABLE"):
        super().__init__(message)
        self.code = code


def voice_service_url() -> str:
    value = os.environ.get("LAB_VOICE_URL") or os.environ.get("LAB_DSH_URL", "http://127.0.0.1:8766")
    parsed = urlsplit(value)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.path not in ("", "/") or parsed.username:
        raise ValueError("语音识别服务地址必须是服务器本机 HTTP 接口")
    return value.rstrip("/")


def canonical_voice_wave(audio: bytes) -> bytes:
    try:
        if not audio.startswith(b"RIFF"):
            raise ValueError("录音格式必须是 WAV")
        with wave.open(io.BytesIO(audio), "rb") as source:
            if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, 16000):
                raise ValueError("录音必须是 16 kHz 单声道 PCM16 WAV")
            frames = source.getnframes()
            if not 0 < frames <= 16000 * 120:
                raise ValueError("录音必须短于两分钟且包含音频")
            pcm = source.readframes(frames)
            if len(pcm) != frames * 2:
                raise ValueError("录音文件不完整，请重新录音")
    except (wave.Error, EOFError) as exc:
        raise ValueError("录音格式无效，请重新录音") from exc
    result = io.BytesIO()
    with wave.open(result, "wb") as destination:
        destination.setparams((1, 2, 16000, frames, "NONE", "not compressed"))
        destination.writeframes(pcm)
    return result.getvalue()


def transcribe(audio: bytes) -> dict:
    wav = canonical_voice_wave(audio)
    try:
        with httpx.Client(trust_env=False, timeout=125) as client:
            response = client.post(
                voice_service_url() + "/voice",
                content=wav,
                headers={"Content-Type": "audio/wav"},
            )
            response.raise_for_status()
            payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("text", ""), str):
            raise VoiceServiceUnavailable("离线语音识别返回格式无效，请改用文字输入")
        return payload
    except VoiceServiceUnavailable:
        raise
    except (httpx.HTTPError, ValueError) as exc:
        raise VoiceServiceUnavailable("离线语音识别暂时不可用，请重试或改用文字输入") from exc